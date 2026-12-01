"""Keyless free providers: no account, no key, public rate limits.

    esmatlas_fold(sequence)  -> PDB text   https://api.esmatlas.com/foldSequence/v1/pdb/
    colabfold_msa(sequence)  -> {file: text} from https://api.colabfold.com (public MSA server)

Both answered on 27 Nov 2026 with ubiquitin (76 residues). They are shared public
services: expect throttling and outages, keep inputs short, and do not send anything
confidential (the ColabFold server stores queries for a while). docs/providers.md has the
full list, including the providers that need a signup.
"""

from __future__ import annotations

import io
import json
import re
import tarfile
import time
import urllib.error
import urllib.request
import uuid

ESM_URL = "https://api.esmatlas.com/foldSequence/v1/pdb/"
COLABFOLD = "https://api.colabfold.com"
ESM_MAX_RESIDUES = 400  # the Atlas endpoint documents a ~400 residue limit
_AA = re.compile(r"^[ACDEFGHIKLMNPQRSTVWY]+$")


class FreeProviderError(RuntimeError):
    pass


def _check(sequence: str, limit: int | None = None) -> str:
    seq = "".join(sequence.split()).upper()
    if not _AA.match(seq):
        raise FreeProviderError("sequence must be the 20 standard amino acids, one letter each")
    if limit and len(seq) > limit:
        raise FreeProviderError(f"sequence has {len(seq)} residues; this service takes at most {limit}")
    return seq


def _open(req: urllib.request.Request, timeout: int):
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise FreeProviderError(f"{req.full_url} -> HTTP {exc.code}: {exc.read().decode(errors='replace')[:300]}") from exc
    except urllib.error.URLError as exc:
        raise FreeProviderError(f"{req.full_url} failed: {exc.reason}") from exc


def esmatlas_fold(sequence: str, timeout: int = 120) -> str:
    """ESMFold v1 structure as PDB text (pLDDT in the B-factor column)."""
    seq = _check(sequence, ESM_MAX_RESIDUES)
    req = urllib.request.Request(ESM_URL, data=seq.encode(), method="POST")
    with _open(req, timeout) as response:
        text = response.read().decode()
    if "ATOM" not in text:
        raise FreeProviderError("ESM Atlas returned no structure: " + text[:200])
    return text


def _multipart(fields: dict[str, tuple[str | None, str]]) -> tuple[bytes, str]:
    """fields: name -> (filename or None, text). The ColabFold server wants `q` as a file part."""
    boundary = uuid.uuid4().hex
    out = io.BytesIO()
    for name, (filename, value) in fields.items():
        out.write(f"--{boundary}\r\n".encode())
        disp = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
        out.write(f"Content-Disposition: {disp}\r\n\r\n{value}\r\n".encode())
    out.write(f"--{boundary}--\r\n".encode())
    return out.getvalue(), f"multipart/form-data; boundary={boundary}"


def colabfold_msa(sequence: str, *, env_db: bool = True, wait_s: int = 300) -> dict[str, str]:
    """Run the public ColabFold MSA server. Returns the tar contents, e.g. {"uniref.a3m": ...}."""
    seq = _check(sequence)
    body, ctype = _multipart({"q": ("q.fa", f">q\n{seq}\n"), "mode": (None, "env" if env_db else "all")})
    req = urllib.request.Request(f"{COLABFOLD}/ticket/msa", data=body, headers={"Content-Type": ctype}, method="POST")
    with _open(req, 60) as response:
        ticket = json.loads(response.read().decode())
    ticket_id = ticket.get("id")
    status = ticket.get("status")
    if not ticket_id:
        raise FreeProviderError(f"ColabFold returned no ticket: {ticket}")
    deadline = time.time() + wait_s
    while status not in ("COMPLETE",):
        if status in ("ERROR", "UNKNOWN") or time.time() > deadline:
            raise FreeProviderError(f"ColabFold MSA ended as {status!r} (ticket {ticket_id})")
        time.sleep(4)
        with _open(urllib.request.Request(f"{COLABFOLD}/ticket/{ticket_id}"), 30) as response:
            status = json.loads(response.read().decode()).get("status")
    with _open(urllib.request.Request(f"{COLABFOLD}/result/download/{ticket_id}"), 120) as response:
        archive = response.read()
    files: dict[str, str] = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for member in tar.getmembers():
            if member.isfile() and member.size < 50 * 1024 * 1024 and "/" not in member.name.strip("./"):
                files[member.name] = tar.extractfile(member).read().decode(errors="replace")  # type: ignore[union-attr]
    if not files:
        raise FreeProviderError("ColabFold archive was empty")
    return files
