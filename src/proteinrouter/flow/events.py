"""Telemetry: a thread-safe event bus with a bounded in-memory ring and an append-only JSONL log.

Every state change of a run is an event `{seq, ts, run_id, type, step, item, data}`:
`seq` is strictly increasing and survives restarts (runs/_events/events.jsonl, rotated by
size, plus runs/<id>/events.jsonl per run). Events carry statuses, counts, ids and
scrubbed messages only: never tool arguments or outputs.

Tool and provider statistics are folded from the same events, so a restart rebuilds them
from the log. Standard library only.
"""

from __future__ import annotations

import bisect
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

TYPES = (
    "run.queued", "run.started", "run.finished", "step.started", "step.progress", "step.finished",
    "step.failed", "item.done", "item.failed", "log", "spend", "approval.requested", "route.decided", "route.failover",
)
MAX_STR = 2000  # characters of any string in an event
KEEP_ROTATED = 3
DURATIONS_KEPT = 500  # per tool, for p50/p95
PROVIDERS = ("nvidia", "sciai", "japanfold", "local")


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _clean(value: Any, scrub: Callable[[str], str], depth: int = 0) -> Any:
    if isinstance(value, str):
        return scrub(value)[:MAX_STR]
    if isinstance(value, dict) and depth < 3:
        return {str(k)[:64]: _clean(v, scrub, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)) and depth < 3:
        return [_clean(v, scrub, depth + 1) for v in value[:50]]
    if isinstance(value, (bool, int, float)) or value is None:
        return value if not isinstance(value, float) or value == value and abs(value) != float("inf") else None
    return scrub(str(value))[:MAX_STR]


def _parse_line(raw: bytes | str) -> dict | None:
    """One stored event, or None for a corrupt or foreign line."""
    try:
        ev = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(ev, dict) or type(ev.get("seq")) is not int or ev["seq"] < 1 or not isinstance(ev.get("type"), str):
        return None
    return ev


def _read_lines(path: Path, tail_bytes: int | None = None):
    """Yield raw lines of a file (the last `tail_bytes` of it when given); never raises."""
    try:
        with path.open("rb") as fh:
            if tail_bytes is not None:
                size = fh.seek(0, os.SEEK_END)
                if size > tail_bytes:
                    fh.seek(size - tail_bytes)
                    fh.readline()  # drop the partial first line
                else:
                    fh.seek(0)
            for line in fh:
                yield line
    except OSError:
        return


class ToolStats:
    """calls, failures, p50/p95 and the last error per tool, folded from events."""

    def __init__(self):
        self.tools: dict[str, dict] = {}

    def observe(self, ev: dict) -> None:
        typ, d = ev.get("type"), ev.get("data")
        if not isinstance(d, dict):
            return
        if typ in ("item.done", "item.failed"):
            failed = typ == "item.failed"
        elif typ in ("step.finished", "step.failed") and d.get("map") is False:
            failed = typ == "step.failed"
        elif typ == "route.failover":  # a routed attempt that failed and was retried on another lane: one failed call of the lane it left
            failed, d = True, {"tool": d.get("from"), "duration_s": d.get("seconds"), "error": d.get("error")}
        else:
            return
        tool = d.get("tool")
        if not isinstance(tool, str) or not tool:
            return
        t = self.tools.get(tool)
        if t is None:
            t = self.tools[tool] = {"calls": 0, "failures": 0, "durations": [], "last_error": None, "last_used": None}
        t["calls"] += 1
        t["last_used"] = ev.get("ts")
        dur = d.get("duration_s")
        if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur >= 0:
            t["durations"].append(float(dur))
            if len(t["durations"]) > DURATIONS_KEPT:
                del t["durations"][0]
        if failed:
            t["failures"] += 1
            err = d.get("error")
            t["last_error"] = str(err)[:300] if err else "failed"

    @staticmethod
    def _pct(sorted_values: list[float], q: float) -> float | None:
        if not sorted_values:
            return None
        i = min(len(sorted_values) - 1, max(0, int(round(q * (len(sorted_values) - 1)))))
        return round(sorted_values[i], 3)

    def snapshot(self) -> tuple[dict, dict]:
        tools, providers = {}, {p: {"calls": 0, "failures": 0, "last_error": None, "_ts": ""} for p in PROVIDERS}
        for name, t in sorted(self.tools.items()):
            ds = sorted(t["durations"])
            tools[name] = {
                "calls": t["calls"], "failures": t["failures"], "p50_s": self._pct(ds, 0.5), "p95_s": self._pct(ds, 0.95),
                "last_error": t["last_error"], "last_used": t["last_used"],
            }
            p = providers.setdefault(name.split(".", 1)[0], {"calls": 0, "failures": 0, "last_error": None, "_ts": ""})
            p["calls"] += t["calls"]
            p["failures"] += t["failures"]
            if t["last_error"] and str(t["last_used"] or "") >= p["_ts"]:
                p["last_error"], p["_ts"] = t["last_error"], str(t["last_used"] or "")
        for p in providers.values():
            p.pop("_ts")
        return tools, providers


