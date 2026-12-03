"""HTTP API in front of the runner. Standard library only.

Public (no token, GET/HEAD only): /healthz, /about (evaluation brief), /skill (shows in a browser),
/skill.md, /schema.json, /catalog, and the dashboard page at / and /dashboard (static, holds no data).
Everything else needs `Authorization: Bearer <token>`:

    POST /validate                 body: spec, or {"spec": ..., "inputs": ...}   -> report, runs nothing
    POST /runs                     same body, plus optional Idempotency-Key header -> 202 {id, ...}
    GET  /runs                     recent runs with progress counts (?limit=, default 200, at most 1000; ?demo=exclude|include|only, default exclude)
    GET  /runs/<id>                state: run status, per-step status, spend, error
    GET  /runs/<id>/spec           the spec as submitted
    GET  /runs/<id>/log?tail=200   run.log lines, text/plain
    GET  /runs/<id>/events         Server-Sent Events of one run (or JSON with Accept: application/json)
    GET  /events?after=<seq>       Server-Sent Events of everything; GET /stats for numbers
    GET  /runs/<id>/outputs        the spec's outputs, once the run succeeded
    GET  /runs/<id>/steps/<sid>    one step's output data
    GET  /runs/<id>/files          artifact names
    GET  /runs/<id>/files/<path>   one artifact
    GET  /runs/<id>/archive        those artifacts as one zip
    POST /runs/<id>/approve        body {"step": "<sid>"}  records the token name on approved_by
    POST /runs/<id>/cancel         records the token name on cancelled_by
    POST /runs/<id>/fork           body {"name"?, "fork_intent"?, "branch"?, "args"?: {step id: {arg: value}}}
    GET  /runs/<id>/history        parent_run_id chain from this run back to the root
    POST /decisions                body {phase, choice, reason, citations: [{ref, contribution}]}
    GET  /decisions/<id>           one decision record
    POST /runs/<id>/invalidate     body {"reason": "..."}  keeps the run, marks it stale
    POST /runs/external            body {name, command, exit_code, stdout, ...}  records a finished script, does not run it
    POST /mcp                      one JSON-RPC message for the eight MCP tools
    POST /runs/<id>/delete         body {"confirm": "<the same run id>"}  admin only, off unless FLOW_ALLOW_DELETE=1
    GET  /search?q=                citation-weighted search of runs, decisions, candidates, and calibration sets
    POST /catalog/gaps             body {wanted_capability, why_existing_tools_failed, fallback_used_run_id?}
    GET  /catalog/proposals        recorded scripts proposed as tools; a proposal is not callable
    POST /catalog/proposals        body {name, summary, reads, returns, fixture, proved_by}
    POST /catalog/proposals/<name>/accept   a different person accepts it; it stays untested until a fixture run passes
    POST /panels                   name a candidate set as the official panel; refused when controls do not match
    GET  /panels/<id>              one official panel
    GET  /campaigns                slugs from directory names under runs/campaigns
    POST /campaigns/<slug>/calibration-sets   body {id, positives, negatives, settings}; refused if controls or settings are omitted
    GET  /campaigns/<slug>/calibration-sets   json stems in that campaign
    GET  /campaigns/<slug>/calibration-sets/<id>
    POST /campaigns/<slug>/rules   next version of the gate rules
    GET  /campaigns/<slug>/rules   integer versions, ascending
    POST /campaigns/<slug>/select  immutable panel snapshot; refused when the cited controls are missing or were scored differently
    GET  /campaigns/<slug>/panels             version tokens, ascending
    GET  /campaigns/<slug>/panels/v<N>        that snapshot, including the diff against the previous version
    POST /aliases                  body {sequence or candidate_id, namespace, label}
    GET  /aliases                  {candidate_id, namespace, label} rows from runs/_aliases; optional ?candidate_id=
    GET  /aliases/resolve          ?namespace=&label= returns the canonical candidate_id and its alias history

Tokens come from FLOW_API_TOKEN and FLOW_API_TOKENS (comma separated, each either
`token` or `name:token`; a named token marks its runs `submitted_by: name`). The
server will not start without one unless --insecure-no-auth is given on a loopback
address. A spec can only name tools in the catalog, never run shell, and can only
read structures under data/structures or files inside its own run.

See docs/workflow-runner.md for status codes and the Limits section for env knobs.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import queue
import re
import select
import socket
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote

from proteinrouter.flow import skillgen
from proteinrouter.flow import spec as specmod
from proteinrouter.flow.catalog import Catalog
from proteinrouter.flow.decisions import DecisionRejected
from proteinrouter.flow.campaign import (
    CampaignRefused,
    list_aliases,
    list_calibration_sets,
    list_campaigns,
    list_panels,
    list_rules,
)
from proteinrouter.flow.provenance import PanelRefused
from proteinrouter.flow.external import register_external
from proteinrouter.flow.mcp import McpApp
from proteinrouter.flow.engine import (
    TERMINAL,
    BadIdempotencyKey,
    CorruptRun,
    Executor,
    IdempotencyConflict,
    LimitExceeded,
    RunStore,
    SpecInvalid,
    StateConflict,
    _scrub,
    add_secrets,
    now,
)

MAX_BODY = 2 * 1024 * 1024  # default; the live value is Limits.max_body_bytes
MAX_PATH = 2048
TOKEN_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")
TOKEN_RE = re.compile(r"[\x21-\x7e]{16,256}")
DASHBOARD = Path(__file__).resolve().parent / "static" / "dashboard.html"
ABOUT = Path(__file__).resolve().parent / "static" / "about.html"
DASHBOARD_CSP = (
    "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; "
    "img-src 'self' data: blob:; frame-ancestors 'none'"
)
ABOUT_CSP = "default-src 'self'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"


def _panel_records(root) -> list:
    from proteinrouter.flow.provenance import PANEL_ID_RE

    directory = Path(root) / "_panels"
    if not directory.is_dir():
        return []
    out = []
    for path in sorted(directory.glob("p-*.json")):
        if not PANEL_ID_RE.fullmatch(path.stem):
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("id") == path.stem:
            out.append(record)
    return out
KEEPALIVE_S = 15.0
SSE_BATCH = 500
LENGTH_RE = re.compile(r"[0-9]{1,12}")
CHUNK_RE = re.compile(rb"[0-9a-fA-F]{1,8}")

# route name -> (public, allowed methods; HEAD is allowed wherever GET is)
ROUTES = {
    "healthz": (True, ("GET",)),
    "skill": (True, ("GET",)),
    "skill_view": (True, ("GET",)),
    "schema": (True, ("GET",)),
    "catalog": (True, ("GET",)),
    "about": (True, ("GET",)),
    "dashboard": (True, ("GET",)),
    "favicon": (True, ("GET",)),
    "stats": (False, ("GET",)),
    "events": (False, ("GET",)),
    "spec": (False, ("GET",)),
    "inputs": (False, ("GET",)),
    "log": (False, ("GET",)),
    "run_events": (False, ("GET",)),
    "validate": (False, ("POST",)),
    "runs": (False, ("GET", "POST")),
    "run": (False, ("GET",)),
    "outputs": (False, ("GET",)),
    "step": (False, ("GET",)),
    "files": (False, ("GET",)),
    "file": (False, ("GET",)),
    "archive": (False, ("GET",)),
    "approve": (False, ("POST",)),
    "cancel": (False, ("POST",)),
    "fork": (False, ("POST",)),
    "history": (False, ("GET",)),
    "decisions": (False, ("GET", "POST")),
    "decision": (False, ("GET",)),
    "invalidate": (False, ("POST",)),
    "external": (False, ("POST",)),
    "mcp": (False, ("POST",)),
    "panels": (False, ("GET", "POST")),
    "panel": (False, ("GET",)),
    "delete": (False, ("POST",)),
    "search": (False, ("GET",)),
    "gaps": (False, ("POST",)),
    "proposals": (False, ("GET", "POST")),
    "proposal": (False, ("GET",)),
    "proposal_accept": (False, ("POST",)),
    "calibration_sets": (False, ("GET", "POST")),
    "calibration_set": (False, ("GET",)),
    "campaign_rules": (False, ("GET", "POST")),
    "campaign_select": (False, ("POST",)),
    "campaign_panel": (False, ("GET",)),
    "campaign_panels": (False, ("GET",)),
    "campaigns": (False, ("GET",)),
    "aliases": (False, ("GET", "POST")),
    "alias_resolve": (False, ("GET",)),
}
_TOP = {
    "healthz": "healthz", "about": "about", "skill.md": "skill", "skill": "skill_view", "schema.json": "schema", "catalog": "catalog", "validate": "validate", "runs": "runs",
    "dashboard": "dashboard", "favicon.svg": "favicon", "favicon.ico": "favicon", "stats": "stats", "events": "events", "decisions": "decisions", "mcp": "mcp", "panels": "panels", "search": "search",
    "aliases": "aliases", "campaigns": "campaigns",
}
FAVICON = DASHBOARD.parent / "favicon.svg"
_RUN_SUB = {"outputs": "outputs", "files": "files", "approve": "approve", "cancel": "cancel", "fork": "fork", "history": "history", "invalidate": "invalidate", "delete": "delete", "spec": "spec", "inputs": "inputs", "log": "log", "events": "run_events"}


def _route(segs: list[str]):
    n = len(segs)
    if n == 0:
        return "dashboard", []
    if n == 1:
        name = _TOP.get(segs[0])
        return (name, []) if name else None
    if segs[0] == "decisions" and n == 2:
        return "decision", [segs[1]]
    if segs[0] == "panels" and n == 2:
        return "panel", [segs[1]]
    if n == 2 and segs == ["catalog", "gaps"]:
        return "gaps", []
    if segs[0] == "catalog" and n == 2 and segs[1] == "proposals":
        return "proposals", []
    if segs[0] == "catalog" and n == 3 and segs[1] == "proposals":
        return "proposal", [segs[2]]
    if segs[0] == "catalog" and n == 4 and segs[1] == "proposals" and segs[3] == "accept":
        return "proposal_accept", [segs[2]]
    if segs[0] == "aliases" and n == 2 and segs[1] == "resolve":
        return "alias_resolve", []
    if segs[0] == "campaigns" and n >= 3:
        slug = segs[1]
        if n == 3 and segs[2] == "calibration-sets":
            return "calibration_sets", [slug]
        if n == 4 and segs[2] == "calibration-sets":
            return "calibration_set", [slug, segs[3]]
        if n == 3 and segs[2] == "rules":
            return "campaign_rules", [slug]
        if n == 3 and segs[2] == "select":
            return "campaign_select", [slug]
        if n == 3 and segs[2] == "panels":
            return "campaign_panels", [slug]
        if n == 4 and segs[2] == "panels":
            return "campaign_panel", [slug, segs[3]]
        return None
    if not segs or segs[0] != "runs":
        return None
    if n == 2 and segs[1] == "external":
        return "external", []
    if n == 2:
        return "run", [segs[1]]
    if n == 3 and segs[2] == "archive":
        return "archive", [segs[1]]
    if n == 3 and segs[2] in _RUN_SUB:
        return _RUN_SUB[segs[2]], [segs[1]]
    if n == 4 and segs[2] == "steps":
        return "step", [segs[1], segs[3]]
    if n >= 4 and segs[2] == "files":
        return "file", [segs[1], "/".join(segs[3:])]
    return None


class _HttpError(Exception):
    def __init__(self, code: int, message: str, close: bool = False, headers: dict | None = None, **extra):
        super().__init__(message)
        self.code, self.message, self.close, self.headers, self.extra = code, message, close, headers or {}, extra


# --------------------------------------------------------------------------- tokens


def parse_tokens(multi: str | None = "", single: str | None = "") -> dict[str, str]:
    """{token: name} from FLOW_API_TOKENS (`token` or `name:token`, comma separated) and FLOW_API_TOKEN.

    Raises ValueError (never containing a token) for a short, malformed or doubly named token.
    A plain token must not contain `:`.
    """
    out: dict[str, str] = {}
    for entry in ((multi or "").split(",") + (single or "").split(",")):
        entry = entry.strip()
        if not entry:
            continue
        name, sep, token = entry.partition(":")
        if sep:
            if not TOKEN_NAME_RE.fullmatch(name):
                raise ValueError("a token entry with ':' must read name:token, name being letters, digits, . _ - (32 at most)")
        else:
            name, token = None, entry
        if not TOKEN_RE.fullmatch(token):
            raise ValueError(f"token{' for ' + name if name else ''} must be 16 to 256 printable characters without spaces")
        if name is None:
            name = "token-" + hashlib.sha256(token.encode()).hexdigest()[:6]
        if out.get(token, name) != name:
            raise ValueError("the same token is listed under two names")
        out[token] = name
    return out


# ---------------------------------------------------------------------- JSON parsing


def _no_dupes(pairs):
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key[:40]!r}")
        out[key] = value
    return out


def _bad_constant(name):
    raise ValueError("NaN and Infinity are not allowed")


def _parse_int(text):
    value = int(text)
    if abs(value) >= specmod.MAX_INT:
        raise ValueError("integer beyond +-2^63")
    return value


def _parse_float(text):
    value = float(text)
    if value in (float("inf"), float("-inf")) or value != value:
        raise ValueError("number out of range")
    return value


def parse_body(data: bytes, limits: specmod.Limits):
    """Strict JSON: UTF-8 only, no duplicate keys, NaN, Infinity, huge numbers or deep nesting. None for an empty body."""
    if not data.strip():
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _HttpError(400, "body is not valid UTF-8") from None
    try:
        value = json.loads(text, object_pairs_hook=_no_dupes, parse_constant=_bad_constant, parse_int=_parse_int, parse_float=_parse_float)
    except RecursionError:
        raise _HttpError(400, "body is nested too deeply") from None
    except ValueError as exc:
        raise _HttpError(400, "body is not valid JSON: " + str(exc)[:120]) from None
    problems = specmod.shape_errors(value, limits)
    if problems:
        raise _HttpError(400, problems[0], errors=problems)
    return value


# ----------------------------------------------------------------------- the service


class FlowService:
    """Run store, a worker pool, and the queue that connects them."""

    def __init__(self, store: RunStore, workers: int = 2):
        self.store = store
        self.executor = Executor(store)
        self.queue: "queue.Queue[str]" = queue.Queue()
        self._queued: set[str] = set()  # waiting in the queue
        self._executing: set[str] = set()  # a worker is inside execute()
        self._again: set[str] = set()  # enqueued while executing: run once more afterwards
        self._running_by: dict[str, int] = {}
        self._lock = threading.Lock()
        self.started = now()
        self.started_mono = time.monotonic()
        self._threads = [threading.Thread(target=self._work, daemon=True, name=f"flow-{i}") for i in range(max(1, workers))]

    def start(self) -> None:
        for run_id in self.store.unfinished():  # a crash or restart left it unfinished
            self.enqueue(run_id)
        for t in self._threads:
            t.start()

    def load(self) -> dict:
        """Worker pool numbers for /stats."""
        with self._lock:
            return {"queue_depth": len(self._queued), "workers": {"total": len(self._threads), "busy": len(self._executing)}}

    def enqueue(self, run_id: str) -> None:
        with self._lock:
            if run_id in self._queued:
                return
            if run_id in self._executing:
                self._again.add(run_id)
                return
            self._queued.add(run_id)
        self.queue.put(run_id)

    def cancel(self, run_id: str, actor: str | None = None) -> None:
        """Ask for a cancel. A run no worker holds is closed right away; a running one stops at its next check."""
        self.store.cancel(run_id, actor)
        with self._lock:
            if run_id not in self._executing:
                self.store.cancel_idle(run_id)

    def _work(self) -> None:
        while True:
            run_id = self.queue.get()
            try:
                self._run_one(run_id)
            except BaseException:  # the worker must outlive anything
                print(_scrub(traceback.format_exc()))
            finally:
                self.queue.task_done()

    def _run_one(self, run_id: str) -> None:
        owner = self.store.owner(run_id)
        with self._lock:
            self._queued.discard(run_id)
            if run_id in self._executing:
                self._again.add(run_id)
                return
            if self._running_by.get(owner, 0) >= self.store.limits.max_running_per_token:
                self._queued.add(run_id)
                deferred = True
            else:
                self._running_by[owner] = self._running_by.get(owner, 0) + 1
                self._executing.add(run_id)
                deferred = False
        if deferred:  # this token already has its share of workers; let others pass
            self.queue.put(run_id)
            time.sleep(0.2)
            return
        try:
            self.executor.execute(run_id)
        except BaseException as exc:
            print(_scrub(traceback.format_exc()))
            self.store.force_fail(run_id, f"engine error: {type(exc).__name__}")
        finally:
            with self._lock:
                self._executing.discard(run_id)
                self._running_by[owner] = max(0, self._running_by.get(owner, 1) - 1)
                again = run_id in self._again
                self._again.discard(run_id)
                if again and run_id not in self._queued:
                    self._queued.add(run_id)
                else:
                    again = False
            if again:
                self.queue.put(run_id)
            try:  # a cancel that arrived just as the run paused for approval
                if (self.store.path(run_id) / "CANCEL").exists():
                    self.store.cancel_idle(run_id)
            except KeyError:
                pass


# ------------------------------------------------------------------------ transport


class _DeadlineIO(socket.SocketIO):
    """Socket reader with an overall deadline, so a client that drips bytes cannot hold a thread."""

    deadline: float | None = None
    header_budget = 20.0
    first = False

    def arm(self, idle: float, header: float) -> None:
        self.deadline = time.monotonic() + idle
        self.header_budget = header
        self.first = True

    def readinto(self, b):
        if self.deadline is not None:
            left = self.deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("read deadline passed")
            self._sock.settimeout(left)
        n = super().readinto(b)
        if self.first and n:
            self.first = False
            self.deadline = time.monotonic() + self.header_budget
        return n


class _Writer(io.RawIOBase):
    """Socket writer that always sends everything (sendall), with the socket's own timeout."""

    def __init__(self, sock):
        self._sock = sock

    def writable(self):
        return True

    def write(self, b):
        self._sock.sendall(b)
        return len(b)


