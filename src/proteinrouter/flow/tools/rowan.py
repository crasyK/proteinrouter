"""Rowan tools: credit balance, protein co-folding (Boltz-2 and others) and BoltzGen binder design.

Rowan is a REST API at https://api.rowansci.com (header `X-API-Key`). We do not use the
`rowan-python` SDK (stdlib only); the endpoints below were read from its source (v3.2.4):

  GET  /user/me                    user, organization, credits, enabled_workflows
  POST /workflow                   {workflow_type, workflow_data, name, max_credits} -> {uuid, ...}
  GET  /workflow/{uuid}            object_status (0 queued, 1 running, 2 ok, 3 failed, 4 stopped,
                                   5 awaiting queue, 6 draft, 7 preempted), object_data, credits_charged
  POST /workflow/{uuid}/stop
  GET  /protein/{uuid}?workflow_uuid=...   structure as JSON (chains -> residues -> atoms)

Credits are the only cost (3 credits a GPU minute). The org balance and the weekly allowance
are separate numbers in `/user/me`; the SDK's `whoami().credits` shows only the personal one
(0.0 here). Every submit re-reads the live balance and refuses when it cannot cover the
estimate. `ROWAN_MAX_CREDITS_PER_JOB` (default 20) caps `max_credits` sent with the job: the
account's first run with a cap of 3 was stopped at 3.07 credits, so do not set it lower than 20.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from proteinrouter.flow.catalog import Ctx, P, Result, StepError, Tool

BASE = "https://api.rowansci.com"
POLL_S = 5
MAX_RUN_S = 1800
MAX_BYTES = 40_000_000  # one API response
MAX_ATOMS = 400_000
MAX_SEQ = 4000  # residues per chain
MAX_CHAINS = 8
MAX_STRUCTURES = 5
CREDITS_PER_GPU_MIN = 3.0
DEFAULT_CAP = 20

_QUEUED, _RUNNING, _OK, _FAILED, _STOPPED, _AWAIT, _DRAFT, _PREEMPTED = range(8)
_STATE = {0: "queued", 1: "running", 2: "completed", 3: "failed", 4: "stopped", 5: "awaiting_queue", 6: "draft", 7: "preempted"}
_TERMINAL = (_OK, _FAILED, _STOPPED, _PREEMPTED)


class _NetError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D401 - urllib hook
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _base() -> str:
    url = os.environ.get("ROWAN_API_URL", BASE).rstrip("/")
    if not url.startswith("https://"):
        raise StepError("ROWAN_API_URL must be an https URL")
    return url


def _http(method: str, path: str, body: Any = None) -> tuple[int, bytes]:
    """One HTTP call; (status, body) for any status, _NetError on a network failure. Tests replace this.

    The key is read here and never leaves this function. Redirects are not followed.
    """
    key = os.environ.get("ROWAN_API_KEY", "")
    if not key:
        raise StepError("ROWAN_API_KEY is not set (see .env.example)")
    headers = {"X-API-Key": key, "Accept": "application/json", "User-Agent": "proteinrouter-flow/0.1"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(_base() + path, data=data, headers=headers, method=method)
    try:
        with _opener.open(req, timeout=90) as resp:
            return resp.status, resp.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(100_000)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise _NetError(str(getattr(exc, "reason", exc))) from None


def _json(payload: bytes) -> Any:
    try:
        return json.loads(payload.decode() or "null")
    except ValueError:
        return None


def _problem(status: int, payload: bytes) -> str:
    data = _json(payload)
    if isinstance(data, dict) and data.get("detail"):
        detail = data["detail"]
        text = detail if isinstance(detail, str) else json.dumps(detail)
    else:
        text = payload.decode(errors="replace")[:200] or f"HTTP {status}"
    return text[:400]


def _call(method: str, path: str, body: Any = None, what: str = "request") -> Any:
    try:
        status, payload = _http(method, path, body)
    except _NetError as exc:
        raise StepError(f"Rowan {what}: network error: {exc}") from None
    if len(payload) > MAX_BYTES:
        raise StepError(f"Rowan {what}: response is larger than {MAX_BYTES // 1_000_000} MB")
    if status >= 300:
        hint = ""
        if status in (401, 403):
            hint = " (check ROWAN_API_KEY)" if "access" not in _problem(status, payload).lower() else " (not on this plan)"
        raise StepError(f"Rowan {what} failed: HTTP {status}: {_problem(status, payload)}{hint}")
    data = _json(payload)
    if data is None:
        raise StepError(f"Rowan {what}: the answer was not JSON")
    return data


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _unit(value: Any) -> float | None:
    """A 0..1 score: numbers above 1 are taken as 0..100; missing stays None."""
    x = _num(value)
    if x is None:
        return None
    return round(x / 100 if x > 1.0 else x, 4)


# ------------------------------------------------------------------ balance


def read_balance() -> dict[str, Any]:
    """Live credit balance. `credits_available` adds the personal, organization and weekly numbers."""
    user = _call("GET", "/user/me", what="balance")
    if not isinstance(user, dict):
        raise StepError("Rowan balance: unexpected answer from /user/me")
    org = user.get("organization") if isinstance(user.get("organization"), dict) else {}
    sub = org.get("subscription") if isinstance(org.get("subscription"), dict) else {}
    plan = sub.get("subscription_plan") if isinstance(sub.get("subscription_plan"), dict) else {}
    parts = {
        "user_credits": _num(user.get("credits")),
        "organization_credits": _num(org.get("credits")),
        "organization_weekly_credits": _num(org.get("weekly_credits")),
    }
    return {
        **parts,
        "credits_available": round(sum(v for v in parts.values() if v is not None), 2),
        "plan": plan.get("display_name") or plan.get("name"),
        "max_concurrency": user.get("max_concurrency"),
        "enabled_workflows": [str(w) for w in (user.get("enabled_workflows") or [])][:100],
    }


def _balance_tool(args: dict, ctx: Ctx) -> Result:
    data = read_balance()
    ctx.log(f"Rowan credits available {data['credits_available']} (plan {data['plan']})")
    return Result(data)


# ------------------------------------------------------------------ jobs


def credit_cap(requested: Any = None) -> int:
    try:
        cap = int(os.environ.get("ROWAN_MAX_CREDITS_PER_JOB", DEFAULT_CAP))
    except ValueError:
        raise StepError("ROWAN_MAX_CREDITS_PER_JOB must be a whole number") from None
    if cap < 1:
        raise StepError("ROWAN_MAX_CREDITS_PER_JOB must be at least 1")
    if requested is not None:
        if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
            raise StepError("max_credits must be a whole number of credits, 1 or more")
        return min(cap, requested)
    return cap


def estimate_credits(residues: int, extra_minutes: float = 0.0) -> float:
    """Rough cost: about a minute of GPU per 150 residues plus a minute of start-up, 3 credits a minute."""
    return round(CREDITS_PER_GPU_MIN * (1.0 + residues / 150.0 + extra_minutes), 2)


def _guard(estimate: float, cap: int) -> dict[str, Any]:
    """Refuse before submitting when the cap or the live balance cannot cover the estimate."""
    if estimate > cap:
        raise StepError(
            f"estimated {estimate} credits is above the per-job cap of {cap}; raise ROWAN_MAX_CREDITS_PER_JOB "
            "(and the max_credits argument) or send a smaller input"
        )
    bal = read_balance()
    if bal["credits_available"] < estimate:
        raise StepError(
            f"insufficient Rowan credits: {bal['credits_available']} available (personal {bal['user_credits']}, "
            f"organization {bal['organization_credits']}, weekly {bal['organization_weekly_credits']}), "
            f"this job needs about {estimate}"
        )
    return bal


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


def _failure_reason(wf: dict) -> str:
    data = wf.get("object_data") if isinstance(wf.get("object_data"), dict) else {}
    msgs = []
    for m in data.get("messages") or []:
        if isinstance(m, dict) and (m.get("title") or m.get("body")):
            msgs.append(f"{m.get('title', '')}: {m.get('body', '')}".strip(": "))
    if msgs:
        return "; ".join(msgs)[:500]
    log = str(wf.get("object_logfile") or "").strip().splitlines()
    return " | ".join(line.strip() for line in log[-4:] if line.strip())[:500]


def run_workflow(ctx: Ctx, workflow_type: str, workflow_data: dict, name: str, max_credits: int, what: str) -> dict:
    """Submit, poll until a terminal state, cancel on request. Returns the final workflow JSON."""
    wf = _call(
        "POST",
        "/workflow",
        {"workflow_type": workflow_type, "workflow_data": workflow_data, "name": name, "max_credits": max_credits},
        what=f"{what} submit",
    )
    uuid = wf.get("uuid") if isinstance(wf, dict) else None
    if not isinstance(uuid, str) or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", uuid):
        raise StepError(f"Rowan {what} submit: no workflow uuid in the answer")
    ctx.log(f"Rowan {what} submitted: workflow {uuid} (max {max_credits} credits)")
    started = time.monotonic()
    last_state, last_log = None, started
    while True:
        if ctx.cancelled():
            try:
                _call("POST", f"/workflow/{uuid}/stop", what=f"{what} stop")
            except StepError:
                pass
            raise StepError(f"cancelled (Rowan workflow {uuid} was asked to stop)")
        wf = _call("GET", f"/workflow/{uuid}", what=f"{what} status")
        status = wf.get("object_status") if isinstance(wf, dict) else None
        state = _STATE.get(status, str(status))
        now = time.monotonic()
        if state != last_state or now - last_log >= 60:
            ctx.log(f"Rowan {what} {state} after {int(now - started)} s")
            last_state, last_log = state, now
        if status in _TERMINAL:
            break
        if now - started > MAX_RUN_S:
            try:
                _call("POST", f"/workflow/{uuid}/stop", what=f"{what} stop")
            except StepError:
                pass
            raise StepError(f"Rowan workflow {uuid} ran longer than {MAX_RUN_S // 60} minutes; asked it to stop")
        _nap(ctx, POLL_S)
    if status != _OK:
        reason = _failure_reason(wf)
        raise StepError(f"Rowan {what} {state} (workflow {uuid}, {wf.get('credits_charged')} credits charged)" + (f": {reason}" if reason else ""))
    ctx.log(f"Rowan {what} completed: {wf.get('credits_charged')} credits, {wf.get('elapsed')} s")
    return wf


# ------------------------------------------------------------------ structures


def _atom_name(atom: dict) -> str:
    return str(atom.get("name") or atom.get("element") or "X")


def protein_json_to_pdb(protein: dict, keep_hydrogens: bool = False) -> str:
    """PDB text from Rowan's structure JSON (models -> polymer/non_polymer -> residues -> atoms).

    Polymer atoms are ATOM, ligands and ions HETATM. Hydrogens are dropped by default (Rowan
    protonates co-folding outputs); chain ids are cut to one character.
    """
    data = protein.get("data") if isinstance(protein.get("data"), dict) else protein
    models = data.get("models") if isinstance(data, dict) else None
    if not models or not isinstance(models, list) or not isinstance(models[0], dict):
        raise StepError("Rowan structure has no models")
    model = models[0]
    records: list[tuple[int, str, str, str, int, dict]] = []  # serial, group, chain, resname, resnum, atom
    for chain_key, poly in (model.get("polymer") or {}).items():
        chain = str((poly.get("internal_id") or chain_key) or "A")[:1]
        for res_key, res in (poly.get("residues") or {}).items():
            tail = str(res_key).split(".", 1)[-1]
            try:
                num = int(re.sub(r"[^0-9-]", "", tail) or 0)
            except ValueError:
                num = 0
            for serial, atom in (res.get("atoms") or {}).items():
                records.append((int(serial), "ATOM  ", chain, str(res.get("name") or "UNK"), num, atom))
    for key, comp in (model.get("non_polymer") or {}).items():
        chain = str(comp.get("polymer") or "Z")[:1]
        tail = str(key).split(".", 1)[-1]
        try:
            num = int(re.sub(r"[^0-9-]", "", tail) or 1)
        except ValueError:
            num = 1
        for serial, atom in (comp.get("atoms") or {}).items():
            records.append((int(serial), "HETATM", chain, str(comp.get("name") or "LIG"), num, atom))
    if len(records) > MAX_ATOMS:
        raise StepError("Rowan structure has too many atoms")
    records.sort(key=lambda r: r[0])
    lines: list[str] = []
    n = 0
    last_chain = None
    for _serial, group, chain, resname, num, atom in records:
        element = str(atom.get("element") or "").strip().capitalize()
        if element == "H" and not keep_hydrogens:
            continue
        try:
            x, y, z = float(atom["x"]), float(atom["y"]), float(atom["z"])
        except (KeyError, TypeError, ValueError):
            raise StepError("Rowan structure has an atom without coordinates") from None
        if last_chain is not None and chain != last_chain and group == "ATOM  ":
            lines.append("TER")
        last_chain = chain
        name = _atom_name(atom)
        aname = f" {name:<3}" if len(element) <= 1 and len(name) < 4 else f"{name:<4}"[:4]
        n += 1
        occ = _num(atom.get("occupancy"))
        bfac = _num(atom.get("bvalue"))
        lines.append(
            f"{group}{n % 100000:5d} {aname} {resname[:3]:>3} {chain}{num % 10000:4d}    "
            f"{x:8.3f}{y:8.3f}{z:8.3f}{1.0 if occ is None else occ:6.2f}{0.0 if bfac is None else bfac:6.2f}"
            f"          {element[:2]:>2}"
        )
    if not lines:
        raise StepError("Rowan structure had no heavy atoms")
    return "\n".join(lines) + "\nEND\n"


def fetch_structure(uuid: str, workflow_uuid: str) -> str:
    if not isinstance(uuid, str) or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", uuid):
        raise StepError("Rowan result has no structure uuid")
    q = urllib.parse.urlencode({"workflow_uuid": workflow_uuid})
    return protein_json_to_pdb(_call("GET", f"/protein/{uuid}?{q}", what="structure download"))


# ------------------------------------------------------------------ cofold

_AA = re.compile(r"[A-Za-z]+")
_SMILES = re.compile(r"[A-Za-z0-9@+\-\[\]\(\)=#$%/\\.:*]+")


def _clean_chains(chains: Any) -> list[tuple[str, str]]:
    if not isinstance(chains, dict) or not chains:
        raise StepError('chains must be an object like {"A": "SEQUENCE", "B": "SEQUENCE"}')
    if len(chains) > MAX_CHAINS:
        raise StepError(f"at most {MAX_CHAINS} chains")
    out = []
    for cid, seq in chains.items():
        text = re.sub(r"\s+", "", str(seq)).upper()
        if not text or not _AA.fullmatch(text):
            raise StepError(f"chain {cid} must be a protein sequence of letters")
        if len(text) > MAX_SEQ:
            raise StepError(f"chain {cid} is longer than {MAX_SEQ} residues")
        out.append((str(cid), text))
    return out


def _smiles_list(value: Any) -> list[str]:
    if value in (None, ""):
        return []
    items = value if isinstance(value, list) else re.split(r"[\s,]+", str(value).strip())
    out = [str(s).strip() for s in items if str(s).strip()]
    if len(out) > 4:
        raise StepError("at most 4 ligands")
    for s in out:
        if len(s) > 400 or not _SMILES.fullmatch(s):
            raise StepError(f"ligand SMILES looks wrong: {s[:40]!r}")
    return out


def _cofold(args: dict, ctx: Ctx) -> Result:
    chains = _clean_chains(args.get("chains"))
    smiles = _smiles_list(args.get("ligand_smiles"))
    model = str(args.get("model") or "boltz_2")
    samples = int(args.get("num_samples") or 1)
    if not 1 <= samples <= MAX_STRUCTURES:
        raise StepError(f"num_samples must be 1 to {MAX_STRUCTURES}")
    residues = sum(len(s) for _, s in chains)
    estimate = estimate_credits(residues, 0.5 * len(smiles) + 0.3 * (samples - 1))
    cap = credit_cap(args.get("max_credits"))
    _guard(estimate, cap)
    ctx.log(f"Rowan co-fold {model}: {len(chains)} chain(s), {residues} residues, {len(smiles)} ligand(s), ~{estimate} credits")
    data = {
        "initial_protein_sequences": [s for _, s in chains],
        "initial_smiles_list": smiles,
        "model": model,
        "use_msa_server": bool(args.get("use_msa_server", True)),
        "use_potentials": False,
        "num_samples": samples if samples > 1 else None,
        "do_pose_refinement": False,
        "compute_strain": False,
        "contact_constraints": [],
        "pocket_constraints": [],
        "bond_constraints": [],
        "templates": [],
    }
    if smiles and args.get("affinity"):
        data["ligand_binding_affinity_index"] = 0
    wf = run_workflow(ctx, "protein_cofolding", data, "proteinrouter-cofold", cap, "co-fold")
    uuid = wf["uuid"]
    result = wf.get("object_data") if isinstance(wf.get("object_data"), dict) else {}
    predictions = [r for r in (result.get("cofolding_results") or []) if isinstance(r, dict)]
    primary = predictions[0] if predictions else result
    struct_uuids = [p.get("predicted_structure_uuid") for p in predictions if p.get("predicted_structure_uuid")][:MAX_STRUCTURES]
    if not struct_uuids and result.get("predicted_structure_uuid"):
        struct_uuids = [result["predicted_structure_uuid"]]
    if not struct_uuids:
        raise StepError(f"Rowan co-fold finished but returned no structure (workflow {uuid})")
    files = {f"model_{i}.pdb": fetch_structure(u, uuid) for i, u in enumerate(struct_uuids)}
    scores = primary.get("scores") if isinstance(primary.get("scores"), dict) else (result.get("scores") or {})
    n_chains = len(chains) + len(smiles)
    iptm = _unit(scores.get("iptm")) if n_chains > 1 else None  # Rowan reports 0.0 for a lone chain
    plddt = _unit(scores.get("avg_lddt"))
    if plddt is None:
        per_res = [v for v in (primary.get("lddt") or []) if _num(v) is not None]
        plddt = _unit(sum(per_res) / len(per_res)) if per_res else None
    affinity = primary.get("affinity_score") if isinstance(primary.get("affinity_score"), dict) else None
    out = {
        "ptm": _unit(scores.get("ptm")),
        "iptm": iptm,
        "plddt": plddt,
        "confidence": _unit(scores.get("confidence_score")),
        "affinity": {k: v for k, v in affinity.items() if _num(v) is not None} if affinity else None,
        "n_structures": len(files),
        "structure_file": ctx.rel("model_0.pdb"),
        "structure_files": [ctx.rel(name) for name in files],
        "structure_format": "pdb",
        "job_id": uuid,
        "provider_state": _STATE[_OK],
        "credits_charged": _num(wf.get("credits_charged")),
        "elapsed_s": _num(wf.get("elapsed")),
    }
    return Result(out, files)


# ------------------------------------------------------------------ binder design (BoltzGen)

PROTOCOLS = ("protein-anything", "peptide-anything", "nanobody-anything", "protein-small_molecule")


def _binder_design(args: dict, ctx: Ctx) -> Result:
    target = re.sub(r"\s+", "", str(args.get("target_sequence") or "")).upper()
    if not target or not _AA.fullmatch(target) or len(target) > MAX_SEQ:
        raise StepError(f"target_sequence must be a protein sequence of letters, at most {MAX_SEQ} residues")
    length = str(args.get("binder_length") or "70..100").strip()
    if not re.fullmatch(r"\d{1,3}(\.\.\d{1,3})?", length):
        raise StepError("binder_length must look like '70..100' or '80'")
    protocol = str(args.get("protocol") or "protein-anything")
    num = int(args.get("num_designs") or 4)
    budget = int(args.get("budget") or min(num, 2))
    if not 1 <= num <= 20 or not 1 <= budget <= num:
        raise StepError("num_designs must be 1 to 20 and budget 1 to num_designs")
    # BoltzGen on Rowan runs on GPU for each design plus a refolding pass; this is a guess to be replaced by a measured one
    estimate = round(CREDITS_PER_GPU_MIN * (2.0 + 0.75 * num + len(target) / 200.0), 2)
    cap = credit_cap(args.get("max_credits"))
    _guard(estimate, cap)
    ctx.log(f"Rowan binder design {protocol}: target {len(target)} residues, {num} designs, ~{estimate} credits")
    data = {
        "binder_design_input": {
            "protein_entities": [{"id": "B", "sequence": length}, {"id": "A", "sequence": target}],
            "ligand_entities": [],
            "file_entities": [],
            "constraints": [],
        },
        "binder_design_settings": {"protocol": protocol, "num_designs": num, "budget": budget},
    }
    wf = run_workflow(ctx, "protein_binder_design", data, "proteinrouter-binder", cap, "binder design")
    uuid = wf["uuid"]
    result = wf.get("object_data") if isinstance(wf.get("object_data"), dict) else {}
    binders = [b for b in (result.get("generated_binders") or []) if isinstance(b, dict)][:budget]
    if not binders:
        raise StepError(f"Rowan binder design finished with no designs (workflow {uuid})")
    sequences: list[str] = []
    scores: list[float | None] = []
    files: dict[str, str] = {}
    paths: list[str] = []
    rows = []
    for i, b in enumerate(binders):
        seqs = b.get("binder_sequences") or []
        seq = (seqs[0].get("sequence") if seqs and isinstance(seqs[0], dict) else None) or b.get("binder_sequence")
        sc = b.get("scores") if isinstance(b.get("scores"), dict) else {}
        sequences.append(str(seq or ""))
        scores.append(_num(sc.get("quality_score")))
        rows.append({"iptm": _unit(sc.get("iptm")), "design_ptm": _unit(sc.get("design_ptm")), "min_interaction_pae": _num(sc.get("min_interaction_pae")),
                     "num_filters_passed": sc.get("num_filters_passed")})
        if b.get("bound_structure"):
            name = f"design_{i}.pdb"
            files[name] = fetch_structure(str(b["bound_structure"]), uuid)
            paths.append(ctx.rel(name))
    order = sorted(range(len(sequences)), key=lambda i: -(scores[i] if scores[i] is not None else -1.0))
    return Result(
        {
            "sequences": [sequences[i] for i in order],
            "scores": [scores[i] for i in order],
            "design_metrics": [rows[i] for i in order],
            "structure_file": paths[order[0]] if paths and order[0] < len(paths) else (paths[0] if paths else None),
            "structure_files": paths,
            "structure_format": "pdb" if paths else None,
            "binder_chain": "B",
            "n_designs": len(sequences),
            "job_id": uuid,
            "provider_state": _STATE[_OK],
            "credits_charged": _num(wf.get("credits_charged")),
            "elapsed_s": _num(wf.get("elapsed")),
        },
        files,
    )


TOOLS: list[Tool] = [
    Tool(
        "rowan.balance",
        "Live Rowan credit balance and plan (free, read-only). Use it to check before a co-fold or design step.",
        "ok",
        (),
        {
            "credits_available": "personal + organization + weekly credits, the number the submit guard uses",
            "user_credits": "personal credits (the SDK shows only this one)",
            "organization_credits": "organization credits",
            "organization_weekly_credits": "organization weekly allowance left",
            "plan": "subscription plan name",
            "max_concurrency": "jobs the account may run at once",
            "enabled_workflows": "workflow slugs the account may submit (the API's own list; MSA is listed but refused)",
        },
        handler=_balance_tool,
        timeout_s=120,
        note="Reads GET /user/me. The SDK's whoami() credits field is 0.0 while the organization holds the real balance, so this tool adds them up.",
    ),
    Tool(
        "rowan.cofold",
        "Co-fold proteins (and optionally a small-molecule ligand) with Boltz-2 on Rowan. Same `chains` argument as nvidia.boltz2, so they are interchangeable. Returns the complex as a PDB plus ptm, iptm and plddt.",
        "ok",
        (
            P("chains", "json", 'object of chain id to protein sequence, e.g. {"A": "SEQ", "B": "SEQ"}; Rowan names the chains A, B, ... in this order', required=True),
            P("ligand_smiles", "string", "optional ligand SMILES (several: separate with spaces or commas, at most 4)"),
            P("model", "string", "co-folding model", default="boltz_2", choices=("boltz_2", "chai_1r", "openfold_3", "boltz_1")),
            P("num_samples", "integer", "structures to sample", default=1, maximum=5),
            P("use_msa_server", "boolean", "build an MSA on Rowan's server (better accuracy, a little slower)", default=True),
            P("affinity", "boolean", "ask Boltz for a binding-affinity estimate of the first ligand (needs ligand_smiles)", default=False),
            P("max_credits", "integer", "cap for this job in credits; the env var ROWAN_MAX_CREDITS_PER_JOB (default 20) is the ceiling"),
        ),
        {
            "ptm": "predicted TM score, 0 to 1",
            "iptm": "interface pTM, 0 to 1; null for a single chain without ligand",
            "plddt": "mean pLDDT, 0 to 1",
            "confidence": "Rowan's aggregate confidence, 0 to 1",
            "affinity": "object of predicted affinity values (pIC50, probability), or null; a prediction, not a measurement",
            "n_structures": "structures returned",
            "structure_file": "run-relative path of the first model (PDB, heavy atoms only); pass it to any `structure` argument",
            "structure_files": "run-relative paths of every sampled model",
            "structure_format": '"pdb"',
            "job_id": "Rowan workflow uuid",
            "provider_state": '"completed"',
            "credits_charged": "credits the job cost",
            "elapsed_s": "seconds the job ran",
        },
        handler=_cofold,
        timeout_s=2100,
        note=(
            "Costs credits (3 per GPU minute). Ran twice through the flow engine on 27 Nov on ubiquitin: 72 to 84 s, 3.6 and 4.2 credits, "
            "ptm 0.91 to 0.92, plddt 0.93. Before every submit the live balance is read and the call is refused if it cannot cover the "
            "estimate (about 3 x (1 + residues/150) credits). Only boltz_2 and a single chain were run; a ligand, several chains and other "
            "models are unrun."
        ),
    ),
    Tool(
        "rowan.binder_design",
        "Design binders against a protein target sequence with BoltzGen on Rowan. Returns binder sequences ranked by BoltzGen quality score (higher is better) and the bound complexes as PDB.",
        "untested",
        (
            P("target_sequence", "string", "target protein sequence", required=True),
            P("binder_length", "string", "binder length as '70..100' (range) or '80'", default="70..100"),
            P("protocol", "string", "BoltzGen protocol", default="protein-anything", choices=PROTOCOLS),
            P("num_designs", "integer", "designs to generate", default=4, maximum=20),
            P("budget", "integer", "designs kept in the final diversity-optimized set (at most num_designs)", default=2, maximum=20),
            P("max_credits", "integer", "cap for this job in credits; ROWAN_MAX_CREDITS_PER_JOB (default 20) is the ceiling"),
        ),
        {
            "sequences": "binder sequences, best first",
            "scores": "BoltzGen quality_score aligned with `sequences`, higher is better, null if missing",
            "design_metrics": "list aligned with `sequences` of iptm, design_ptm, min_interaction_pae, num_filters_passed",
            "structure_file": "run-relative path of the best design's bound complex (PDB)",
            "structure_files": "run-relative paths of the complexes",
            "structure_format": '"pdb"',
            "binder_chain": '"B"',
            "n_designs": "designs returned",
            "job_id": "Rowan workflow uuid",
            "provider_state": '"completed"',
            "credits_charged": "credits the job cost",
            "elapsed_s": "seconds the job ran",
        },
        handler=_binder_design,
        timeout_s=2100,
        risk="high",
        risk_reason="a core design step on paid credits that has never run: the credit estimate is a guess and the default 20-credit cap may stop a larger job early.",
        note=(
            "Enabled on the account (listed by rowan.balance) but never run: the credit estimate is a guess and the default cap of 20 "
            "credits may stop a larger job early. Target is folded from the sequence (no structure input yet)."
        ),
    ),
]
