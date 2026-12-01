"""Thin MCP server: eleven ledger verbs over JSON-RPC.

`McpApp.handle` answers one JSON-RPC object. `serve_stdio` reads newline-delimited
messages, and also Content-Length frames when that header is present, and writes
responses to stdout. Logs never go to stdout. The HTTP server calls `handle` for
POST /mcp; this module does not mount that route.
"""

from __future__ import annotations

import json
import re
import shlex
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable

from proteinrouter.flow import spec as specmod
from proteinrouter.flow.decisions import STEP_REF_RE, DecisionRejected, iter_records
from proteinrouter.flow.engine import (
    RUN_ID_RE,
    BadIdempotencyKey,
    CorruptRun,
    IdempotencyConflict,
    LimitExceeded,
    SpecInvalid,
)

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "proteinrouter"
SERVER_VERSION = "0.1.0"
SEARCH_LIMIT = 8
VISIT_LIMIT = 8
CAPABILITY_LIMIT = 7
MAX_FRAME_BYTES = 8 * 1024 * 1024

NOT_IN_LEDGER = "not in the ledger"
EXTERNAL_UNAVAILABLE = "external runs are not available"

_STATUS_RANK = {"ok": 0, "untested": 1, "blocked": 2, "planned": 3}


def _dump(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, default=str)


def _text_result(payload: Any, is_error: bool) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": _dump(payload)}], "isError": is_error}


def _errors(message: str) -> dict[str, Any]:
    return _text_result({"errors": [message]}, True)


def _as_object(value: Any, label: str) -> tuple[dict | None, dict | None]:
    if not isinstance(value, dict):
        return None, _errors(f"{label} must be an object")
    return value, None


def _required_str(args: dict, key: str) -> tuple[str | None, dict | None]:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        return None, _errors(f"{key} must be text")
    return value, None


def _optional_str(args: dict, key: str) -> tuple[str | None, dict | None]:
    if key not in args or args[key] is None:
        return None, None
    if not isinstance(args[key], str):
        return None, _errors(f"{key} must be text")
    return args[key], None


def _optional_object(args: dict, key: str) -> tuple[dict | None, dict | None]:
    if key not in args or args[key] is None:
        return None, None
    if not isinstance(args[key], dict):
        return None, _errors(f"{key} must be an object")
    return args[key], None


def _optional_int(args: dict, key: str) -> tuple[int | None, dict | None]:
    if key not in args or args[key] is None:
        return None, None
    value = args[key]
    if isinstance(value, bool) or not isinstance(value, int):
        return None, _errors(f"{key} must be an integer")
    return value, None


