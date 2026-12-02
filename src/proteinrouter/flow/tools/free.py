"""Flow tools: free, keyless public services (ESM Atlas ESMFold, ColabFold MSA server).

No account, no key, no SLA. These are shared public services: they throttle and go down,
and the ColabFold server stores queries, so send only public or generic sequences.
HTTP is done here (not through proteinrouter.free_providers) so the handlers can retry on
429/5xx with backoff, stop when the run is cancelled, and refuse redirects to other hosts.
"""

from __future__ import annotations

import io
import json
import re
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable

from proteinrouter.flow.catalog import Ctx, P, Result, StepError, Tool

ESM_URL = "https://api.esmatlas.com/foldSequence/v1/pdb/"
COLABFOLD_URL = "https://api.colabfold.com"
ESM_MAX_RESIDUES = 400
MSA_MAX_RESIDUES = 1500
MAX_DOWNLOAD = 64 * 1024 * 1024
A3M_INLINE_BYTES = 512 * 1024  # `a3m` is put in data only when the alignment is at most this big
RETRY_STATUS = {429, 500, 502, 503, 504}
_AA = re.compile(r"^[ACDEFGHIKLMNPQRSTVWY]+$")


# ------------------------------------------------------------------ HTTP layer


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects only within the original host; anything else is an error."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            raise urllib.error.HTTPError(req.full_url, code, "redirect to another host refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SameHostRedirect)


def _sleep(seconds: float, ctx: Ctx) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if ctx.cancelled():
            raise StepError("cancelled")
        time.sleep(min(0.25, max(0.0, end - time.monotonic())))


def _http(
    ctx: Ctx,
    what: str,
    url: str,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 60,
    deadline: float,
    retries: int = 4,
) -> bytes:
    """One request with retries on 429/5xx/network errors (backoff 2, 4, 8, 16 s, Retry-After honoured)."""
    attempt = 0
    while True:
        if ctx.cancelled():
            raise StepError("cancelled")
        left = deadline - time.monotonic()
        if left <= 0:
            raise StepError(f"{what} timed out")
        req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data is not None else "GET")
        problem = ""
        wait = min(2.0 * 2**attempt, 30.0)
        try:
            with _OPENER.open(req, timeout=min(timeout, max(left, 1.0))) as response:
                body = response.read(MAX_DOWNLOAD + 1)
            if len(body) > MAX_DOWNLOAD:
                raise StepError(f"{what} response is larger than {MAX_DOWNLOAD // (1024 * 1024)} MB")
            return body
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(300).decode(errors="replace")
            except Exception:  # noqa: BLE001 - the body is only for the message
                pass
            if exc.code not in RETRY_STATUS:
                raise StepError(f"{what} failed: HTTP {exc.code} {detail.strip()[:200]}".strip()) from None
            problem = f"HTTP {exc.code}"
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            if retry_after and retry_after.isdigit():
                wait = min(float(retry_after), 60.0)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            problem = f"{type(reason).__name__}: {reason}"[:120]
        attempt += 1
        if attempt > retries:
            raise StepError(f"{what} failed after {retries + 1} attempts ({problem}); the public service may be down or throttling, try again later")
        ctx.log(f"{what}: {problem}, retry {attempt}/{retries} in {wait:.0f}s")
        if time.monotonic() + wait >= deadline:
            raise StepError(f"{what} timed out ({problem})")
        _sleep(wait, ctx)


def _sequence(args: dict, limit: int, service: str) -> str:
    seq = "".join(str(args["sequence"]).split()).upper()
    if not seq or not _AA.match(seq):
        raise StepError("sequence must be the 20 standard amino acids, one letter each (no X, U, gaps or FASTA header)")
    if len(seq) > limit:
        raise StepError(f"sequence has {len(seq)} residues; {service} takes at most {limit}. Fold a domain or use a hosted model (nvidia.boltz2) for longer chains")
    return seq


def _timeout(args: dict, default: float, maximum: float) -> float:
    try:
        value = float(args.get("timeout_s", default))
    except (TypeError, ValueError):
        raise StepError("timeout_s must be a number") from None
    if value <= 0:
        raise StepError("timeout_s must be positive")
    return min(value, maximum)


# ------------------------------------------------------------------ ESMFold


def _mean_plddt(pdb: str) -> float | None:
    """Mean C-alpha B-factor, scaled to 0..1 (the Atlas writes 0..1, some tools 0..100)."""
    values = []
    for line in pdb.splitlines():
        if line.startswith("ATOM") and line[12:16].strip() == "CA":
            try:
                values.append(float(line[60:66]))
            except ValueError:
                continue
    if not values:
        return None
    mean = sum(values) / len(values)
    if max(values) > 1.5:
        mean /= 100.0
    return round(min(max(mean, 0.0), 1.0), 4)


