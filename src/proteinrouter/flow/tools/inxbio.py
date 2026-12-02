"""InXBio tools: ESMFold2, Boltz-2 and BindCraft2 through InXBio's MCP server (JSON-RPC over HTTP).

InXBio is a Galaxy-based platform. A job is: create a history, upload inputs, `run_tool`, poll
`get_job_status`, then read outputs. Facts learned live on 27 Nov 2026 (53 tools listed):

- The MCP URL is INXBIO_MCP_URL (https://platform.inx.bio/api/mcp/). It is stateless (no session id).
  Each tool takes the key as an `api_key` argument (INXBIO_API_KEY); nothing else is needed headless.
- Cloudflare answers HTTP 403 "error 1010" to Python's default User-Agent, so we send our own.
- Inputs can only be uploaded from a URL. `data:` URLs are refused, but `base64://<base64 text>` works,
  so sequences and structures are uploaded as small base64 files.
- Results come back as datasets. `download_dataset` returns a signed-looking URL on a Galaxy host
  (demo.protxplain.com) that needs the key in an `x-api-key` header; `peek_dataset_content` returns a
  bounded text preview (used for the small summary tables).
- There is no MCP tool that cancels a tool job (only workflow invocations), and no tool that shows a
  budget or a job cost: `connect`, `get_user` and `get_server_info` carry no balance. So the spend guard
  is ours: a per-job estimate per tool, `INXBIO_MAX_USD_PER_JOB` (default 2) and `INXBIO_MAX_USD_TOTAL`
  (default 10, per runner process). The estimates are guesses: no dollar figure has been observed.

The US$50 budget is shared by the whole team. Keep jobs tiny.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from proteinrouter.flow.catalog import Ctx, P, Result, StepError, Tool, load_structure_pdb, slice_pdb, structure_format

POLL_S = 8
MAX_RUN_S = 3300
MAX_BYTES = 30_000_000
MAX_UPLOAD_BYTES = 200_000  # a base64 URL travels as a tool argument, so keep inputs small
MAX_SEQ = 4000
MAX_CHAINS = 8
MAX_STRUCTURES = 3
DEFAULT_URL = "https://platform.inx.bio/api/mcp/"
DOWNLOAD_HOST_SUFFIXES = (".protxplain.com", ".inx.bio")

# Guesses in US$ per job (nothing was billed visibly). The point is to refuse early, not to be exact.
EST_USD = {"esmfold2": 0.15, "boltz2": 0.30, "bindcraft2": 3.00}

_spent = 0.0
_spent_lock = threading.Lock()


class _NetError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D401 - urllib hook
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _url() -> str:
    url = os.environ.get("INXBIO_MCP_URL", DEFAULT_URL)
    if not url.startswith("https://"):
        raise StepError("INXBIO_MCP_URL must be an https URL")
    return url


def _key() -> str:
    key = os.environ.get("INXBIO_API_KEY", "")
    if not key:
        raise StepError("INXBIO_API_KEY is not set (see .env.example)")
    return key


def _http(method: str, url: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    """One HTTP call; (status, body) for any status, _NetError on network failure. Tests replace this."""
    hdrs = {"User-Agent": "proteinrouter-flow/0.1", "Accept": "application/json, text/event-stream"}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with _opener.open(req, timeout=120) as resp:
            return resp.status, resp.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(100_000)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise _NetError(str(getattr(exc, "reason", exc))) from None


def _scrub(text: str) -> str:
    key = os.environ.get("INXBIO_API_KEY", "")
    return text.replace(key, "[redacted]") if len(key) >= 8 else text


def _sse_json(payload: bytes) -> Any:
    text = payload.decode(errors="replace").strip()
    if text.startswith(("event:", "data:")):
        lines = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
        text = lines[-1] if lines else ""
    try:
        return json.loads(text)
    except ValueError:
        return None


_rpc_id = 0


def _rpc(method: str, params: dict | None = None, what: str = "request") -> Any:
    global _rpc_id
    _rpc_id += 1
    body = json.dumps({"jsonrpc": "2.0", "id": _rpc_id, "method": method, "params": params or {}}).encode()
    try:
        status, payload = _http("POST", _url(), body, {"Content-Type": "application/json"})
    except _NetError as exc:
        raise StepError(f"InXBio {what}: network error: {_scrub(str(exc))}") from None
    if len(payload) > MAX_BYTES:
        raise StepError(f"InXBio {what}: response is larger than {MAX_BYTES // 1_000_000} MB")
    if status >= 300:
        text = _scrub(payload.decode(errors="replace"))
        if status == 403 and "1010" in text:
            raise StepError(f"InXBio {what}: Cloudflare blocked the client (error 1010, browser signature)")
        raise StepError(f"InXBio {what}: HTTP {status}: {text[:300]}")
    msg = _sse_json(payload)
    if not isinstance(msg, dict):
        raise StepError(f"InXBio {what}: the answer was not JSON-RPC")
    if msg.get("error"):
        raise StepError(f"InXBio {what}: {_scrub(json.dumps(msg['error']))[:300]}")
    return msg.get("result")


def call_tool(name: str, args: dict | None = None) -> Any:
    """Run one MCP tool with the key as its `api_key` argument; returns the structured result (or parsed text)."""
    result = _rpc("tools/call", {"name": name, "arguments": {**(args or {}), "api_key": _key()}}, what=name)
    if not isinstance(result, dict):
        raise StepError(f"InXBio {name}: empty answer")
    text = "".join(c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict))
    if result.get("isError"):
        raise StepError(f"InXBio {name}: {_scrub(text)[:500] or 'tool error'}")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    try:
        return json.loads(text)
    except ValueError:
        return {"text": text}


def list_tools() -> list[dict]:
    """Every tool the server offers (name, description, inputSchema). Free, not used by the flow tools."""
    tools: list[dict] = []
    cursor = None
    for _ in range(10):
        result = _rpc("tools/list", {"cursor": cursor} if cursor else {}, what="tools/list") or {}
        tools += [t for t in result.get("tools") or [] if isinstance(t, dict)]
        cursor = result.get("nextCursor")
        if not cursor:
            break
    return tools


# ------------------------------------------------------------------ spend guard


def spend_guard(tool: str) -> float:
    """Refuse when this tool's estimate is above the per-job cap or would pass the per-process total."""
    global _spent
    est = EST_USD[tool]
    try:
        per_job = float(os.environ.get("INXBIO_MAX_USD_PER_JOB", "2"))
        total = float(os.environ.get("INXBIO_MAX_USD_TOTAL", "10"))
    except ValueError:
        raise StepError("INXBIO_MAX_USD_PER_JOB and INXBIO_MAX_USD_TOTAL must be numbers") from None
    if est > per_job:
        raise StepError(
            f"refused: inxbio.{tool} is estimated at US${est:.2f} per job, above INXBIO_MAX_USD_PER_JOB={per_job:g}. "
            "The US$50 InXBio budget is shared by the team; raise the cap only with the team's agreement"
        )
    with _spent_lock:
        if _spent + est > total:
            raise StepError(f"refused: this runner already committed US${_spent:.2f} to InXBio, the next job would pass INXBIO_MAX_USD_TOTAL={total:g}")
        _spent += est
    return est