class McpApp:
    """JSON-RPC tools over one run store. `author` is recorded on writes."""

    def __init__(self, store, enqueue: Callable[[str], None] | None = None, author: str = "local"):
        self.store = store
        self.enqueue = enqueue
        self.author = author or "local"

    def handle(self, message: dict) -> dict | None:
        """One JSON-RPC object. Return a response object, or None for a notification.

        Protocol failures are a JSON-RPC `error` (`-32600` invalid request, `-32601`
        unknown method, `-32602` invalid params, `-32603` internal error). A tool that
        ran and refused the work still returns a `result`: `isError` is true and the
        text is a JSON object, usually `{"errors": [...]}`.
        """
        if not isinstance(message, dict):
            return _rpc_error(None, -32600, "Invalid Request")
        if message.get("jsonrpc", "2.0") != "2.0":
            if "id" not in message:
                return None
            return _rpc_error(message.get("id"), -32600, "Invalid Request")
        method = message.get("method")
        if not isinstance(method, str):
            if "id" not in message:
                return None
            return _rpc_error(message.get("id"), -32600, "Invalid Request")
        if method.startswith("notifications/") or "id" not in message:
            return None
        req_id = message.get("id")
        params = message.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _rpc_error(req_id, -32602, "Invalid params")
        try:
            result = self._dispatch(method, params)
        except Exception:
            return _rpc_error(req_id, -32603, "Internal error")
        if result is None:
            return _rpc_error(req_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _dispatch(self, method: str, params: dict) -> dict | None:
        if method == "initialize":
            return {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": _tool_defs()}
        if method == "tools/call":
            return self._tools_call(params)
        return None

    def _tools_call(self, params: dict) -> dict:
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or name not in _TOOL_FNS:
            shown = name if isinstance(name, str) else None
            return _errors(f"unknown tool {shown!r}" if shown else "tool name must be text")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _errors("arguments must be an object")
        return _TOOL_FNS[name](self, arguments)

    # ---------------------------------------------------------------- tools

    def _substrate_search(self, args: dict) -> dict:
        query, err = _required_str(args, "query")
        if err:
            return err
        assert query is not None
        kind = args.get("kind", None)
        if kind is not None and kind not in ("run", "decision", "candidate", "calibration"):
            return _errors("kind must be run, decision, candidate, or calibration")
        limit = args.get("limit", SEARCH_LIMIT)
        if limit is None:
            limit = SEARCH_LIMIT
        if isinstance(limit, bool) or not isinstance(limit, int):
            return _errors("limit must be an integer")
        limit = min(SEARCH_LIMIT, max(1, limit))
        index = getattr(self.store, "index", None)
        search = getattr(index, "search", None)
        if search is None:
            return _text_result([], False)
        return _text_result(search(query, kind, limit), False)

    def _search_runs(self, hits: dict[str, dict[str, str]], needle: str) -> None:
        for run_id, name in self._index_rows("SELECT id, name FROM runs"):
            self._take_run(hits, run_id, name if isinstance(name, str) else "", from_file=False, needle=needle)
        root = getattr(self.store, "root", None)
        if root is None:
            return
        try:
            entries = list(root.iterdir())
        except OSError:
            return
        for path in entries:
            if path.is_symlink() or not path.is_dir() or not RUN_ID_RE.fullmatch(path.name):
                continue
            try:
                state = json.loads((path / "state.json").read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeError):
                continue
            if not isinstance(state, dict):
                continue
            name = state.get("name") if isinstance(state.get("name"), str) else ""
            self._take_run(hits, path.name, name, from_file=True, needle=needle)

    def _search_decisions(self, hits: dict[str, dict[str, str]], needle: str) -> None:
        for decision_id, phase in self._index_rows("SELECT id, phase FROM decisions"):
            self._take_decision(
                hits,
                decision_id if isinstance(decision_id, str) else "",
                "",
                "",
                phase if isinstance(phase, str) else "",
                from_file=False,
                needle=needle,
            )
        root = getattr(self.store, "root", None)
        if root is None:
            return
        for record in iter_records(root):
            self._take_decision(
                hits,
                str(record.get("id") or ""),
                record.get("choice") if isinstance(record.get("choice"), str) else "",
                record.get("reason") if isinstance(record.get("reason"), str) else "",
                record.get("phase") if isinstance(record.get("phase"), str) else "",
                from_file=True,
                needle=needle,
            )

    def _take_run(self, hits: dict[str, dict[str, str]], run_id: str, name: str, *, from_file: bool, needle: str) -> None:
        if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
            return
        ref = f"run:{run_id}"
        if needle in name.casefold():
            hits[ref] = {"ref": ref, "title": name, "kind": "run"}
        elif from_file:
            hits.pop(ref, None)

    def _take_decision(
        self,
        hits: dict[str, dict[str, str]],
        decision_id: str,
        choice: str,
        reason: str,
        phase: str,
        *,
        from_file: bool,
        needle: str,
    ) -> None:
        if not decision_id:
            return
        ref = f"dec:{decision_id}"
        fields = (choice, reason, phase)
        if any(needle in text.casefold() for text in fields):
            hits[ref] = {"ref": ref, "title": choice or phase or decision_id, "kind": "decision"}
        elif from_file:
            hits.pop(ref, None)

    def _index_rows(self, sql: str) -> list[tuple]:
        index = getattr(self.store, "index", None)
        db = getattr(index, "_db", None)
        if db is None:
            return []
        try:
            return list(db.execute(sql))
        except sqlite3.Error:
            return []

    def _substrate_visit(self, args: dict) -> dict:
        refs = args.get("refs")
        if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
            return _errors("refs must be a list of strings")
        if len(refs) > VISIT_LIMIT:
            return _errors("at most 8 refs")
        return _text_result([self._visit_one(ref) for ref in refs], False)

    def _visit_one(self, ref: str) -> dict[str, Any]:
        if ref.startswith("cand:") or ref.startswith("cal:"):
            return {"ref": ref, "error": NOT_IN_LEDGER}
        run = _RUN_REF.fullmatch(ref)
        if run:
            return self._visit_run(ref, run.group(1))
        decision = _DEC_REF.fullmatch(ref)
        if decision:
            return self._visit_decision(ref, decision.group(1))
        step = STEP_REF_RE.fullmatch(ref)
        if step:
            return self._visit_step(ref, step.group(1), step.group(2))
        return {"ref": ref, "error": NOT_IN_LEDGER}

    def _visit_run(self, ref: str, run_id: str) -> dict[str, Any]:
        try:
            state = self.store.state(run_id)
        except (KeyError, CorruptRun):
            return {"ref": ref, "error": NOT_IN_LEDGER}
        return {"ref": ref, "state": state}

    def _visit_decision(self, ref: str, decision_id: str) -> dict[str, Any]:
        try:
            record = self.store.decision(decision_id)
        except (KeyError, CorruptRun):
            return {"ref": ref, "error": NOT_IN_LEDGER}
        return {"ref": ref, "state": record}

    def _visit_step(self, ref: str, run_id: str, step_id: str) -> dict[str, Any]:
        try:
            state = self.store.state(run_id)
        except (KeyError, CorruptRun):
            return {"ref": ref, "error": NOT_IN_LEDGER}
        steps = state.get("steps") if isinstance(state, dict) else None
        step = steps.get(step_id) if isinstance(steps, dict) else None
        if not isinstance(step, dict):
            return {"ref": ref, "error": NOT_IN_LEDGER}
        return {"ref": ref, "state": step}

    def _find_capability(self, args: dict) -> dict:
        goal, err = _required_str(args, "goal")
        if err:
            return err
        assert goal is not None
        modality, err = _optional_str(args, "modality")
        if err:
            return err
        needle = goal.strip().casefold()
        mode = modality.casefold() if modality and modality.strip() else None
        catalog = getattr(self.store, "catalog", None)
        tools = getattr(catalog, "tools", {}) or {}
        found = []
        for tool in tools.values():
            name = getattr(tool, "name", "") or ""
            summary = getattr(tool, "summary", "") or ""
            hay = f"{name}\n{summary}".casefold()
            if needle not in hay:
                continue
            if mode is not None and mode not in hay:
                continue
            found.append(
                {
                    "name": name,
                    "status": getattr(tool, "status", ""),
                    "cost_usd": getattr(tool, "cost_usd", 0.0),
                    "summary": summary,
                    "_name_hit": needle in name.casefold(),
                    "_rank": _STATUS_RANK.get(getattr(tool, "status", ""), 9),
                }
            )
        found.sort(key=lambda item: (0 if item["_name_hit"] else 1, item["_rank"], item["name"]))
        cleaned = [{k: item[k] for k in ("name", "status", "cost_usd", "summary")} for item in found[:CAPABILITY_LIMIT]]
        return _text_result(cleaned, False)

    def _validate_spec(self, args: dict) -> dict:
        spec = args.get("spec")
        inputs, err = _optional_object(args, "inputs")
        if err:
            return err
        report = specmod.validate(spec, self.store.catalog, inputs, self.store.max_run_usd, self.store.limits)
        return _text_result(report, not bool(report.get("ok")))

    def _submit_run(self, args: dict) -> dict:
        spec, err = _as_object(args.get("spec"), "spec")
        if err:
            return err
        inputs, err = _optional_object(args, "inputs")
        if err:
            return err
        key, err = _optional_str(args, "idempotency_key")
        if err:
            return err
        try:
            run_id, created = self.store.create(spec, inputs, key, self.author)
        except SpecInvalid as exc:
            return _text_result(exc.report, True)
        except BadIdempotencyKey as exc:
            return _errors(str(exc))
        except IdempotencyConflict as exc:
            return _text_result({"errors": [str(exc)], "id": exc.run_id}, True)
        except LimitExceeded as exc:
            return _errors(str(exc))
        if created and self.enqueue is not None:
            self.enqueue(run_id)
        status = self.store.state(run_id)["status"]
        return _text_result({"id": run_id, "status": status, "created": created, "url": f"/runs/{run_id}"}, False)

    def _fork_run(self, args: dict) -> dict:
        parent, err = _required_str(args, "parent_run_id")
        if err:
            return err
        intent, err = _required_str(args, "fork_intent")
        if err:
            return err
        overrides, err = _optional_object(args, "args")
        if err:
            return err
        name, err = _optional_str(args, "name")
        if err:
            return err
        assert parent is not None and intent is not None
        body: dict[str, Any] = {"fork_intent": intent.strip()}
        if name and name.strip():
            body["name"] = name.strip()
        if overrides:
            body["args"] = overrides
        try:
            child, reused = self.store.fork(parent.strip(), body, self.author)
        except SpecInvalid as exc:
            return _text_result(exc.report, True)
        except KeyError:
            return _errors("unknown run")
        except CorruptRun:
            return _errors("run state is unreadable")
        except (BadIdempotencyKey, LimitExceeded) as exc:
            return _errors(str(exc))
        state = self.store.state(child)
        if state["status"] == "queued" and self.enqueue is not None:
            self.enqueue(child)
        return _text_result(
            {"id": child, "parent_run_id": parent.strip(), "reused": reused, "url": f"/runs/{child}"},
            False,
        )

    def _publish_decision(self, args: dict) -> dict:
        if "author" in args:
            return _errors("author is recorded from the caller, not the arguments")
        phase, err = _required_str(args, "phase")
        if err:
            return err
        choice, err = _required_str(args, "choice")
        if err:
            return err
        reason, err = _required_str(args, "reason")
        if err:
            return err
        if "citations" not in args or not isinstance(args.get("citations"), list):
            return _errors("citations must be a list")
        skipped, err = _optional_list(args, "alternatives_skipped")
        if err:
            return err
        rule_kind, err = _optional_str(args, "rule_kind")
        if err:
            return err
        ttl_days, err = _optional_int(args, "ttl_days")
        if err:
            return err
        body: dict[str, Any] = {
            "phase": phase.strip(),
            "choice": choice.strip(),
            "reason": reason.strip(),
            "citations": args["citations"],
        }
        if skipped is not None:
            body["alternatives_skipped"] = skipped
        if rule_kind is not None:
            body["rule_kind"] = rule_kind
        if ttl_days is not None:
            body["ttl_days"] = ttl_days
        try:
            record = self.store.publish_decision(body, self.author)
        except DecisionRejected as exc:
            return _text_result({"ok": False, "errors": list(exc.errors)}, True)
        return _text_result({"id": record["id"], "url": f"/decisions/{record['id']}"}, False)

    def _register_external_run(self, args: dict) -> dict:
        name, err = _required_str(args, "name")
        if err:
            return err
        command, err = _command_argv(args.get("command"))
        if err:
            return err
        if "exit_code" not in args:
            return _errors("exit_code must be an integer")
        exit_code, err = _optional_int(args, "exit_code")
        if err or exit_code is None:
            return err or _errors("exit_code must be an integer")
        stdout, err = _required_text(args, "stdout")
        if err:
            return err
        stderr, err = _optional_str(args, "stderr")
        if err:
            return err
        script_text, err = _optional_str(args, "script_text")
        if err:
            return err
        outputs, err = _optional_list(args, "outputs")
        if err:
            return err
        gap_note, err = _optional_str(args, "gap_note")
        if err:
            return err
        assert name is not None and command is not None and stdout is not None
        body: dict[str, Any] = {"name": name, "command": command, "exit_code": exit_code, "stdout": stdout}
        if stderr is not None:
            body["stderr"] = stderr
        if script_text is not None:
            body["script_text"] = script_text
        if outputs is not None:
            body["outputs"] = outputs
        if gap_note is not None:
            body["gap_note"] = gap_note
        try:
            from proteinrouter.flow.external import register_external
        except (ImportError, AttributeError):
            return _errors(EXTERNAL_UNAVAILABLE)
        try:
            result = register_external(self.store, body, self.author)
        except (ImportError, AttributeError):
            return _errors(EXTERNAL_UNAVAILABLE)
        except ValueError as exc:
            return _errors(str(exc))
        return _text_result(result if result is not None else {"ok": True}, False)

    def _run_history(self, args: dict) -> dict:
        run_id, err = _required_str(args, "run_id")
        if err:
            return err
        assert run_id is not None
        from proteinrouter.flow.bundle import history

        try:
            chain = history(self.store, run_id.strip())
        except KeyError:
            return _errors("unknown run")
        except CorruptRun:
            return _errors("run state is unreadable")
        return _text_result({"history": chain}, False)

    def _list_campaign(self, args: dict) -> dict:
        slug, err = _required_str(args, "slug")
        if err:
            return err
        assert slug is not None
        slug = slug.strip()
        if not _CAMPAIGN_SLUG.fullmatch(slug):
            return _errors("unknown campaign")
        root = getattr(self.store, "root", None)
        if root is None:
            return _errors("unknown campaign")
        campaign_dir = Path(root) / "campaigns" / slug
        try:
            present = campaign_dir.is_dir()
            if present:
                body = {
                    "campaign": slug,
                    "calibration_sets": _calibration_ids(campaign_dir),
                    "rules": _rule_versions(campaign_dir),
                    "panels": _panel_names(campaign_dir),
                }
        except OSError:
            return _errors("campaign directory is unreadable")
        if not present:
            return _errors("unknown campaign")
        return _text_result(body, False)

    def _resolve_alias(self, args: dict) -> dict:
        namespace, err = _required_str(args, "namespace")
        if err:
            return err
        label, err = _required_str(args, "label")
        if err:
            return err
        assert namespace is not None and label is not None
        from proteinrouter.flow.campaign import resolve_alias

        root = getattr(self.store, "root", None)
        if root is None:
            return _errors("unknown alias")
        try:
            record = resolve_alias(Path(root), namespace, label)
        except KeyError:
            return _errors("unknown alias")
        return _text_result(record, False)


def _command_argv(value: Any) -> tuple[list[str] | None, dict | None]:
    """The ledger stores argv. A string is split as a shell command; a list is argv already."""
    if isinstance(value, str) and value.strip():
        try:
            parts = shlex.split(value)
        except ValueError:
            return None, _errors("command must be text")
        if parts and all(parts):
            return parts, None
        return None, _errors("command must be text")
    if isinstance(value, list) and value and all(isinstance(part, str) and part for part in value):
        return list(value), None
    return None, _errors("command must be text")


def _required_text(args: dict, key: str) -> tuple[str | None, dict | None]:
    """Like `_required_str`, but an empty string is still text (stdout may be empty)."""
    if key not in args or not isinstance(args.get(key), str):
        return None, _errors(f"{key} must be text")
    return args[key], None


def _optional_list(args: dict, key: str) -> tuple[list | None, dict | None]:
    if key not in args or args[key] is None:
        return None, None
    if not isinstance(args[key], list):
        return None, _errors(f"{key} must be a list")
    return args[key], None


_RUN_REF = re.compile(r"^run:(r-[0-9a-f]{12})$")
_DEC_REF = re.compile(r"^dec:(d-[0-9a-f]{12})$")
_CAMPAIGN_SLUG = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_VERSION_FILE = re.compile(r"^v([1-9][0-9]*)\.json$")


def _calibration_ids(campaign_dir: Path) -> list[str]:
    ids: list[str] = []
    for path in _dir_files(campaign_dir / "calibration_sets"):
        if path.suffix == ".json" and _CAMPAIGN_SLUG.fullmatch(path.stem):
            ids.append(path.stem)
    return sorted(ids)


def _rule_versions(campaign_dir: Path) -> list[int]:
    versions: list[int] = []
    for path in _dir_files(campaign_dir / "rules"):
        match = _VERSION_FILE.fullmatch(path.name)
        if match:
            versions.append(int(match.group(1)))
    return sorted(versions)


def _panel_names(campaign_dir: Path) -> list[str]:
    found: list[tuple[int, str]] = []
    for path in _dir_files(campaign_dir / "panels"):
        match = _VERSION_FILE.fullmatch(path.name)
        if match:
            version = int(match.group(1))
            found.append((version, f"v{version}"))
    found.sort()
    return [name for _version, name in found]


def _dir_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    files: list[Path] = []
    for path in directory.iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        files.append(path)
    return files


def _tool_defs() -> list[dict[str, Any]]:
    return [
        {
            "name": "substrate_search",
            "description": (
                "Citation-weighted search of runs, decisions, candidates, and calibration sets. "
                "Returns at most 8 {ref, title, kind} rows.\n"
                "Use when: you are about to start a run or a script and need what the ledger already holds.\n"
                "Do not use when: you already have a ref and need the record itself."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "kind": {"type": "string", "enum": ["run", "decision", "candidate", "calibration"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 8, "default": 8},
                },
                "required": ["query"],
            },
        },
        {
            "name": "substrate_visit",
            "description": (
                "Fetch up to 8 ledger records by ref. run: returns the run state, dec: the decision, "
                "step: that step's state. cand: and cal: are not in the ledger.\n"
                "Use when: you have refs and need the run, decision, or step.\n"
                "Do not use when: you only have a phrase to look up."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "refs": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
                },
                "required": ["refs"],
            },
        },
        {
            "name": "find_capability",
            "description": (
                "Match catalog tools by name and summary. Returns at most 7 tools with name, status, cost_usd, and summary.\n"
                "Use when: you need a catalog tool for a goal and do not yet know its name.\n"
                "Do not use when: you already have a spec to check or submit."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string"},
                    "modality": {"type": "string"},
                },
                "required": ["goal"],
            },
        },
        {
            "name": "validate_spec",
            "description": (
                "Validate a workflow spec and return the report. Does not start a run.\n"
                "Use when: you want the errors and warnings before anything is queued.\n"
                "Do not use when: you want the run to start."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "spec": {"type": "object"},
                    "inputs": {"type": "object"},
                },
                "required": ["spec"],
            },
        },
        {
            "name": "submit_run",
            "description": (
                "Validate and register a run. An enqueue hook is called only when the run is newly created. "
                "The same idempotency key returns the existing run.\n"
                "Use when: the spec is ready and you want it on the ledger.\n"
                "Do not use when: you only want the validation report, or you are branching a run that already exists."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "spec": {"type": "object"},
                    "inputs": {"type": "object"},
                    "idempotency_key": {"type": "string"},
                },
                "required": ["spec"],
            },
        },
        {
            "name": "fork_run",
            "description": (
                "Branch a run with a fork_intent and optional per-step argument overrides. "
                "Finished steps whose definition is unchanged are reused. The child is enqueued when it is queued.\n"
                "Use when: you want a child of an existing run, including a change to one step's arguments.\n"
                "Do not use when: there is no parent run to branch."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "parent_run_id": {"type": "string"},
                    "fork_intent": {"type": "string"},
                    "args": {"type": "object"},
                    "name": {"type": "string"},
                },
                "required": ["parent_run_id", "fork_intent"],
            },
        },
        {
            "name": "publish_decision",
            "description": (
                "Record a citation-checked decision. The author is the server caller; an author argument is refused.\n"
                "Use when: you are publishing a choice or a provider quirk that cites ledger records.\n"
                "Do not use when: you have no citation, or you want to set the author yourself."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "phase": {"type": "string"},
                    "choice": {"type": "string"},
                    "reason": {"type": "string"},
                    "citations": {"type": "array"},
                    "alternatives_skipped": {"type": "array"},
                    "rule_kind": {"type": "string"},
                    "ttl_days": {"type": "integer"},
                },
                "required": ["phase", "choice", "reason", "citations"],
            },
        },
        {
            "name": "register_external_run",
            "description": (
                "Register a finished local command on the ledger when no catalog tool fits.\n"
                "Use when: a command already ran and its stdout, exit code, and outputs should be recorded.\n"
                "Do not use when: a catalog tool can do the work, or the command has not finished."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "command": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
                    "exit_code": {"type": "integer"},
                    "stdout": {"type": "string"},
                    "stderr": {"type": "string"},
                    "script_text": {"type": "string"},
                    "outputs": {"type": "array", "items": {"type": "object"}},
                    "gap_note": {"type": "string"},
                },
                "required": ["name", "command", "exit_code", "stdout"],
            },
        },
        {
            "name": "run_history",
            "description": (
                "Follow parent_run_id from this run back to the root. The first item is the run; the last is the root.\n"
                "Use when: you have a run id and need the parent chain already on the ledger.\n"
                "Do not use when: you want to submit a run, or you need one step's full state."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {"type": "string"},
                },
                "required": ["run_id"],
            },
        },
        {
            "name": "list_campaign",
            "description": (
                "Read one campaign directory and list its calibration set ids, rule versions, and panel versions.\n"
                "Use when: you have a campaign slug and need the calibration sets, rules, and panels already stored.\n"
                "Do not use when: you want to write a calibration set, a rule, or a panel, or you want to submit a run."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string"},
                },
                "required": ["slug"],
            },
        },
        {
            "name": "resolve_alias",
            "description": (
                "Resolve a namespace and label to the canonical candidate id and the aliases stored for it.\n"
                "Use when: you have a display label and need the candidate id it names.\n"
                "Do not use when: you want to attach a new label, or you want to submit a run."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "namespace": {"type": "string"},
                    "label": {"type": "string"},
                },
                "required": ["namespace", "label"],
            },
        },
    ]


