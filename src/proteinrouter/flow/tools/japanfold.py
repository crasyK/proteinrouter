"""JapanFold tools: fold, embed and four binder-design protocols (hosted, billed per processor hour).

Every call is an async job: POST /v1/jobs, poll GET /v1/jobs/{id}?wait=N, read
GET /v1/jobs/{id}/results, download artifacts. `run_job` does that once for all
tools. Cost is cents per call (US$0.26 per processor hour); the spec's budget cap
is the only spend control, so there is no per-step approval.

Request formats were read from GET /v1/models, https://japanfold.aiand.com/skill.md
and checked by real jobs (see docs/resources.md).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from typing import Any, Callable

from proteinrouter import japanfold
from proteinrouter.flow.catalog import Ctx, P, Result, StepError, Tool, load_structure

# ------------------------------------------------------------------ transport

POLL_S = 15  # server-side hold per poll; also how fast a cancel is noticed
MAX_RUN_S = 3300  # a little over the provider's own 2700 s design runtime limit
MAX_SUBMIT_TRIES = 40  # 429/503 backoff attempts (about 20 minutes at the 30 s cap)
MAX_FILE_BYTES = 60_000_000
SLOTS = int(os.environ.get("JAPANFOLD_CONCURRENCY", "2"))  # the account is held on two jobs at a time
_slots = threading.BoundedSemaphore(max(1, SLOTS))
_TERMINAL = ("succeeded", "failed", "canceled", "cancelled")


class _NetError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D401 - urllib hook
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _http(method: str, path: str, body: Any = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    """One HTTP call. Returns (status, lowercase headers, body) for any status; raises _NetError on a network failure.

    Tests replace this function. The key is read here and never leaves this function.
    """
    try:
        key = japanfold._key()
    except japanfold.JapanFoldError as exc:
        raise StepError(str(exc)) from None
    hdrs = {"Authorization": f"Bearer {key}", "Accept": "application/json", "X-JapanFold-Client": "proteinrouter-flow"}
    hdrs.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    url = japanfold.BASE + path
    for _ in range(4):  # follow a redirect by hand so the key is not sent to another host
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with _opener.open(req, timeout=90) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read(MAX_FILE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            out = {k.lower(): v for k, v in exc.headers.items()}
            if exc.code in (301, 302, 303, 307, 308) and out.get("location"):
                url = urllib.parse.urljoin(url, out["location"])
                data = None
                method = "GET"
                if urllib.parse.urlparse(url).netloc != urllib.parse.urlparse(japanfold.BASE).netloc:
                    hdrs.pop("Authorization", None)
                continue
            return exc.code, out, exc.read(200_000)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise _NetError(str(getattr(exc, "reason", exc))) from None
    raise _NetError("too many redirects")


def _json(payload: bytes) -> Any:
    try:
        return json.loads(payload.decode() or "null")
    except ValueError:
        return None


def _problem(status: int, payload: bytes) -> str:
    data = _json(payload)
    if isinstance(data, dict):
        text = data.get("detail") or data.get("title") or data
        if isinstance(text, str) and text.startswith("{"):
            inner = _json(text.encode())
            if isinstance(inner, dict):
                text = inner.get("detail") or text
        return str(text)[:400]
    return payload.decode(errors="replace")[:200] or f"HTTP {status}"


def _nap(ctx: Ctx, seconds: float) -> None:
    """Sleep in one-second slices so a cancel is noticed."""
    left = float(seconds)
    while True:
        if ctx.cancelled():
            raise StepError("cancelled")
        if left <= 0:
            return
        step = min(1.0, left)
        time.sleep(step)
        left -= step


@dataclass
class Outcome:
    job_id: str
    job: dict
    results: dict
    billed_usd: float | None
    billable_s: float | None
    seconds: int
    artifacts: dict[str, bytes] = field(default_factory=dict)

    def fetch(self, path: str) -> bytes:
        if path not in self.artifacts:
            # Accept */*: with Accept: application/json the endpoint returns a signed-URL envelope instead of the file
            status, _, payload = _http("GET", f"/v1/jobs/{self.job_id}/artifacts/{urllib.parse.quote(path, safe='/')}", headers={"Accept": "*/*"})
            if status != 200:
                raise StepError(f"JapanFold artifact {path} could not be downloaded (HTTP {status}): {_problem(status, payload)}")
            if len(payload) > MAX_FILE_BYTES:
                raise StepError(f"JapanFold artifact {path} is larger than {MAX_FILE_BYTES // 1_000_000} MB")
            self.artifacts[path] = payload
        return self.artifacts[path]

    def text(self, path: str) -> str:
        return self.fetch(path).decode("utf-8", errors="replace")


def _cancel_job(job_id: str, ctx: Ctx) -> None:
    try:
        _http("POST", f"/v1/jobs/{job_id}/cancel")
        ctx.log(f"cancelled JapanFold job {job_id}")
    except Exception:  # best effort
        pass


def _submit(body: dict, ctx: Ctx) -> dict:
    key = "jf-" + hashlib.sha256((ctx.idempotency_key + json.dumps(body, sort_keys=True)).encode()).hexdigest()[:40]
    net_failures = 0
    for attempt in range(MAX_SUBMIT_TRIES):
        if ctx.cancelled():
            raise StepError("cancelled")
        try:
            status, hdrs, payload = _http("POST", "/v1/jobs", body, {"Idempotency-Key": key})
        except _NetError as exc:  # same key: a retry returns the first job instead of a second one
            net_failures += 1
            if net_failures > 4:
                raise StepError(f"JapanFold unreachable: {exc}") from None
            _nap(ctx, 3 * net_failures)
            continue
        if status in (200, 201, 202):
            job = _json(payload)
            if not isinstance(job, dict) or not job.get("id"):
                raise StepError("JapanFold accepted the job but returned no id")
            return job
        if status in (429, 503):  # account at its concurrency limit, queue too busy, or no chip serves the model yet
            wait = min(30, max(2, int(hdrs.get("retry-after", "0") or 0) or min(30, 3 * (attempt + 1))))
            ctx.log(f"JapanFold busy (HTTP {status}: {_problem(status, payload)[:120]}); retrying in {wait}s")
            _nap(ctx, wait)
            continue
        if status == 402:
            raise StepError(f"JapanFold balance is spent: {_problem(status, payload)}")
        if status == 401:
            raise StepError("JapanFold rejected the API key (401)")
        raise StepError(f"JapanFold refused the job (HTTP {status}): {_problem(status, payload)}")
    raise StepError("JapanFold stayed busy (429/503) for too long; try again later")


def run_job(model: str, job_input: Any, params: dict, ctx: Ctx, name: str) -> Outcome:
    """Submit one job, wait for it, return the finished job, its results and billing.

    Holds one of two local slots for the whole job, so a map step with concurrency 4 does
    not trip the account's two-jobs limit; a 429/503 at submit is also retried politely.
    """
    while not _slots.acquire(timeout=1):
        if ctx.cancelled():
            raise StepError("cancelled")
    job_id = None
    cancel_sent = False
    try:
        body = {"model": model, "input": job_input, "name": name}
        if params:
            body["params"] = params
        job = _submit(body, ctx)
        job_id = str(job["id"])
        ctx.log(f"submitted JapanFold job {job_id} ({model})")
        started = time.monotonic()
        last_state, last_log, net_failures = None, started, 0
        state = job
        while state.get("status") not in _TERMINAL:
            if ctx.cancelled():
                _cancel_job(job_id, ctx)
                cancel_sent = True
                raise StepError("cancelled")
            if time.monotonic() - started > MAX_RUN_S:
                _cancel_job(job_id, ctx)
                raise StepError(f"JapanFold job {job_id} ran longer than {MAX_RUN_S // 60} minutes; cancelled it")
            polled = time.monotonic()
            try:
                status, hdrs, payload = _http("GET", f"/v1/jobs/{job_id}?wait={POLL_S}", headers={"Prefer": f"wait={POLL_S}"})
            except _NetError as exc:
                net_failures += 1
                if net_failures > 6:
                    raise StepError(f"JapanFold unreachable while waiting for job {job_id}: {exc}") from None
                _nap(ctx, 5)
                continue
            if status >= 500 or status == 429:
                net_failures += 1
                if net_failures > 6:
                    raise StepError(f"JapanFold error while waiting for job {job_id} (HTTP {status})")
                _nap(ctx, 5)
                continue
            if status != 200:
                raise StepError(f"JapanFold job {job_id} could not be read (HTTP {status}): {_problem(status, payload)}")
            net_failures = 0
            state = _json(payload) or {}
            now = time.monotonic()
            shown = state.get("stage") or state.get("status")
            queue = state.get("queue") or {}
            if shown != last_state or now - last_log >= 60:
                extra = f", queue reason {queue['reason']}, {queue.get('accounts_ahead', 0)} accounts ahead" if queue.get("reason") else ""
                ctx.log(f"JapanFold job {job_id}: {state.get('status')}{' / ' + str(state['stage']) if state.get('stage') else ''}{extra}, {int(now - started)}s")
                last_state, last_log = shown, now
            if state.get("status") in _TERMINAL:
                break
            if state.get("wait_refused") or hdrs.get("retry-after"):
                _nap(ctx, min(POLL_S, max(1, int(hdrs.get("retry-after", "5") or 5))))
            else:  # `?wait=` can return at once for a job that is still waiting: pace the loop ourselves
                _nap(ctx, POLL_S - (time.monotonic() - polled))
        seconds = int(time.monotonic() - started)
        final = state.get("status")
        if final == "failed":
            raise StepError(f"JapanFold job {job_id} failed: {state.get('error') or 'no reason given'}")
        if final in ("canceled", "cancelled"):
            raise StepError(f"JapanFold job {job_id} was cancelled on the provider side")
        status, _, payload = _http("GET", f"/v1/jobs/{job_id}/results")
        results = _json(payload)
        if status != 200 or not isinstance(results, dict):
            raise StepError(f"JapanFold job {job_id} succeeded but its results could not be read (HTTP {status}): {_problem(status, payload)}")
        billed = billable = None
        try:
            ustatus, _, upayload = _http("GET", f"/v1/jobs/{job_id}/usage")
            usage = _json(upayload) if ustatus == 200 else None
            if isinstance(usage, dict):
                billed = usage.get("amount")
                billable = usage.get("billable_s")
        except Exception:  # billing detail is informational
            pass
        if state.get("partial"):
            ctx.log(f"JapanFold job {job_id} delivered part of the request: {state['partial']}")
        if state.get("warnings"):
            ctx.log(f"JapanFold warnings: {str(state['warnings'])[:300]}")
        ctx.log(f"JapanFold job {job_id} succeeded in {seconds}s" + (f", billed ${billed}" if billed is not None else ""))
        return Outcome(job_id, state, results, billed, billable, seconds)
    except BaseException:
        if job_id and ctx.cancelled() and not cancel_sent:
            _cancel_job(job_id, ctx)
        raise
    finally:
        _slots.release()


# ------------------------------------------------------------------ small parsers

_AA3 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C", "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P", "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M",
}


def chain_sequences(text: str) -> dict[str, str]:
    """Chain id -> one-letter sequence from the CA atoms of a PDB or mmCIF text."""
    chains: dict[str, dict[Any, str]] = {}
    if "_atom_site." in text:
        cols: list[str] = []
        started = False
        for line in text.splitlines():
            if line.startswith("_atom_site."):
                cols.append(line.split()[0])
                continue
            if not cols:
                continue
            if line.startswith(("ATOM", "HETATM")):
                started = True
                if not line.startswith("ATOM"):
                    continue
                parts = line.split()
                if len(parts) < len(cols):
                    continue
                row = dict(zip(cols, parts))
                if row.get("_atom_site.label_atom_id") != "CA":
                    continue
                chain = row.get("_atom_site.auth_asym_id") or row.get("_atom_site.label_asym_id", "A")
                seq_id = row.get("_atom_site.auth_seq_id") or row.get("_atom_site.label_seq_id")
                key = (seq_id, row.get("_atom_site.pdbx_PDB_ins_code"))
                chains.setdefault(chain, {}).setdefault(key, _AA3.get(row.get("_atom_site.label_comp_id", ""), "X"))
            elif started and line.startswith(("#", "loop_", "_")):
                break
    else:
        for line in text.splitlines():
            if line.startswith("ATOM") and line[12:16].strip() == "CA":
                key = (line[22:26].strip(), line[26:27].strip())
                chains.setdefault(line[21], {}).setdefault(key, _AA3.get(line[17:20].strip(), "X"))
    return {c: "".join(res.values()) for c, res in chains.items()}


def is_mmcif(text: str) -> bool:
    return "_atom_site." in text and "loop_" in text


def _read_npy(data: bytes) -> list[float]:
    if data[:6] != b"\x93NUMPY":
        raise StepError("embedding file is not a numpy array")
    major = data[6]
    hlen, off = (struct.unpack("<H", data[8:10])[0], 10) if major == 1 else (struct.unpack("<I", data[8:12])[0], 12)
    header = data[off : off + hlen].decode("latin1")
    m = re.search(r"'descr':\s*'([<>|=]?)([fiu])(\d)'", header)
    if not m:
        raise StepError(f"unsupported embedding dtype in header {header[:80]!r}")
    order = ">" if m.group(1) == ">" else "<"
    kind, size = m.group(2), int(m.group(3))
    fmt = {("f", 2): "e", ("f", 4): "f", ("f", 8): "d", ("i", 4): "i", ("i", 8): "q"}.get((kind, size))
    if not fmt:
        raise StepError(f"unsupported embedding dtype {kind}{size}")
    body = data[off + hlen :]
    n = len(body) // size
    return list(struct.unpack(f"{order}{n}{fmt}", body[: n * size]))


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _unit(value: Any) -> float | None:
    """A confidence on 0..1; models that report 0..100 are divided by 100."""
    number = _num(value)
    if number is None:
        return None
    return round(number / 100 if number > 1.0 else number, 4)


def _positive_int(args: dict, name: str, default: int, maximum: int) -> int:
    try:
        value = int(args.get(name, default))
    except (TypeError, ValueError):
        raise StepError(f"`{name}` must be an integer") from None
    if value < 1:
        raise StepError(f"`{name}` must be at least 1")
    return min(value, maximum)


_SEQ = re.compile(r"^[A-Za-z]+$")
_CHAIN_ID = re.compile(r"^[A-Za-z0-9]{1,5}$")


def _clean_sequence(value: Any, what: str, maximum: int = 1600) -> str:
    seq = re.sub(r"\s+", "", str(value or "")).upper()
    if not seq or not _SEQ.match(seq):
        raise StepError(f"{what} must be a protein sequence in one-letter codes")
    if len(seq) > maximum:
        raise StepError(f"{what} is {len(seq)} residues; the limit here is {maximum}")
    return seq


# ------------------------------------------------------------------ fold


def _pae_path(results: dict) -> str | None:
    """Path of the PAE matrix artifact of a Boltz-2 job run with write_pae, or None.

    Preferred: artifacts of type "pae"; fallback: entries of the top-level `pae` list (dicts or plain
    path strings) that carry a path. With several, the first that mentions model_0 (the best model), else the first.
    """
    found: list[tuple[str, str]] = []  # (path to download, text to look for model_0 in)
    for a in results.get("artifacts") or []:
        if isinstance(a, dict) and a.get("type") == "pae" and a.get("path"):
            found.append((str(a["path"]), f"{a['path']} {a.get('native_path') or ''}"))
    if not found:
        for a in results.get("pae") or []:
            if isinstance(a, str) and a:
                found.append((a, a))
            elif isinstance(a, dict) and a.get("path"):
                found.append((str(a["path"]), f"{a['path']} {a.get('native_path') or ''}"))
    for path, label in found:
        if "model_0" in label:
            return path
    return found[0][0] if found else None


def _fold(args: dict, ctx: Ctx) -> Result:
    model = str(args.get("model", "esmfold2"))
    write_pae = bool(args.get("write_pae", False))
    if write_pae and model != "boltz2":
        raise StepError("write_pae needs model boltz2")
    chains_arg, sequence = args.get("chains"), args.get("sequence")
    if bool(chains_arg) == bool(sequence):
        raise StepError("give exactly one of `sequence` (one chain) or `chains` (an object of chain id to sequence)")
    if sequence:
        chains = {"A": _clean_sequence(sequence, "`sequence`")}
        job_input: Any = chains["A"]
    else:
        if not isinstance(chains_arg, dict) or not 1 <= len(chains_arg) <= 8:
            raise StepError("`chains` must be an object like {\"A\": \"SEQUENCE\", \"B\": \"SEQUENCE\"} with 1 to 8 chains")
        chains = {}
        for cid, seq in chains_arg.items():
            if not _CHAIN_ID.match(str(cid)):
                raise StepError(f"chain id {cid!r} must be 1 to 5 letters or digits")
            chains[str(cid)] = _clean_sequence(seq, f"chain {cid}")
        job_input = "sequences:\n" + "".join(f"  - protein: {{id: {cid}, sequence: {seq}}}\n" for cid, seq in chains.items())
    if sum(map(len, chains.values())) > 1500:
        raise StepError("total residues above 1500; JapanFold folds up to 1664 (ESMFold-2) or 1920 (Boltz-2) but this tool caps lower")
    # Boltz-2 gets the strong settings of nvidia.boltz2 (5 samples, 10 recycling) unless the caller says otherwise.
    # ESMFold-2 keeps its old request (1 sample, the model's own 10 recycling steps), so the declared defaults are
    # left unset and resolved here, per model.
    boltz = model == "boltz2"
    params: dict[str, Any] = {
        "use_msa_server": bool(args.get("use_msa", True)),
        "diffusion_samples": _positive_int(args, "diffusion_samples", 5 if boltz else 1, 5),
        "seed": int(args.get("seed", 0)),
    }
    if args.get("recycling_steps") is not None:  # documented 1-10
        params["recycling_steps"] = _positive_int(args, "recycling_steps", 10, 10)
    elif boltz:
        params["recycling_steps"] = 10  # the model's own Boltz-2 default is 3, which is weak
    if write_pae:
        params["write_pae"] = True
    out = run_job(model, job_input, params, ctx, "flow-fold")
    rows = out.results.get("rows") or []
    ok_rows = [r for r in rows if r.get("status", "ok") == "ok"]
    if not ok_rows:
        raise StepError(f"JapanFold fold job {out.job_id} returned no scored structure: {json.dumps(rows)[:300]}")
    row = ok_rows[0]
    structures = out.results.get("structures") or {}
    paths = structures.get(row.get("id")) or next(iter(structures.values()), [])
    if not paths:
        paths = [a["path"] for a in out.results.get("artifacts", []) if a.get("type") == "structure"]
    if not paths:
        raise StepError(f"JapanFold fold job {out.job_id} returned no structure file")
    files: dict[str, str | bytes] = {f"model_{i}.cif": out.text(p) for i, p in enumerate(paths[:5])}
    if write_pae:
        pae_path = _pae_path(out.results)
        if pae_path is None:
            types = sorted({str(a.get("type")) for a in out.results.get("artifacts") or [] if isinstance(a, dict)})
            raise StepError(f"JapanFold fold job {out.job_id} returned no PAE artifact although write_pae was set; artifact types returned: {', '.join(types) or 'none'}")
        files["pae.npz"] = out.fetch(pae_path)
    multi = len(chains) > 1
    data = {
        "structure_file": ctx.rel("model_0.cif"),
        "structure_format": "mmcif",
        "ptm": _unit(row.get("ptm")),
        "iptm": _unit(row.get("iptm")) if multi else None,
        "plddt": _unit(row.get("plddt", row.get("complex_plddt"))),
        "confidence": _unit(row.get("confidence_score")),
        "n_structures": sum(1 for n in files if n.startswith("model_")),
        "n_chains": len(chains),
        "pae_file": ctx.rel("pae.npz") if write_pae else None,
        "model": model,
        "job_id": out.job_id,
        "provider_state": out.job.get("status"),
        "billed_usd": out.billed_usd,
        "seconds": out.seconds,
    }
    if multi and isinstance(row.get("pair_chains_iptm"), dict):
        data["pair_chains_iptm"] = row["pair_chains_iptm"]
    return Result(data, files)


# ------------------------------------------------------------------ embed


def _embed(args: dict, ctx: Ctx) -> Result:
    model = str(args.get("model", "esmc-600m"))
    if args.get("sequences") and args.get("sequence"):
        raise StepError("give `sequence` or `sequences`, not both")
    raw = args.get("sequences") or ([args["sequence"]] if args.get("sequence") else None)
    if not isinstance(raw, list) or not 1 <= len(raw) <= 32:
        raise StepError("give `sequence` (one) or `sequences` (a list of 1 to 32)")
    seqs = [_clean_sequence(s, f"sequence {i + 1}", 2000) for i, s in enumerate(raw)]
    params = {"pool": str(args.get("pool", "mean")), "format": "npz"}
    out = run_job(model, [{"id": f"s{i}", "sequence": s} for i, s in enumerate(seqs)], params, ctx, "flow-embed")
    rows = out.results.get("sequences") or []
    if len(rows) != len(seqs):
        raise StepError(f"JapanFold embed job {out.job_id} returned {len(rows)} embeddings for {len(seqs)} sequences")
    order = {r["id"]: r for r in rows}
    vectors = []
    for i in range(len(seqs)):
        row = order.get(f"s{i}") or rows[i]
        try:
            with zipfile.ZipFile(io.BytesIO(out.fetch(row["file"]))) as zf:
                vectors.append([round(v, 5) for v in _read_npy(zf.read("pooled.npy"))])
        except zipfile.BadZipFile:
            raise StepError(f"embedding file {row['file']} is not a valid archive") from None
        except KeyError:
            raise StepError(f"embedding file {row['file']} has no pooled vector") from None
    dim = len(vectors[0])
    payload = json.dumps({"model": model, "pool": params["pool"], "dim": dim, "ids": [f"s{i}" for i in range(len(seqs))], "vectors": vectors})
    return Result(
        {
            "embeddings_file": ctx.rel("embeddings.json"),
            "dim": dim,
            "count": len(vectors),
            "lengths": [len(s) for s in seqs],
            "model": model,
            "pool": params["pool"],
            "job_id": out.job_id,
            "provider_state": out.job.get("status"),
            "billed_usd": out.billed_usd,
            "seconds": out.seconds,
        },
        {"embeddings.json": payload},
    )


# ------------------------------------------------------------------ design (shared)

_CONTIG = re.compile(r"^[A-Za-z0-9,/\-\s]{1,300}$")
_HOTSPOT = re.compile(r"^[A-Za-z]\d{1,5}$")
_SEGMENT = re.compile(r"^(?:([A-Za-z])(\d+)(?:-(\d+))?|(\d+)(?:-(\d+))?)$")


MAX_TARGET_CHARS = 1_100_000  # JapanFold's own limit for RFD4 (it rejects the job after billing it)
_MAX_TARGET_CHARS_OTHER = 1_000_000  # the other design tools keep the earlier, more careful limit


def _too_big(n: int, limit: int) -> StepError:
    return StepError(
        f"the target structure is {n:,} characters; JapanFold refuses more than {limit:,} (and still bills the rejected job). "
        "Crop the target first with the catalog tool `local.crop_structure` (chain and residue range, writes an mmCIF) "
        "and pass the result as `file:<path>`; an already cropped mmCIF can be passed through `file:` too."
    )


def _target_input(value: Any, ctx: Ctx, *, need_mmcif: bool, max_chars: int = _MAX_TARGET_CHARS_OTHER) -> str:
    """`pdb:ID` and `afdb:ACC` go to JapanFold as ids (it fetches the mmCIF itself); anything else is text.

    The size of an id target cannot be known here (no free download helper in this repo), so it is not checked.
    """
    text = str(value or "").strip()
    if re.fullmatch(r"(?i)pdb:[0-9a-z]{4}", text):
        return "pdb:" + text[4:].upper()
    if re.fullmatch(r"(?i)afdb:[0-9a-z]{6,10}", text):
        return "afdb:" + text[5:].upper()
    body = load_structure(text, ctx)
    if len(body) > max_chars:
        raise _too_big(len(body), max_chars)
    if need_mmcif and not is_mmcif(body):
        raise StepError("this protocol takes mmCIF only; use `pdb:<id>`, an mmCIF `file:` from an earlier step, or pick japanfold.design_rfd3 for PDB text")
    return body


def _contig(args: dict) -> str:
    contig = str(args.get("contig", "")).strip()
    if not contig or not _CONTIG.match(contig):
        raise StepError("`contig` is required, e.g. '60-60, /0, A1-129' (letters, digits, commas, slashes, dashes only)")
    return contig


def _hotspots(value: Any, required: bool) -> str | None:
    if value in (None, "", []):
        if required:
            raise StepError("`hotspots` is required, e.g. [\"A56\", \"A115\"]")
        return None
    items = [h.strip() for h in value.split(",")] if isinstance(value, str) else [str(h).strip() for h in value]
    if not 1 <= len(items) <= 30 or not all(_HOTSPOT.match(h) for h in items):
        raise StepError("`hotspots` must be 1 to 30 residues like A56 (chain letter then number)")
    return ",".join(items)


def split_binder(contig: str, designed_sequence: str, designed_length: int | None = None) -> str | None:
    """Cut the binder out of a design sequence that also carries the kept target residues.

    The sequence follows the contig order. Works when the contig has fixed-length designed
    segments plus at most one range. Returns None when it cannot tell.
    """
    segments = []
    for token in re.split(r"[,\s]+", contig):
        if not token or token.startswith("/"):
            continue
        m = _SEGMENT.match(token)
        if not m:
            return None
        if m.group(1):
            lo = int(m.group(2))
            hi = int(m.group(3)) if m.group(3) else lo
            segments.append(("keep", hi - lo + 1, hi - lo + 1))
        else:
            lo = int(m.group(4))
            hi = int(m.group(5)) if m.group(5) else lo
            segments.append(("design", lo, hi))
    total = designed_length or len(designed_sequence)
    keep = sum(n for kind, n, _ in segments if kind == "keep")
    ranges = [s for s in segments if s[0] == "design" and s[1] != s[2]]
    fixed = sum(s[1] for s in segments if s[0] == "design" and s[1] == s[2])
    if len(ranges) > 1 or total != len(designed_sequence):
        return None
    solved = total - keep - fixed
    pos, parts = 0, []
    for kind, lo, hi in segments:
        n = lo if kind == "keep" else (lo if lo == hi else solved)
        if kind == "design":
            if n < 1:
                return None
            parts.append(designed_sequence[pos : pos + n])
        pos += n
    return "".join(parts) or None


def _binder_from_structure(contig: str, structure_text: str, designed_sequence: str) -> str | None:
    """Read the binder from the design's own structure: the one polymer chain the contig does not keep.

    The raw designed_sequence does not follow contig order (with a kept Zn chain the binder comes last, without one
    it comes first) and a designed linker inside a kept chain looks like binder in a contig split. The structure
    names its chains, so it is the more reliable source. Returns None unless exactly one chain qualifies and its
    residues occur in the raw sequence.
    """
    kept = {m.group(1).upper() for t in re.split(r"[,\s]+", contig) if (m := _SEGMENT.match(t)) and m.group(1)}
    extra = {c: s for c, s in chain_sequences(structure_text).items() if c.upper() not in kept}
    if len(extra) != 1:
        return None
    seq = next(iter(extra.values()))
    return seq if seq and "X" not in seq and seq in designed_sequence else None


def _ranked(designs: list[dict]) -> list[dict]:
    def key(item: tuple[int, dict]):
        i, d = item
        rank = _num(d.get("final_rank"))
        return (0, rank, i) if rank is not None else (1, 0, i)

    return [d for _, d in sorted(enumerate(designs), key=key)]


def _design_result(out: Outcome, ctx: Ctx, tool: str, engine_note: str, extra: Callable[[dict], dict], contig: str | None = None, sequenced: bool = True, model: str = "") -> Result:
    designs = _ranked(out.results.get("designs") or [])
    if not designs:
        raise StepError(f"JapanFold {engine_note} job {out.job_id} returned no designs")
    files: dict[str, str] = {}
    summary, sequences, full_sequences = [], [], []
    for i, d in enumerate(designs):
        path = d.get("structure")
        if not path:
            continue
        name = f"design_{i}.cif"
        files[name] = out.text(path)
        entry = {"rank": i + 1, "id": d.get("id"), "structure_file": ctx.rel(name)}
        full = d.get("designed_sequence")
        if sequenced and full:
            binder = None
            if contig:
                binder = _binder_from_structure(contig, files[name], full) or split_binder(contig, full, d.get("designed_length"))
            else:
                binder = full
            entry["sequence"] = binder or full
            entry["binder_split"] = bool(binder) if contig else None
            sequences.append(entry["sequence"])
            full_sequences.append(full)
        entry.update(extra(d))
        summary.append(entry)
    if not files:
        raise StepError(f"JapanFold {engine_note} job {out.job_id} returned designs without structure files")
    data = {
        "structure_file": summary[0]["structure_file"],
        "structure_format": "mmcif",
        "structure_files": [s["structure_file"] for s in summary],
        "sequences": sequences,
        "count": len(summary),
        "designs": summary,
        "job_id": out.job_id,
        "provider_state": out.job.get("status"),
        "billed_usd": out.billed_usd,
        "seconds": out.seconds,
        "ptm": None,
        "iptm": None,
        "plddt": None,
    }
    if full_sequences:
        data["full_sequences"] = full_sequences
    if out.job.get("partial"):
        data["partial"] = out.job["partial"]
    return Result(data, files)


def _rfd_extra(d: dict) -> dict:
    return {k: d[k] for k in ("motif_rmsd", "num_chains", "chains_expected", "designed_length") if k in d}


# ------------------------------------------------------------------ design: RFD4


def _design_rfd4(args: dict, ctx: Ctx) -> Result:
    contig = _contig(args)
    params: dict[str, Any] = {"contig": contig, "num_designs": _positive_int(args, "num_designs", 4, 8), "seed": int(args.get("seed", 42))}
    hotspots = _hotspots(args.get("hotspots"), required=False)
    if hotspots:
        params["hotspots"] = hotspots
    if args.get("recipe"):
        params["recipe"] = str(args["recipe"])
    target = _target_input(args.get("structure"), ctx, need_mmcif=True, max_chars=MAX_TARGET_CHARS)
    out = run_job("rfd4-binder", target, params, ctx, "flow-rfd4")
    result = _design_result(out, ctx, "rfd4", "RFD4", _rfd_extra, contig=contig)
    result.data["scores"] = [d.get("motif_rmsd") for d in result.data["designs"]][: len(result.data["sequences"])]
    return result


# ------------------------------------------------------------------ design: RFD3


def _design_rfd3(args: dict, ctx: Ctx) -> Result:
    contig = _contig(args)
    params = {"contig": contig, "num_designs": _positive_int(args, "num_designs", 4, 5), "num_timesteps": _positive_int(args, "num_timesteps", 100, 200), "seed": int(args.get("seed", 42))}
    target = _target_input(args.get("structure"), ctx, need_mmcif=False)
    out = run_job("rfd3-binder", target, params, ctx, "flow-rfd3")
    result = _design_result(out, ctx, "rfd3", "RFD3", _rfd_extra, contig=contig)
    result.data["scores"] = [d.get("motif_rmsd") for d in result.data["designs"]][: len(result.data["sequences"])]
    return result


# ------------------------------------------------------------------ design: PXDesign


def _design_pxdesign(args: dict, ctx: Ctx) -> Result:
    chains = str(args.get("chains", "")).replace(" ", "")
    if not re.fullmatch(r"[A-Za-z](,[A-Za-z])*", chains):
        raise StepError("`chains` is required: target chain letters like A or A,B")
    binder_length = _positive_int(args, "binder_length", 80, 200)
    if binder_length < 8:
        raise StepError("`binder_length` must be 8 to 200")
    params = {
        "chains": chains,
        "binder_length": binder_length,
        "hotspots": _hotspots(args.get("hotspots"), required=True),
        "num_designs": _positive_int(args, "num_designs", 4, 8),
        "n_step": _positive_int(args, "n_step", 200, 400),
        "seed": int(args.get("seed", 42)),
    }
    target = _target_input(args.get("structure"), ctx, need_mmcif=False)
    out = run_job("pxdesign-binder", target, params, ctx, "flow-pxdesign")
    result = _design_result(out, ctx, "pxdesign", "PXDesign", lambda d: {k: d[k] for k in ("fit_rmsd", "binder_residues") if k in d}, sequenced=False)
    result.data["fit_rmsd"] = [d.get("fit_rmsd") for d in result.data["designs"]]
    result.data["scores"] = []
    result.data["note"] = "PXDesign returns backbones only (binder residues are GLY, no sequence). Run nvidia.proteinmpnn on a design's structure_file, then refold with japanfold.fold."
    return result


# ------------------------------------------------------------------ design: BoltzGen


def _design_boltzgen(args: dict, ctx: Ctx) -> Result:
    if args.get("target_sequence"):
        target = _clean_sequence(args["target_sequence"], "`target_sequence`", 1000)
    elif args.get("structure"):
        text = load_structure(str(args["structure"]), ctx)
        seqs = chain_sequences(text)
        chain = str(args.get("chain") or "")
        if not chain:
            if len(seqs) != 1:
                raise StepError(f"structure has chains {', '.join(seqs) or 'none'}; set `chain` to pick the target")
            chain = next(iter(seqs))
        if chain not in seqs:
            raise StepError(f"chain {chain} not found; the structure has {', '.join(seqs) or 'no protein chains'}")
        target = _clean_sequence(seqs[chain], f"chain {chain}", 1000)
    else:
        raise StepError("give `target_sequence`, or `structure` plus `chain`")
    lo = _positive_int(args, "binder_length_min", 60, 200)
    hi = _positive_int(args, "binder_length_max", max(lo, 80), 200)
    if hi < lo or lo < 8:
        raise StepError("binder length must satisfy 8 <= binder_length_min <= binder_length_max <= 200")
    binding = str(args.get("binding_residues", "") or "").replace(" ", "")
    entry = f"id: A, sequence: {target}"
    if binding:
        if not re.fullmatch(r"\d+(\.\.\d+)?(,\d+(\.\.\d+)?)*", binding):
            raise StepError("`binding_residues` must look like '45..52' or '12,45..52' (1-based positions on the target sequence)")
        entry += f", binding_types: {{binding: '{binding}'}}"
    spec = f"entities:\n  - protein: {{{entry}}}\n  - protein: {{id: B, sequence: {lo}..{hi}}}\n"
    num = _positive_int(args, "num_designs", 10, 10)
    params: dict[str, Any] = {"num_designs": num, "budget": _positive_int(args, "budget", num, 10), "fast": bool(args.get("fast", False))}
    if args.get("seed") is not None:
        params["seed"] = int(args["seed"])
    out = run_job("protein-anything", spec, params, ctx, "flow-boltzgen")

    def extra(d: dict) -> dict:
        return {
            k: v
            for k, v in {
                "design_to_target_iptm": _num(d.get("design_to_target_iptm")),
                "design_ptm": _num(d.get("design_ptm")),
                "min_design_to_target_pae": _num(d.get("min_design_to_target_pae")),
                "quality_score": _num(d.get("quality_score")),
                "liability_num_violations": _num(d.get("liability_num_violations")),
            }.items()
            if v is not None
        }

    result = _design_result(out, ctx, "boltzgen", "BoltzGen", extra)
    designs = result.data["designs"]
    result.data["scores"] = [d.get("design_to_target_iptm") for d in designs][: len(result.data["sequences"])]
    result.data["iptm"] = _unit(designs[0].get("design_to_target_iptm")) if designs else None
    result.data["ptm"] = _unit(designs[0].get("design_ptm")) if designs else None
    result.data["target_length"] = len(target)
    return result


# ------------------------------------------------------------------ score: AF2 initial guess

AF2IG_MAX_RESIDUES = 1024  # documented: AF2-IG counts the target plus the binder


def _score_af2ig(args: dict, ctx: Ctx) -> Result:
    """Score a binder you already have with AF2 initial guess (model `af2ig`).

    Request shape from https://japanfold.aiand.com/skill.md: `input` is nested YAML, `target:` with `structure: |` and
    `chain:`, then `binder:` with `sequence:` and `chain:`. No params: the model takes no MSA, sampling or seed.
    """
    target_chain, binder_chain = str(args.get("target_chain") or "A"), str(args.get("binder_chain") or "B")
    for what, cid in (("target_chain", target_chain), ("binder_chain", binder_chain)):
        if not _CHAIN_ID.match(cid):
            raise StepError(f"`{what}` {cid!r} must be 1 to 5 letters or digits")
    if target_chain == binder_chain:
        raise StepError("`target_chain` and `binder_chain` must be different chains of the structure")
    if not args.get("structure"):
        raise StepError("`structure` is required: the target chain AND the binder backbone in one structure (`file:<path>`, inline text, or `pdb:<id>`)")
    if not args.get("binder_sequence"):
        raise StepError("`binder_sequence` is required: the binder's sequence to score on its backbone")
    sequence = _clean_sequence(args["binder_sequence"], "`binder_sequence`", AF2IG_MAX_RESIDUES)
    target = _target_input(args["structure"], ctx, need_mmcif=False)
    if re.fullmatch(r"(?i)(pdb|afdb):\S+", target):
        structure_yaml = "  structure: " + target + "\n"  # an id: JapanFold fetches it; chains and size are checked on its side
    else:
        seqs = chain_sequences(target)
        for cid in (target_chain, binder_chain):
            if cid not in seqs:
                raise StepError(f"chain {cid} not found in the structure; it has {', '.join(seqs) or 'no protein chains'}")
        have = len(seqs[binder_chain])
        if have != len(sequence):
            if "X" in seqs[binder_chain]:
                ctx.log(f"binder chain {binder_chain} has non-standard residues, length check skipped ({have} read, {len(sequence)} given)")
            else:
                raise StepError(f"`binder_sequence` has {len(sequence)} residues but chain {binder_chain} of the structure has {have}: they must be the same length (AF2-IG re-predicts from those coordinates)")
        total = len(seqs[target_chain]) + len(sequence)
        if total > AF2IG_MAX_RESIDUES:
            raise StepError(
                f"target chain {target_chain} plus the binder is {total} residues; AF2-IG accepts at most {AF2IG_MAX_RESIDUES} "
                "(target plus binder). Crop the target first with the catalog tool `local.crop_structure` and pass the result as `file:<path>`."
            )
        structure_yaml = "  structure: |\n" + "".join(f"    {line}\n" for line in target.splitlines())  # _target_input already stripped it
    job_input = f"target:\n{structure_yaml}  chain: {target_chain}\nbinder:\n  sequence: {sequence}\n  chain: {binder_chain}\n"
    out = run_job("af2ig", job_input, {}, ctx, "flow-af2ig")
    rows = out.results.get("rows") or []
    row = next((r for r in rows if isinstance(r, dict) and r.get("status", "ok") == "ok" and any(r.get(k) is not None for k in ("iptm", "interface_pae", "ipae"))), None)
    if row is None:
        raise StepError(f"JapanFold af2ig job {out.job_id} returned no scored row: {json.dumps(rows)[:300]}")
    files: dict[str, str] = {}
    structure_file = structure_format = None
    paths = [a.get("path") for a in out.results.get("artifacts", []) if a.get("type") == "structure" and a.get("path")]
    if paths:  # the docs do not say what af2ig writes; keep it when the job lists one
        ext = "pdb" if str(paths[0]).lower().endswith(".pdb") else "cif"
        files[f"scored.{ext}"] = out.text(paths[0])
        structure_file = ctx.rel(f"scored.{ext}")
        structure_format = "pdb" if ext == "pdb" else "mmcif"
    ipae = _num(row.get("ipae"))
    interface_pae = _num(row.get("interface_pae"))
    data = {
        "iptm": _unit(row.get("iptm")),
        "ptm": _unit(row.get("ptm")),
        "plddt": _unit(row.get("plddt")),
        "ipae": ipae if ipae is not None else interface_pae,
        "interface_pae": interface_pae if interface_pae is not None else ipae,
        "pae": _num(row.get("pae")),
        "metrics": row,
        "structure_file": structure_file,
        "structure_format": structure_format,
        "target_chain": target_chain,
        "binder_chain": binder_chain,
        "binder_length": len(sequence),
        "model": "af2ig",
        "job_id": out.job_id,
        "provider_state": out.job.get("status"),
        "billed_usd": out.billed_usd,
        "seconds": out.seconds,
    }
    return Result(data, files)


# ------------------------------------------------------------------ catalog

_STATUS = "ok"
_NOTE_COMMON = (
    "Billed per processor hour (US$0.26/h); cost_usd is an upper estimate, budget.usd_max is the only spend control. "
    "JapanFold keeps a job for 30 days, so a result can be collected later from its job list (no catalog tool for that). "
)
_DESIGN_RET = {
    "structure_file": "run-relative path of the top-ranked design, mmCIF (target chain plus designed binder)",
    "structure_format": "\"mmcif\"",
    "structure_files": "run-relative paths of all designs, best first",
    "sequences": "designed binder sequences (target residues cut out), best first",
    "count": "designs returned",
    "designs": "per-design summaries: rank, id, structure_file, sequence and metrics",
    "ptm": "null (the model reports no pTM)",
    "iptm": "null unless the tool says otherwise",
    "plddt": "null",
    "job_id": "JapanFold job id",
    "provider_state": "last job state, succeeded",
    "billed_usd": "what JapanFold billed for this job",
}

TOOLS = [
    Tool(
        "japanfold.fold",
        "Fold a protein or complex with ESMFold-2 (fast, MSA optional) or Boltz-2 (most capable). Returns the mmCIF and ptm/iptm/plddt.",
        _STATUS,
        (
            P("model", "string", "folding model", default="esmfold2", choices=("esmfold2", "boltz2")),
            P("sequence", "string", "one protein chain (use this or `chains`)"),
            P("chains", "json", "complex: object of chain id to sequence, e.g. {\"A\": \"SEQ\", \"B\": \"SEQ\"}; up to 8 chains, 1500 residues in total"),
            P("use_msa", "boolean", "build an MSA with JapanFold's server (better accuracy, a little slower)", default=True),
            P("diffusion_samples", "integer", "structures to sample; unset = 5 for boltz2 (matches nvidia.boltz2; 1 was too weak), 1 for esmfold2", maximum=5),
            P("recycling_steps", "integer", "trunk recycling steps, 1 to 10; unset = 10 for boltz2 (matches nvidia.boltz2; the model's own 3 was too weak) and esmfold2's own default (10)", maximum=10),
            P("seed", "integer", "noise seed", default=0),
            P("write_pae", "boolean", "Boltz-2 only: also save the PAE matrix (needed by local.ipsae); the matrix belongs to the best model_0", default=False),
        ),
        {
            "structure_file": "run-relative path of the best model, mmCIF (model_0.cif)",
            "structure_format": "\"mmcif\"",
            "ptm": "predicted TM score, 0 to 1",
            "iptm": "interface pTM, 0 to 1; null for a single chain",
            "plddt": "mean pLDDT, 0 to 1",
            "confidence": "Boltz-2 ranking confidence, 0 to 1 (null for ESMFold-2)",
            "n_structures": "models saved (model_0.cif is best)",
            "pair_chains_iptm": "chain-pair ipTM matrix, complexes only",
            "pae_file": "run-relative path of pae.npz (key `pae`, N x N, Angstrom) of the best model; null unless `write_pae` is true",
            "job_id": "JapanFold job id",
            "provider_state": "last job state, succeeded",
            "billed_usd": "what JapanFold billed",
        },
        cost_usd=0.01,
        handler=_fold,
        note=_NOTE_COMMON
        + "Confidence scores are not measured affinity. For boltz2 the defaults are `diffusion_samples: 5` and `recycling_steps: 10`, the same as nvidia.boltz2 (1 sample and 3 recycling "
        "were too weak: ozoralizumab/ALB8 ipTM 0.252 default vs 0.625 strong, best candidate 0.903 vs 0.934; about 3x runtime, still fractions of a cent). "
        "This tool takes both `diffusion_samples` and `recycling_steps` (JapanFold documents recycling_steps as 1 to 10 in its params table); for esmfold2 they stay at 1 sample and the model's own recycling unless you set them. "
        "Never validate a binder only against a cropped target (the same binder scored ipTM 0.70 against a 62-residue crop and 0.32 against full albumin, "
        "because it bound a cut surface that is buried in the real protein), and always check WHERE it bound (contacts with the intended site), not only the confidence number. "
        "With `write_pae: true` (boltz2 only) the PAE matrix of the best model is saved as pae.npz and returned as `pae_file`; the run fails if JapanFold returns no PAE artifact. "
        "Use it with local.ipsae: structure = structure_file, pae = `file:<pae_file>`, chain ids as you submitted them (PAE rows follow the submission chain order). Same cost as without it.",
    ),
    Tool(
        "japanfold.embed",
        "ESM Cambrian protein embeddings: one pooled vector per sequence, saved as JSON.",
        _STATUS,
        (
            P("model", "string", "embedding model", default="esmc-600m", choices=("esmc-300m", "esmc-600m")),
            P("sequence", "string", "one protein sequence (use this or `sequences`)"),
            P("sequences", "list", "list of up to 32 sequences"),
            P("pool", "string", "how residues are pooled into one vector", default="mean", choices=("mean", "max", "cls")),
        ),
        {
            "embeddings_file": "run-relative path of embeddings.json: {ids, vectors, dim, model, pool}",
            "dim": "vector length (960 for 300m, 1152 for 600m)",
            "count": "vectors returned",
            "lengths": "residues per sequence",
            "job_id": "JapanFold job id",
            "provider_state": "last job state, succeeded",
            "billed_usd": "what JapanFold billed",
        },
        cost_usd=0.01,
        handler=_embed,
        note=_NOTE_COMMON,
    ),
    Tool(
        "japanfold.score_af2ig",
        "AF2 initial-guess score (ipTM, interface pAE, pLDDT) of a binder you already have, the standard binder filter. Needs the target and binder in one structure plus the binder sequence.",
        "untested",
        (
            P(
                "structure",
                "structure",
                "the complex: target chain AND binder backbone in one structure (`file:<run path>`, inline PDB/mmCIF text, or `pdb:<id>`/`afdb:<acc>`). "
                "Text is size-checked here (1,000,000 characters, 1024 residues for target chain plus binder) before anything is sent; ids are not.",
                required=True,
            ),
            P("binder_sequence", "string", "the binder's sequence to score; must be the same length as the binder chain in the structure", required=True),
            P("target_chain", "string", "target chain id in the structure", default="A"),
            P("binder_chain", "string", "binder chain id in the structure", default="B"),
        ),
        {
            "iptm": "interface pTM, 0 to 1",
            "interface_pae": "interface predicted aligned error in Angstrom (lower is better)",
            "ipae": "same quantity as the provider's `ipae` field, Angstrom",
            "pae": "mean predicted aligned error, Angstrom",
            "ptm": "predicted TM score, 0 to 1",
            "plddt": "mean pLDDT, 0 to 1",
            "metrics": "the provider's raw result row, unmodified",
            "structure_file": "run-relative path of the re-predicted complex when the job lists one, else null",
            "structure_format": "\"mmcif\" or \"pdb\" when structure_file is set, else null",
            "target_chain": "chain scored as target",
            "binder_chain": "chain scored as binder",
            "binder_length": "binder residues",
            "job_id": "JapanFold job id",
            "provider_state": "last job state, succeeded",
            "billed_usd": "what JapanFold billed",
        },
        cost_usd=0.01,
        handler=_score_af2ig,
        risk="medium",
        risk_reason="no job has run: the nested YAML request and result field names are the documented ones, the structure artifact is unverified and the cost is a guess, but it is one short deterministic pass.",
        note=_NOTE_COMMON
        + "Not run through the engine yet (untested): the request follows the provider's documentation, the response fields are the documented ones, the dollar cost is a guess (no MSA, one deterministic pass). "
        "AF2-IG (AlphaFold2 initial guess, params_model_1_ptm, up to 1024 residues counting target plus binder, no MSA, no sampling, no seed: the same input gives the same answer) re-predicts the complex from the coordinates you give it. "
        "Its input is NESTED YAML, which this tool builds for you; by hand it is {\"model\": \"af2ig\", \"input\": <this YAML>}:\n"
        "target:\n  structure: |\n    ATOM      1  N   MET A   1  ...   (target chain AND binder backbone, indented)\n  chain: A\nbinder:\n  sequence: SPEDEIQALEEKNAQLKQEIAALEEKI\n  chain: B\n"
        "Chains default to target A and binder B. `structure:` also takes `pdb:1ABC` or `afdb:P69905`. A chain list (Boltz-style `sequences:`) is a different input and is refused; so are use_msa_server, sampling_steps and diffusion_samples, "
        "and the binder chain must be in the structure with the same length as the sequence. The server's error messages name the problem and show the shape, so read them. "
        "Worked example: after japanfold.design_rfd4, pass a design's `structure_file`, its binder `sequences[i]` and (target A, binder B) as they are. For a PXDesign backbone give the sequence from nvidia.proteinmpnn. "
        "CALIBRATE BEFORE YOU TRUST A NUMBER: AF2-IG run on 25 crystal structures of known albumin binders passed none of the literature thresholds, and ALB8 (from an approved drug) scored interface pAE 27 (ipAE 27 A). "
        "So the literature cut-offs (ipAE below about 10, ipTM above about 0.5) are not a verdict here: first run this same scorer on a known-binder reference set (crystal structures of binders that work against your target) "
        "and judge candidates against that distribution, for example with local.calibrate, never against a number from a paper. "
        "Scores are predicted confidences, not measured binding.",
    ),
    Tool(
        "japanfold.design_rfd4",
        "RFD4-Proteina binder design (all-atom, sequenced) against a target structure. Returns ranked designs with binder sequences.",
        _STATUS,
        (
            P(
                "structure",
                "structure",
                "target: `pdb:<id>` or `afdb:<uniprot>` (JapanFold fetches the mmCIF; numbering is the file's label_seq_id), or an mmCIF `file:<run path>` "
                "(also inline mmCIF text). mmCIF only: PDB text is refused. JapanFold rejects a target above 1,100,000 characters and still bills the job; "
                "`file:` and inline targets are size-checked here before anything is sent, `pdb:`/`afdb:` ids are not (size unverified). "
                "For a big target crop it first with `local.crop_structure` (chain + residue range -> mmCIF) and pass the result as `file:<path>`; "
                "an already cropped mmCIF can be passed through `file:` as well.",
                required=True,
            ),
            P(
                "contig",
                "string",
                "e.g. '60-60, /0, A1-129': designed binder length, new chain, kept target range. Numbering is that of the file actually sent "
                "(label_seq_id for an id; a cropped or Biopython-MMCIFIO-written file renumbers from 1). "
                "A kept range may not skip an unresolved gap: if residues 299 and 300 are missing (7DJN), 'A192-298, A301-353' is rejected and the gap must be "
                "a designed spacer, e.g. 'A1-107, 2, A108-160' in the renumbered file.",
                required=True,
            ),
            P("hotspots", "list", "optional epitope residues like [\"A56\", \"A115\"], same numbering as the contig"),
            P("num_designs", "integer", "designs to make", default=4, maximum=8),
            P("recipe", "string", "RFD4 thinking recipe", default="thinking_medium"),
            P("seed", "integer", "noise seed", default=42),
        ),
        _DESIGN_RET | {"scores": "motif_rmsd per design (lower is better; a structural order, not a confidence)", "full_sequences": "design sequence including kept target residues"},
        cost_usd=0.05,
        handler=_design_rfd4,
        note=_NOTE_COMMON
        + "RFD4 accepts mmCIF only (PDB is rejected; it needs bonds and formal charges). The result has `rows: null`: sequences exist only in the mmCIF "
        "artifacts, where chain A is the target and chain B the designed binder (the tool reads the binder from chain B). "
        "A target above 1,100,000 characters is refused by JapanFold after billing; `file:` and inline targets are checked here first, ids are not (unverified). "
        "Designs are ranked by motif and chain count, not confidence: refold with japanfold.fold (boltz2, chains {A: target, B: binder}) and read iptm "
        "(see its note for the settings that matter, and check where the binder sits, not only the score).",
    ),
    Tool(
        "japanfold.design_rfd3",
        "RFdiffusion3 binder design (all-atom) against a target structure. Returns ranked designs with sequences from the model's own head.",
        _STATUS,
        (
            P("structure", "structure", "target: `pdb:<id>`, `afdb:<uniprot>`, or `file:<run path>` (PDB or mmCIF)", required=True),
            P("contig", "string", "e.g. 'A17-131,/0,60-80': kept target range and the designed binder. Numbering follows the file; check it.", required=True),
            P("num_designs", "integer", "designs to make", default=4, maximum=5),
            P("num_timesteps", "integer", "sampling steps", default=100, maximum=200),
            P("seed", "integer", "noise seed", default=42),
        ),
        _DESIGN_RET | {"scores": "motif_rmsd per design (lower is better; RFD3 copies the motif so it is usually 0.0)", "full_sequences": "design sequence including kept target residues"},
        cost_usd=0.02,
        handler=_design_rfd3,
        note=_NOTE_COMMON + "RFD3 takes no hotspot argument: aim with the contig. Refold designs before trusting them; upstream suggests redesigning with ProteinMPNN.",
    ),
    Tool(
        "japanfold.design_pxdesign",
        "PXDesign binder backbones against a target structure. Backbone only: no sequence, no ranking, no confidence.",
        _STATUS,
        (
            P("structure", "structure", "target: `pdb:<id>`, `afdb:<uniprot>`, or `file:<run path>` (PDB or mmCIF)", required=True),
            P("chains", "string", "target chain letters, e.g. A or A,B", required=True),
            P("hotspots", "list", "epitope residues like [\"A56\", \"A115\"]", required=True),
            P("binder_length", "integer", "binder residues, 8 to 200", default=80, maximum=200),
            P("num_designs", "integer", "designs to make", default=4, maximum=8),
            P("n_step", "integer", "diffusion steps", default=200, maximum=400),
            P("seed", "integer", "noise seed", default=42),
        ),
        _DESIGN_RET | {"sequences": "empty: PXDesign returns no sequence", "scores": "empty", "fit_rmsd": "per design; says whether the target conditioning worked (lower is better)"},
        cost_usd=0.02,
        handler=_design_pxdesign,
        note=_NOTE_COMMON + "Take a design's structure_file to nvidia.proteinmpnn for sequences, then refold with japanfold.fold.",
    ),
    Tool(
        "japanfold.design_boltzgen",
        "BoltzGen (protein-anything) binder design: generate, inverse-fold, refold, score, filter. Returns a ranked, sequenced top set with confidence.",
        _STATUS,
        (
            P("target_sequence", "string", "target protein sequence (use this or `structure` plus `chain`)"),
            P("structure", "structure", "target structure to read a chain from: `pdb:7DJN`, `file:<run path>` or inline text (must be resolvable locally)"),
            P("chain", "string", "chain of `structure` to target"),
            P("binding_residues", "string", "epitope as 1-based positions on the target sequence, e.g. '45..52' or '12,45..52'"),
            P("binder_length_min", "integer", "shortest binder", default=60, maximum=200),
            P("binder_length_max", "integer", "longest binder", default=80, maximum=200),
            P("num_designs", "integer", "binders to generate before filtering", default=10, maximum=10),
            P("budget", "integer", "ranked designs to keep", default=10, maximum=10),
            P("fast", "boolean", "higher throughput, slightly less accurate", default=False),
            P("seed", "integer", "noise seed (leave out for a fresh draw)"),
        ),
        _DESIGN_RET | {
            "sequences": "binder sequences, best first",
            "scores": "design_to_target_iptm per design, 0 to 1 (higher is better)",
            "iptm": "top design's design_to_target_iptm",
            "ptm": "top design's design_ptm",
            "target_length": "residues in the target sequence sent",
        },
        cost_usd=0.10,
        handler=_design_boltzgen,
        note=_NOTE_COMMON + "Slowest of the design tools (about 2 minutes for 2 designs). Scores come from BoltzGen's own refold, not from measured binding.",
    ),
]