def _nap(ctx: Ctx, seconds: float) -> None:
    left = float(seconds)
    while True:
        if ctx.cancelled():
            raise StepError("cancelled")
        if left <= 0:
            return
        step = min(1.0, left)
        time.sleep(step)
        left -= step


# ------------------------------------------------------------------ Galaxy steps

_ID = re.compile(r"[0-9a-f]{8,64}")


def _id(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise StepError(f"InXBio returned no {what} id")
    return value


def new_history(ctx: Ctx, tool: str) -> str:
    h = call_tool("create_history", {"name": f"proteinrouter-flow {tool} {ctx.idempotency_key[:8]}"})
    return _id(h.get("id"), "history")


def upload_text(ctx: Ctx, history_id: str, name: str, text: str, file_type: str) -> str:
    """Upload text as a dataset (base64:// URL) and wait until it is `ok`. Returns the dataset id."""
    raw = text.encode()
    if len(raw) > MAX_UPLOAD_BYTES:
        raise StepError(f"input {name} is larger than {MAX_UPLOAD_BYTES // 1000} KB; send a smaller structure")
    out = call_tool(
        "upload_file_from_url",
        {"history_id": history_id, "url": "base64://" + base64.b64encode(raw).decode(), "file_type": file_type, "file_name": name},
    )
    outputs = out.get("outputs") or []
    if not outputs:
        raise StepError("InXBio upload returned no dataset")
    dataset_id = _id(outputs[0].get("id"), "dataset")
    deadline = time.monotonic() + 300
    while True:
        ds = call_tool("get_dataset_details", {"dataset_id": dataset_id}).get("dataset") or {}
        state = ds.get("state")
        if state == "ok":
            return dataset_id
        if state in ("error", "deleted", "discarded", "failed_metadata"):
            raise StepError(f"InXBio upload of {name} ended as {state}")
        if time.monotonic() > deadline:
            raise StepError(f"InXBio upload of {name} did not finish in 5 minutes")
        _nap(ctx, 3)


def run_job(ctx: Ctx, history_id: str, tool_id: str, inputs: dict, label: str) -> tuple[str, dict[str, str], dict[str, str]]:
    """Submit and wait. Returns (job id, output name -> dataset id, output name -> collection id)."""
    sub = call_tool("run_tool", {"history_id": history_id, "tool_id": tool_id, "inputs": inputs})
    jobs = sub.get("jobs") or []
    if not jobs:
        raise StepError(f"InXBio {label}: run_tool created no job")
    job_id = _id(jobs[0].get("id"), "job")
    datasets = {o["output_name"]: o["id"] for o in sub.get("outputs") or [] if isinstance(o, dict) and o.get("output_name") and o.get("id")}
    collections = {o.get("output_name") or o.get("name"): o["id"] for o in sub.get("output_collections") or [] if isinstance(o, dict) and o.get("id")}
    ctx.log(f"InXBio {label} submitted: job {job_id} in history {history_id}")
    started = time.monotonic()
    last, last_log = None, started
    while True:
        try:
            _nap(ctx, 0)
        except StepError:
            raise StepError(f"cancelled (InXBio has no cancel for tool jobs: job {job_id} may keep running and be billed)") from None
        job = (call_tool("get_job_status", {"job_id": job_id}).get("job")) or {}
        state = str(job.get("state"))
        now = time.monotonic()
        if state != last or now - last_log >= 60:
            ctx.log(f"InXBio {label} {state} after {int(now - started)} s")
            last, last_log = state, now
        if state == "ok":
            return job_id, datasets, collections
        if state in ("error", "deleted", "failed", "stopped", "deleting"):
            raise StepError(f"InXBio {label} {state} (job {job_id}): {_job_error(datasets)}")
        if now - started > MAX_RUN_S:
            raise StepError(f"InXBio job {job_id} ran longer than {MAX_RUN_S // 60} minutes; stopped waiting (it may keep running)")
        try:
            _nap(ctx, POLL_S)
        except StepError:
            raise StepError(f"cancelled (InXBio has no cancel for tool jobs: job {job_id} may keep running and be billed)") from None


def _job_error(datasets: dict[str, str]) -> str:
    for dataset_id in list(datasets.values())[:1]:
        try:
            e = call_tool("get_job_errors", {"dataset_id": dataset_id})
        except StepError as exc:
            return str(exc)[:300]
        text = " ".join(str(e.get(k) or "") for k in ("info", "stderr")).strip()
        return _scrub(text)[-500:] or "no error text from the server"
    return "no output dataset to read an error from"


def peek(dataset_id: str) -> str:
    return str(call_tool("peek_dataset_content", {"dataset_id": dataset_id}).get("content_preview") or "")


def download(dataset_id: str, cap: int = MAX_BYTES) -> str:
    """Dataset text through the signed URL; the key goes only to InXBio hosts."""
    meta = call_tool("download_dataset", {"dataset_id": dataset_id})
    url = str(meta.get("download_url") or "")
    parsed = urllib.parse.urlparse(url)
    mcp_host = urllib.parse.urlparse(_url()).hostname or ""
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not (host == mcp_host or host.endswith(DOWNLOAD_HOST_SUFFIXES)):
        raise StepError(f"InXBio gave a download URL on an unexpected host ({host or 'none'}); not sending the key there")
    try:
        status, payload = _http("GET", url, None, {"x-api-key": _key()})
    except _NetError as exc:
        raise StepError(f"InXBio download: network error: {_scrub(str(exc))}") from None
    if status >= 300:
        raise StepError(f"InXBio download: HTTP {status}")
    if len(payload) > cap:
        raise StepError(f"InXBio result is larger than {cap // 1_000_000} MB")
    return payload.decode(errors="replace")


def collection_members(collection_id: str, limit: int) -> list[str]:
    elements = (call_tool("get_collection_details", {"collection_id": collection_id}).get("collection") or {}).get("elements") or []
    ids = [e["object"]["id"] for e in elements if isinstance(e, dict) and isinstance(e.get("object"), dict) and e["object"].get("id")]
    return ids[:limit]


def _rows(tsv: str) -> list[dict[str, str]]:
    return [dict(r) for r in csv.DictReader(io.StringIO(tsv), delimiter="\t")]


def _f(value: Any) -> float | None:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float("inf") else None


def _unit(value: Any) -> float | None:
    x = _f(value)
    if x is None:
        return None
    return round(x / 100 if x > 1.0 else x, 4)


# ------------------------------------------------------------------ inputs


def _chains(chains: Any) -> list[tuple[str, str]]:
    if not isinstance(chains, dict) or not chains:
        raise StepError('chains must be an object like {"A": "SEQUENCE", "B": "SEQUENCE"}')
    if len(chains) > MAX_CHAINS:
        raise StepError(f"at most {MAX_CHAINS} chains")
    out = []
    for cid, seq in chains.items():
        cid = str(cid)
        text = re.sub(r"\s+", "", str(seq)).upper()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,15}", cid):
            raise StepError(f"chain id {cid!r} must be 1 to 16 letters, digits, _ . or -")
        if not text or not text.isalpha():
            raise StepError(f"chain {cid} must be a protein sequence of letters")
        if len(text) > MAX_SEQ:
            raise StepError(f"chain {cid} is longer than {MAX_SEQ} residues")
        out.append((cid, text))
    return out