class FlowHTTPServer(ThreadingHTTPServer):
    """Threaded server with a cap on simultaneous connections."""

    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = True

    def __init__(self, address, handler, max_connections: int = 128):
        self._slots = threading.BoundedSemaphore(max(1, max_connections))
        self.stopping = threading.Event()  # streams end when this is set
        self.bus = None
        super().__init__(address, handler)

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return  # a client that vanished mid-request is normal, not a traceback
        print(_scrub(traceback.format_exc()))

    def shutdown(self):
        self.stopping.set()
        if self.bus is not None:
            self.bus.wake()
        super().shutdown()

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                body = b'{"error": "server is busy, retry shortly"}'
                request.settimeout(2)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 2\r\nConnection: close\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def make_handler(service: FlowService, tokens, public_url: str, limits: specmod.Limits | None = None):
    store, catalog = service.store, service.store.catalog
    lim = limits or store.limits
    if not isinstance(tokens, dict):
        tokens = parse_tokens(",".join(tokens))
    token_digests = [(hashlib.sha256(t.encode()).digest(), name) for t, name in tokens.items()]
    hsts = public_url.startswith("https://")
    bus = store.bus
    sse_lock = threading.Lock()
    sse_open = [0]
    public_cache: dict[str, tuple[float, bytes]] = {}

    def cached(name: str, make) -> bytes:
        hit = public_cache.get(name)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        raw = make()
        public_cache[name] = (time.monotonic() + 30, raw)
        return raw

    class Handler(BaseHTTPRequestHandler):
        server_version = "proteinrouter-flow"
        sys_version = ""
        protocol_version = "HTTP/1.1"

        # ---- plumbing
        def version_string(self) -> str:
            return self.server_version

        def setup(self):
            self.connection = self.request
            self.connection.settimeout(lim.body_timeout_s)
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            self._raw = _DeadlineIO(self.connection, "rb")
            self.rfile = io.BufferedReader(self._raw, 65536)
            self.wfile = _Writer(self.connection)

        def handle_one_request(self):
            self._head = False
            self._body_read = False
            self._owner = None
            self._close = False
            self._raw.arm(lim.idle_timeout_s, lim.header_timeout_s)
            super().handle_one_request()

        def log_request(self, code="-", size="-"):  # path only: never a query string, header or body
            path = ascii(getattr(self, "path", "").split("?", 1)[0][:120])
            print(f"[flow] {getattr(self, 'command', None)} {path} -> {code} {getattr(self, '_owner', None) or '-'}")

        def log_error(self, fmt, *args):
            pass  # http.server puts the raw request line (with any query string) in these

        def log_message(self, fmt, *args):
            pass

        def send_error(self, code, message=None, explain=None):
            short = self.responses.get(code, ("error", ""))[0]
            self._close = True
            self._send(code, {"error": short.lower() if code >= 500 or code in (414, 431) else short})

        def _headers(self, code: int, ctype: str, length: int, extra: dict | None = None) -> None:
            self.connection.settimeout(lim.body_timeout_s)  # writes: a reader that stalls this long is dropped
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if code != 204:  # RFC 9110: a 204 carries no Content-Length
                self.send_header("Content-Length", str(length))
            extra = dict(extra or {})
            self.send_header("Cache-Control", extra.pop("Cache-Control", "no-store"))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            if not ctype.startswith("text/html"):
                self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
            if hsts:
                self.send_header("Strict-Transport-Security", "max-age=31536000")
            for k, v in extra.items():
                self.send_header(k, v)
            headers = getattr(self, "headers", None)
            unread = not self._body_read and headers is not None and bool(
                headers.get("Transfer-Encoding") or (headers.get("Content-Length") or "0").strip() not in ("", "0")
            )
            if self._close or unread:
                self.close_connection = True
                self.send_header("Connection", "close")
            self.end_headers()

        def _send(self, code: int, body, ctype: str = "application/json", extra: dict | None = None) -> None:
            raw = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body, indent=1)).encode("utf-8")
            if ctype.startswith("text/") or ctype == "application/json":
                ctype += "; charset=utf-8"
            self._headers(code, ctype, len(raw), extra)
            if not (self._head or self.command == "HEAD") and code not in (204, 304):
                self.wfile.write(raw)

        def _err(self, code: int, message: str, extra: dict | None = None, **fields) -> None:
            self._send(code, {"error": message, **fields}, extra=extra)

        # ---- request parsing
        def _segments(self) -> list[str]:
            target = self.path
            if len(target) > MAX_PATH:
                raise _HttpError(414, "request target too long", close=True)
            if not target.startswith("/"):
                raise _HttpError(400, "request target must start with /", close=True)
            path = target.split("?", 1)[0].split("#", 1)[0]
            raw = path[1:]
            if raw.endswith("/"):
                raw = raw[:-1]  # one trailing slash is fine
            if not raw:
                return []
            segs = []
            for piece in raw.split("/"):
                seg = unquote(piece)
                if not seg or seg in (".", "..") or "/" in seg or "\\" in seg or any(ord(c) < 32 or ord(c) == 127 for c in seg):
                    raise _HttpError(404, "not found")
                segs.append(seg)
            return segs

        def _auth(self) -> str:
            if not tokens:  # serve() only allows this with --insecure-no-auth on loopback
                return "anonymous"
            values = self.headers.get_all("Authorization") or []
            given = ""
            if len(values) == 1:
                parts = values[0].split(None, 1)
                if len(parts) == 2 and parts[0].lower() == "bearer":
                    given = parts[1].strip()
            digest = hashlib.sha256(given.encode("utf-8", "replace")).digest()
            who = None
            for token_digest, name in token_digests:  # no early exit: same work for every outcome
                if hmac.compare_digest(digest, token_digest):
                    who = name
            if who and given:
                return who
            raise _HttpError(401, "missing or wrong bearer token", headers={"WWW-Authenticate": "Bearer"})

        def _read_exact(self, n: int) -> bytes:
            data = self.rfile.read(n)
            if len(data) != n:
                raise _HttpError(400, "body ended early", close=True)
            return data

        def _body(self):
            """Parsed JSON body (None if empty). Raises _HttpError."""
            te, cl = self.headers.get_all("Transfer-Encoding"), self.headers.get_all("Content-Length")
            if te and cl:
                raise _HttpError(400, "send either Content-Length or Transfer-Encoding, not both", close=True)
            self._raw.deadline = time.monotonic() + lim.body_timeout_s
            try:
                if te:
                    if len(te) != 1 or te[0].strip(" \t").lower() != "chunked":
                        raise _HttpError(501, "only Transfer-Encoding: chunked is supported", close=True)
                    data = self._read_chunked()
                elif cl:
                    if len(cl) != 1 or not LENGTH_RE.fullmatch(cl[0].strip(" \t")):
                        raise _HttpError(400, "bad Content-Length", close=True)
                    length = int(cl[0])
                    if length > lim.max_body_bytes:
                        raise _HttpError(413, f"body must be at most {lim.max_body_bytes} bytes", close=True)
                    data = self._read_exact(length)
                else:
                    data = b""
            except TimeoutError:
                raise _HttpError(408, "timed out reading the body", close=True) from None
            self._body_read = True
            return parse_body(data, lim)

        def _read_chunked(self) -> bytes:
            out = bytearray()
            while True:
                line = self.rfile.readline(66)
                size_text = line.split(b";", 1)[0].strip()
                if not line.endswith(b"\n") or not CHUNK_RE.fullmatch(size_text):
                    raise _HttpError(400, "bad chunk header", close=True)
                size = int(size_text, 16)
                if size == 0:
                    for _ in range(32):  # discard trailers
                        if self.rfile.readline(8193) in (b"\r\n", b"\n", b""):
                            return bytes(out)
                    raise _HttpError(400, "too many trailers", close=True)
                if len(out) + size > lim.max_body_bytes:
                    raise _HttpError(413, f"body must be at most {lim.max_body_bytes} bytes", close=True)
                out += self._read_exact(size)
                if self.rfile.readline(3) not in (b"\r\n", b"\n"):
                    raise _HttpError(400, "bad chunk terminator", close=True)

        @staticmethod
        def _split(body):
            """Accept {"spec":..., "inputs":...} or a bare spec."""
            if isinstance(body, dict) and "spec" in body and "steps" not in body:
                extra = sorted(set(body) - {"spec", "inputs"})
                if extra:
                    raise _HttpError(400, f"unknown key {extra[0]!r} next to `spec`; a wrapper has only `spec` and `inputs`")
                inputs = body.get("inputs")
                if inputs is not None and not isinstance(inputs, dict):
                    raise _HttpError(400, "inputs must be a JSON object")
                return body["spec"], inputs or {}
            return body, {}

        # ---- dispatch
        def _handle(self, method: str) -> None:
            try:
                self._dispatch(method)
            except (BrokenPipeError, ConnectionError, TimeoutError):  # the client went away while we were answering
                self.close_connection = True

        def _dispatch(self, method: str) -> None:
            self._head = method == "HEAD"
            verb = "GET" if self._head else method
            try:
                route = _route(self._segments())
                if route and ROUTES[route[0]][0]:  # public
                    name, args = route
                    if verb not in ROUTES[name][1]:
                        raise _HttpError(405, "method not allowed", headers={"Allow": self._allow(name)})
                else:
                    self._owner = self._auth()
                    if route is None:
                        raise _HttpError(404, "not found")
                    name, args = route
                    if verb not in ROUTES[name][1]:
                        raise _HttpError(405, "method not allowed", headers={"Allow": self._allow(name)})
                body = self._body() if verb == "POST" else None
                getattr(self, "r_" + name)(*args, **({"body": body} if verb == "POST" else {}))
            except _HttpError as exc:
                self._close = self._close or exc.close
                self._err(exc.code, exc.message, extra=exc.headers, **exc.extra)
            except KeyError:
                self._err(404, "not found")
            except CorruptRun:
                self._err(500, "run state is unreadable")
            except (BrokenPipeError, ConnectionError, TimeoutError):
                self.close_connection = True
            except Exception:
                print(_scrub(traceback.format_exc()))
                self.close_connection = True
                try:
                    self._err(500, "internal error")
                except Exception:
                    pass

        @staticmethod
        def _allow(name: str) -> str:
            methods = ROUTES[name][1]
            return ", ".join(sorted(set(methods) | ({"HEAD"} if "GET" in methods else set()) | {"OPTIONS"}))

        def do_GET(self):
            self._handle("GET")

        def do_HEAD(self):
            self._handle("HEAD")

        def do_POST(self):
            self._handle("POST")

        do_PUT = do_PATCH = do_DELETE = do_TRACE = lambda self: self._handle(self.command)

        def do_OPTIONS(self):
            # No Access-Control-* headers: browsers from other origins are refused (same-origin dashboard only).
            self._head = False
            self._headers(204, "text/plain", 0, {"Allow": "GET, HEAD, POST, OPTIONS"})

        # ---- routes
        def r_healthz(self):
            self._send(200, {"ok": True, "catalog_version": catalog.version, "spec_version": specmod.SPEC_VERSION})

        def _skill_bytes(self) -> bytes:
            return skillgen.render(catalog, public_url, store.max_run_usd).encode()

        def r_skill(self):
            if any(name.startswith("script.") for name in catalog.tools):
                self._send(200, self._skill_bytes(), "text/markdown")
            else:
                self._send(200, cached("skill", self._skill_bytes), "text/markdown")

        def r_skill_view(self):
            # same file as /skill.md, but text/plain so a browser shows it instead of downloading it
            if any(name.startswith("script.") for name in catalog.tools):
                self._send(200, self._skill_bytes(), "text/plain")
            else:
                self._send(200, cached("skill", self._skill_bytes), "text/plain")

        def r_schema(self):
            self._send(200, cached("schema", lambda: json.dumps(specmod.SPEC_SCHEMA, indent=1).encode()))

        def r_catalog(self):
            def make():
                return json.dumps(skillgen.catalog_json(catalog), indent=1).encode()

            if any(name.startswith("script.") for name in catalog.tools):
                self._send(200, make())
            else:
                self._send(200, cached("catalog", make))

        def r_validate(self, body):
            spec, inputs = self._split(body)
            self._send(200, specmod.validate(spec, catalog, inputs, store.max_run_usd, lim))

        def _query(self) -> dict[str, str]:
            return {k: v[-1] for k, v in parse_qs(self.path.partition("?")[2].split("#", 1)[0], keep_blank_values=True).items()}

        def _int_arg(self, q: dict, name: str, default: int, low: int = 0, high: int | None = None) -> int:
            raw = q.get(name)
            if raw is None or raw == "":
                return default
            if not raw.isascii() or not raw.isdigit() or len(raw) > 12:
                raise _HttpError(400, f"{name} must be a non-negative integer")
            value = int(raw)
            return max(low, value if high is None else min(value, high))

        def r_runs(self, body=None):
            if self.command in ("GET", "HEAD"):
                q = self._query()
                limit = self._int_arg(q, "limit", 200, 1, 1000)
                demo = q.get("demo", "exclude")
                if demo not in ("exclude", "include", "only"):
                    raise _HttpError(400, "demo must be exclude, include or only")
                return self._send(200, {"runs": store.list(limit, demo)})
            spec, inputs = self._split(body)
            keys = self.headers.get_all("Idempotency-Key")
            if keys is not None and len(keys) != 1:
                raise _HttpError(400, "send one Idempotency-Key header")
            try:
                run_id, created = store.create(spec, inputs, keys[0].strip() if keys else None, self._owner)
            except SpecInvalid as exc:
                return self._send(422, exc.report)
            except BadIdempotencyKey as exc:
                raise _HttpError(400, str(exc)) from None
            except IdempotencyConflict as exc:
                raise _HttpError(409, str(exc), id=exc.run_id) from None
            except LimitExceeded as exc:
                raise _HttpError(429, str(exc), headers={"Retry-After": str(exc.retry_after)}) from None
            if created:
                service.enqueue(run_id)
            status = store.state(run_id)["status"]
            self._send(202 if created else 200, {"id": run_id, "status": status, "created": created, "url": f"/runs/{run_id}"})

        def r_run(self, run_id):
            self._send(200, store.state(run_id))

        def r_history(self, run_id):
            from proteinrouter.flow.bundle import history

            self._send(200, {"history": history(store, run_id)})

        def r_dashboard(self):
            try:
                raw = cached("dashboard", DASHBOARD.read_bytes)
            except OSError:
                raise _HttpError(404, "not found") from None
            self._send(200, raw, "text/html", {"Content-Security-Policy": DASHBOARD_CSP})

        def r_about(self):
            try:
                raw = cached("about", ABOUT.read_bytes)
            except OSError:
                raise _HttpError(404, "not found") from None
            self._send(200, raw, "text/html", {"Content-Security-Policy": ABOUT_CSP})

        def r_favicon(self):
            try:
                raw = cached("favicon", FAVICON.read_bytes)
            except OSError:
                raise _HttpError(404, "not found") from None
            self._send(200, raw, "image/svg+xml", {"Cache-Control": "public, max-age=86400"})

        def r_spec(self, run_id):
            try:
                raw = (store.path(run_id) / "spec.json").read_bytes()
            except OSError:
                raise KeyError(run_id) from None
            self._send(200, raw)

        def r_inputs(self, run_id):
            try:
                with (store.path(run_id) / "inputs.json").open("rb") as fh:
                    raw = fh.read(2 * lim.max_body_bytes + 1)
            except OSError:
                raise KeyError(run_id) from None
            try:
                if len(raw) > 2 * lim.max_body_bytes:
                    raise ValueError("too large")
                values = json.loads(raw)
                if not isinstance(values, dict):
                    raise ValueError("not an object")
            except ValueError:
                raise _HttpError(500, "run inputs are unreadable") from None
            self._send(200, {"inputs": values})

        def r_log(self, run_id):
            tail = self._int_arg(self._query(), "tail", 200, 1, 2000)
            path = store.path(run_id) / "run.log"
            data = b""
            try:
                with path.open("rb") as fh:
                    size = fh.seek(0, 2)
                    window = 1024 * 1024
                    fh.seek(max(0, size - window))
                    data = fh.read(window)
                    if size > window:
                        data = data.partition(b"\n")[2]
            except OSError:
                pass
            lines = data.decode("utf-8", "replace").splitlines()[-tail:]
            self._send(200, "".join(line + "\n" for line in lines), "text/plain")

        def r_stats(self):
            counts = {k: 0 for k in ("queued", "running", "waiting_approval", "succeeded", "failed", "cancelled")}
            total = today = 0.0
            day = now()[:10]
            demos = 0
            for s in store.summaries():
                if s["demo"]:  # synthetic runs stay out of every real number
                    demos += 1
                    continue
                if s.get("status") in counts:
                    counts[s["status"]] += 1
                spent = s.get("spent_usd") if isinstance(s.get("spent_usd"), (int, float)) else 0.0
                total += spent
                if str(s.get("created") or "")[:10] == day:
                    today += spent
            tools, providers = bus.snapshot()
            self._send(
                200,
                {
                    "started": service.started,
                    "uptime_s": int(time.monotonic() - service.started_mono),
                    "runs": counts,
                    "demo_runs": demos,
                    "spent_usd_total": round(total, 4),
                    "spent_usd_today": round(today, 4),
                    **service.load(),
                    "tools": tools,
                    "providers": providers,
                },
            )

        def r_events(self):
            self._events(None)

        def r_run_events(self, run_id):
            store.path(run_id)  # 404 for an unknown run
            self._events(run_id)

        def _events(self, run_id):
            q = self._query()
            after = self._int_arg(q, "after", 0)
            last_id = (self.headers.get("Last-Event-ID") or "").strip()
            if last_id.isascii() and last_id.isdigit() and len(last_id) <= 12:
                after = max(after, int(last_id))
            accept = self.headers.get("Accept") or ""
            if "application/json" in accept and "text/event-stream" not in accept:
                limit = self._int_arg(q, "limit", SSE_BATCH, 1, 1000)
                if after == 0:
                    limit = min(limit, SSE_BATCH)
                evs, nxt = bus.read(after, run_id, limit)
                return self._send(200, {"events": evs, "next": nxt})
            if self._head:
                return self._send(200, b"", "text/event-stream")
            with sse_lock:
                if sse_open[0] >= lim.max_sse:
                    raise _HttpError(429, f"too many live streams (limit {lim.max_sse}); use polling with Accept: application/json", headers={"Retry-After": "5"})
                sse_open[0] += 1
            try:
                self._stream(run_id, after)
            except OSError:  # the client went away (reset, broken pipe, write timeout)
                pass
            finally:
                with sse_lock:
                    sse_open[0] -= 1
                self.close_connection = True

        def _gone(self) -> bool:
            """True once the peer closed its end (a read that returns EOF)."""
            try:
                ready, _, _ = select.select([self.connection], [], [], 0)
                return bool(ready) and self.connection.recv(1, socket.MSG_PEEK) == b""
            except (OSError, ValueError):
                return True

        def _stream(self, run_id, after: int) -> None:
            self.connection.settimeout(lim.body_timeout_s)
            self.send_response(200)
            for k, v in (
                ("Content-Type", "text/event-stream; charset=utf-8"), ("Cache-Control", "no-store"), ("X-Accel-Buffering", "no"),
                ("Connection", "keep-alive"), ("Transfer-Encoding", "chunked"), ("X-Content-Type-Options", "nosniff"),
                ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer"), ("Cross-Origin-Resource-Policy", "same-origin"),
                ("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"),
            ):
                self.send_header(k, v)
            if hsts:
                self.send_header("Strict-Transport-Security", "max-age=31536000")
            self.end_headers()

            def chunk(text: str) -> None:
                data = text.encode("utf-8")
                self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")

            chunk("retry: 3000\n: connected\n\n")
            last_write = time.monotonic()
            evs, cursor = bus.read(after, run_id, SSE_BATCH)
            while True:
                if evs:
                    chunk("".join(f"id: {e['seq']}\ndata: {json.dumps(e, separators=(',', ':'))}\n\n" for e in evs))
                    last_write = time.monotonic()
                if self.server.stopping.is_set():
                    chunk("")  # terminal chunk: a clean end of stream
                    return
                if len(evs) >= SSE_BATCH:
                    evs, cursor = bus.read(cursor, run_id, SSE_BATCH)
                    continue
                left = KEEPALIVE_S - (time.monotonic() - last_write)
                bus.wait(cursor, min(2.0, max(0.05, left)))
                if self._gone():
                    return
                if time.monotonic() - last_write >= KEEPALIVE_S:
                    chunk(": keepalive\n\n")
                    last_write = time.monotonic()
                evs, cursor = bus.read(cursor, run_id, SSE_BATCH)

        def r_outputs(self, run_id):
            state = store.state(run_id)
            if state["status"] != "succeeded":
                raise _HttpError(409, f"run is {state['status']}, outputs exist only after success")
            self._send(200, (store.path(run_id) / "outputs.json").read_bytes())

        def r_step(self, run_id, step_id):
            try:
                data = store.step_output(run_id, step_id)
            except ValueError:
                raise _HttpError(500, "step output is unreadable") from None
            self._send(200, data)

        def r_files(self, run_id):
            self._send(200, {"files": store.files(run_id)})

        def r_file(self, run_id, rel):
            path = store.file(run_id, rel)
            with path.open("rb") as fh:
                size = path.stat().st_size
                self._headers(200, "text/plain; charset=utf-8", size)
                sent = 0
                while not self._head and sent < size:
                    chunk = fh.read(min(65536, size - sent))
                    if not chunk:
                        self.close_connection = True  # file shrank under us: do not pretend the body is complete
                        return
                    self.wfile.write(chunk)
                    sent += len(chunk)

        def r_archive(self, run_id):
            tmp = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
            with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for rel in store.files(run_id):
                    try:
                        path = store.file(run_id, rel)
                    except KeyError:
                        continue
                    archive.write(path, arcname=rel)
            tmp.seek(0, io.SEEK_END)
            size = tmp.tell()
            tmp.seek(0)
            self._headers(200, "application/zip", size, {"Content-Disposition": f'attachment; filename="{run_id}.zip"'})
            sent = 0
            while not self._head and sent < size:
                chunk = tmp.read(min(65536, size - sent))
                if not chunk:
                    self.close_connection = True
                    return
                self.wfile.write(chunk)
                sent += len(chunk)
            tmp.close()

        def r_approve(self, run_id, body):
            step = body.get("step") if isinstance(body, dict) else None
            if not isinstance(step, str):
                raise _HttpError(400, 'body must be {"step": "<step id>"}')
            try:
                requeue = store.approve(run_id, step, self._owner)
            except StateConflict as exc:
                raise _HttpError(409, str(exc)) from None
            if requeue:
                service.enqueue(run_id)
            self._send(200, {"id": run_id, "approved": step, "actor": self._owner})

        def r_cancel(self, run_id, body=None):
            state = store.state(run_id)
            if state["demo"]:
                raise _HttpError(409, "demo run: a synthetic run for show; it cannot be cancelled")
            if state["status"] in TERMINAL:
                raise _HttpError(409, f"run already {state['status']}")
            service.cancel(run_id, self._owner)
            self._send(202, {"id": run_id, "cancel": "requested", "status": store.state(run_id)["status"], "actor": self._owner})

        def r_fork(self, run_id, body=None):
            if body is None:
                body = {}
            if not isinstance(body, dict):
                raise _HttpError(400, "body must be a JSON object")
            try:
                child, reused = store.fork(run_id, body, self._owner)
            except SpecInvalid as exc:
                return self._send(422, exc.report)
            except CorruptRun:
                raise _HttpError(500, "run state is unreadable") from None
            state = store.state(child)
            if state["status"] == "queued":
                service.enqueue(child)
            self._send(202, {"id": child, "parent_run_id": run_id, "status": state["status"], "reused": reused, "url": f"/runs/{child}"})

        def r_decisions(self, body=None):
            if self.command in ("GET", "HEAD"):
                from proteinrouter.flow.decisions import iter_records
                self._send(200, {"decisions": list(iter_records(store.root))})
                return
            if not isinstance(body, dict):
                raise _HttpError(400, "body must be a JSON object")
            try:
                record = store.publish_decision(body, self._owner)
            except DecisionRejected as exc:
                return self._send(422, {"ok": False, "errors": exc.errors})
            self._send(201, {"id": record["id"], "url": f"/decisions/{record['id']}"})

        def r_decision(self, decision_id):
            self._send(200, store.decision(decision_id))

        def r_external(self, body):
            if not isinstance(body, dict):
                raise _HttpError(400, "body must be a JSON object")
            try:
                record = register_external(store, body, self._owner)
            except ValueError as exc:
                raise _HttpError(400, str(exc)) from None
            self._send(201, record)

        def r_mcp(self, body):
            if not isinstance(body, dict):
                raise _HttpError(400, "body must be a JSON object")
            response = McpApp(store, service.enqueue, self._owner or "local").handle(body)
            if response is None:
                self._headers(202, "application/json", 0)
                return
            self._send(200, response)

        def r_panels(self, body=None):
            if self.command in ("GET", "HEAD"):
                self._send(200, {"panels": _panel_records(store.root)})
                return
            if not isinstance(body, dict):
                raise _HttpError(400, "body must be a JSON object")
            try:
                record = store.select_panel(body, self._owner)
            except PanelRefused as exc:
                return self._send(422, {"ok": False, "errors": exc.errors})
            self._send(201, {"id": record["id"], "url": f"/panels/{record['id']}"})

        def r_panel(self, panel_id):
            self._send(200, store.panel(panel_id))

        def _campaign_refused(self, exc: CampaignRefused):
            return self._send(422, {"ok": False, "errors": exc.errors})

        def r_campaigns(self):
            self._send(200, {"campaigns": list_campaigns(store.root)})

        def r_calibration_sets(self, slug, body=None):
            if self.command in ("GET", "HEAD"):
                self._send(200, {"calibration_sets": list_calibration_sets(store.root, slug)})
                return
            if not isinstance(body, dict):
                raise _HttpError(400, "body must be a JSON object")
            try:
                record = store.create_calibration_set(slug, body, self._owner)
            except CampaignRefused as exc:
                return self._campaign_refused(exc)
            self._send(201, {"id": record["id"], "url": f"/campaigns/{slug}/calibration-sets/{record['id']}"})

        def r_calibration_set(self, slug, set_id):
            self._send(200, store.calibration_set(slug, set_id))

        def r_campaign_rules(self, slug, body=None):
            if self.command in ("GET", "HEAD"):
                self._send(200, {"rules": list_rules(store.root, slug)})
                return
            if not isinstance(body, dict):
                raise _HttpError(400, "body must be a JSON object")
            try:
                record = store.create_panel_rule(slug, body, self._owner)
            except CampaignRefused as exc:
                return self._campaign_refused(exc)
            self._send(201, {"version": record["version"], "url": f"/campaigns/{slug}/rules/v{record['version']}"})

        def r_campaign_select(self, slug, body=None):
            if not isinstance(body, dict):
                raise _HttpError(400, "body must be a JSON object")
            try:
                record = store.select_campaign_panel(slug, body, self._owner)
            except CampaignRefused as exc:
                return self._campaign_refused(exc)
            self._send(201, {"version": record["version"], "url": f"/campaigns/{slug}/panels/v{record['version']}"})

        def r_campaign_panels(self, slug):
            self._send(200, {"panels": list_panels(store.root, slug)})

        def r_campaign_panel(self, slug, version):
            self._send(200, store.campaign_panel(slug, version))

        def r_aliases(self, body=None):
            if self.command in ("GET", "HEAD"):
                query = self._query()
                candidate_id = query["candidate_id"] if "candidate_id" in query else None
                self._send(200, {"aliases": list_aliases(store.root, candidate_id)})
                return
            if not isinstance(body, dict):
                raise _HttpError(400, "body must be a JSON object")
            try:
                record = store.add_alias(body, self._owner)
            except CampaignRefused as exc:
                return self._campaign_refused(exc)
            self._send(201, record)

        def r_alias_resolve(self):
            query = self._query()
            if not query.get("namespace") or not query.get("label"):
                raise _HttpError(400, "namespace and label are required")
            self._send(200, store.resolve_alias(query["namespace"], query["label"]))

        def r_search(self):
            q = self._query()
            kind = q.get("kind") or None
            if kind not in (None, "run", "decision", "candidate", "calibration"):
                raise _HttpError(400, "kind must be run, decision, candidate, or calibration")
            limit = self._int_arg(q, "limit", 8, 1, 8)
            self._send(200, {"hits": store.index.search(q.get("q", ""), kind, limit)})

        def r_gaps(self, body):
            if not isinstance(body, dict):
                raise _HttpError(400, "body must be a JSON object")
            try:
                record = store.record_gap(body, self._owner)
            except ValueError as exc:
                raise _HttpError(400, str(exc)) from None
            self._send(201, {"id": record["id"], "wanted_capability": record["wanted_capability"]})

        def r_proposals(self, body=None):
            from proteinrouter.flow.proposals import list_proposals, propose

            if self.command in ("GET", "HEAD"):
                self._send(200, {"proposals": list_proposals(store.root)})
                return
            if not isinstance(body, dict):
                raise _HttpError(400, "body must be a JSON object")
            try:
                record = propose(store, body, self._owner)
            except ValueError as exc:
                raise _HttpError(400, str(exc)) from None
            self._send(201, record)

        def r_proposal(self, name):
            from proteinrouter.flow.proposals import list_proposals

            found = next((item for item in list_proposals(store.root) if item["name"] == name), None)
            if found is None:
                raise KeyError(name)
            self._send(200, found)

        def r_proposal_accept(self, name, body=None):
            from proteinrouter.flow.proposals import accept

            if body not in (None, {}):
                raise _HttpError(400, "accept takes no fields")
            try:
                record = accept(store, name, self._owner)
            except ValueError as exc:
                raise _HttpError(400, str(exc)) from None
            self._send(200, record)

        def r_delete(self, run_id, body=None):
            import os

            if os.environ.get("FLOW_ALLOW_DELETE", "").strip() != "1":
                raise _HttpError(403, "delete is off")
            admins = {name.strip() for name in os.environ.get("FLOW_ADMINS", "").split(",") if name.strip()}
            if self._owner not in admins:
                raise _HttpError(403, "delete is admin-only")
            if not isinstance(body, dict):
                raise _HttpError(400, "body must be a JSON object")
            try:
                report = store.delete_run(run_id, body.get("confirm"), self._owner)
            except ValueError as exc:
                raise _HttpError(400, str(exc)) from None
            except StateConflict as exc:
                raise _HttpError(409, str(exc)) from None
            self._send(200, report)

        def r_invalidate(self, run_id, body=None):
            if not isinstance(body, dict):
                raise _HttpError(400, "body must be a JSON object")
            try:
                report = store.invalidate(run_id, body, self._owner)
            except ValueError as exc:
                raise _HttpError(400, str(exc)) from None
            self._send(200, report)

    return Handler


