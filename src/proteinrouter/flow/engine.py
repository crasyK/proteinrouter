"""Deterministic run executor.

Everything a run needs lives in its directory, so a run survives a crash and can
be resumed by calling `execute` again:

    runs/<id>/spec.json        the spec as submitted
    runs/<id>/inputs.json      resolved input values
    runs/<id>/state.json       status of the run and each step (rewritten atomically)
    runs/<id>/run.log          one line per event, secrets scrubbed, control characters escaped
    runs/<id>/CANCEL           exists when a cancel was requested
    runs/<id>/approvals/<sid>  exists once a human approved that step
    runs/<id>/steps/<sid>/     output.json (single step) or items/<n>.json (map step),
                               plus artifacts such as model_0.cif

Independent steps run in parallel: a step starts as soon as every step it needs
(`needs` plus inferred `${steps.X}` references) is done, up to MAX_PARALLEL_STEPS
at once per run (env FLOW_MAX_PARALLEL_STEPS), and always inside each provider's own
caps. The items of a map step run in parallel up to the step's `concurrency`. A chain
of dependent steps runs one after another. The first failed step stops new steps from
starting, running steps finish, and the run fails with that first error; the
remaining steps are marked skipped. A step that needs approval is never started
beside others: the run drains what is in flight, then waits. Finished steps and finished map items are
never run again on resume (a map item that failed under on_error: continue counts
as finished).

Handlers run in their own daemon thread so the worker survives anything they do:
raise (even SystemExit), hang past the step timeout, return junk, or write too much.
A handler that ignores ctx.cancelled() past the grace period is abandoned (its thread
keeps running but its result is discarded).
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import threading
import time
import traceback
import weakref
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from proteinrouter.flow import router
from proteinrouter.flow import spec as specmod
from proteinrouter.flow.catalog import REPO, Catalog, Ctx, Result, StepError, Tool
from proteinrouter.flow.cas import ContentStore
from proteinrouter.flow.decisions import DECISION_ID_RE, check_reason, cited_run, prepare
from proteinrouter.flow.provenance import PANEL_ID_RE, PanelRefused, prepare_panel
from proteinrouter.flow.events import EventBus
from proteinrouter.flow.index import SubstrateIndex
from proteinrouter.flow.provenance import PairingError, artifact_record, bind_samples, call_provenance

RUN_ID_RE = re.compile(r"r-[0-9a-f]{12}")
_STEP_DEFN = ("id", "tool", "capability", "args", "map_over", "needs", "route", "lane_args")


def _step_defn(step: dict) -> str:
    return json.dumps({k: step[k] for k in _STEP_DEFN if k in step}, sort_keys=True, default=str)


def _step_deps(step: dict) -> set[str]:
    deps = set(step.get("needs") or [])
    deps.update(re.findall(r"\$\{steps\.([a-z][a-z0-9_]*)", json.dumps(step, default=str)))
    deps.discard(step.get("id"))
    return deps
SECRET_NAME_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|IBAN|CLAIM_URL)", re.I)
IDEM_KEY_RE = re.compile(r"[A-Za-z0-9._:~-]{1,128}")
ARTIFACT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
RESERVED_ARTIFACTS = ("output.json", "items")
TERMINAL = ("succeeded", "failed", "cancelled")
MAX_ABANDONED = 32  # stuck handler threads tolerated before steps are refused until a restart
MAX_MESSAGE = 1500  # characters of an error message kept in state.json
DEFAULT_PARALLEL_STEPS = 4  # independent steps of one run that may run at once
MAX_PARALLEL_STEPS_CEILING = 16


def parallel_steps_from_env() -> int:
    """FLOW_MAX_PARALLEL_STEPS clamped to 1..16; the default when unset or not a number."""
    raw = os.environ.get("FLOW_MAX_PARALLEL_STEPS", "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_PARALLEL_STEPS
    return max(1, min(value, MAX_PARALLEL_STEPS_CEILING))

_EXTRA_SECRETS: set[str] = set()


def add_secrets(values) -> None:
    """Register values (API tokens) that must never appear in logs or errors."""
    _EXTRA_SECRETS.update(v for v in values if isinstance(v, str) and len(v) >= 8)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _scrub(text: str) -> str:
    for name, value in os.environ.items():
        if SECRET_NAME_RE.search(name) and len(value) >= 8:
            text = text.replace(value, "[redacted]")
            if "," in value or ":" in value:  # FLOW_API_TOKENS=alice:tok1,bob:tok2
                for piece in re.split(r"[,:]", value):
                    if len(piece.strip()) >= 8:
                        text = text.replace(piece.strip(), "[redacted]")
    for value in _EXTRA_SECRETS:
        text = text.replace(value, "[redacted]")
    return text


_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _oneline(text: str, limit: int = 2000) -> str:
    """One log line: secrets removed, control and invisible characters escaped, length capped."""
    text = _scrub(str(text))[:limit]
    return "".join(
        ch if ch.isprintable() else _ESCAPES.get(ch, f"\\u{ord(ch):04x}" if ord(ch) > 255 else f"\\x{ord(ch):02x}") for ch in text
    )


def _clip(text: str, limit: int = MAX_MESSAGE) -> str:
    text = _scrub(str(text))
    return text if len(text) <= limit else text[:limit] + "... [truncated]"


def _stale_marker(run_dir: Path) -> dict | None:
    path = run_dir / "STALE"
    if not path.is_file():
        return None
    try:
        raw = _read_json(path)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(raw, dict):
        return None
    reason, by, at = raw.get("reason"), raw.get("by"), raw.get("at")
    if not isinstance(reason, str) or not isinstance(by, str) or not isinstance(at, str):
        return None
    marker = {"reason": reason, "by": by, "at": at}
    because = raw.get("stale_because")
    if isinstance(because, str) and because:
        marker["stale_because"] = because
    return marker


def _named_actor(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text or any(ch.isspace() for ch in text) or len(text) > 64:
        return None
    return text


def _approval_actor(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if not text.startswith("{"):
        return None
    try:
        raw = json.loads(text)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    return _named_actor_text(raw.get("by"))


def _named_actor_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or any(ch.isspace() for ch in text) or len(text) > 64:
        return None
    return text


def _apply_cancelled_by(state: dict, run_dir: Path) -> None:
    who = _named_actor(run_dir / "cancelled_by")
    if who:
        state["cancelled_by"] = who


def _apply_stale(state: dict, marker: dict | None) -> None:
    if not marker:
        return
    state["stale"] = True
    state["stale_reason"] = marker["reason"]
    state["stale_by"] = marker["by"]
    state["stale_at"] = marker["at"]
    because = marker.get("stale_because")
    if isinstance(because, str) and because:
        state["stale_because"] = because
    else:
        state.pop("stale_because", None)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{secrets.token_hex(4)}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(value, indent=1))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _dir_size(root: Path) -> int:
    """Bytes under root, not following symlinks."""
    total, stack = 0, [str(root)]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _finite(value: Any) -> Any:
    """Replace NaN/Infinity (not valid JSON) with None."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, list):
        return [_finite(v) for v in value]
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    return value


class CorruptRun(Exception):
    """state.json of a run is missing or unreadable."""


class SpecInvalid(ValueError):
    def __init__(self, report: dict):
        super().__init__("spec is invalid")
        self.report = report


class BadIdempotencyKey(ValueError):
    pass


class IdempotencyConflict(Exception):
    def __init__(self, run_id: str):
        super().__init__("Idempotency-Key was already used with a different body")
        self.run_id = run_id


class LimitExceeded(Exception):
    """A per-token or per-server limit; the HTTP layer answers 429."""

    def __init__(self, message: str, retry_after: int = 30):
        super().__init__(message)
        self.retry_after = retry_after


class StateConflict(Exception):
    """The request does not fit the run's current state; the HTTP layer answers 409."""