def _fasta(chains: list[tuple[str, str]]) -> str:
    return "".join(f">{cid}\n{seq}\n" for cid, seq in chains)


def _boltz_yaml(chains: list[tuple[str, str]], msa_empty: bool) -> str:
    lines = ["version: 1", "sequences:"]
    for cid, seq in chains:
        lines += ["  - protein:", f"      id: {cid}", f"      sequence: {seq}"]
        if msa_empty:
            lines.append("      msa: empty")
    return "\n".join(lines) + "\n"


def _fold_result(ctx: Ctx, job_id: str, structure_text: str, ext: str, summary_tsv: str, n_chains: int, history_id: str) -> Result:
    rows = _rows(summary_tsv)
    row = rows[0] if rows else {}

    def pick(*names: str):
        for n in names:
            for key, value in row.items():
                if key.lower() == n and _f(value) is not None:
                    return value
        return None

    ptm = _unit(pick("ptm", "complex_ptm"))
    iptm = _unit(pick("iptm", "protein_iptm", "complex_iptm")) if n_chains > 1 else None
    plddt = _unit(pick("mean_plddt", "plddt", "complex_plddt"))
    name = f"model_0.{ext}"
    return Result(
        {
            "ptm": ptm,
            "iptm": iptm,
            "plddt": plddt,
            "n_structures": 1,
            "structure_file": ctx.rel(name),
            "structure_files": [ctx.rel(name)],
            "structure_format": structure_format(structure_text),
            "job_id": job_id,
            "provider_state": "ok",
            "history_id": history_id,
        },
        {name: structure_text},
    )


