"""Register a finished Python command with the workflow runner.

The hook posts the argv, exit code, and the stdout the caller already captured.
It does not execute the command.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import shlex
import sys
import urllib.error
import urllib.request
from pathlib import Path

_TIMEOUT_S = 2
_OFFLINE = "proteinrouter: the run was not registered; POST /runs/external when the server is up"


def offline_line() -> str:
    return _OFFLINE


def _argv(command: str) -> list[str]:
    try:
        parts = shlex.split(command)
    except ValueError:
        return [command]
    return parts or [command]


def _is_python_invocation(argv: list[str]) -> bool:
    if not argv:
        return False
    base = argv[0].replace("\\", "/").rsplit("/", 1)[-1]
    return base in {"python", "python3"}


def _script_text(argv: list[str]) -> str | None:
    for part in argv:
        if not part.endswith(".py"):
            continue
        path = Path(part)
        if not path.is_file():
            continue
        try:
            return path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
    return None


def _post(server: str, token: str, body: dict) -> str:
    request = urllib.request.Request(
        server.rstrip("/") + "/runs/external",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as response:
            status = response.status
            raw = response.read()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, http.client.HTTPException):
        return "offline"
    if status not in (200, 201):
        return "offline"
    try:
        run_id = json.loads(raw.decode("utf-8"))["id"]
    except (json.JSONDecodeError, KeyError, TypeError, UnicodeError, AttributeError):
        return "offline"
    return f"registered {run_id}"


def consider(
    command: str,
    stdout: str,
    exit_code: int,
    *,
    stderr: str = "",
    server: str,
    token: str,
) -> str:
    """Return ``registered <id>``, ``skipped``, or ``offline``."""
    if not command or not command.strip():
        return "skipped"
    if "proteinrouter" in command and "exec" in command:
        return "skipped"
    argv = _argv(command)
    if not _is_python_invocation(argv):
        return "skipped"
    body = {
        "name": "external",
        "command": argv,
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
    }
    script_text = _script_text(argv)
    if script_text is not None:
        body["script_text"] = script_text
    return _post(server, token, body)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="proteinrouter.flow.hook")
    parser.add_argument("--server", default=os.environ.get("FLOW_URL", ""))
    parser.add_argument("--token", default=os.environ.get("FLOW_API_TOKEN", ""))
    args = parser.parse_args(argv)
    payload = json.load(sys.stdin)
    result = consider(
        payload.get("command", ""),
        payload.get("stdout", ""),
        int(payload.get("exit_code", 0)),
        stderr=payload.get("stderr", "") or "",
        server=args.server,
        token=args.token,
    )
    print(result)
    if result == "offline":
        print(offline_line(), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