class RunStore:
    """Creates run directories and reads their state."""

    def __init__(self, root: str | Path, catalog: Catalog, max_run_usd: float = 5.0, limits: specmod.Limits | None = None):
        self.root = Path(root)
        self.catalog = catalog
        self.max_run_usd = max_run_usd
        self.limits = limits or specmod.Limits.from_env()
        self.root.mkdir(parents=True, exist_ok=True)
        self._create_lock = threading.Lock()
        self._locks: "weakref.WeakValueDictionary[str, threading.Lock]" = weakref.WeakValueDictionary()
        self._locks_guard = threading.Lock()
        self._open: dict[str, str] = {}  # run id -> submitter, for runs that are not finished
        self._cache: dict[str, tuple[tuple[int, int], dict]] = {}
        self._decision_lock = threading.Lock()
        self.index = SubstrateIndex(self.root / "_index" / "substrate.db")
        from proteinrouter.flow.proposals import load_accepted

        load_accepted(self.catalog, self.root)
        self.bus = EventBus(
            self.root, self.limits.events_ring, self.limits.events_max_bytes, _scrub, self.limits.max_log_events_per_run
        )
        for run_id in self._run_ids():
            try:
                s = self._read_state(self.root / run_id)
            except CorruptRun:
                continue
            if s["status"] not in TERMINAL and s.get("demo") is not True:
                self._open[run_id] = s.get("submitted_by") or "anonymous"

    # ---- paths and locks

    def path(self, run_id: str) -> Path:
        if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
            raise KeyError(run_id)
        path = self.root / run_id
        if not path.is_dir():
            raise KeyError(run_id)
        return path

    def run_lock(self, run_id: str) -> threading.Lock:
        """One lock per run, shared by everything that rewrites its state.json. Keep the reference while you use it."""
        with self._locks_guard:
            lock = self._locks.get(run_id)
            if lock is None:
                lock = self._locks[run_id] = threading.Lock()
            return lock

    def _run_ids(self) -> list[str]:
        try:
            return [p.name for p in self.root.iterdir() if RUN_ID_RE.fullmatch(p.name) and p.is_dir()]
        except OSError:
            return []

    # ---- create

    def create(self, spec: dict, inputs: dict | None, idempotency_key: str | None = None, submitted_by: str | None = None) -> tuple[str, bool]:
        """Validate and register a run. Returns (run_id, created).

        Raises SpecInvalid (report), BadIdempotencyKey, IdempotencyConflict, LimitExceeded.
        The same key from the same submitter and the same body returns the existing run.
        """
        owner = submitted_by or "anonymous"
        if idempotency_key is not None and not IDEM_KEY_RE.fullmatch(idempotency_key):
            raise BadIdempotencyKey("Idempotency-Key must be 1 to 128 characters from A-Z a-z 0-9 . _ : ~ -")
        early = specmod.shape_errors(spec, self.limits, "spec") + (specmod.shape_errors(inputs, self.limits, "inputs") if isinstance(inputs, dict) else [])
        if early:
            raise SpecInvalid({"ok": False, "errors": early, "warnings": [], "plan": {}})
        with self._create_lock:
            fingerprint = hashlib.sha256(json.dumps([spec, inputs or {}], sort_keys=True, default=str).encode()).hexdigest()
            if idempotency_key is not None:
                found = self._idem_lookup(owner, idempotency_key)
                if found:
                    run_id, old = found
                    if old is not None and old != fingerprint:
                        raise IdempotencyConflict(run_id)
                    return run_id, False
            self._prune()
            open_runs = sum(1 for o in list(self._open.values()) if o == owner)
            if open_runs >= self.limits.max_open_runs_per_token:
                raise LimitExceeded(
                    f"{owner} already has {open_runs} unfinished runs (limit {self.limits.max_open_runs_per_token}); wait for some to finish or cancel them"
                )
            report = specmod.validate(spec, self.catalog, inputs or {}, self.max_run_usd, self.limits)
            if not report["ok"]:
                raise SpecInvalid(report)
            values, _ = specmod.resolve_inputs(spec.get("inputs", {}), inputs or {})
            run_id = "r-" + secrets.token_hex(6)
            run_dir = self.root / run_id
            run_dir.mkdir()
            try:
                _write_json(run_dir / "spec.json", spec)
                _write_json(run_dir / "inputs.json", values)
                steps = {
                    s["id"]: {"status": "pending", "tool": s.get("tool"), "map": "map_over" in s, **({"capability": s["capability"]} if "capability" in s else {})}
                    for s in spec["steps"]
                }
                state = {
                        "id": run_id,
                        "name": spec["name"],
                        "kind": spec.get("kind"),
                        "demo": False,  # only the demo seeder writes true, straight to disk
                        "status": "queued",
                        "submitted_by": owner,
                        "created": now(),
                        "started": None,
                        "finished": None,
                        "error": None,
                        "spent_usd": 0.0,
                        "calls": 0,
                        "budget_usd": report["plan"]["budget_usd"],
                        "est_cost_usd": report["plan"]["est_cost_usd"],
                        "approved": [],
                        "steps": steps,
                        "warnings": report["warnings"],
                        **({"parent_run_id": spec["parent_run_id"]} if spec.get("parent_run_id") else {}),
                        **({"fork_intent": spec["fork_intent"]} if spec.get("fork_intent") else {}),
                        **({"branch": spec["branch"]} if spec.get("branch") else {}),
                    }
                _write_json(run_dir / "state.json", state)
            except BaseException:
                shutil.rmtree(run_dir, ignore_errors=True)
                raise
            self._open[run_id] = owner
            if idempotency_key is not None:
                self._idem_store(owner, idempotency_key, run_id, fingerprint)
            try:
                self.index.upsert(state)
            except Exception:
                pass
            self.bus.emit(run_id, "run.queued", name=spec["name"], submitted_by=owner, kind=spec.get("kind"))
            return run_id, True

    def fork(self, parent_id: str, body: dict | None, submitted_by: str | None = None) -> tuple[str, list[str]]:
        """Copy a run. Steps whose definition and finished inputs are unchanged are copied as done.

        Returns (new run id, step ids that were reused). The new run stays queued when any step still has to run.
        """
        import copy

        parent_dir = self.path(parent_id)
        try:
            parent_spec = _read_json(parent_dir / "spec.json")
            parent_inputs = _read_json(parent_dir / "inputs.json")
            parent_state = self._read_state(parent_dir)
        except (OSError, ValueError):
            raise CorruptRun(parent_id) from None
        body = body or {}
        allowed = {"name", "fork_intent", "args", "branch"}
        unknown = sorted(set(body) - allowed)
        if unknown:
            raise SpecInvalid({"ok": False, "errors": [f"unknown fork key `{unknown[0]}`"], "warnings": [], "plan": {}})
        spec = copy.deepcopy(parent_spec)
        spec["parent_run_id"] = parent_id
        if body.get("name"):
            spec["name"] = body["name"]
        if body.get("fork_intent"):
            spec["fork_intent"] = body["fork_intent"]
        if "branch" in body:
            spec["branch"] = body["branch"]
        overrides = body.get("args") or {}
        if overrides and not isinstance(overrides, dict):
            raise SpecInvalid({"ok": False, "errors": ["args must be an object of step id to arguments"], "warnings": [], "plan": {}})
        for sid, args in overrides.items():
            step = next((s for s in spec["steps"] if s.get("id") == sid), None)
            if step is None:
                raise SpecInvalid({"ok": False, "errors": [f"fork args name unknown step `{sid}`"], "warnings": [], "plan": {}})
            if not isinstance(args, dict):
                raise SpecInvalid({"ok": False, "errors": [f"fork args for `{sid}` must be an object"], "warnings": [], "plan": {}})
            step["args"] = {**(step.get("args") or {}), **args}
        declared = {k: v for k, v in parent_spec.get("inputs", {}).items() if isinstance(v, dict)}
        fork_inputs = {k: v for k, v in parent_inputs.items() if k in declared} if isinstance(parent_inputs, dict) else {}
        run_id, _ = self.create(spec, fork_inputs, submitted_by=submitted_by)
        reused = self._reuse_steps(parent_dir, self.path(run_id), parent_spec, spec, parent_state)
        return run_id, reused

    def _reuse_steps(self, parent_dir: Path, run_dir: Path, parent_spec: dict, spec: dict, parent_state: dict) -> list[str]:
        parent_steps = {s["id"]: s for s in parent_spec.get("steps", []) if isinstance(s, dict) and "id" in s}
        new_steps = {s["id"]: s for s in spec.get("steps", []) if isinstance(s, dict) and "id" in s}
        memo: dict[str, bool] = {}

        def reusable(sid: str) -> bool:
            if sid in memo:
                return memo[sid]
            memo[sid] = False
            old, new = parent_steps.get(sid), new_steps.get(sid)
            if old is None or new is None or _step_defn(old) != _step_defn(new):
                return False
            prior = parent_state.get("steps", {}).get(sid)
            if not isinstance(prior, dict) or prior.get("status") != "done":
                return False
            if not all(reusable(dep) for dep in _step_deps(new)):
                return False
            memo[sid] = True
            return True

        reused = [sid for sid in new_steps if reusable(sid)]
        if not reused:
            return []
        state = self._read_state(run_dir)
        for sid in reused:
            src = parent_dir / "steps" / sid
            if src.is_dir():
                shutil.copytree(src, run_dir / "steps" / sid)
            kept = parent_state["steps"][sid]
            state["steps"][sid].update({k: kept[k] for k in ("status", "started", "finished", "provenance", "route", "lane", "cost_usd", "items_done", "items_total") if k in kept})
        _write_json(run_dir / "state.json", state)
        return reused

    def _prune(self) -> None:
        """Keep disk use bounded: past max_kept_runs (+10%), delete the oldest finished runs down to the limit."""
        keep = self.limits.max_kept_runs
        ids = self._run_ids()
        if len(ids) <= keep + keep // 10:
            return
        finished = []
        demos = 0
        for run_id in ids:
            try:
                s = self._read_state(self.root / run_id)
            except CorruptRun:
                continue
            if s.get("demo") is True:  # demo runs neither count towards the limit nor are ever deleted
                demos += 1
            elif s["status"] in TERMINAL:
                finished.append((str(s.get("finished") or s.get("created") or ""), run_id))
        if len(ids) - demos <= keep + keep // 10:
            return
        for _, run_id in sorted(finished)[: max(0, len(ids) - demos - keep)]:
            shutil.rmtree(self.root / run_id, ignore_errors=True)
            self._cache.pop(run_id, None)

    def _idem_file(self, owner: str, key: str) -> Path:
        return self.root / "_idempotency" / hashlib.sha256(f"{owner}\0{key}".encode()).hexdigest()

    def _idem_lookup(self, owner: str, key: str) -> tuple[str, str | None] | None:
        file = self._idem_file(owner, key)
        try:
            raw = file.read_text(encoding="utf-8").strip()
            rec = json.loads(raw) if raw.startswith("{") else {"run_id": raw, "fp": None}
            run_id = rec["run_id"]
            self.path(run_id)  # a record whose run is gone is stale
            return run_id, rec.get("fp")
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _idem_store(self, owner: str, key: str, run_id: str, fingerprint: str) -> None:
        _write_json(self._idem_file(owner, key), {"run_id": run_id, "fp": fingerprint})

    # ---- read

    def _read_state(self, run_dir: Path) -> dict:
        try:
            s = _read_json(run_dir / "state.json")
        except (OSError, ValueError, RecursionError):
            raise CorruptRun(run_dir.name) from None
        if not isinstance(s, dict) or not isinstance(s.get("steps"), dict) or not isinstance(s.get("status"), str) or s.get("id") != run_dir.name:
            raise CorruptRun(run_dir.name)
        return s

    def state(self, run_id: str) -> dict:
        """Raises KeyError for an unknown run, CorruptRun if its state.json is unreadable."""
        s = self._read_state(self.path(run_id))
        s.setdefault("kind", None)  # runs written before run kinds existed
        demo = s.pop("demo", None) is True  # absent in old runs; kept right after kind
        out = {}
        for key, value in s.items():
            out[key] = value
            if key == "kind":
                out["demo"] = demo
        return out

    def owner(self, run_id: str) -> str:
        return self._open.get(run_id) or "anonymous"

    def summaries(self) -> list[dict]:
        """A summary of every readable run (unsorted), cached per run by state.json's mtime and size."""
        out = []
        seen = set()
        for run_id in self._run_ids():
            seen.add(run_id)
            try:
                st = (self.root / run_id / "state.json").stat()
            except OSError:
                continue
            key = (st.st_mtime_ns, st.st_size)
            cached = self._cache.get(run_id)
            if cached and cached[0] == key:
                summary = cached[1]
            else:
                try:
                    s = self._read_state(self.root / run_id)
                    summary = {k: s.get(k) for k in ("id", "name", "kind", "status", "submitted_by", "created", "finished", "spent_usd", "budget_usd", "error")}
                    summary["demo"] = s.get("demo") is True
                    if s.get("parent_run_id"):
                        summary["parent_run_id"] = s["parent_run_id"]
                    if s.get("fork_intent"):
                        summary["fork_intent"] = s["fork_intent"]
                    if s.get("branch"):
                        summary["branch"] = s["branch"]
                    if s.get("stale") is True:
                        summary["stale"] = True
                        if isinstance(s.get("stale_reason"), str) and s["stale_reason"]:
                            summary["stale_reason"] = s["stale_reason"]
                    steps = [x for x in s["steps"].values() if isinstance(x, dict)]
                    summary.update(
                        items_done=sum(x.get("items_done") or 0 for x in steps if isinstance(x.get("items_done"), int)),
                        items_total=sum(x.get("items_total") or 0 for x in steps if isinstance(x.get("items_total"), int)),
                        steps_done=sum(1 for x in steps if x.get("status") == "done"),
                        steps_total=len(steps),
                    )
                except (CorruptRun, TypeError):
                    summary = {}
                self._cache[run_id] = (key, summary)
            if summary:
                out.append(summary)
        for gone in set(self._cache) - seen:
            self._cache.pop(gone, None)
        return out

    def list(self, limit: int = 200, demo: str = "exclude") -> list[dict]:
        """Newest first. demo: "exclude" (default) real runs only, "include" both, "only" demo runs only."""
        out = self.summaries()
        if demo != "include":
            out = [s for s in out if s["demo"] == (demo == "only")]
        out.sort(key=lambda s: str(s.get("created") or ""), reverse=True)
        return out[:limit]

    def unfinished(self) -> list[str]:
        """Ids of runs a restart should pick up again (queued or running), oldest first."""
        found = []
        for run_id in self._run_ids():
            try:
                s = self._read_state(self.root / run_id)
            except CorruptRun:
                print(f"[flow] {run_id}: state.json is unreadable, skipping")
                continue
            if s["status"] in ("queued", "running") and s.get("demo") is not True:  # a demo run's status is as stored
                found.append((str(s.get("created") or ""), run_id))
        return [r for _, r in sorted(found)]

    # ---- state changes

    def mark_closed(self, run_id: str) -> None:
        self._open.pop(run_id, None)

    def cancel(self, run_id: str, actor: str | None = None) -> None:
        run_dir = self.path(run_id)
        (run_dir / "CANCEL").write_text(now())
        who = _named_actor_text(actor) or "anonymous"
        (run_dir / "cancelled_by").write_text(who)

    def cancel_idle(self, run_id: str) -> bool:
        """Close a run that no worker is executing (queued, or waiting for approval) as cancelled. True if it was closed."""
        run_dir = self.path(run_id)
        with self.run_lock(run_id):
            try:
                state = self._read_state(run_dir)
            except CorruptRun:
                return False
            if state["status"] in TERMINAL or state.get("demo") is True:
                return False
            for st in state["steps"].values():
                if isinstance(st, dict) and st.get("status") in ("pending", "waiting_approval", "running"):
                    st["status"] = "skipped"
            state.update(status="cancelled", error="cancelled by request", finished=now())
            _apply_cancelled_by(state, run_dir)
            _write_json(run_dir / "state.json", state)
            with (run_dir / "run.log").open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(f"{now()} run cancelled: cancelled by request\n")
        self.mark_closed(run_id)
        self.bus.emit(run_id, "run.finished", status="cancelled", error="cancelled by request", actor=state.get("cancelled_by"))
        self.bus.emit(run_id, "log", message="run cancelled: cancelled by request")
        return True

    def force_fail(self, run_id: str, message: str) -> None:
        """Mark a run failed after an unexpected engine error, so it is not stuck as running."""
        failed = False
        try:
            run_dir = self.path(run_id)
            with self.run_lock(run_id):
                state = self._read_state(run_dir)
                if state["status"] not in TERMINAL:
                    for st in state["steps"].values():
                        if isinstance(st, dict) and st.get("status") in ("pending", "running", "waiting_approval"):
                            st["status"] = "skipped"
                    state.update(status="failed", error=_clip(message), finished=now())
                    _write_json(run_dir / "state.json", state)
                    failed = True
        except (KeyError, CorruptRun, OSError):
            pass
        self.mark_closed(run_id)
        if failed:
            self.bus.emit(run_id, "run.finished", status="failed", error=_clip(message))

    def _citation_run(self, run_id: str) -> str:
        row = self.index.run(run_id)
        if row is None:
            return "missing"
        return "stale" if row["stale"] else "ok"

    def _citation_step(self, run_id: str, step_id: str) -> str:
        status = self._citation_run(run_id)
        if status != "ok":
            return status
        try:
            steps = self._read_state(self.path(run_id)).get("steps")
        except (KeyError, CorruptRun):
            return "missing"
        if not isinstance(steps, dict) or step_id not in steps:
            return "missing"
        return "ok"

    def publish_decision(self, body: dict, author: str | None) -> dict:
        """Store a citation-checked decision. Raises DecisionRejected when the citation check fails."""
        record = prepare(body, author or "anonymous", self._citation_run, self._citation_step, _scrub)
        record.update(id="d-" + secrets.token_hex(6), created_at=now(), stale=False, superseded_by=None)
        directory = self.root / "_decisions"
        directory.mkdir(parents=True, exist_ok=True)
        with self._decision_lock:
            path = directory / f"{record['id']}.json"
            while path.exists():
                record["id"] = "d-" + secrets.token_hex(6)
                path = directory / f"{record['id']}.json"
            _write_json(path, record)
            try:
                self.index.upsert_decision(record)
            except Exception:
                path.unlink(missing_ok=True)
                raise
        run_id = next(cited for cited in (cited_run(item["ref"]) for item in record["citations"]) if cited)
        self.bus.emit(run_id, "decision.published", decision_id=record["id"], phase=record["phase"], author=record["author"])
        return record

    def decision(self, decision_id: str) -> dict:
        if not isinstance(decision_id, str) or not DECISION_ID_RE.fullmatch(decision_id):
            raise KeyError(decision_id)
        path = self.root / "_decisions" / f"{decision_id}.json"
        try:
            record = _read_json(path)
        except (OSError, ValueError, RecursionError):
            raise KeyError(decision_id) from None
        if not isinstance(record, dict) or record.get("id") != decision_id:
            raise KeyError(decision_id)
        return record

    def _stamp_stale(self, run_id: str, marker: dict) -> str:
        """Write the STALE marker, the state fields, and the index. Returns the run status."""
        run_dir = self.path(run_id)
        with self.run_lock(run_id):
            _write_json(run_dir / "STALE", marker)
            state = self._read_state(run_dir)
            _apply_stale(state, marker)
            _write_json(run_dir / "state.json", state)
            self.index.upsert(state)
            return state["status"]

    def invalidate(self, run_id: str, body: dict, actor: str | None) -> dict:
        """Mark a run stale, keep its files, and mark decisions that cite it stale.

        Every other run that shares its artifact bytes is marked stale too, once, with the same
        reason and actor and ``stale_because`` set to this run. Decisions that cite those runs
        are marked stale as well. Campaign panel snapshots whose text cites this run or one of
        those runs are marked stale in place. Files stay on disk.

        Raises KeyError for an unknown run, ValueError for a bad body, CorruptRun if state.json is unreadable.
        """
        if not isinstance(body, dict) or set(body) != {"reason"}:
            raise ValueError('body must be {"reason": "..."}')
        who = actor or "anonymous"
        reason = check_reason(body.get("reason"), _scrub)
        marker = {"reason": reason, "by": who, "at": now()}
        status = self._stamp_stale(run_id, marker)
        shares = self.index.shares_of(run_id)
        stale_runs = []
        for other in sorted({row["run_id"] for row in shares if isinstance(row.get("run_id"), str) and row["run_id"] != run_id}):
            self._stamp_stale(other, {**marker, "stale_because": run_id})
            stale_runs.append(other)
        marked = []
        seen: set[str] = set()
        with self._decision_lock:
            for target in [run_id, *stale_runs]:
                for decision_id in self.index.citing(target):
                    if decision_id in seen:
                        continue
                    seen.add(decision_id)
                    try:
                        record = self.decision(decision_id)
                    except KeyError:
                        continue
                    record.update(stale=True, stale_reason=reason, stale_because=target, stale_by=who, stale_at=marker["at"])
                    _write_json(self.root / "_decisions" / f"{decision_id}.json", record)
                    self.index.upsert_decision(record)
                    marked.append({"id": decision_id, "stale": True})
        panels = self._mark_campaign_panels(run_id, stale_runs, reason, who, marker["at"])
        self.bus.emit(run_id, "run.invalidated", reason=reason, actor=who, decisions=len(marked))
        return {
            "id": run_id,
            "stale": True,
            "reason": reason,
            "actor": who,
            "status": status,
            "shares": shares,
            "stale_runs": stale_runs,
            "decisions": marked,
            "panels": panels,
        }

    def _mark_campaign_panels(self, run_id: str, stale_runs: list[str], reason: str, actor: str, at: str) -> list[str]:
        """Mark ``campaigns/*/panels/v*.json`` snapshots that cite ``run_id`` or a sharing run.

        Symlinks are skipped. A snapshot that cites neither id is left unchanged. The
        invalidated run wins when a file cites it; otherwise ``stale_because`` is the
        sharing run the file cites. Paths are relative to the store root and sorted.
        """
        campaigns = self.root / "campaigns"
        if campaigns.is_symlink() or not campaigns.is_dir():
            return []
        try:
            campaign_dirs = sorted(campaigns.iterdir(), key=lambda item: item.name)
        except OSError:
            return []
        marked: list[str] = []
        for campaign in campaign_dirs:
            if campaign.is_symlink() or not campaign.is_dir():
                continue
            directory = campaign / "panels"
            if directory.is_symlink() or not directory.is_dir():
                continue
            try:
                files = sorted(directory.glob("v*.json"), key=lambda item: item.name)
            except OSError:
                continue
            for path in files:
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    text = path.read_text(encoding="utf-8")
                except OSError:
                    continue
                because = run_id if run_id in text else next((other for other in stale_runs if other in text), None)
                if because is None:
                    continue
                try:
                    record = json.loads(text)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(record, dict):
                    continue
                record.update(stale=True, stale_reason=reason, stale_because=because, stale_by=actor, stale_at=at)
                _write_json(path, record)
                marked.append(path.relative_to(self.root).as_posix())
        marked.sort()
        return marked

    def select_panel(self, body: dict, author: str | None) -> dict:
        """Write an official panel, or raise PanelRefused when the controls do not match."""
        record = prepare_panel(body, author or "anonymous")
        record.update(id="p-" + secrets.token_hex(6), created_at=now())
        directory = self.root / "_panels"
        directory.mkdir(parents=True, exist_ok=True)
        with self._decision_lock:
            path = directory / f"{record['id']}.json"
            while path.exists():
                record["id"] = "p-" + secrets.token_hex(6)
                path = directory / f"{record['id']}.json"
            _write_json(path, record)
        return record

    def panel(self, panel_id: str) -> dict:
        if not isinstance(panel_id, str) or not PANEL_ID_RE.fullmatch(panel_id):
            raise KeyError(panel_id)
        path = self.root / "_panels" / f"{panel_id}.json"
        try:
            record = _read_json(path)
        except (OSError, ValueError, RecursionError):
            raise KeyError(panel_id) from None
        if not isinstance(record, dict) or record.get("id") != panel_id:
            raise KeyError(panel_id)
        return record

    def create_calibration_set(self, slug: str, body: dict, author: str | None) -> dict:
        from proteinrouter.flow.campaign import create_calibration_set

        return create_calibration_set(self.root, slug, body, author or "anonymous")

    def calibration_set(self, slug: str, set_id: str) -> dict:
        from proteinrouter.flow.campaign import read_calibration_set

        return read_calibration_set(self.root, slug, set_id)

    def create_panel_rule(self, slug: str, body: dict, author: str | None) -> dict:
        from proteinrouter.flow.campaign import create_rule

        return create_rule(self.root, slug, body, author or "anonymous")

    def select_campaign_panel(self, slug: str, body: dict, author: str | None) -> dict:
        from proteinrouter.flow.campaign import select_version

        return select_version(self.root, slug, body, author or "anonymous")

    def campaign_panel(self, slug: str, version: str) -> dict:
        from proteinrouter.flow.campaign import read_panel

        return read_panel(self.root, slug, version)

    def add_alias(self, body: dict, author: str | None) -> dict:
        from proteinrouter.flow.campaign import add_alias

        return add_alias(self.root, self.index, body, author or "anonymous")

    def resolve_alias(self, namespace: str, label: str) -> dict:
        from proteinrouter.flow.campaign import resolve_alias

        return resolve_alias(self.root, namespace, label)

    def record_gap(self, body: dict, author: str | None) -> dict:
        """Record a capability the catalog does not have. The fallback run must already be in the index."""
        if not isinstance(body, dict) or set(body) - {"wanted_capability", "why_existing_tools_failed", "fallback_used_run_id"}:
            raise ValueError("body must name wanted_capability and why_existing_tools_failed")
        wanted = body.get("wanted_capability")
        if not isinstance(wanted, str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,64}", wanted.strip()):
            raise ValueError("wanted_capability must be a short slug")
        why = body.get("why_existing_tools_failed")
        if not isinstance(why, str) or not why.strip() or len(why.strip()) > 400:
            raise ValueError("why_existing_tools_failed must be text")
        fallback = body.get("fallback_used_run_id")
        if fallback is not None and (not isinstance(fallback, str) or not RUN_ID_RE.fullmatch(fallback) or self.index.run(fallback) is None):
            raise ValueError("fallback_used_run_id is not in the index")
        record = {
            "id": "g-" + secrets.token_hex(6),
            "wanted_capability": wanted.strip(),
            "why_existing_tools_failed": _scrub(why.strip()),
            "author": author or "anonymous",
            "created_at": now(),
        }
        if isinstance(fallback, str):
            record["fallback_used_run_id"] = fallback
        directory = self.root / "_gaps"
        directory.mkdir(parents=True, exist_ok=True)
        _write_json(directory / f"{record['id']}.json", record)
        return record

    def delete_run(self, run_id: str, confirm: str | None, actor: str | None) -> dict:
        """Remove a finished run. Cancelled runs stay. The caller must repeat the run id."""
        if confirm != run_id:
            raise ValueError("confirm must repeat the run id")
        who = actor or "anonymous"
        run_dir = self.path(run_id)
        with self.run_lock(run_id):
            state = self._read_state(run_dir)
            if state.get("demo") is True:
                raise StateConflict("demo run: it cannot be deleted")
            if state["status"] == "cancelled":
                raise StateConflict("cancelled runs stay in the ledger")
            if state["status"] not in ("succeeded", "failed"):
                raise StateConflict(f"run is {state['status']}; mark it stale, or let it finish")
        marked = []
        with self._decision_lock:
            for decision_id in self.index.citing(run_id):
                try:
                    record = self.decision(decision_id)
                except KeyError:
                    continue
                record.update(stale=True, stale_reason="run deleted", stale_because=run_id, stale_by=who, stale_at=now())
                _write_json(self.root / "_decisions" / f"{decision_id}.json", record)
                self.index.upsert_decision(record)
                marked.append(decision_id)
        shutil.rmtree(run_dir)
        self.index.forget_run(run_id)
        self.mark_closed(run_id)
        self.bus.emit(run_id, "run.deleted", actor=who)
        return {"id": run_id, "deleted": True, "actor": who, "decisions": marked}

    def approve(self, run_id: str, step_id: str, actor: str | None = None) -> bool:
        """Record an approval. True if the run should be queued again.

        Raises KeyError (no such step) or StateConflict (run finished, cancel requested, step already settled).
        """
        run_dir = self.path(run_id)
        with self.run_lock(run_id):
            state = self._read_state(run_dir)
            if state.get("demo") is True:
                raise StateConflict("demo run: a synthetic run for show; it cannot be approved")
            if step_id not in state["steps"]:
                raise KeyError(step_id)
            if state["status"] in TERMINAL:
                raise StateConflict(f"run already {state['status']}")
            if (run_dir / "CANCEL").exists():
                raise StateConflict("cancel was already requested")
            st = state["steps"][step_id]
            if st.get("status") in ("done", "failed", "skipped"):
                raise StateConflict(f"step {step_id} is already {st['status']}")
            (run_dir / "approvals").mkdir(exist_ok=True)
            who = _named_actor_text(actor)
            if who:
                (run_dir / "approvals" / step_id).write_text(json.dumps({"at": now(), "by": who}))
                state.setdefault("approved_by", {})[step_id] = who
            else:
                (run_dir / "approvals" / step_id).write_text(now())
            if step_id not in state["approved"]:
                state["approved"].append(step_id)
            requeue = state["status"] == "waiting_approval" and st.get("status") == "waiting_approval"
            if requeue:
                state["status"] = "queued"
            if requeue or state["status"] != "running":
                _write_json(run_dir / "state.json", state)  # a running executor merges approvals/ itself
            return requeue

    def step_output(self, run_id: str, step_id: str) -> Any:
        run_dir = self.path(run_id)
        if not specmod.ID_RE.fullmatch(step_id):
            raise KeyError(step_id)
        return load_step_output(run_dir, step_id)

    def files(self, run_id: str) -> list[str]:
        run_dir = self.path(run_id)
        names = []
        for p in sorted((run_dir / "steps").rglob("*")):
            if p.is_file() and not p.is_symlink() and not p.name.endswith(".tmp"):
                names.append(str(p.relative_to(run_dir)))
        return names

    def file(self, run_id: str, rel: str) -> Path:
        """An artifact under steps/, confined to the run (symlinks and .. cannot leave it)."""
        run_dir = self.path(run_id).resolve()
        if not isinstance(rel, str) or "\x00" in rel or "\\" in rel:
            raise KeyError(rel)
        try:
            path = (run_dir / rel).resolve()
        except (OSError, ValueError, RuntimeError):
            raise KeyError(rel) from None
        steps = run_dir / "steps"
        if steps not in path.parents or not path.is_file() or path.name.endswith(".tmp"):
            raise KeyError(rel)
        return path


