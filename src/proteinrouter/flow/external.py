"""Record a local script in the run ledger.

`register_external` stores a command that already finished. It does not run it.
`exec_local` runs a command once, then stores that same result. The script's
libraries stay in the child process; this module does not import them.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Any

from proteinrouter.flow.cas import ContentStore
from proteinrouter.flow.engine import _scrub, _write_json, now
from proteinrouter.flow.provenance import artifact_record, call_provenance

_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")
_STEP = "script"
_TOOL = "external.local"
_KIND = "external-local"
_STREAMS = ("stdout.txt", "stderr.txt")


def register_external(store, body: dict, submitted_by: str | None) -> dict:
    """Store a script that already ran. Returns the run id, status, script hash, and URL."""
    fields = _require(body)
    actor = submitted_by.strip() if isinstance(submitted_by, str) and submitted_by.strip() else "anonymous"
    root = Path(store.root)
    run_id, run_dir = _mint(store, root)
    try:
        records = _store_bytes(root, fields)
        state = _state(store, run_id, actor, fields, records)
        step_dir = run_dir / "steps" / _STEP
        step_dir.mkdir(parents=True)
        (step_dir / "stdout.txt").write_bytes(fields["stdout"].encode("utf-8"))
        (step_dir / "stderr.txt").write_bytes(fields["stderr"].encode("utf-8"))
        for name, raw in fields["outputs"]:
            dest = step_dir / name
            if dest.parent != step_dir:
                raise ValueError("output name must not contain a slash or NUL")
            dest.write_bytes(raw)
        _write_json(run_dir / "spec.json", _spec(fields))
        _write_json(run_dir / "inputs.json", _inputs(fields))
        _write_json(run_dir / "state.json", state)
        (run_dir / "run.log").write_text(_log_line(state), encoding="utf-8")
        store.index.upsert(state)
    except BaseException:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise
    return {"id": run_id, "status": state["status"], "script_sha256": fields["script_sha256"], "url": f"/runs/{run_id}"}


def exec_local(store, command: list[str], submitted_by: str | None, *, cwd: str | None = None, timeout_s: float = 60) -> dict:
    """Run `command` once, capture its output, and store the record. A timeout is exit code 124."""
    if not isinstance(command, list) or not command or any(not isinstance(part, str) or part == "" for part in command):
        raise ValueError("missing command")
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
        raise ValueError("bad timeout")
    workdir = Path(cwd) if cwd else Path.cwd()
    script_text, script_path = _read_script(command, workdir)
    before = _snapshot(workdir)
    try:
        completed = subprocess.run(
            list(command),
            cwd=str(workdir),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=float(timeout_s),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        exit_code = 124
        stdout = _as_text(exc.stdout)
        stderr = _as_text(exc.stderr)
        note = f"command timed out after {timeout_s}s"
        stderr = f"{stderr.rstrip()}\n{note}" if stderr else note
    else:
        exit_code = 1 if completed.returncode is None else int(completed.returncode)
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
    body: dict[str, Any] = {
        "name": script_path.name if script_path is not None else _label(command),
        "command": list(command),
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "outputs": _new_outputs(workdir, before),
    }
    if script_text is not None:
        body["script_text"] = script_text
    return register_external(store, body, submitted_by)


def _require(body: dict) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ValueError("body must be an object")
    name = body.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name empty")
    command = body.get("command", None)
    if not isinstance(command, list) or not command or any(not isinstance(part, str) or part == "" for part in command):
        raise ValueError("missing command")
    exit_code = body.get("exit_code", None)
    if type(exit_code) is not int:
        raise ValueError("bad exit_code")
    stdout = body.get("stdout", None)
    if not isinstance(stdout, str):
        raise ValueError("missing stdout")
    stderr = body.get("stderr", "")
    if stderr is None:
        stderr = ""
    if not isinstance(stderr, str):
        raise ValueError("stderr must be a string")
    gap = body.get("gap_note", None)
    if gap is not None and not isinstance(gap, str):
        raise ValueError("gap_note must be a string")
    script_sha256, script_raw = _script(body)
    return {
        "name": name.strip(),
        "command": list(command),
        "exit_code": exit_code,
        "stdout": _scrub(stdout),
        "stderr": _scrub(stderr),
        "gap_note": None if gap is None else _scrub(gap),
        "script_sha256": script_sha256,
        "script_raw": script_raw,
        "outputs": _outputs(body.get("outputs", [])),
    }


def _script(body: dict) -> tuple[str, bytes | None]:
    text = body.get("script_text", None)
    given = body.get("script_sha256", None)
    raw = None
    digest = None
    if text is not None:
        if not isinstance(text, str):
            raise ValueError("script_text must be a string")
        raw = text.encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
    if given is not None:
        if not isinstance(given, str) or _SHA256.fullmatch(given) is None:
            raise ValueError("bad script_sha256")
        given = given.lower()
        if digest is not None and given != digest:
            raise ValueError("script_sha256 does not match script_text")
        digest = digest or given
    if digest is None:
        digest = hashlib.sha256(b"").hexdigest()
    return digest, raw


def _outputs(value: Any) -> list[tuple[str, bytes]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("outputs must be a list")
    found: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("output must be an object")
        name = item.get("name")
        if not isinstance(name, str) or _bad_name(name):
            raise ValueError("output name must not contain a slash or NUL")
        if name in _STREAMS:
            raise ValueError("output name is reserved")
        if name in seen:
            raise ValueError("duplicate output name")
        seen.add(name)
        if "text" in item and "b64" in item:
            raise ValueError("output needs text or b64")
        if "text" in item:
            if not isinstance(item["text"], str):
                raise ValueError("output text must be a string")
            raw = item["text"].encode("utf-8")
        elif "b64" in item:
            if not isinstance(item["b64"], str):
                raise ValueError("output b64 must be a string")
            try:
                raw = base64.b64decode(item["b64"], validate=True)
            except ValueError:
                raise ValueError("output b64 is not valid base64") from None
        else:
            raise ValueError("output needs text or b64")
        found.append((name, raw))
    return found


def _bad_name(name: str) -> bool:
    return (
        not name
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or name in (".", "..")
        or Path(name).name != name
    )


def _store_bytes(root: Path, fields: dict) -> list[dict]:
    cas = ContentStore(root / "_cas")
    records = []
    if fields["script_raw"] is not None:
        records.append(_put(cas, "script.py", fields["script_raw"]))
    for name, raw in fields["outputs"]:
        records.append(_put(cas, name, raw))
    return records


def _put(cas: ContentStore, name: str, raw: bytes) -> dict:
    digest = cas.put(raw)
    record = artifact_record(name, raw)
    record["cas"] = f"sha256/{digest[:2]}/{digest}"
    return record


def _spec(fields: dict) -> dict:
    return {
        "spec_version": "0.1",
        "name": fields["name"],
        "kind": _KIND,
        "steps": [{"id": _STEP, "tool": _TOOL, "args": {"command": fields["command"]}}],
    }


def _inputs(fields: dict) -> dict:
    return {"command": fields["command"], "script_sha256": fields["script_sha256"], "exit_code": fields["exit_code"]}


def _state(store, run_id: str, actor: str, fields: dict, records: list[dict]) -> dict:
    version = getattr(getattr(store, "catalog", None), "version", "0")
    args = {"command": fields["command"], "exit_code": fields["exit_code"]}
    call = call_provenance(_TOOL, version, args, {}, {"artifacts": records, "samples": []}, None)
    call["script_sha256"] = fields["script_sha256"]
    status = "succeeded" if fields["exit_code"] == 0 else "failed"
    stamp = now()
    error = None if fields["exit_code"] == 0 else f"exit code {fields['exit_code']}"
    step: dict[str, Any] = {
        "status": "done" if fields["exit_code"] == 0 else "failed",
        "tool": _TOOL,
        "started": stamp,
        "finished": stamp,
        "exit_code": fields["exit_code"],
        "error": error,
        "provenance": {"calls": [call]},
    }
    if fields["gap_note"] is not None:
        step["gap_note"] = fields["gap_note"]
    state: dict[str, Any] = {
        "id": run_id,
        "name": fields["name"],
        "kind": _KIND,
        "demo": False,
        "status": status,
        "submitted_by": actor,
        "created": stamp,
        "started": stamp,
        "finished": stamp,
        "error": error,
        "spent_usd": 0.0,
        "calls": 0,
        "budget_usd": 0.0,
        "est_cost_usd": 0.0,
        "approved": [],
        "warnings": [],
        "command": fields["command"],
        "exit_code": fields["exit_code"],
        "script_sha256": fields["script_sha256"],
        "steps": {_STEP: step},
    }
    if fields["gap_note"] is not None:
        state["gap_note"] = fields["gap_note"]
    return state


def _log_line(state: dict) -> str:
    return _scrub(f"{state['created']} external-local {state['status']} exit={state['exit_code']} name={state['name']}\n")


def _mint(store, root: Path) -> tuple[str, Path]:
    lock = getattr(store, "_create_lock", None)

    def allocate() -> tuple[str, Path]:
        for _ in range(8):
            run_id = "r-" + secrets.token_hex(6)
            run_dir = root / run_id
            try:
                run_dir.mkdir()
            except FileExistsError:
                continue
            return run_id, run_dir
        raise RuntimeError("could not allocate a run id")

    if lock is None:
        return allocate()
    with lock:
        return allocate()


def _read_script(command: list[str], workdir: Path) -> tuple[str | None, Path | None]:
    for arg in command:
        if not arg.endswith(".py"):
            continue
        candidate = Path(arg)
        path = candidate if candidate.is_absolute() else workdir / candidate
        if not path.is_file() or path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise ValueError("script is not utf-8 text") from None
        except OSError:
            raise ValueError("script is not readable") from None
        return text, path
    return None, None


def _snapshot(workdir: Path) -> set[str]:
    try:
        return {path.name for path in workdir.iterdir() if path.is_file() and not path.is_symlink()}
    except OSError:
        return set()


def _new_outputs(workdir: Path, before: set[str]) -> list[dict]:
    try:
        entries = sorted(workdir.iterdir(), key=lambda path: path.name)
    except OSError:
        return []
    outputs = []
    for path in entries:
        if path.name in before or path.is_symlink() or not path.is_file() or _bad_name(path.name) or path.name in _STREAMS:
            continue
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            outputs.append({"name": path.name, "b64": base64.b64encode(raw).decode("ascii")})
        else:
            outputs.append({"name": path.name, "text": text})
    return outputs


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return bytes(value).decode("utf-8", errors="replace")


def _label(command: list[str]) -> str:
    label = " ".join(command).strip()
    return label[:80] or "external"
