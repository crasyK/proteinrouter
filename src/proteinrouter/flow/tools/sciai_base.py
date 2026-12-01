"""Shared plumbing for Nebius Scientific AI tools.

    out = run_batch(ctx, "esm2-650m", "score-sequences", params, entries)
    out.files["result"]      # bytes of each output artifact, keyed by manifest entry name
    out.semantic["result"]   # its semantic_type
    out.op                   # the final get_operation dict
    out.result               # the get_operation_result dict

`entries` are (name, semantic_type, media_type, bytes[, compression]) exactly as in
scripts/sciai_smoke.py. `run_native` does the same for the one-call *_native tools.

Behaviour every tool gets for free:
  * progress lines through ctx.log (state changes, and every ~60 s while waiting)
  * cancel: when ctx.cancelled() turns true the remote operation is cancelled
  * a failed, cancelled or timed-out operation raises StepError with the provider's reason
  * an `error` object inside a normal result is treated as a failure
  * signed download URLs are never logged

Never retry a submit with a new idempotency key after a timeout (docs/resources.md):
submit_batch makes a fresh key per call, so callers must not loop around it.
"""

from __future__ import annotations

import gzip
import io
import json
import tarfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from proteinrouter import sciai
from proteinrouter.flow.catalog import Ctx, StepError

TERMINAL_OK = {"succeeded", "completed"}
TERMINAL_BAD = {"failed", "cancelled", "canceled", "error"}
MAX_ARTIFACT_BYTES = 50 * 1024 * 1024
_client: sciai.SciAI | None = None
_client_lock = threading.Lock()


@dataclass
class Outputs:
    op: dict[str, Any]
    result: dict[str, Any]
    files: dict[str, bytes] = field(default_factory=dict)
    semantic: dict[str, str] = field(default_factory=dict)

    @property
    def job_id(self) -> str:
        return op_id_of(self.op)

    @property
    def state(self) -> str:
        return _state(self.op)

    @property
    def payload(self) -> dict[str, Any]:
        """The inline result of a native tool (result["result"]); {} for a batch job."""
        inner = self.result.get("result")
        return inner if isinstance(inner, dict) else {}

    def text(self, name: str) -> str:
        return self.files[name].decode()

    def json(self, name: str) -> Any:
        return json.loads(self.files[name])


def client() -> sciai.SciAI:
    global _client
    with _client_lock:
        if _client is None:
            try:
                c = sciai.SciAI()
                c.start()  # one MCP session shared by every thread of the runner
            except sciai.SciAIError as exc:
                raise StepError(str(exc)[:300]) from None
            _client = c
        return _client