def clear_demo_runs(root: str | Path) -> list[str]:
    """Delete only the runs whose state.json is readable and says "demo": true; return their ids.

    Anything else is left alone: real runs, runs without the flag, directories whose state.json cannot be read.
    """
    root = Path(root)
    removed = []
    try:
        entries = sorted(p for p in root.iterdir() if RUN_ID_RE.fullmatch(p.name) and p.is_dir() and not p.is_symlink())
    except OSError:
        return removed
    for run_dir in entries:
        try:
            state = _read_json(run_dir / "state.json")
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(state, dict) and state.get("demo") is True and state.get("id") == run_dir.name:
            shutil.rmtree(run_dir, ignore_errors=True)
            removed.append(run_dir.name)
    return removed


def load_step_output(run_dir: Path, sid: str) -> Any:
    """Single step: its data dict. Map step: {"items": [...], "count": n}."""
    step_dir = run_dir / "steps" / sid
    single = step_dir / "output.json"
    if single.is_file():
        return _read_json(single)
    items_dir = step_dir / "items"
    if items_dir.is_dir():
        files = sorted(items_dir.glob("*.json"), key=lambda p: int(p.stem))
        items = [_read_json(f) for f in files]
        return {"items": items, "count": len(items)}
    raise KeyError(sid)