def make_server(service: FlowService, tokens, public_url: str, host: str = "127.0.0.1", port: int = 0, limits: specmod.Limits | None = None) -> FlowHTTPServer:
    lim = limits or service.store.limits
    httpd = FlowHTTPServer((host, port), make_handler(service, tokens, public_url, lim), lim.max_connections)
    httpd.bus = service.store.bus
    return httpd


def serve(runs_dir: str, host: str, port: int, workers: int, public_url: str, max_run_usd: float, insecure_no_auth: bool = False, catalog: Catalog | None = None):
    import os

    from proteinrouter.flow.catalog import default_catalog

    try:
        tokens = parse_tokens(os.environ.get("FLOW_API_TOKENS"), os.environ.get("FLOW_API_TOKEN"))
        limits = specmod.Limits.from_env()
    except ValueError as exc:
        raise SystemExit(f"flow: {exc}")
    if not tokens and not (insecure_no_auth and host in ("127.0.0.1", "localhost", "::1")):
        raise SystemExit(
            "Set FLOW_API_TOKEN (16+ characters) in .env, or pass --insecure-no-auth on a loopback address.\n"
            "A fresh token: python3 -m proteinrouter.flow token\n"
            "Several people: FLOW_API_TOKENS=alice:<token>,bob:<token> (runs record who submitted them)"
        )
    add_secrets(tokens)
    store = RunStore(Path(runs_dir), catalog or default_catalog(), max_run_usd, limits)
    service = FlowService(store, workers)
    service.start()
    httpd = make_server(service, tokens, public_url, host, port, limits)
    print(f"[flow] listening on http://{host}:{httpd.server_address[1]}  runs in {runs_dir}  workers {workers}  auth {'on, ' + str(len(tokens)) + ' token(s)' if tokens else 'OFF'}")
    return httpd, service