def tar_of(files: dict[str, str | bytes], *, gz: bool = False) -> bytes:
    """A tar (optionally gzipped) of name -> content, the layout most batch models take."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for name, content in files.items():
            data = content.encode() if isinstance(content, str) else content
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            t.addfile(info, io.BytesIO(data))
    return gzip.compress(buf.getvalue()) if gz else buf.getvalue()


def _state(op: Any) -> str:
    """Lowercase provider state. Batch ops carry `state`; native ops only `operation.status`."""
    if not isinstance(op, dict):
        return ""
    inner = op.get("operation") if isinstance(op.get("operation"), dict) else {}
    return str(op.get("state") or op.get("status") or inner.get("status") or "").lower()


def op_id_of(op: Any) -> str:
    if not isinstance(op, dict):
        return ""
    inner = op.get("operation") if isinstance(op.get("operation"), dict) else {}
    return str(op.get("operation_id") or op.get("id") or inner.get("id") or inner.get("operation_id") or "")


def _reason(op: dict[str, Any]) -> str:
    graph = op.get("graph") if isinstance(op.get("graph"), dict) else {}
    stage_reasons = [str(s.get("reason")) for s in graph.get("stages", []) if isinstance(s, dict) and s.get("reason")]
    return str(op.get("reason") or op.get("error") or "; ".join(stage_reasons) or "")[:400]


def _op_id(submitted: Any) -> str:
    if isinstance(submitted, dict):
        if submitted.get("error"):
            raise StepError("submit rejected: " + json.dumps(submitted["error"])[:500])
        op = submitted.get("operation_id") or submitted.get("id") or submitted.get("operation")
        if isinstance(op, dict):
            op = op.get("id") or op.get("operation_id")
        if op:
            return str(op)
    raise StepError("submit returned no operation id: " + json.dumps(submitted)[:300])


def wait_for(ctx: Ctx, op_id: str, timeout_s: float, poll_s: float = 8.0) -> dict[str, Any]:
    """Poll until terminal. Raises StepError on failure, cancel or timeout (and cancels remotely)."""
    c = client()
    start = time.time()
    last_state, last_log = None, 0.0
    poll_errors = 0
    while True:
        if ctx.cancelled():
            _cancel(ctx, op_id)
            raise StepError("cancelled")
        try:
            op = c.call("get_operation", {"operation_id": op_id})
            poll_errors = 0
        except sciai.SciAIError as exc:
            poll_errors += 1
            ctx.log(f"{op_id}: poll error, will retry: {str(exc)[:160]}")
            if poll_errors == 3:  # the MCP session may have expired; open a fresh one
                try:
                    c.start()
                except sciai.SciAIError:
                    pass
            if poll_errors >= 20:
                raise StepError(f"{op_id}: provider unreachable, gave up polling: {str(exc)[:200]}") from None
            op = {}
        state = _state(op)
        now = time.time()
        if state != last_state or now - last_log > 60:
            ctx.log(f"{op_id}: {state or 'unknown'}" + (f" ({op.get('phase')})" if op.get("phase") else "") + f" after {int(now - start)}s")
            last_state, last_log = state, now
        if state in TERMINAL_OK:
            return op
        if state in TERMINAL_BAD:
            raise StepError(f"{op_id} {state}: {_reason(op)}")
        if now - start > timeout_s:
            _cancel(ctx, op_id)
            raise StepError(f"{op_id} still {state or 'unknown'} after {int(timeout_s)}s; cancel requested")
        time.sleep(poll_s)


def _cancel(ctx: Ctx, op_id: str) -> None:
    try:
        client().call("cancel_operation", {"operation_id": op_id})
        ctx.log(f"{op_id}: cancel requested")
    except Exception as exc:  # best effort; the caller is already failing
        ctx.log(f"{op_id}: cancel failed: {str(exc)[:160]}")


def download(artifact_id: str, max_bytes: int = MAX_ARTIFACT_BYTES) -> bytes:
    """Fetch one artifact. The signed URL is used once and never logged or put in an error."""
    try:
        handle = client().call("download_scientific_artifact", {"artifact_id": artifact_id})["handle"]
    except (sciai.SciAIError, KeyError, TypeError) as exc:
        raise StepError(f"artifact {artifact_id} download handle failed: {type(exc).__name__}") from None
    req = urllib.request.Request(handle["url"], headers=handle.get("headers") or {})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = resp.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        raise StepError(f"artifact {artifact_id} download failed: HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise StepError(f"artifact {artifact_id} download failed: {type(getattr(exc, 'reason', exc)).__name__}") from None
    if len(data) > max_bytes:
        raise StepError(f"artifact {artifact_id} is over {max_bytes} bytes")
    return data


def _check_result(op_id: str, result: Any) -> dict[str, Any]:
    """Errors can arrive as a normal result: top-level `error`, a failed status, or upstream_success false."""
    if not isinstance(result, dict):
        raise StepError(f"{op_id}: unexpected result of type {type(result).__name__}")
    if result.get("error"):
        raise StepError(f"{op_id} result carries an error: " + json.dumps(result["error"])[:500])
    status = str(result.get("status") or result.get("terminal_status") or "").lower()
    inner = result.get("operation") if isinstance(result.get("operation"), dict) else {}
    status = status or str(inner.get("status") or "").lower()
    if status in TERMINAL_BAD:
        raise StepError(f"{op_id} result status {status}: " + json.dumps(result.get("reason") or result.get("detail") or "")[:300])
    if result.get("upstream_success") is False:
        raise StepError(f"{op_id}: the model endpoint reported failure: " + json.dumps(result.get("result"))[:400])
    payload = result.get("result")
    if isinstance(payload, dict) and payload.get("error"):
        raise StepError(f"{op_id} result carries an error: " + json.dumps(payload["error"])[:500])
    return result


def collect(ctx: Ctx, op: dict[str, Any], want: Callable[[str, str], bool] | None = None) -> Outputs:
    """Fetch the result and every artifact in its output manifest (those `want(name, semantic_type)` accepts)."""
    c = client()
    op_id = op_id_of(op)
    try:
        result = c.call("get_operation_result", {"operation_id": op_id})
    except sciai.SciAIError as exc:
        raise StepError(f"{op_id}: could not read the result: {str(exc)[:300]}") from None
    out = Outputs(op=op, result=_check_result(op_id, result))
    manifest_ref = (out.result.get("output_manifest") or {}).get("artifact_id")
    if manifest_ref:
        try:
            manifest = json.loads(download(manifest_ref))
        except ValueError:
            raise StepError(f"{op_id}: output manifest is not JSON") from None
        for entry in manifest.get("entries", []):
            name, sem = entry["name"], entry.get("semantic_type", "")
            if want is not None and not want(name, sem):
                continue
            out.files[name] = download(entry["artifact"]["artifact_id"])
            out.semantic[name] = sem
        ctx.log(f"{op_id}: collected {len(out.files)} artifact(s): {', '.join(sorted(out.files)) or 'none'}")
    else:
        ctx.log(f"{op_id}: result read")
    return out


def run_batch(
    ctx: Ctx,
    model_id: str,
    operation: str,
    parameters: dict[str, Any],
    entries: list[tuple],
    *,
    timeout_s: float = 1800,
    service_class: str = "customer-batch",
    want: Callable[[str, str], bool] | None = None,
) -> Outputs:
    """Submit a scientific-batch job, wait for it, return its artifacts."""
    c = client()
    try:
        submitted = sciai.submit_batch(c, model_id, operation, parameters, entries, service_class=service_class)
    except sciai.SciAIError as exc:
        raise StepError(f"{model_id} submit failed: {str(exc)[:500]}") from None
    op_id = _op_id(submitted)
    ctx.log(f"{model_id}: submitted {op_id}")
    op = wait_for(ctx, op_id, timeout_s)
    return collect(ctx, op, want)


def run_native(ctx: Ctx, tool: str, args: dict[str, Any], *, timeout_s: float = 600) -> Outputs:
    """Call a one-shot *_native tool (wait_seconds 0), then wait and read the inline result (`Outputs.payload`)."""
    c = client()
    key = f"jb-{uuid.uuid4()}"
    try:
        submitted = c.call(tool, {**args, "idempotency_key": key, "wait_seconds": 0})
    except sciai.SciAIError as exc:
        raise StepError(f"{tool} failed: {str(exc)[:500]}") from None
    op_id = _op_id(submitted)
    ctx.log(f"{tool}: submitted {op_id}")
    op = wait_for(ctx, op_id, timeout_s, poll_s=3.0)
    return collect(ctx, op)