# ------------------------------------------------------------------ tools


def _esmfold2(args: dict, ctx: Ctx) -> Result:
    chains = _chains(args.get("chains"))
    spend_guard("esmfold2")
    history = new_history(ctx, "esmfold2")
    fasta = upload_text(ctx, history, "complex.fasta", _fasta(chains), "fasta")
    job, outs, _ = run_job(ctx, history, "andromeda_esmfold2", {"sequences": {"src": "hda", "id": fasta}}, "ESMFold2")
    if "structure" not in outs or "summary" not in outs:
        raise StepError(f"InXBio ESMFold2 job {job} listed no structure or summary output")
    structure = download(outs["structure"])
    return _fold_result(ctx, job, structure, "cif", peek(outs["summary"]), len(chains), history)


def _samples(args: dict) -> int:
    try:
        value = int(args.get("diffusion_samples", 5))
    except (TypeError, ValueError):
        raise StepError("`diffusion_samples` must be an integer") from None
    if value < 1:
        raise StepError("`diffusion_samples` must be at least 1")
    return min(value, 5)


def _boltz2(args: dict, ctx: Ctx) -> Result:
    chains = _chains(args.get("chains"))
    use_msa = bool(args.get("use_msa_server", False))
    samples = _samples(args)  # refuse a bad value before anything is created or spent
    spend_guard("boltz2")
    history = new_history(ctx, "boltz2")
    yaml_id = upload_text(ctx, history, "complex.yaml", _boltz_yaml(chains, msa_empty=not use_msa), "yaml")
    inputs = {
        "input": {"src": "hda", "id": yaml_id},
        "input_format": "yaml",
        "sampling_steps": int(args.get("sampling_steps", 50)),
        "diffusion_samples": samples,
        "use_msa_server": use_msa,
        "output_format": "mmcif",
    }
    job, outs, colls = run_job(ctx, history, "andromeda_boltz2", inputs, "Boltz-2")
    members = collection_members(colls["structures_mmcif"], 1) if "structures_mmcif" in colls else []
    if not members or "summary" not in outs:
        raise StepError(f"InXBio Boltz-2 job {job} returned no structure or summary")
    structure = download(members[0])
    return _fold_result(ctx, job, structure, "cif", peek(outs["summary"]), len(chains), history)