def _esmatlas_fold(args: dict, ctx: Ctx) -> Result:
    seq = _sequence(args, ESM_MAX_RESIDUES, "the ESM Atlas endpoint")
    timeout = _timeout(args, 120, 600)
    started = time.monotonic()
    ctx.log(f"ESMFold: submitting {len(seq)} residues to the public ESM Atlas")
    body = _http(
        ctx, "ESM Atlas", ESM_URL, data=seq.encode(), headers={"Content-Type": "text/plain"},
        timeout=timeout, deadline=started + timeout,
    )
    pdb = body.decode(errors="replace")
    if "ATOM" not in pdb:
        raise StepError("ESM Atlas returned no structure: " + pdb.strip()[:200])
    residues = {line[21:27] for line in pdb.splitlines() if line.startswith("ATOM")}
    if len(residues) != len(seq):
        raise StepError(f"ESM Atlas returned {len(residues)} residues for a {len(seq)} residue input")
    plddt = _mean_plddt(pdb)
    elapsed = round(time.monotonic() - started, 1)
    ctx.log(f"ESMFold: done in {elapsed}s, mean pLDDT {plddt}")
    return Result(
        {
            "structure_file": ctx.rel("model_0.pdb"),
            "structure_format": "pdb",
            "plddt": plddt,
            "ptm": None,
            "length": len(seq),
            "elapsed_s": elapsed,
        },
        {"model_0.pdb": pdb},
    )


# ------------------------------------------------------------------ ColabFold MSA


def _multipart(fields: dict[str, tuple[str | None, str]]) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    out = io.BytesIO()
    for name, (filename, value) in fields.items():
        out.write(f"--{boundary}\r\n".encode())
        disp = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
        out.write(f"Content-Disposition: {disp}\r\n\r\n{value}\r\n".encode())
    out.write(f"--{boundary}--\r\n".encode())
    return out.getvalue(), f"multipart/form-data; boundary={boundary}"


def _json(raw: bytes, what: str) -> dict:
    try:
        value = json.loads(raw.decode())
    except ValueError:
        raise StepError(f"{what} returned something that is not JSON: {raw[:120]!r}") from None
    if not isinstance(value, dict):
        raise StepError(f"{what} returned an unexpected answer")
    return value


def _a3m_records(text: str) -> list[tuple[str, str]]:
    records: list[tuple[str, list[str]]] = []
    for line in text.replace("\x00", "").splitlines():
        if line.startswith(">"):
            records.append((line, []))
        elif records and line.strip():
            records[-1][1].append(line.strip())
    return [(head, "".join(parts)) for head, parts in records]


def _untar(archive: bytes) -> dict[str, str]:
    files: dict[str, str] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
            for member in tar.getmembers():
                name = member.name.strip("./")
                if member.isfile() and "/" not in name and member.size < MAX_DOWNLOAD:
                    files[name] = tar.extractfile(member).read().decode(errors="replace")  # type: ignore[union-attr]
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise StepError(f"ColabFold result was not a readable archive ({type(exc).__name__})") from None
    return files


