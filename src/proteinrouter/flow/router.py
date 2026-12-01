"""ProteinRouter v1: expand a capability step into lanes, keep lane health, classify failures.

Pure helpers and the circuit breaker. The engine (engine.py) does the running, charging and events.
Standard library only.

    plan_for(step, catalog)   which lanes a step may use (validation and engine share it)
    classify_error(message)   is a failed attempt worth trying on another lane?
    LaneHealth                per-lane circuit breaker, persisted in runs/_health/lanes.json
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from proteinrouter.flow.catalog import Capability, Catalog, Lane

PIN_RE = re.compile(r"^pin:([A-Za-z0-9_.]+)$")
ROUTE_MODES = ("fast", "pin:<tool name>")

# The env var each handler already reads. An empty or unset value means this machine has no such lane.
# Planning only looks at the variable: it does not open a connection and it does not invent a second name.
_LANE_CREDENTIAL = {
    "japanfold": "JAPANFOLD_API_KEY",  # proteinrouter.japanfold._key
    "nvidia": "NVIDIA_CLOUD_API_KEY",  # proteinrouter.nvidia_nim._key
    "sciai": "SCIAI_API_KEY",  # proteinrouter.sciai.SciAI
    "h100": "H100_SSH_HOST",  # proteinrouter.flow.tools.h100 (no default host counts as configured)
}


def _configured(tool: str) -> bool:
    """True when this machine can use the lane. A tool with no credential in the table above is always configured (test fakes)."""
    var = _LANE_CREDENTIAL.get(tool.split(".", 1)[0])
    if var is None:
        return True
    return bool(os.environ.get(var, "").strip())


def _lane_order() -> list[str] | None:
    """Tool names from FLOW_LANE_ORDER, or None when that variable is unset (catalog order).

    A set but blank value is an empty allow-list: every lane is omitted.
    """
    if "FLOW_LANE_ORDER" not in os.environ:
        return None
    raw = os.environ.get("FLOW_LANE_ORDER") or ""
    seen: dict[str, int] = {}
    for name in (part.strip() for part in raw.split(",")):
        if name:
            seen.setdefault(name, len(seen))
    return list(seen)


def _machine_lanes(cap: Capability) -> list[Lane]:
    """Catalog lanes this machine will try, in order, before the `ok` check."""
    lanes = list(cap.lanes)
    order = _lane_order()
    if order is not None:
        rank = {name: i for i, name in enumerate(order)}
        lanes = [ln for ln in lanes if ln.tool in rank]
        lanes.sort(key=lambda ln: rank[ln.tool])
    return [ln for ln in lanes if _configured(ln.tool)]


def _lane_ok(catalog: Catalog, lane: Lane) -> bool:
    tool = catalog.get(lane.tool)
    return tool is not None and tool.runnable and tool.status == "ok"


def _no_machine_lane(cap: Capability) -> str:
    return f"this machine has no lane for capability `{cap.name}`"


# ------------------------------------------------------------------ expansion


@dataclass
class RoutePlan:
    capability: Capability
    mode: str  # "fast" or "pin"
    lanes: list[Lane]  # candidate lanes in static order (pin: just the pinned one)


def plan_for(step: dict, catalog: Catalog) -> tuple[RoutePlan | None, list[str]]:
    """The lanes a capability step may use, plus every problem found (so a spec author gets them all at once).

    A lane is on this machine only when its credential is set. `FLOW_LANE_ORDER`, when set, is that order and
    drops every lane it does not name. Only lanes whose tool is `ok` are candidates. `route` is "fast" (default)
    or "pin:<tool>" (exactly that lane, no failover). Nothing here calls a provider.
    """
    errors: list[str] = []
    name = step.get("capability")
    cap = catalog.routes.get(name) if isinstance(name, str) else None
    if cap is None:
        return None, [f"unknown capability `{name}`. Known: {sorted(catalog.routes)}"]
    route = step.get("route", "fast")
    # Configured first, then `ok`: an untested, blocked or planned tool never gets a request it did not ask for.
    available = _machine_lanes(cap)
    runnable = [ln for ln in available if _lane_ok(catalog, ln)]
    mode, lanes = "fast", runnable
    if not isinstance(route, str):
        errors.append("route must be \"fast\" or \"pin:<tool name>\"")
    elif route != "fast":
        m = PIN_RE.match(route)
        if not m:
            errors.append(f"route `{route[:40]}` must be \"fast\" or \"pin:<tool name>\"")
        else:
            lane = cap.lane(m.group(1))
            if lane is None:
                errors.append(f"route `{route[:60]}`: `{m.group(1)}` is not a lane of `{cap.name}`. Lanes: {[ln.tool for ln in cap.lanes]}")
            elif lane.tool not in {ln.tool for ln in available}:
                errors.append(_no_machine_lane(cap))
            elif not _lane_ok(catalog, lane):
                errors.append(f"route `{route}`: tool `{lane.tool}` is not `ok` here (only ok lanes are routable); call it as a plain `tool` step instead")
            else:
                mode, lanes = "pin", [lane]
    if not lanes and not errors:
        if not available:
            errors.append(_no_machine_lane(cap))
        else:
            errors.append(f"capability `{cap.name}` has no runnable lane in this catalog")
    return (RoutePlan(cap, mode, lanes) if lanes else None), errors


# ------------------------------------------------------------ classification

# HTTP status codes written by our clients ("HTTP 429", "-> HTTP 503: ...").
_HTTP = re.compile(r"\bhttp[ /]?(\d{3})\b", re.I)
_RETRY_HTTP = {401, 403, 408, 425, 429}  # 401/403: this lane's credentials or grants, not the caller's input
_RETRYABLE_TEXT = re.compile(
    r"rate.?limit|too many requests|throttl|timed out|time.?out|deadline|connection (?:refused|reset|aborted|error)|"
    r"remote end closed|broken pipe|\[errno|name or service not known|temporary failure|network is unreachable|"
    r"unreachable|retries exhausted|service unavailable|bad gateway|gateway time|overloaded|try again|temporarily|"
    r"still \w+ after \d+s|stayed (?:queued|pending)|never (?:started|scheduled)|queued for|admission|"
    r"EXECUTION_FAILED|SERVERLESS_REQUEST_FAILED|returned no |(?:key|token|credential)\w* (?:is )?(?:not set|missing|invalid)|"
    r"not granted|forbidden|unauthori[sz]ed|quota|insufficient (?:credit|fund|balance)|\bssl\b|handler for .* abandoned",
    re.I,
)


def classify_error(message: str) -> bool:
    """True if the failure says something about the LANE (busy, down, slow, empty, not entitled), so another lane may do better.

    False for failures that say something about the REQUEST (bad arguments, 4xx caller mistakes) and for anything
    we do not recognise: an unknown failure does not fan out to more lanes (and more spend).
    """
    text = str(message)
    m = _HTTP.search(text)
    if m:
        code = int(m.group(1))
        if code >= 500 or code in _RETRY_HTTP:
            return True
        if 400 <= code < 500:
            return False
    return bool(_RETRYABLE_TEXT.search(text))


# --------------------------------------------------------------- lane health

_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path | None) -> threading.RLock:
    if path is None:
        return threading.RLock()
    key = str(path.resolve())
    with _PATH_LOCKS_GUARD:
        return _PATH_LOCKS.setdefault(key, threading.RLock())


class LaneHealth:
    """Circuit breaker per lane (a lane is a catalog tool name).

    Closed -> open: `threshold` retryable failures within `window_s` open the lane for `open_s`.
    Open -> half-open: after `open_s` one probe request is allowed; success closes the lane, failure re-opens it.
    Failures that are the caller's fault never count. State lives in `path` (atomic writes, one lock per file per
    process); with path None it is in memory only. `known_dead` lanes are always treated as out.
    """

    def __init__(
        self,
        path: str | Path | None = None,
        known_dead=frozenset(),
        clock: Callable[[], float] = time.time,
        threshold: int = 3,
        window_s: float = 600.0,
        open_s: float = 600.0,
    ):
        self.path = Path(path) if path is not None else None
        self.known_dead = frozenset(known_dead)
        self.clock = clock
        self.threshold, self.window_s, self.open_s = threshold, window_s, open_s
        self._lock = _lock_for(self.path)
        self._mem: dict = {"version": 1, "lanes": {}}

    # ---- storage (call with the lock held)

    def _load(self) -> dict:
        if self.path is None:
            return self._mem
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("lanes"), dict):
                return data
        except (OSError, ValueError, RecursionError):
            pass
        return {"version": 1, "lanes": {}}

    def _save(self, data: dict) -> None:
        if self.path is None:
            self._mem = data
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + f".{secrets.token_hex(4)}.tmp")
            try:
                with tmp.open("w", encoding="utf-8") as fh:
                    fh.write(json.dumps(data, indent=1))
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.path)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        except OSError:
            pass  # health is advice: never fail a run because the file cannot be written

    @staticmethod
    def _rec(data: dict, lane: str) -> dict:
        rec = data["lanes"].get(lane)
        if not isinstance(rec, dict):
            rec = data["lanes"][lane] = {}
        rec.setdefault("failures", [])
        rec.setdefault("opened_at", None)
        rec.setdefault("probing", None)
        return rec

    def _status(self, rec: dict, now: float) -> tuple[str, float]:
        """(closed|open|half_open, seconds until it changes) for one record."""
        opened = rec.get("opened_at")
        if not isinstance(opened, (int, float)):
            return "closed", 0.0
        if now < opened + self.open_s:
            return "open", opened + self.open_s - now
        probing = rec.get("probing")
        if isinstance(probing, (int, float)) and now < probing + self.open_s:
            return "open", probing + self.open_s - now  # a probe is already in flight
        return "half_open", 0.0

    # ---- public

    def status(self, lane: str) -> tuple[str, float]:
        with self._lock:
            return self._status(self._rec(self._load(), lane), self.clock())

    def begin(self, lane: str) -> None:
        """A request is about to go to this lane: if it is half-open, that request is the probe."""
        with self._lock:
            data = self._load()
            rec = self._rec(data, lane)
            now = self.clock()
            if self._status(rec, now)[0] == "half_open":
                rec["probing"] = now
                self._save(data)

    def record_success(self, lane: str) -> None:
        with self._lock:
            data = self._load()
            rec = self._rec(data, lane)
            was_open = rec["opened_at"] is not None
            rec.update(opened_at=None, probing=None, last_success=self.clock())
            if was_open:
                rec["failures"] = []  # a successful probe closes the breaker with a clean slate
            self._save(data)

    def record_failure(self, lane: str, error: str = "") -> None:
        """Count one retryable failure. Never call this for a caller's mistake."""
        with self._lock:
            data = self._load()
            rec = self._rec(data, lane)
            now = self.clock()
            state, _ = self._status(rec, now)
            rec["last_error"] = str(error)[:300]
            if state == "half_open":  # the probe failed: open again for a full period
                rec.update(opened_at=now, probing=None, failures=[now])
            elif state == "open":  # a forced try while every lane was open: remember the error, keep the clock
                pass
            else:
                rec["failures"] = [t for t in rec["failures"] if isinstance(t, (int, float)) and t > now - self.window_s] + [now]
                if len(rec["failures"]) >= self.threshold:
                    rec.update(opened_at=now, probing=None)
            self._save(data)

    def snapshot(self) -> dict[str, dict]:
        with self._lock:
            data, now = self._load(), self.clock()
            out = {}
            for lane in list(data["lanes"]):
                rec = self._rec(data, lane)
                state, left = self._status(rec, now)
                out[lane] = {"state": state, "open_remaining_s": round(left, 1), "recent_failures": len(rec["failures"]), "last_error": rec.get("last_error")}
            return out

    def order(self, lanes: list[Lane]) -> tuple[list[Lane], list[dict], str]:
        """(lanes in the order to try, skipped [{lane, reason}], why).

        Healthy lanes (closed, or half-open and so due a probe) keep their static order. Open and known-dead lanes
        are skipped. If NO lane is healthy they are all tried anyway: open ones first, shortest remaining time first,
        then known-dead ones, so a step never fails just because every breaker is open.
        """
        with self._lock:
            data, now = self._load(), self.clock()
            healthy, out = [], []
            for ln in lanes:
                if ln.tool in self.known_dead:
                    out.append((ln, 1e12, "known dead"))
                    continue
                state, left = self._status(self._rec(data, ln.tool), now)
                if state == "open":
                    out.append((ln, left, f"circuit open, {int(left)}s left"))
                else:
                    healthy.append(ln)
            if healthy:
                return healthy, [{"lane": ln.tool, "reason": why} for ln, _, why in out], "healthy lanes in static order" + ("; open lanes skipped" if out else "")
            ranked = sorted(out, key=lambda x: x[1])
            return [ln for ln, _, _ in ranked], [], "every lane is open or known dead: trying them anyway, shortest-open first"
