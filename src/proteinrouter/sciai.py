"""Client for the Nebius Scientific AI workspace (MCP over HTTP, JSON-RPC).

Reads SCIAI_MCP_URL and SCIAI_API_KEY from the environment (see .env.example).
`call` runs any MCP tool by name. Submitting a job spends the workspace budget,
so nothing here submits on its own; callers choose a tool and its arguments.
The key is never printed.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any


class SciAIError(RuntimeError):
    pass


class SciAI:
    def __init__(self, url: str | None = None, key: str | None = None) -> None:
        self.url = url or os.environ.get("SCIAI_MCP_URL", "")
        self.key = key or os.environ.get("SCIAI_API_KEY", "")
        if not self.url or not self.key:
            raise SciAIError("SCIAI_MCP_URL / SCIAI_API_KEY are not set (see .env.example).")
        self._sid: str | None = None
        self._id = 0

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self._id += 1
        headers = {
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._sid:
            headers["Mcp-Session-Id"] = self._sid
        body = json.dumps(
            {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}}
        ).encode()
        req = urllib.request.Request(self.url, body, headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                self._sid = resp.headers.get("Mcp-Session-Id") or self._sid
                text = resp.read().decode()
        except urllib.error.HTTPError as exc:
            raise SciAIError(f"{method} -> HTTP {exc.code}: {exc.read().decode(errors='replace')[:500]}") from exc
        except urllib.error.URLError as exc:
            raise SciAIError(f"{method} failed: {exc.reason}") from exc
        if text.lstrip().startswith("event:") or text.lstrip().startswith("data:"):
            lines = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
            text = lines[-1] if lines else "{}"
        msg = json.loads(text)
        if "error" in msg:
            raise SciAIError(f"{method}: {msg['error']}")
        return msg.get("result")

    def start(self) -> None:
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "proteinrouter", "version": "0.1.0"},
            },
        )

    def tools(self) -> list[dict[str, Any]]:
        if self._sid is None and self._id == 0:
            self.start()
        return self._rpc("tools/list")["tools"]

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        """Run one MCP tool. Returns structured content when present, else parsed text."""
        if self._sid is None and self._id == 0:
            self.start()
        result = self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
        if result.get("isError"):
            raise SciAIError(f"{name}: {_text(result)}")
        if result.get("structuredContent") is not None:
            return result["structuredContent"]
        text = _text(result)
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text


def _text(result: dict[str, Any]) -> str:
    return "".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")


# ---- scientific-batch helpers -------------------------------------------------

import hashlib
import time
import uuid

MANIFEST_SCHEMA = "fs2-serve.nebius.ai/scientific-artifact-manifest/v1"
MANIFEST_TYPE = "application/vnd.fs2.scientific-manifest+json"
REQUEST_SCHEMA = "fs2-serve.nebius.ai/scientific-run-request/v1"


def upload(client: SciAI, model_id: str, data: bytes, media_type: str, compression: str = "none") -> dict[str, Any]:
    """Reserve, PUT and finalize one immutable input. Returns the artifact reference."""
    sha = hashlib.sha256(data).hexdigest()
    begin = client.call(
        "begin_scientific_artifact_upload",
        {"model_id": model_id, "sha256": sha, "size_bytes": len(data), "media_type": media_type,
         "compression": compression},
    )
    handle = begin["handle"]
    req = urllib.request.Request(
        handle["url"], data, {**(handle.get("headers") or {}), "Content-Type": media_type}, method="PUT"
    )
    try:
        urllib.request.urlopen(req, timeout=120).read()
    except urllib.error.URLError as exc:
        if isinstance(exc, urllib.error.HTTPError):
            body = exc.read().decode(errors="replace")
            if not (exc.code == 412 and "KeyAlreadyExists" in body):  # identical bytes already stored
                raise SciAIError(f"artifact PUT -> HTTP {exc.code}: {body[:300]}") from exc
        else:  # larger bodies sometimes drop the TLS stream under urllib; curl copes
            import subprocess
            done = subprocess.run(
                ["curl", "-sS", "-m", "120", "-X", "PUT", "-H", f"Content-Type: {media_type}",
                 "-H", "If-None-Match: *", "--data-binary", "@-", "-o", "/dev/null", "-w", "%{http_code}", handle["url"]],
                input=data, capture_output=True,
            )
            if done.stdout.decode() not in {"200", "201", "204", "412"}:
                raise SciAIError(f"artifact PUT via curl failed: {done.stdout.decode()} {done.stderr.decode()[:200]}") from exc
    client.call("finalize_scientific_artifact_upload", {"upload_id": begin["upload_id"]})
    return begin["artifact"]


def submit_batch(
    client: SciAI,
    model_id: str,
    operation: str,
    parameters: dict[str, Any],
    entries: list[tuple],
    *,
    service_class: str = "customer-batch",
    output_prefix: str | None = None,
) -> dict[str, Any]:
    """Upload entries (name, semantic_type, media_type, bytes), a manifest, then submit."""
    manifest_entries = [
        {"name": name, "semantic_type": sem, "artifact": upload(client, model_id, data, media, *rest)}
        for name, sem, media, data, *rest in entries
    ]
    manifest = json.dumps({"schema": MANIFEST_SCHEMA, "entries": manifest_entries}).encode()
    manifest_ref = upload(client, model_id, manifest, MANIFEST_TYPE)
    request: dict[str, Any] = {
        "schema": REQUEST_SCHEMA,
        "operation": operation,
        "service_class": service_class,
        "input_manifest": manifest_ref,
        "parameters": parameters,
    }
    if output_prefix:
        request["output_prefix"] = output_prefix
    return client.call(
        "submit_scientific_run",
        {"model_id": model_id, "request": request, "idempotency_key": f"jb-{uuid.uuid4()}"},
    )


def wait(client: SciAI, operation_id: str, timeout: float = 900, every: float = 10) -> Any:
    """Poll an operation until it reaches a terminal state or the timeout passes."""
    end = time.time() + timeout
    while True:
        op = client.call("get_operation", {"operation_id": operation_id})
        state = str(op.get("state") or op.get("status") or "").lower() if isinstance(op, dict) else ""
        if state in {"succeeded", "completed", "failed", "cancelled", "canceled", "error"} or time.time() > end:
            return op
        time.sleep(every)