def _colabfold_msa(args: dict, ctx: Ctx) -> Result:
    seq = _sequence(args, MSA_MAX_RESIDUES, "the ColabFold MSA server")
    timeout = _timeout(args, 300, 900)
    max_depth = int(args.get("max_depth", 1024))
    if max_depth < 1:
        raise StepError("max_depth must be at least 1")
    env = bool(args.get("environmental", False))
    started = time.monotonic()
    deadline = started + timeout
    body, ctype = _multipart({"q": ("q.fa", f">query\n{seq}\n"), "mode": (None, "env" if env else "all")})
    ctx.log(f"ColabFold: submitting {len(seq)} residues to the public MSA server")
    ticket = _json(
        _http(ctx, "ColabFold submit", f"{COLABFOLD_URL}/ticket/msa", data=body, headers={"Content-Type": ctype}, timeout=60, deadline=deadline),
        "ColabFold submit",
    )
    ticket_id = ticket.get("id")
    status = ticket.get("status")
    if not isinstance(ticket_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{4,128}", ticket_id):
        raise StepError(f"ColabFold returned no usable ticket (status {status!r})")
    ctx.log(f"ColabFold: ticket {ticket_id[:8]}... {status}")
    last, last_log = status, time.monotonic()
    while status != "COMPLETE":
        if status in ("ERROR", "UNKNOWN"):
            raise StepError(f"ColabFold MSA ended as {status} (ticket {ticket_id})")
        if time.monotonic() >= deadline:
            raise StepError(f"ColabFold MSA still {status} after {timeout:.0f}s (ticket {ticket_id}); raise timeout_s or retry later")
        _sleep(2.0 if status in ("PENDING", "RUNNING", "RATELIMIT", None) else 4.0, ctx)
        info = _json(_http(ctx, "ColabFold poll", f"{COLABFOLD_URL}/ticket/{ticket_id}", timeout=30, deadline=deadline), "ColabFold poll")
        status = info.get("status")
        if status != last or time.monotonic() - last_log > 60:
            ctx.log(f"ColabFold: {status}")
            last, last_log = status, time.monotonic()
    archive = _http(ctx, "ColabFold download", f"{COLABFOLD_URL}/result/download/{ticket_id}", timeout=120, deadline=max(deadline, time.monotonic() + 60))
    files = _untar(archive)
    uniref = files.get("uniref.a3m")
    if not uniref:
        raise StepError("ColabFold archive had no uniref.a3m (files: " + ", ".join(sorted(files)) + ")")
    records = _a3m_records(uniref)
    if env:
        extra = next((t for n, t in files.items() if n.endswith(".a3m") and n != "uniref.a3m"), "")
        seen = {r[1] for r in records}
        records += [r for r in _a3m_records(extra)[1:] if r[1] not in seen]
    if not records or records[0][1].upper() != seq:
        raise StepError("ColabFold alignment does not start with the query sequence")
    full_depth = len(records)
    kept = records[:max_depth]
    a3m = "".join(f"{head}\n{body}\n" for head, body in kept)
    elapsed = round(time.monotonic() - started, 1)
    ctx.log(f"ColabFold: done in {elapsed}s, {full_depth} sequences, keeping {len(kept)}")
    data: dict[str, Any] = {
        "a3m_file": ctx.rel("msa.a3m"),
        "depth": len(kept),
        "full_depth": full_depth,
        "database": "colabfold_uniref30+envdb" if env else "colabfold_uniref30",
        "job_id": ticket_id,
        "provider_state": "COMPLETE",
        "elapsed_s": elapsed,
    }
    if len(a3m.encode()) <= A3M_INLINE_BYTES:
        data["a3m"] = a3m
    else:
        data["a3m"] = None
        ctx.log(f"ColabFold: alignment is {len(a3m) // 1024} KB, left out of `a3m`; lower max_depth to chain it into nvidia.boltz2")
    return Result(data, {"msa.a3m": a3m})


# ------------------------------------------------------------------ catalog


TOOLS: list[Tool] = [
    Tool(
        "free.esmatlas_fold",
        "ESMFold v1 single-sequence structure from the keyless public ESM Atlas API. Fast (1 to 5 s), no MSA, no key. Up to 400 residues. Returns a PDB.",
        "ok",
        (
            P("sequence", "string", "protein sequence, 20 standard amino acids, at most 400 residues", required=True),
            P("timeout_s", "number", "wall-clock limit for the call, seconds", default=120, maximum=600),
        ),
        {
            "structure_file": "run-relative path of the PDB; pass it to any `structure` argument",
            "structure_format": "\"pdb\"",
            "plddt": "mean C-alpha pLDDT, 0 to 1",
            "ptm": "always null (the public endpoint does not report pTM)",
            "length": "residues folded",
            "elapsed_s": "wall time of the call",
        },
        handler=_esmatlas_fold,
        timeout_s=660,
        note="Shared public service, no SLA, may throttle or be down. Send only public or generic sequences. Single-sequence prediction: weaker on designed binders and orphan proteins than MSA-based models.",
    ),
    Tool(
        "free.colabfold_msa",
        "ColabFold MSA from the keyless public ColabFold server (MMseqs2, UniRef30). Returns an A3M like nvidia.msa_search, so `msas` chains into nvidia.boltz2.",
        "ok",
        (
            P("sequence", "string", "protein sequence, 20 standard amino acids, at most 1500 residues", required=True),
            P("max_depth", "integer", "keep the query plus this many best-ordered hits (the server returns thousands)", default=1024, maximum=16384),
            P("environmental", "boolean", "also search the environmental database (slower, deeper)", default=False),
            P("timeout_s", "number", "wall-clock limit for the whole job, seconds", default=300, maximum=900),
        ),
        {
            "a3m": "alignment text, or null when over 512 KB (lower max_depth); pass as `msas` {\"A\": ...} to nvidia.boltz2",
            "a3m_file": "run-relative path of the A3M artifact (always written)",
            "depth": "sequences kept, query included",
            "full_depth": "sequences the server returned",
            "database": "database used",
            "job_id": "ColabFold ticket id",
            "provider_state": "last state the server reported",
            "elapsed_s": "wall time of the job",
        },
        handler=_colabfold_msa,
        timeout_s=960,
        note="Shared public service, no SLA, stores queries for a while: send only public or generic sequences. Seconds when the query is cached, about 30 s cold, minutes when busy.",
    ),
]
