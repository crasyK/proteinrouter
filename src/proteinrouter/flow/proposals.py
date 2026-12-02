"""Turn a recorded script into a shared tool only after a second person accepts it.

A proposal is a JSON file under ``runs/_proposals``. It names the script bytes
from a succeeded external run, the arguments, the return fields, and one
concrete fixture. It is not a catalog tool. A different person accepts it, and
only then does a spec get to call it. The tool stays untested, with no cost,
no approval, and no screening gate, until a run calls it with the fixture.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from proteinrouter.flow.catalog import PARAM_TYPES, Catalog, Param, Result, StepError, Tool
from proteinrouter.flow.engine import RUN_ID_RE, _scrub, _write_json, now
from proteinrouter.flow.spec import check_param, refs_in

_LOCK = threading.Lock()
_NAME = re.compile(r"^script\.[a-z][a-z0-9_]{1,40}$")
_KEY = re.compile(r"^[a-z][a-z0-9_]{0,32}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")
_READ_KEYS = {"name", "type", "description", "required", "default"}
_BODY_KEYS = {"name", "summary", "reads", "returns", "fixture", "proved_by"}
_FORBIDDEN = {"gate", "requires_approval", "approval", "cost", "cost_usd", "handler", "status", "risk"}
_KEEP_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "HOME", "TMPDIR", "TMP", "TEMP", "SYSTEMROOT")
_RISK_REASON = "accepted from a recorded script; the fixture has not passed"
_MAX_SCRIPT = 256 * 1024
_MAX_STDOUT = 1_000_000
_MAX_PARAMS = 12
_CALL_TIMEOUT = 60.0

# A script tool is local and free. These fields are fixed so a proposal cannot
# name itself into an approval or a screening gate.


def propose(store, body: dict, author: str | None) -> dict:
    """Store a proposal. The script is not callable."""
    who = _person(author, "propose")
    record = _proposal(store, body, who)
    with _LOCK:
        path = _path(store.root, record["name"])
        if path.is_file():
            raise ValueError(f"a proposal named {record['name']} already exists")
        if store.catalog.get(record["name"]) is not None:
            raise ValueError(f"{record['name']} is already a tool")
        _write_json(path, record)
    return record


def accept(store, name: str, author: str | None) -> dict:
    """A different person makes the proposal a catalog tool. It stays untested."""
    who = _person(author, "accept")
    tool_name = _tool_name(name)
    with _LOCK:
        record = _read(store.root, tool_name)
        if record is None:
            raise KeyError(tool_name)
        if record["status"] == "proposed":
            if who == record["proposed_by"]:
                raise ValueError("the person who proposed this tool cannot accept it")
            record["status"] = "untested"
            record["accepted_by"] = who
            record["accepted_at"] = now()
            record["risk"] = "medium"
            record["risk_reason"] = _RISK_REASON
            _write_json(_path(store.root, tool_name), record)
        _install(store.catalog, store.root, record)
    return record


def list_proposals(root: Path) -> list[dict]:
    directory = Path(root) / "_proposals"
    if not directory.is_dir():
        return []
    found = []
    for path in sorted(directory.glob("script.*.json")):
        record = _load_file(path)
        if record is not None and record["name"] == path.name[: -len(".json")]:
            found.append(record)
    return found


def load_accepted(catalog: Catalog, root: Path) -> None:
    """Add accepted script tools to a catalog. Proposals stay out."""
    for record in list_proposals(root):
        if record["status"] in ("untested", "ok") and catalog.get(record["name"]) is None:
            _install(catalog, root, record)


def note_fixture(store, name: str, args: dict) -> None:
    """Mark an accepted tool ok when a step succeeds with its fixture arguments."""
    if not isinstance(name, str) or not name.startswith("script."):
        return
    try:
        with _LOCK:
            record = _read(store.root, name)
            if record is None or record["status"] != "untested":
                return
            if _canon(args) != _canon(_expected(record)):
                return
            record["status"] = "ok"
            record["proved_at"] = now()
            record["risk"] = ""
            record["risk_reason"] = ""
            _write_json(_path(store.root, name), record)
            _install(store.catalog, store.root, record)
    except (OSError, ValueError, KeyError):
        return


def _proposal(store, body: dict, author: str) -> dict:
    if not isinstance(body, dict):
        raise ValueError("body must be an object")
    if _FORBIDDEN & set(body):
        raise ValueError("a script tool cannot set a gate, an approval, or a cost")
    extra = set(body) - _BODY_KEYS
    if extra:
        raise ValueError(f"unknown key {sorted(extra)[0]}")
    name = body.get("name")
    if not isinstance(name, str) or _NAME.fullmatch(name) is None:
        raise ValueError("name must look like script.<slug>")
    summary = _line(body.get("summary"), "summary", 200)
    reads = _reads(body.get("reads"))
    returns = _returns(body.get("returns"))
    fixture = _fixture(body.get("fixture"), reads)
    proved_by, digest = _proving(store, body.get("proved_by"))
    return {
        "name": name,
        "summary": summary,
        "status": "proposed",
        "reads": reads,
        "returns": returns,
        "fixture": fixture,
        "proved_by": proved_by,
        "script_sha256": digest,
        "proposed_by": author,
        "proposed_at": now(),
    }


def _reads(value: Any) -> list[dict]:
    if not isinstance(value, list) or len(value) > _MAX_PARAMS:
        raise ValueError("reads must be a list of arguments")
    found = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict) or set(item) - _READ_KEYS:
            raise ValueError("a read needs name, type, and description")
        param_name = item.get("name")
        if not isinstance(param_name, str) or _KEY.fullmatch(param_name) is None or param_name in seen:
            raise ValueError("each read needs its own short name")
        seen.add(param_name)
        type_ = item.get("type")
        if type_ not in PARAM_TYPES:
            raise ValueError(f"read `{param_name}` has an unknown type")
        description = _line(item.get("description"), f"read `{param_name}`", 200)
        required = item.get("required", False)
        if not isinstance(required, bool):
            raise ValueError(f"read `{param_name}` required must be true or false")
        stored = {"name": param_name, "type": type_, "description": description, "required": required}
        if "default" in item:
            if required:
                raise ValueError(f"read `{param_name}` cannot be required and have a default")
            if item["default"] is None:
                raise ValueError(f"read `{param_name}` default cannot be null")
            reason = check_param(item["default"], Param(param_name, type_, description))
            if reason:
                raise ValueError(f"read `{param_name}` default {reason}")
            stored["default"] = item["default"]
        found.append(stored)
    return found


def _returns(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or not value or len(value) > _MAX_PARAMS:
        raise ValueError("returns must name at least one field")
    out = {}
    for key, text in value.items():
        if not isinstance(key, str) or _KEY.fullmatch(key) is None:
            raise ValueError("each return field needs a short name")
        out[key] = _line(text, f"return `{key}`", 200)
    return out


def _fixture(value: Any, reads: list[dict]) -> dict:
    if not isinstance(value, dict):
        raise ValueError("fixture must be an object of concrete arguments")
    if refs_in(value):
        raise ValueError("fixture values must be concrete")
    known = {item["name"]: item for item in reads}
    extra = set(value) - set(known)
    if extra:
        raise ValueError(f"fixture has no argument {sorted(extra)[0]}")
    for item in reads:
        if item["name"] not in value and item["required"]:
            raise ValueError(f"fixture is missing `{item['name']}`")
        if item["name"] not in value:
            continue
        reason = check_param(value[item["name"]], Param(item["name"], item["type"], item["description"]))
        if reason:
            raise ValueError(f"fixture `{item['name']}` {reason}")
    return dict(value)


def _proving(store, run_id: Any) -> tuple[str, str]:
    if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("proved_by must be a run id")
    path = Path(store.root) / run_id / "state.json"
    if not path.is_file():
        raise ValueError("proved_by is not in the ledger")
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("proved_by is not readable") from None
    if not isinstance(state, dict) or state.get("demo") is True:
        raise ValueError("proved_by must be a succeeded external script run")
    if state.get("stale") is True:
        raise ValueError("proved_by is stale")
    if state.get("kind") != "external-local" or state.get("status") != "succeeded":
        raise ValueError("proved_by must be a succeeded external script run")
    digest = state.get("script_sha256")
    if not isinstance(digest, str) or _SHA.fullmatch(digest) is None:
        raise ValueError("proved_by has no script bytes")
    raw = _read_cas(store.root, digest)
    if not raw:
        raise ValueError("proved_by has no script bytes")
    if len(raw) > _MAX_SCRIPT:
        raise ValueError("script is too large to become a tool")
    return run_id, digest


def _person(author: str | None, action: str) -> str:
    who = author.strip() if isinstance(author, str) else ""
    if not who or who == "anonymous" or len(who) > 64 or any(ord(c) < 32 for c in who):
        raise ValueError(f"a named person has to {action} this")
    return who


def _line(value: Any, label: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    text = _scrub(value).strip()
    if not text or len(text) > limit or any(ord(c) < 32 for c in text):
        raise ValueError(f"{label} must be one line")
    return text


def _tool_name(name: str) -> str:
    if not isinstance(name, str) or _NAME.fullmatch(name) is None:
        raise KeyError(name)
    return name


def _path(root: Path, name: str) -> Path:
    return Path(root) / "_proposals" / f"{name}.json"


def _read(root: Path, name: str) -> dict | None:
    if _NAME.fullmatch(name) is None:
        return None
    return _load_file(_path(root, name))


def _load_file(path: Path) -> dict | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("name") != path.name[: -len(".json")]:
        return None
    if record.get("status") not in ("proposed", "untested", "ok"):
        return None
    return record


def _expected(record: dict) -> dict:
    args = dict(record["fixture"])
    for item in record["reads"]:
        if item["name"] not in args and "default" in item:
            args[item["name"]] = item["default"]
    return args


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _install(catalog: Catalog, root: Path, record: dict) -> None:
    if record["status"] not in ("untested", "ok"):
        return
    catalog.tools[record["name"]] = _tool(root, record)


def _tool(root: Path, record: dict) -> Tool:
    status = record["status"]
    untested = status == "untested"
    return Tool(
        record["name"],
        record["summary"],
        status,
        _params(record["reads"]),
        dict(record["returns"]),
        cost_usd=0.0,
        handler=_handler(root, record),
        requires_approval=False,
        gate=None,
        timeout_s=_CALL_TIMEOUT,
        risk="medium" if untested else "",
        risk_reason=_RISK_REASON if untested else "",
    )


def _params(reads: list[dict]) -> tuple[Param, ...]:
    return tuple(
        Param(
            item["name"],
            item["type"],
            item["description"],
            required=bool(item.get("required")),
            default=item["default"] if "default" in item else None,
        )
        for item in reads
    )


def _handler(root: Path, record: dict):
    digest = record["script_sha256"]
    fields = tuple(record["returns"])

    def run(args: dict, ctx) -> Result:
        raw = _read_cas(root, digest)
        if not raw:
            raise StepError("the recorded script is not in the store")
        script = ctx.step_dir / "script.py"
        script.write_bytes(raw)
        ctx.log(f"script {digest[:12]}")
        proc = subprocess.Popen(
            [sys.executable, "-I", "-B", str(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(ctx.step_dir),
            env=_child_env(),
            start_new_session=True,
            text=True,
        )
        payload = json.dumps(args, sort_keys=True)
        deadline = time.monotonic() + _CALL_TIMEOUT - 5
        stdout = stderr = ""
        try:
            while True:
                if ctx.cancelled() or time.monotonic() >= deadline:
                    _kill(proc)
                    raise StepError("script was cancelled" if ctx.cancelled() else "script timed out")
                try:
                    stdout, stderr = proc.communicate(payload, timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    payload = None
        finally:
            if proc.poll() is None:
                _kill(proc)
        if len(stdout) > _MAX_STDOUT:
            raise StepError("script stdout is too large")
        if proc.returncode != 0:
            detail = _scrub(stderr or stdout).strip().replace("\n", " ")[:200]
            raise StepError(f"script exited {proc.returncode}" + (f": {detail}" if detail else ""))
        try:
            data = json.loads(stdout)
        except ValueError:
            raise StepError("script stdout must be one JSON object") from None
        if not isinstance(data, dict):
            raise StepError("script stdout must be one JSON object")
        missing = [key for key in fields if key not in data]
        if missing:
            raise StepError(f"script did not return `{missing[0]}`")
        return Result({key: data[key] for key in fields})

    return run


def _child_env() -> dict[str, str]:
    env = {}
    for key in _KEEP_ENV:
        value = os.environ.get(key)
        if value:
            env[key] = value
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _kill(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        proc.kill()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        return


def _read_cas(root: Path, digest: str) -> bytes | None:
    path = Path(root) / "_cas" / "sha256" / digest[:2] / digest
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if hashlib.sha256(raw).hexdigest() != digest:
        return None
    return raw
