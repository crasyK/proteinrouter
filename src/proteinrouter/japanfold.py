"""Thin JapanFold client.

Base URL and auth follow https://japanfold.aiand.com/llms.txt :
Authorization: Bearer $JAPANFOLD_API_KEY against https://api.japanfold.aiand.com.

`status` and `models` do not submit a job. `submit_design` does, and it spends
credits, so the CLI does not call it. This module does not pick hotspots.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

BASE = "https://api.japanfold.aiand.com"

# Protocols from GET /v1/models on 2026-11-27. Re-check against the live JapanFold model list.
DESIGN_PROTOCOLS = (
    "protein-anything",
    "peptide-anything",
    "nanobody-anything",
    "antibody-anything",
    "protein-small_molecule",
    "protein-redesign",
    "rfd3-binder",
    "rfd3-scaffold",
    "rfd3-na-binder",
    "pxdesign-binder",
    "rfd4-binder",
    "rfd4-scaffold",
)


class JapanFoldError(RuntimeError):
    pass


def _key() -> str:
    key = os.environ.get("JAPANFOLD_API_KEY", "").strip()
    if not key:
        raise JapanFoldError(
            "JAPANFOLD_API_KEY is not set. Add it to .env (see .env.example)."
        )
    return key


def request(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    key_required: bool = True,
) -> Any:
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if key_required:
        headers["Authorization"] = f"Bearer {_key()}"
    req = urllib.request.Request(
        BASE + path, data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            payload = response.read().decode()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:500]
        raise JapanFoldError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise JapanFoldError(f"{method} {path} failed: {exc.reason}") from exc
    if not payload:
        return None
    return json.loads(payload)


def models() -> Any:
    return request("GET", "/v1/models", key_required=False)


def credits() -> Any:
    return request("GET", "/v1/credits")


def submit_design(spec: dict[str, Any]) -> Any:
    """POST /v1/designs. This spends credits. Caller must pass an explicit protocol."""
    protocol = spec.get("protocol")
    if protocol not in DESIGN_PROTOCOLS:
        known = ", ".join(DESIGN_PROTOCOLS)
        raise JapanFoldError(
            f"protocol must be one of: {known}. Refusing to submit."
        )
    if not spec.get("structure") and not spec.get("spec"):
        raise JapanFoldError(
            "Refusing to submit a design with neither structure nor spec."
        )
    return request("POST", "/v1/designs", spec)