class EventBus:
    def __init__(
        self,
        root: str | Path | None = None,
        ring: int = 5000,
        max_bytes: int = 20 * 1024 * 1024,
        scrub: Callable[[str], str] | None = None,
        max_log_events_per_run: int = 20000,
    ):
        self.root = Path(root) if root is not None else None
        self.dir = self.root / "_events" if self.root is not None else None
        self.ring_size = max(10, ring)
        self.max_bytes = max(1024, max_bytes)
        self.scrub = scrub or (lambda s: s)
        self.max_log = max_log_events_per_run
        self._cv = threading.Condition()
        self._ring: list[dict] = []
        self._seq = 0
        self._fh = None
        self._size = 0
        self._log_counts: dict[str, int] = {}
        self.stats = ToolStats()
        self._load()

    def __del__(self):
        try:
            if self._fh:
                self._fh.close()
        except Exception:
            pass

    # ---- files

    def _files(self) -> list[Path]:
        """Global log files, oldest first."""
        if self.dir is None:
            return []
        base = self.dir / "events.jsonl"
        return [base.with_name(f"events.jsonl.{i}") for i in range(KEEP_ROTATED, 0, -1)] + [base]

    def _load(self) -> None:
        files = self._files()
        for path in files:  # statistics from the whole retained log, oldest first
            for raw in _read_lines(path):
                ev = _parse_line(raw)
                if ev:
                    self._seq = max(self._seq, ev["seq"])
                    self.stats.observe(ev)
        tail: list[dict] = []
        for path in reversed(files):  # the ring from the newest events
            got = [ev for ev in map(_parse_line, _read_lines(path, 4 * 1024 * 1024)) if ev]
            tail = got + tail
            if len(tail) >= self.ring_size:
                break
        tail.sort(key=lambda e: e["seq"])
        self._ring = tail[-self.ring_size:]

    def _open(self):
        if self._fh is None and self.dir is not None:
            path = self.dir / "events.jsonl"
            try:
                self.dir.mkdir(parents=True, exist_ok=True)
                self._size = path.stat().st_size if path.exists() else 0
                self._fh = path.open("ab")
                if self._size:  # a crash can leave a partial last line; start a new one
                    with path.open("rb") as rd:
                        rd.seek(-1, os.SEEK_END)
                        if rd.read(1) != b"\n":
                            self._fh.write(b"\n")
                            self._fh.flush()
            except OSError:
                self._fh = None
        return self._fh

    def _rotate(self) -> None:
        try:
            if self._fh:
                self._fh.close()
        except OSError:
            pass
        self._fh = None
        base = self.dir / "events.jsonl"
        try:
            for i in range(KEEP_ROTATED, 1, -1):
                src = base.with_name(f"events.jsonl.{i - 1}")
                if src.exists():
                    os.replace(src, base.with_name(f"events.jsonl.{i}"))
            os.replace(base, base.with_name("events.jsonl.1"))
        except OSError:
            pass
        self._size = 0

    # ---- write

    def emit(self, run_id: str, type: str, step: str | None = None, item: int | None = None, **data) -> dict | None:
        """Record one event; returns it (None if a flood limit dropped it). Never raises."""
        try:
            return self._emit(run_id, type, step, item, data)
        except Exception:  # telemetry must never break a run
            return None

    def _emit(self, run_id, type, step, item, data) -> dict | None:
        data = _clean(data, self.scrub)
        with self._cv:
            if type == "log":
                n = self._log_counts.get(run_id, 0) + 1
                self._log_counts[run_id] = n
                if len(self._log_counts) > 1000:  # bounded: forget the oldest run
                    del self._log_counts[next(iter(self._log_counts))]
                if n > self.max_log:
                    if n > self.max_log + 1:
                        return None
                    data = {"message": f"log events for this run are capped at {self.max_log}; see run.log for the rest"}
            self._seq += 1
            ev = {"seq": self._seq, "ts": iso_now(), "run_id": run_id, "type": type, "step": step, "item": item, "data": data}
            self._ring.append(ev)
            if len(self._ring) > self.ring_size:
                del self._ring[0]
            self.stats.observe(ev)
            self._write(ev)
            self._cv.notify_all()
        return ev

    def _write(self, ev: dict) -> None:
        if self.dir is None:
            return
        line = (json.dumps(ev, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            fh = self._open()
            if fh is not None:
                if self._size + len(line) > self.max_bytes and self._size > 0:
                    self._rotate()
                    fh = self._open()
                if fh is not None:
                    fh.write(line)
                    fh.flush()
                    self._size += len(line)
        except OSError:
            self._fh = None
        run_dir = self.root / str(ev["run_id"])
        if ev["run_id"] and run_dir.is_dir():
            try:
                with (run_dir / "events.jsonl").open("ab") as fh:
                    fh.write(line)
            except OSError:
                pass

    # ---- read

    @property
    def last_seq(self) -> int:
        return self._seq

    def read(self, after: int, run_id: str | None = None, limit: int = 500) -> tuple[list[dict], int]:
        """(events with seq > after, matching run_id, at most `limit` of them; the last seq scanned).

        after == 0 means "a fresh client": the last `limit` events instead of the first ones.
        """
        limit = max(1, limit)
        with self._cv:
            top = self._seq
            ring = list(self._ring)
        first = ring[0]["seq"] if ring else top + 1
        if after <= 0:
            if run_id is None:
                evs = ring[-limit:]
            else:
                evs = self._run_file(run_id)
                if evs is None:
                    evs = [e for e in ring if e["run_id"] == run_id]
                evs = evs[-limit:]
            return evs, max(top, evs[-1]["seq"] if evs else 0)
        if after >= top:
            return [], after
        if first <= after + 1:  # the ring covers everything after the cursor
            rest = ring[bisect.bisect_right(ring, after, key=lambda e: e["seq"]):]
            if run_id is not None:
                rest = [e for e in rest if e["run_id"] == run_id]
        elif run_id is not None:  # older than the ring: the run's own file is complete
            rest = self._run_file(run_id)
            if rest is None:
                rest = ring
            rest = [e for e in rest if e["seq"] > after and e["run_id"] == run_id]
        else:
            rest = self._global_since(after, limit)
        if len(rest) >= limit:
            rest = rest[:limit]
            return rest, rest[-1]["seq"]
        return rest, top

    def _run_file(self, run_id: str) -> list[dict] | None:
        if self.root is None:
            return None
        path = self.root / run_id / "events.jsonl"
        if not path.is_file():
            return None
        return sorted((e for e in map(_parse_line, _read_lines(path, 8 * 1024 * 1024)) if e), key=lambda e: e["seq"])

    def _global_since(self, after: int, limit: int) -> list[dict]:
        out: list[dict] = []
        for path in self._files():
            for raw in _read_lines(path):
                ev = _parse_line(raw)
                if ev and ev["seq"] > after:
                    out.append(ev)
                    if len(out) >= limit:
                        return sorted(out, key=lambda e: e["seq"])
        return sorted(out, key=lambda e: e["seq"])

    def wait(self, after: int, timeout: float) -> bool:
        """Sleep until an event newer than `after` exists, wake() is called, or the timeout passes."""
        with self._cv:
            if self._seq > after:
                return True
            self._cv.wait(timeout)
            return self._seq > after

    def wake(self) -> None:
        """Wake every waiting stream (the server is shutting down)."""
        with self._cv:
            self._cv.notify_all()
    def snapshot(self) -> tuple[dict, dict]:
        with self._cv:
            return self.stats.snapshot()