def _bindcraft2(args: dict, ctx: Ctx) -> Result:
    target = load_structure_pdb(str(args["target"]), ctx)
    chain = str(args.get("chain") or "").strip()
    if chain:
        target = slice_pdb(target, chain, None)
    designs = int(args.get("num_designs", 1))
    trajectories = int(args.get("max_trajectories", 2))
    hours = float(args.get("runtime_hours", 0.25))
    lo, hi = int(args.get("length_min", 60)), int(args.get("length_max", 90))
    if not (1 <= designs <= 4 and 1 <= trajectories <= 8 and 0.05 <= hours <= 1.0 and 20 <= lo <= hi <= 250):
        raise StepError("num_designs 1-4, max_trajectories 1-8, runtime_hours 0.05-1, length 20-250 with min <= max")
    hotspots = str(args.get("hotspots") or "").strip()
    if hotspots and not re.fullmatch(r"[A-Za-z0-9,\-: ]{1,200}", hotspots):
        raise StepError("hotspots must look like 'A56,A59'")
    spend_guard("bindcraft2")
    history = new_history(ctx, "bindcraft2")
    target_id = upload_text(ctx, history, "target.pdb", target, "pdb")
    inputs = {
        "target": {"src": "hda", "id": target_id},
        "target_options": {"chains": chain, "hotspots": hotspots},
        "binder_options": {"length_min": lo, "length_max": hi},
        "campaign": {"number_of_final_designs": designs, "max_trajectories": trajectories, "runtime_hours": hours},
    }
    job, outs, colls = run_job(ctx, history, "andromeda_bindcraft2", inputs, "BindCraft2")
    sequences: list[str] = []
    if "sequences" in outs:
        text = download(outs["sequences"], 2_000_000)
        sequences = [re.sub(r"\s+", "", block.split("\n", 1)[1]) for block in text.split(">")[1:] if "\n" in block]
    rows = _rows(peek(outs["designs"])) if "designs" in outs else []
    files: dict[str, str] = {}
    paths: list[str] = []
    for i, member in enumerate(collection_members(colls["structures"], MAX_STRUCTURES) if "structures" in colls else []):
        text = download(member)
        name = f"design_{i}.cif"
        files[name] = text
        paths.append(ctx.rel(name))
    scores = [None] * len(sequences)
    return Result(
        {
            "sequences": sequences,
            "scores": scores,
            "design_rows": rows[:20],
            "n_designs": len(sequences),
            "structure_file": paths[0] if paths else None,
            "structure_files": paths,
            "structure_format": "mmcif" if paths else None,
            "job_id": job,
            "provider_state": "ok",
            "history_id": history,
        },
        files,
    )