class Executor:
    def __init__(self, store: RunStore, health: router.LaneHealth | None = None):
        self.store = store
        self.catalog = store.catalog
        # lane health is shared by every run on this machine: runs/_health/lanes.json
        self.health = health or router.LaneHealth(store.root / "_health" / "lanes.json", known_dead=store.catalog.known_dead)
        self.cas = ContentStore(store.root / "_cas")
        self.index = store.index
        self.limits = store.limits
        self._lane_slots: dict[str, threading.BoundedSemaphore] = {}  # per-lane in-flight limit (Lane.max_inflight), shared by every run
        self._lane_slots_lock = threading.Lock()
        self.abandoned: list[threading.Thread] = []  # handler threads we gave up on
        self._abandon_lock = threading.Lock()  # steps of one run run in parallel threads
        self.max_parallel_steps = parallel_steps_from_env()
        self._slocks: dict[str, threading.RLock] = {}
        self._t0: dict[str, dict[str, float]] = {}  # run id -> step id -> monotonic start, for duration_s

    def _emit(self, run_id: str, type: str, step: str | None = None, item: int | None = None, **data) -> None:
        self.store.bus.emit(run_id, type, step, item, **data)

    def _slock(self, run_id: str):
        """Guards every mutation and every serialisation of one run's in-memory state (steps run in parallel threads).

        Lock order: this one first, then the run lock (store.run_lock); never the other way round.
        """
        return self._slocks.setdefault(run_id, threading.RLock())

    def _step_seconds(self, run_id: str, sid: str, pop: bool = True) -> float | None:
        t = self._t0.get(run_id, {})
        start = t.pop(sid, None) if pop else t.get(sid)
        return None if start is None else round(time.monotonic() - start, 3)

    # ---- public

    def execute(self, run_id: str) -> dict:
        """Run (or resume) a run to a stopping point and return its final state."""
        run_dir = self.store.path(run_id)
        try:
            spec = _read_json(run_dir / "spec.json")
            values = _read_json(run_dir / "inputs.json")
        except (OSError, ValueError):
            raise CorruptRun(run_id) from None
        state = self.store._read_state(run_dir)
        if state["status"] in TERMINAL:
            self.store.mark_closed(run_id)
            return state
        lock = self.store.run_lock(run_id)

        def merge_approvals() -> None:
            found = set(state.get("approved", []))
            by = dict(state.get("approved_by") or {})
            try:
                for path in (run_dir / "approvals").iterdir():
                    if not path.is_file() or path.name.endswith(".tmp"):
                        continue
                    found.add(path.name)
                    actor = _approval_actor(path)
                    if actor:
                        by[path.name] = actor
            except OSError:
                pass
            state["approved"] = sorted(name for name in found if specmod.ID_RE.fullmatch(name))
            kept = {name: actor for name, actor in by.items() if name in state["approved"]}
            if kept:
                state["approved_by"] = kept

        slock = self._slock(run_id)

        def save() -> None:
            with slock, lock:  # slock: no other thread mutates state while it is serialised
                merge_approvals()
                _apply_stale(state, _stale_marker(run_dir))
                _apply_cancelled_by(state, run_dir)
                _write_json(run_dir / "state.json", state)

        def log(msg: str) -> None:
            self._log(run_dir, msg, lock)

        state["status"] = "running"
        state["started"] = state["started"] or now()
        save()
        self._emit(run_dir.name, "run.started")
        log("run started")

        report = specmod.validate(spec, self.catalog, values, self.store.max_run_usd, self.limits)
        if not report["ok"]:  # the catalog or the limits changed since submission
            for other in state["steps"].values():
                if other.get("status") in ("pending", "running"):
                    other["status"] = "skipped"
            return self._finish(state, save, log, "failed", _clip("spec is no longer valid: " + "; ".join(report["errors"][:3])))
        steps = {s["id"]: s for s in spec["steps"]}
        try:
            final = self._run_steps(run_dir, spec, values, state, report, steps, save, log, lock, slock, merge_approvals)
            if final is not None:
                return final
            scope = self._scope(run_dir, spec, values, state["id"])
            outputs = {}
            for name, ref in spec.get("outputs", {}).items():
                try:
                    outputs[name] = specmod.resolve(ref, scope, self.limits.max_arg_bytes)
                except KeyError as exc:
                    outputs[name] = {"_error": str(exc.args[0])}
            text = json.dumps(_finite(outputs), indent=1)
            if len(text) > self.limits.max_step_data_bytes:
                return self._finish(state, save, log, "failed", f"outputs are {len(text)} bytes, the limit is {self.limits.max_step_data_bytes}")
            _write_json(run_dir / "outputs.json", json.loads(text))
            return self._finish(state, save, log, "succeeded", None)
        except Exception as exc:  # engine bug, not a step failure
            log("engine error: " + traceback.format_exc())
            return self._finish(state, save, log, "failed", f"engine error: {type(exc).__name__}")
        finally:
            self._slocks.pop(run_id, None)

    # ---- internals

    def _run_steps(self, run_dir, spec, values, state, report, steps, save, log, lock, slock, merge_approvals) -> dict | None:
        """Ready-set scheduler. Returns the run's final or waiting state, or None when every step is done.

        A step is ready once everything in plan["steps"][i]["needs"] is done. Ready steps are dispatched in plan
        order to a pool of at most self.max_parallel_steps. All run-level decisions (cancel, failure, approval,
        gate) are made here, in the calling thread; the pool threads only run _run_step.
        """
        rid = state["id"]
        order = report["plan"]["order"]
        needs = {p["id"]: p["needs"] for p in report["plan"]["steps"]}
        sstate = state["steps"]
        inflight: dict[Future, str] = {}
        stop: tuple | None = None  # first of ("failed", sid, message) and ("cancelled",): no new dispatch after it
        fatal: BaseException | None = None  # an engine bug inside a step task
        cap = max(1, int(self.max_parallel_steps))
        cancel_file = run_dir / "CANCEL"
        pool = ThreadPoolExecutor(max_workers=cap, thread_name_prefix=f"steps-{rid}")

        def unapproved(sid: str) -> bool:
            with slock, lock:
                merge_approvals()
                return sid not in state["approved"]

        try:
            while True:
                blocked = None
                can_dispatch = stop is None and fatal is None
                if can_dispatch and cancel_file.exists() and any(sstate[s]["status"] != "done" for s in order):
                    stop = ("cancelled",)
                    can_dispatch = False
                running = set(inflight.values())
                for sid in (order if can_dispatch else ()):
                    if sstate[sid]["status"] == "done" or sid in running:
                        continue
                    if any(sstate[n]["status"] != "done" for n in needs[sid]):
                        continue
                    step = steps[sid]
                    tool = self.catalog.get(step["tool"]) if "tool" in step else None  # a routed step has no single tool
                    assert tool is not None or "capability" in step
                    if (step.get("approval") or (tool is not None and tool.requires_approval)) and unapproved(sid):
                        blocked = sid  # nothing after it in plan order starts; what is in flight drains first
                        break
                    if len(inflight) >= cap:
                        break
                    if cancel_file.exists():  # checked before every dispatch
                        stop = ("cancelled",)
                        break
                    reason = specmod.gate_reason(tool.gate) if tool is not None and tool.gate else None
                    if reason:
                        message = _clip(f"gate {tool.gate}: {reason}")
                        self._record_failure(state, log, sid, message)
                        stop = ("failed", sid, message)
                        break
                    inflight[pool.submit(self._run_step, run_dir, spec, values, state, step, tool, save, log)] = sid
                    running.add(sid)
                if inflight:
                    finished, _ = wait(list(inflight), timeout=0.2, return_when=FIRST_COMPLETED)
                    for fut in finished:
                        sid = inflight.pop(fut)
                        exc = fut.exception()
                        if exc is None:
                            continue
                        if isinstance(exc, _Cancelled):
                            stop = stop or ("cancelled",)
                        elif isinstance(exc, (StepFailure, StepError)):
                            message = _clip(str(exc))
                            self._record_failure(state, log, sid, message)
                            stop = stop or ("failed", sid, message)
                        else:
                            fatal = fatal or exc
                    continue
                if stop is not None or fatal is not None:
                    break
                if blocked is not None:
                    with slock, lock:  # decided under the lock, so a concurrent approve() either sees this or is seen here
                        merge_approvals()
                        waiting = blocked not in state["approved"]
                        if waiting:
                            sstate[blocked]["status"] = "waiting_approval"
                            state["status"] = "waiting_approval"
                            _write_json(run_dir / "state.json", state)
                    if waiting:
                        self._emit(rid, "approval.requested", blocked)
                        log(f"step {blocked} waits for approval")
                        return state
                    continue
                if all(sstate[s]["status"] == "done" for s in order):
                    return None
                raise RuntimeError("scheduler stalled: no step is ready or running")  # unreachable for an acyclic plan
        finally:
            pool.shutdown(wait=True)  # every task ends: handlers are bounded by their timeout or by cancel

        if fatal is not None:
            raise fatal
        if stop[0] == "cancelled":
            return self._finish(state, save, log, "cancelled", "cancelled by request")
        with slock:
            for other in steps:
                if sstate[other]["status"] == "pending":
                    sstate[other]["status"] = "skipped"
        return self._finish(state, save, log, "failed", f"step {stop[1]}: {stop[2]}")

    def _scope(self, run_dir: Path, spec: dict, values: dict, run_id: str) -> dict:
        steps_scope: dict[str, Any] = {}
        for s in spec["steps"]:
            try:
                steps_scope[s["id"]] = load_step_output(run_dir, s["id"])
            except (KeyError, ValueError, OSError):
                pass
        return {"inputs": values, "steps": steps_scope, "run": {"id": run_id}}

    def _finish(self, state, save, log, status, error) -> dict:
        state["status"] = status
        state["error"] = error
        state["finished"] = now()
        save()
        self._t0.pop(state["id"], None)
        self._emit(state["id"], "run.finished", status=status, error=error)
        log(f"run {status}" + (f": {error}" if error else ""))
        run_id = state["id"]
        try:
            run_dir = self.store.path(run_id)
            with self._slock(run_id), self.store.run_lock(run_id):  # a stale mark written after save() still reaches the index
                _apply_stale(state, _stale_marker(run_dir))
                _apply_cancelled_by(state, run_dir)
                if state.get("stale") is True or state.get("cancelled_by"):
                    _write_json(run_dir / "state.json", state)
                self.index.upsert(state)
        except Exception:
            log("index update failed")
        self.store.mark_closed(state["id"])
        return state

    def _record_failure(self, state, log, sid, message) -> None:
        """Mark one step failed and say so. Called with an already clipped message."""
        with self._slock(state["id"]):
            state["steps"][sid].update(status="failed", error=message, finished=now())
            x = dict(state["steps"][sid])
        extra = {"capability": x["capability"]} if x.get("capability") else {}
        failed_tool = x.get("lane") if x.get("capability") else x.get("tool")  # routed: the lane that was tried last (None if none was)
        self._emit(state["id"], "step.failed", sid, error=message, tool=failed_tool, map=bool(x.get("map")), duration_s=self._step_seconds(state["id"], sid), **extra)
        log(f"step {sid} failed: {message}")

    def _fail(self, state, save, log, steps, sid, message) -> dict:
        message = _clip(message)
        self._record_failure(state, log, sid, message)
        with self._slock(state["id"]):
            for other in steps:
                if state["steps"][other]["status"] == "pending":
                    state["steps"][other]["status"] = "skipped"
        return self._finish(state, save, log, "failed", f"step {sid}: {message}")

    def _note_script_fixture(self, name: str, args: dict) -> None:
        """An accepted script tool becomes ok only when this step used its fixture."""
        from proteinrouter.flow.proposals import note_fixture

        note_fixture(self.store, name, args)

    def _timeout(self, step: dict, tool: Tool) -> float:
        wanted = step.get("timeout_s") or getattr(tool, "timeout_s", None) or self.limits.step_timeout_s
        return float(min(wanted, self.limits.max_step_timeout_s))

    def _run_step(self, run_dir, spec, values, state, step, tool: Tool | None, save, log) -> None:
        sid = step["id"]
        st = state["steps"][sid]
        slock = self._slock(state["id"])  # steps run in parallel threads: mutate state only under it (save() takes it too)
        rt: router.RoutePlan | None = None
        if tool is None:  # a routed step: `capability` instead of `tool`
            rt, _ = router.plan_for(step, self.catalog)
            assert rt is not None
        label = tool.name if tool is not None else f"capability:{rt.capability.name}"
        with slock:
            st.update(status="running", started=st.get("started") or now(), error=None)
            save()
        scope = self._scope(run_dir, spec, values, state["id"])
        step_dir = run_dir / "steps" / sid
        step_dir.mkdir(parents=True, exist_ok=True)
        timeout = self._timeout(step, tool) if tool is not None else None
        rid = state["id"]
        self._t0.setdefault(rid, {})[sid] = time.monotonic()
        started_extra = {"capability": rt.capability.name} if rt else {}
        self._emit(rid, "step.started", sid, tool=tool.name if tool is not None else None, map="map_over" in step, **started_extra)
        log(f"step {sid} ({label}) started")

        try:
            if "map_over" not in step:
                if rt is None:
                    args = self._args(step, tool, scope)
                    self._charge(state, tool, save, sid)
                    result = self._call(tool, args, run_dir, step_dir, f"{state['id']}:{sid}:0", timeout, log)
                    stored = self._store(run_dir, step_dir / "output.json", step_dir, result)
                    with slock:
                        st.update(status="done", finished=now())
                        self._note_provenance(st, tool.name, args, result.data, stored, None)
                        save()
                    self._note_script_fixture(tool.name, args)
                    self._emit(rid, "step.finished", sid, tool=tool.name, map=False, duration_s=self._step_seconds(rid, sid))
                else:
                    try:
                        result, route, lane_args = self._call_routed(rt, step, scope, state, save, run_dir, step_dir, f"{state['id']}:{sid}:0", sid, None, log)
                    except RouteFailure as exc:
                        with slock:
                            st.update(route=exc.route, lane=exc.lane)
                            save()
                        raise
                    stored = self._store(run_dir, step_dir / "output.json", step_dir, result)
                    with slock:
                        st.update(status="done", finished=now(), route=route, lane=route["lane"])
                        self._note_provenance(st, route["lane"], lane_args, result.data, stored, None)
                        save()
                    self._emit(rid, "step.finished", sid, tool=route["lane"], map=False, duration_s=self._step_seconds(rid, sid), capability=rt.capability.name)
                log(f"step {sid} done")
                return

            items = step["map_over"]
            items = specmod.resolve(items, scope, self.limits.max_arg_bytes) if isinstance(items, str) else items
            if not isinstance(items, list) or not items:
                raise StepFailure("map_over did not resolve to a non-empty list")
            if len(items) > self.limits.max_map_items:
                raise StepFailure(f"map_over has {len(items)} items, the limit is {self.limits.max_map_items}")
        except KeyError as exc:
            raise StepFailure(str(exc.args[0])) from None

        items_dir = step_dir / "items"
        items_dir.mkdir(exist_ok=True)
        route_sum: dict | None = None
        if rt is not None:  # per-step view of where the items ran; rebuilt from the finished items on resume
            route_sum = {"capability": rt.capability.name, "lanes": {}, "failover_items": 0, "attempt_failures": 0}
            for done_file in items_dir.glob("*.json"):
                try:
                    prior = _read_json(done_file)
                except (OSError, ValueError):
                    continue
                if isinstance(prior, dict) and isinstance(prior.get("route"), dict):
                    _tally(route_sum, prior["route"])
        with slock:
            st.update(items_total=len(items), items_done=sum(1 for i in range(len(items)) if (items_dir / f"{i}.json").is_file()))
            if route_sum is not None:
                st["route"] = route_sum
            save()
        self._emit(rid, "step.progress", sid, items_done=st["items_done"], items_total=len(items), message=f"{st['items_done']}/{len(items)} items done")
        tolerant = step.get("on_error") == "continue"
        failures: list[str] = []
        flock = threading.Lock()

        def one(index: int) -> None:
            out_file = items_dir / f"{index}.json"
            if out_file.is_file():
                return
            if (run_dir / "CANCEL").exists():
                raise _Cancelled
            item_scope = dict(scope, item=items[index], index=index)
            t_item = time.monotonic()
            failed_msg = None
            ev_tool = tool.name if tool is not None else None  # routed: the lane that ran (or ran last) for this item
            extra = {"capability": rt.capability.name} if rt else {}
            try:
                idir = step_dir / str(index)
                if rt is None:
                    args = self._args(step, tool, item_scope)
                    with flock:
                        self._charge(state, tool, save, sid)
                    result = self._call(tool, args, run_dir, idir, f"{state['id']}:{sid}:{index}", timeout, log)
                    used_args, used_tool = args, tool.name
                else:
                    result, route, used_args = self._call_routed(rt, step, item_scope, state, save, run_dir, idir, f"{state['id']}:{sid}:{index}", sid, index, log)
                    ev_tool = route["lane"]
                    used_tool = route["lane"]
                    with slock:
                        _tally(route_sum, route)
                stored = self._store(run_dir, out_file, idir, result)
                with slock:
                    self._note_provenance(st, used_tool, used_args, result.data, stored, index)
            except (_Cancelled, BudgetExhausted):
                raise  # never swallowed by on_error: continue
            except (StepError, KeyError, StepFailure) as exc:
                message = _clip(str(exc.args[0]) if isinstance(exc, KeyError) else str(exc))
                failed_route = exc.route if isinstance(exc, RouteFailure) else None
                if isinstance(exc, RouteFailure):
                    ev_tool = exc.lane
                    with slock:
                        _tally(route_sum, exc.route)
                if not tolerant:
                    self._emit(rid, "item.failed", sid, index, error=message, tool=ev_tool, duration_s=round(time.monotonic() - t_item, 3), **extra)
                    raise StepFailure(f"item {index}: {message}") from None
                with flock:
                    failures.append(f"item {index}: {message}")
                failed_msg = message
                _write_json(out_file, {"_error": message, **({"route": failed_route} if failed_route else {})})
            except Exception as exc:
                log(f"step {sid} item {index} crashed: " + traceback.format_exc())
                message = _clip(f"{type(exc).__name__}: {exc}")
                if not tolerant:
                    self._emit(rid, "item.failed", sid, index, error=message, tool=ev_tool, duration_s=round(time.monotonic() - t_item, 3), **extra)
                    raise StepFailure(f"item {index}: {message}") from None
                with flock:
                    failures.append(f"item {index}: {message}")
                failed_msg = message
                _write_json(out_file, {"_error": message})
            duration = round(time.monotonic() - t_item, 3)
            with flock:
                with slock:
                    st["items_done"] = st.get("items_done", 0) + 1
                    st["item_failure_count"] = len(failures)
                    save()
                if failed_msg is None:
                    self._emit(rid, "item.done", sid, index, tool=ev_tool, duration_s=duration, **extra)
                else:
                    self._emit(rid, "item.failed", sid, index, error=failed_msg, tool=ev_tool, duration_s=duration, **extra)
                done, total = st["items_done"], st["items_total"]
                self._emit(rid, "step.progress", sid, items_done=done, items_total=total, message=f"{done}/{total} items done" + (f", {len(failures)} failed" if failures else ""))

        workers = max(1, min(int(step.get("concurrency", 1)), 4))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(one, i) for i in range(len(items))]
            error: BaseException | None = None
            for f in futures:
                try:
                    f.result()
                except BaseException as exc:
                    error = error or exc
                    for g in futures:
                        g.cancel()
        if error:
            with slock:
                st["item_failures"] = failures[:20]
                st["item_failure_count"] = len(failures)
            raise error
        if failures:
            log(f"step {sid}: {len(failures)} item(s) failed and were skipped")
        with slock:
            st["item_failures"] = failures[:20]
            st["item_failure_count"] = len(failures)
            st.update(status="done", finished=now())
            save()
        self._emit(rid, "step.finished", sid, tool=tool.name if tool is not None else None, map=True, duration_s=self._step_seconds(rid, sid), items_done=st.get("items_done"), item_failures=len(failures), **started_extra)
        log(f"step {sid} done")

    def _cap_args(self, step: dict, cap, scope: dict) -> dict:
        """The capability's arguments: references resolved, defaults applied, types checked."""
        args = specmod.resolve(step.get("args", {}), scope, self.limits.max_arg_bytes)
        for p in cap.params:
            if p.name not in args:
                if p.default is not None:
                    args[p.name] = p.default
                continue
            reason = specmod.check_param(args[p.name], p)
            if reason:
                raise StepFailure(f"argument `{p.name}` {reason}")
        return args

    def _lane_slot(self, lane) -> threading.BoundedSemaphore:
        with self._lane_slots_lock:
            if lane.tool not in self._lane_slots:
                self._lane_slots[lane.tool] = threading.BoundedSemaphore(max(1, lane.max_inflight))
            return self._lane_slots[lane.tool]

    def _lane_args(self, lane, cap_args: dict, extra: dict | None, tool: Tool) -> dict:
        """Translate capability arguments into one lane's arguments (the lane's own defaults fill the rest)."""
        args = dict(lane.adapt(cap_args))
        if extra:
            args.update(copy.deepcopy(extra))
        for p in tool.params:
            if p.name not in args:
                if p.default is not None:
                    args[p.name] = p.default
                continue
            reason = specmod.check_param(args[p.name], p)
            if reason:
                raise StepFailure(f"argument `{p.name}` {reason}")
        return args

    def _fits(self, state: dict, tool: Tool) -> bool:
        with self._slock(state["id"]):
            return state["spent_usd"] + tool.cost_usd <= state["budget_usd"] + 1e-9

    def _call_routed(self, rt, step, scope, state, save, run_dir, step_dir, key_base, sid, item, log) -> tuple[Result, dict, dict]:
        """Run one call of a capability step on its lanes. Returns (result with data["route"], the route record).

        Lanes come in health order. A retryable failure (429/5xx, timeout, lane deadline, connection error, empty
        output) cancels that attempt and moves to the next lane; a caller's mistake stops the step at once. Each
        lane actually started is charged (cost model of its tool), so budget.usd_max still holds; a lane that does
        not fit the remaining budget is skipped. Raises RouteFailure when nothing succeeded.
        """
        cap, rid = rt.capability, state["id"]
        cap_args = self._cap_args(step, cap, scope)
        extras = step.get("lane_args") or {}
        if rt.mode == "pin":
            ordered, skipped, why = list(rt.lanes), [], f"pinned to {rt.lanes[0].tool} by the spec"
        else:
            ordered, skipped, why = self.health.order(rt.lanes)
        self._emit(rid, "route.decided", sid, item, capability=cap.name, lanes_ordered=[ln.tool for ln in ordered], skipped=skipped, reason=why)
        attempts: list[dict] = []
        notes: list[str] = []
        cancel_file = run_dir / "CANCEL"

        def record(lane: str | None, settings: dict | None = None) -> dict:
            first = ordered[0].tool
            return {
                "capability": cap.name,
                "lane": lane,
                "attempts": [dict(a) for a in attempts],
                "failed_over": lane is not None and lane != first,
                "settings": settings or {},
            }

        for i, lane in enumerate(ordered):
            if cancel_file.exists():
                raise _Cancelled
            tool = self.catalog.get(lane.tool)
            assert tool is not None
            try:
                lane_args = self._lane_args(lane, cap_args, extras.get(lane.tool), tool)
            except (StepError, StepFailure) as exc:
                raise RouteFailure(_clip(f"{lane.tool}: {exc}"), lane.tool if attempts else None, record(None)) from None
            slot = None
            if lane.max_inflight:
                later_ok = [ln for ln in ordered[i + 1:] if self._fits(state, self.catalog.get(ln.tool))]
                slot = self._lane_slot(lane)
                if later_ok and not slot.acquire(blocking=False):  # every job slot is taken: do not queue behind them, use the next lane now
                    attempts.append({"lane": lane.tool, "status": "busy", "seconds": 0.0, "error": f"all {lane.max_inflight} job slots busy"})
                    notes.append(f"{lane.tool}: busy ({lane.max_inflight} jobs in flight)")
                    self._emit(rid, "route.failover", sid, item, **{"from": lane.tool, "to": later_ok[0].tool, "error": f"lane busy: {lane.max_inflight} jobs in flight", "seconds": 0.0})
                    continue
                if not later_ok:  # the last lane that can still run: wait for a slot like any caller would
                    while not slot.acquire(timeout=1):
                        if cancel_file.exists():
                            raise _Cancelled
            try:
                self._charge(state, tool, save, sid)
            except SpendLimit:
                if slot is not None:
                    slot.release()
                attempts.append({"lane": lane.tool, "status": "skipped", "seconds": 0.0, "error": "does not fit budget.usd_max"})
                notes.append(f"{lane.tool}: skipped, ${tool.cost_usd:.2f} does not fit the remaining budget")
                continue
            except BaseException:
                if slot is not None:
                    slot.release()
                raise
            later = [ln for ln in ordered[i + 1:] if self._fits(state, self.catalog.get(ln.tool))]
            full = self._timeout(step, tool)
            limit = min(float(lane.deadline_s), full) if later else full  # the last lane that can still run may take the whole step timeout
            self.health.begin(lane.tool)
            t0 = time.monotonic()
            try:
                result = self._call(
                    tool, lane_args, run_dir, step_dir, f"{key_base}:{lane.tool}", limit, log,
                    label="lane deadline exceeded" if limit < full else "timed out", grace=None if lane.can_cancel else 0.5,
                )
            except (_Cancelled, BudgetExhausted):
                raise
            except (StepError, StepFailure) as exc:
                seconds = round(time.monotonic() - t0, 3)
                message = _clip(str(exc))
                retryable = router.classify_error(message)
                attempts.append({"lane": lane.tool, "status": "failed", "seconds": seconds, "error": message[:300]})
                if not retryable:  # the request is at fault, another lane would say the same
                    raise RouteFailure(_clip(f"{lane.tool}: {message}"), lane.tool, record(None)) from None
                self.health.record_failure(lane.tool, message)
                notes.append(f"{lane.tool}: {message}")
                nxt = later[0] if later else None
                if nxt is not None:
                    self._emit(rid, "route.failover", sid, item, **{"from": lane.tool, "to": nxt.tool, "error": message, "seconds": seconds})
                    log(f"step {sid}: {lane.tool} failed ({message[:160]}); trying {nxt.tool}")
                continue
            finally:
                if slot is not None:
                    slot.release()
            seconds = round(time.monotonic() - t0, 3)
            self.health.record_success(lane.tool)
            attempts.append({"lane": lane.tool, "status": "ok", "seconds": seconds})
            settings = {k: lane_args[k] for k in cap.settings if k in lane_args}
            settings.update({k: result.data[k] for k in cap.result_settings if isinstance(result.data, dict) and k in result.data})
            route = record(lane.tool, settings)
            data = dict(result.data) if isinstance(result.data, dict) else result.data
            if isinstance(data, dict):
                data["route"] = route
            return Result(data, result.files), route, lane_args
        tried = [a for a in attempts if a["status"] != "skipped"]
        if not tried:
            raise BudgetExhausted(f"budget exhausted: spent ${state['spent_usd']:.2f} of ${state['budget_usd']:g}; " + "; ".join(notes))
        notes += [f"{sk['lane']}: not tried ({sk['reason']})" for sk in skipped]
        last = tried[-1]["lane"]
        raise RouteFailure(_clip(f"no lane of `{cap.name}` succeeded: " + "; ".join(notes)), last, record(None))

    def _args(self, step: dict, tool: Tool, scope: dict) -> dict:
        args = specmod.resolve(step.get("args", {}), scope, self.limits.max_arg_bytes)
        for p in tool.params:
            if p.name not in args:
                if p.default is not None:
                    args[p.name] = p.default
                continue
            reason = specmod.check_param(args[p.name], p)
            if reason:
                raise StepFailure(f"argument `{p.name}` {reason}")
        return args

    def _charge(self, state: dict, tool: Tool, save, sid: str | None = None) -> None:
        """Reserve one call's cost. Check and reserve happen under the run's state lock, so concurrent steps and items cannot overspend."""
        with self._slock(state["id"]):
            self._reserve(state, tool, save, sid)
            if tool.cost_usd > 0:  # inside the lock, so spend events arrive in the order the money was reserved
                self._emit(state["id"], "spend", spent_usd=state["spent_usd"], delta=tool.cost_usd, tool=tool.name)

    def _reserve(self, state: dict, tool: Tool, save, sid: str | None) -> None:
        if state.get("calls", 0) >= self.limits.max_calls_per_run:
            raise BudgetExhausted(f"tool call limit reached: {self.limits.max_calls_per_run} calls per run")
        if state["spent_usd"] + tool.cost_usd > state["budget_usd"] + 1e-9:
            raise SpendLimit(
                f"budget exhausted: spent ${state['spent_usd']:.2f} of ${state['budget_usd']:g}, "
                f"{tool.name} costs ${tool.cost_usd:.2f}"
            )
        state["spent_usd"] = round(state["spent_usd"] + tool.cost_usd, 4)
        state["calls"] = state.get("calls", 0) + 1
        if sid is not None and isinstance(state["steps"].get(sid), dict):
            step_state = state["steps"][sid]
            step_state["cost_usd"] = round((step_state.get("cost_usd") or 0.0) + tool.cost_usd, 4)
        save()

    def _call(self, tool: Tool, args: dict, run_dir: Path, step_dir: Path, key: str, timeout: float, log, label: str = "timed out", grace: float | None = None) -> Result:
        """Run the handler in a daemon thread; enforce the timeout and cancel; return a Result or raise.

        `label` names the timeout in the error ("timed out", or "lane deadline exceeded" for a routed lane);
        `grace` overrides how long a handler may ignore cancel or timeout before it is abandoned.
        """
        grace_s = self.limits.cancel_grace_s if grace is None else grace
        step_dir.mkdir(parents=True, exist_ok=True)
        assert tool.handler is not None
        with self._abandon_lock:
            self.abandoned = [t for t in self.abandoned if t.is_alive()]
            stuck = len(self.abandoned)
        if stuck >= MAX_ABANDONED:
            raise StepFailure(f"{stuck} handler threads are stuck; restart the server")
        cancel_file = run_dir / "CANCEL"
        expired = threading.Event()
        box: dict[str, Any] = {}
        ctx = Ctx(
            run_dir=run_dir,
            step_dir=step_dir,
            repo=REPO,
            idempotency_key=key,
            log=lambda msg: self._log(run_dir, f"[{key.split(':', 1)[1]}] {msg}", step=key.split(":")[1]),
            cancelled=lambda: expired.is_set() or cancel_file.exists(),
        )
        handler_args = copy.deepcopy(args)  # a handler mutating its arguments must not change what later items see

        def target() -> None:
            try:
                box["result"] = tool.handler(handler_args, ctx)
            except BaseException as exc:  # SystemExit and friends must not escape the thread silently
                box["exc"] = exc

        thread = threading.Thread(target=target, daemon=True, name=f"handler-{key}")
        thread.start()
        reason = None
        deadline = time.monotonic() + timeout
        give_up = None
        while True:
            thread.join(0.2)
            if not thread.is_alive():
                break
            clock = time.monotonic()
            if reason is None:
                if clock >= deadline:
                    reason = "timeout"
                    expired.set()
                elif cancel_file.exists():
                    reason = "cancel"
                if reason:
                    give_up = clock + grace_s
            elif clock >= give_up:
                with self._abandon_lock:
                    self.abandoned = [t for t in self.abandoned if t.is_alive()] + [thread]
                    alive = len(self.abandoned)
                log(f"handler for {key} ignored {reason} for {grace_s:g}s and was abandoned ({alive} abandoned threads alive)")
                break

        finished = not thread.is_alive()
        exc = box.get("exc")
        if reason is None and cancel_file.exists():  # a cooperative handler can notice before our poll does
            reason = "cancel"
        if reason == "timeout":
            raise StepFailure(f"{label} after {timeout:g}s" + ("" if finished else " (the handler did not stop and was abandoned)"))
        if reason == "cancel" and (not finished or isinstance(exc, (StepError, StepFailure))):
            raise _Cancelled
        if exc is not None:
            if isinstance(exc, (StepError, StepFailure, _Cancelled)):
                raise exc
            log(f"handler for {key} crashed: " + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
            raise StepFailure(f"{type(exc).__name__}: {exc}") from None
        result = box.get("result")
        if not isinstance(result, Result):
            raise StepFailure(f"tool returned {type(result).__name__}, not a Result")
        self._check_disk(run_dir, step_dir)
        return result

    def _check_disk(self, run_dir: Path, step_dir: Path | None = None, extra: int = 0) -> None:
        used = _dir_size(run_dir) + extra
        if used > self.limits.max_run_bytes:
            if step_dir is not None:
                shutil.rmtree(step_dir, ignore_errors=True)  # free what the offending call wrote
            raise BudgetExhausted(f"run exceeded its disk limit of {self.limits.max_run_bytes} bytes")

    def _log(self, run_dir: Path, msg: str, lock=None, step: str | None = None) -> None:
        text = _oneline(msg)
        line = f"{now()} {text}\n"
        try:
            if lock is None:
                lock = self.store.run_lock(run_dir.name)
            with lock, (run_dir / "run.log").open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(line)
        except OSError:
            pass
        self._emit(run_dir.name, "log", step, message=text)

    def _store(self, run_dir: Path, out_file: Path, files_dir: Path, result: Result) -> None:
        lim = self.limits
        data, files = result.data, result.files
        if not isinstance(data, dict):
            raise StepFailure(f"tool data must be an object, got {type(data).__name__}")
        if not isinstance(files, dict):
            raise StepFailure("tool files must be a name -> text-or-bytes mapping")
        try:
            text = json.dumps(data, indent=1, allow_nan=False)
        except ValueError:
            text = json.dumps(_finite(data), indent=1)  # NaN/Infinity become null
        except (TypeError, RecursionError):
            raise StepFailure("tool returned data that is not plain JSON") from None
        if len(text) > lim.max_step_data_bytes:
            raise StepFailure(f"tool data is {len(text)} bytes, the limit is {lim.max_step_data_bytes}")
        encoded: dict[str, bytes] = {}
        for name, body in files.items():
            if not isinstance(name, str) or not ARTIFACT_NAME_RE.fullmatch(name) or name in RESERVED_ARTIFACTS or name.endswith(".tmp"):
                raise StepFailure(f"handler produced a bad artifact name {str(name)[:40]!r}")
            if isinstance(body, (bytes, bytearray)):
                raw = bytes(body)  # a binary artifact (e.g. a PAE .npz) is written as is
            elif isinstance(body, str):
                try:
                    raw = body.encode("utf-8")
                except UnicodeEncodeError:
                    raise StepFailure(f"artifact {name} is not valid text") from None
            else:
                raise StepFailure(f"artifact {name} must be text or bytes")
            if len(raw) > lim.max_artifact_bytes:
                raise StepFailure(f"artifact {name} is {len(raw)} bytes, the limit is {lim.max_artifact_bytes}")
            encoded[name] = raw
        records = []
        for name, raw in encoded.items():
            digest = self.cas.put(raw)
            rec = artifact_record(name, raw)
            rec["cas"] = f"sha256/{digest[:2]}/{digest}"
            records.append(rec)
        try:
            samples = bind_samples(records, data if isinstance(data, dict) else {})
        except PairingError as exc:
            raise StepFailure(str(exc)) from None
        self._check_disk(run_dir, files_dir, sum(map(len, encoded.values())) + len(text))
        for name, raw in encoded.items():
            (files_dir / name).write_bytes(raw)
        _write_json(out_file, json.loads(text))
        return {"artifacts": records, "samples": samples}

    def _note_provenance(self, st: dict, tool_name: str, args: dict, data: dict, stored: dict, index: int | None) -> None:
        """Append one call's provenance. Caller holds the run's state lock."""
        note = st.setdefault("provenance", {"calls": []})
        note["calls"].append(call_provenance(tool_name, self.catalog.version, args, data, stored, index))


def _tally(summary: dict | None, route: dict) -> None:
    """Fold one routed call's record into a map step's per-step route summary."""
    if summary is None:
        return
    lane = route.get("lane")
    if lane:
        summary["lanes"][lane] = summary["lanes"].get(lane, 0) + 1
    if route.get("failed_over"):
        summary["failover_items"] += 1
    summary["attempt_failures"] += sum(1 for a in route.get("attempts") or [] if isinstance(a, dict) and a.get("status") == "failed")
    if any(isinstance(a, dict) and a.get("status") == "busy" for a in route.get("attempts") or []):
        summary["busy_items"] = summary.get("busy_items", 0) + 1  # a lane's job slots were full and the call went on at once (not a failure); key appears only when it happened


class StepFailure(RuntimeError):
    """A step failed; the message is shown to the caller."""


class BudgetExhausted(StepFailure):
    """Money, call count or disk ran out. Stops the run even under on_error: continue."""


class SpendLimit(BudgetExhausted):
    """Only the money ran out for this tool. A routed step skips such a lane and tries a cheaper one."""


class RouteFailure(StepFailure):
    """A routed call failed. `.lane` is the lane tried last (None if none was started), `.route` the provenance so far."""

    def __init__(self, message: str, lane: str | None, route: dict):
        super().__init__(message)
        self.lane = lane
        self.route = route


class _Cancelled(Exception):
    pass