_TOOL_FNS: dict[str, Callable[[McpApp, dict], dict]] = {
    "substrate_search": McpApp._substrate_search,
    "substrate_visit": McpApp._substrate_visit,
    "find_capability": McpApp._find_capability,
    "validate_spec": McpApp._validate_spec,
    "submit_run": McpApp._submit_run,
    "fork_run": McpApp._fork_run,
    "publish_decision": McpApp._publish_decision,
    "register_external_run": McpApp._register_external_run,
    "run_history": McpApp._run_history,
    "list_campaign": McpApp._list_campaign,
    "resolve_alias": McpApp._resolve_alias,
}


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


class _Signal:
    pass


_EOF = _Signal()
_PARSE = _Signal()


def serve_stdio(app: McpApp) -> None:
    """Read JSON-RPC from stdin and write responses to stdout. Never logs to stdout.

    A message is one JSON object on a line. A Content-Length header is also accepted:
    headers end at a blank line, then that many bytes are the body.
    """
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        incoming = _read_message(stdin)
        if incoming is _EOF:
            return
        if incoming is _PARSE:
            _write_message(stdout, _rpc_error(None, -32700, "Parse error"))
            continue
        try:
            response = app.handle(incoming) if isinstance(incoming, dict) else _rpc_error(None, -32600, "Invalid Request")
        except Exception:
            req_id = incoming.get("id") if isinstance(incoming, dict) else None
            response = _rpc_error(req_id, -32603, "Internal error")
        if response is not None:
            _write_message(stdout, response)


def _read_message(stream) -> Any:
    while True:
        line = stream.readline()
        if not line:
            return _EOF
        if len(line) > MAX_FRAME_BYTES:
            return _PARSE
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            return _read_framed(stream, stripped)
        try:
            return json.loads(stripped.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            return _PARSE


def _read_framed(stream, first: bytes) -> Any:
    try:
        length = int(first.split(b":", 1)[1].strip())
    except ValueError:
        return _PARSE
    if length < 0 or length > MAX_FRAME_BYTES:
        return _PARSE
    while True:
        header = stream.readline()
        if not header:
            return _PARSE
        if header.strip() == b"":
            break
    body = stream.read(length)
    if len(body) != length:
        return _PARSE
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return _PARSE


def _write_message(stream, response: dict) -> None:
    stream.write(_dump(response).encode("utf-8") + b"\n")
    stream.flush()