_FOLD_RETURNS = {
    "ptm": "predicted TM score, 0 to 1",
    "iptm": "interface pTM, 0 to 1; null for a single chain",
    "plddt": "mean pLDDT, 0 to 1",
    "n_structures": "structures returned (1)",
    "structure_file": "run-relative path of the model (mmCIF); pass it to any `structure` argument",
    "structure_files": "run-relative paths of the models",
    "structure_format": '"mmcif"',
    "job_id": "InXBio job id",
    "provider_state": '"ok"',
    "history_id": "InXBio history that holds the job's datasets (visible in the web UI)",
}

TOOLS: list[Tool] = [
    Tool(
        "inxbio.esmfold2",
        "Fold a protein complex with ESMFold2 (fast variant, one A100) on InXBio. Same `chains` argument as nvidia.boltz2. Spends from the shared US$50 InXBio budget.",
        "untested",
        (P("chains", "json", 'object of chain id to protein sequence, e.g. {"A": "SEQ", "B": "SEQ"}', required=True),),
        _FOLD_RETURNS,
        cost_usd=EST_USD["esmfold2"],
        handler=_esmfold2,
        timeout_s=3600,
        risk="low",
        risk_reason="the same MCP call sequence ran by hand on 27 Nov (ubiquitin, 90 s, ptm 0.77); one short fold, only the handler is unrun, spend is capped per job.",
        note=(
            "The same sequence of MCP calls was run by hand on 27 Nov (ubiquitin, 90 s, ptm 0.77, plddt 0.82, structure fetched), "
            "but this handler has not run through the flow engine, so it stays untested. The dollar cost is not shown by InXBio: "
            "cost_usd is a guess. Guard: refuses above INXBIO_MAX_USD_PER_JOB (default 2) and INXBIO_MAX_USD_TOTAL (default 10 per runner process). "
            "Each call creates one InXBio history named 'proteinrouter-flow ...'. A cancelled run cannot stop the remote job."
        ),
    ),
    Tool(
        "inxbio.boltz2",
        "Boltz-2 native on InXBio (protein chains, optional hosted MSA). Same `chains` argument as nvidia.boltz2. Spends from the shared US$50 InXBio budget.",
        "untested",
        (
            P("chains", "json", 'object of chain id to protein sequence, e.g. {"A": "SEQ", "B": "SEQ"}', required=True),
            P("use_msa_server", "boolean", "build an MSA with the hosted ColabFold server (better, slower); false runs single-sequence", default=False),
            P("sampling_steps", "integer", "diffusion steps", default=50, maximum=200),
            P("diffusion_samples", "integer", "structures to sample (5 matches nvidia.boltz2; 1 is fast but weak)", default=5, maximum=5),
        ),
        _FOLD_RETURNS,
        cost_usd=EST_USD["boltz2"],
        handler=_boltz2,
        timeout_s=3600,
        risk="medium",
        risk_reason="no run history and the summary column names are assumed, but it is one short fold with a per-job spend cap (est. US$0.30); nvidia.boltz2 and sciai.boltz2 are working alternatives.",
        note=(
            "Default diffusion_samples is 5, as on nvidia.boltz2 (1 failed to recognise a known binder). This tool has no recycling_steps argument: nothing in the InXBio tool schema we hold documents one, so it runs at the tool's own default. "
            "Never run. Tool schema read live: input is a Boltz YAML (or FASTA), outputs `structures_mmcif` (a collection) and `summary` (tabular); "
            "the summary column names are assumed (ptm, iptm, plddt variants). Same spend guard as inxbio.esmfold2. "
            "A cancelled run cannot stop the remote job."
        ),
    ),
    Tool(
        "inxbio.bindcraft2",
        "BindCraft2 binder design against a target structure on InXBio, tiny campaign (1 to 4 final designs, minutes of runtime). Spends from the shared US$50 InXBio budget.",
        "untested",
        (
            P("target", "structure", "target structure, e.g. `pdb:7DJN` (bundled: 7DJN, 8Z8V, 8OI2), or a `structure_file` from an earlier step (under 200 KB as PDB: slice it with `chain`). For any other PDB id use `local.crop_structure` (free, fetches any id from RCSB) and pass its `structure_file` here as `file:<path>`", required=True),
            P("chain", "string", "keep only this target chain, e.g. A"),
            P("hotspots", "string", "optional hotspot residues like 'A56,A59'"),
            P("length_min", "integer", "binder length minimum", default=60),
            P("length_max", "integer", "binder length maximum", default=90),
            P("num_designs", "integer", "accepted designs wanted", default=1, maximum=4),
            P("max_trajectories", "integer", "maximum trajectories", default=2, maximum=8),
            P("runtime_hours", "number", "scientific runtime limit in hours", default=0.25, maximum=1),
        ),
        {
            "sequences": "designed binder sequences from the campaign's sequences FASTA",
            "scores": "null for each sequence (the metrics are in `design_rows`)",
            "design_rows": "rows of the designs table as returned (column names are BindCraft2's), at most 20",
            "n_designs": "designs returned",
            "structure_file": "run-relative path of the first design (mmCIF), or null",
            "structure_files": "run-relative paths of up to 3 designs",
            "structure_format": '"mmcif"',
            "job_id": "InXBio job id",
            "provider_state": '"ok"',
            "history_id": "InXBio history that holds the datasets",
        },
        cost_usd=EST_USD["bindcraft2"],
        requires_approval=True,
        handler=_bindcraft2,
        timeout_s=4500,
        risk="high",
        risk_reason="never run, up to 75 min of GPU time, estimate US$3 is above the default US$2 per-job cap so it refuses to start, and output parsing is written from the schema only.",
        note=(
            "Never run, and with the default INXBIO_MAX_USD_PER_JOB=2 it refuses to start (estimate US$3, a guess: nothing is billed visibly). "
            "Raise the cap only with the team. Schema read live (target FASTA/PDB/mmCIF, sections target_options, binder_options, campaign); "
            "output parsing of the `sequences`, `designs` and `structures` outputs is written from the schema, not from a run. "
            "A cancelled run cannot stop the remote job."
        ),
    ),
]
