"""Nebius Scientific AI: sequence design, backbone/binder design and the blocked models.

Shared plumbing (submit, wait, cancel, download) lives in tools/sciai_base.py.
Output field names follow docs/flow-conventions.md, and sciai.proteinmpnn returns
exactly what nvidia.proteinmpnn returns so the two are interchangeable.
"""

from __future__ import annotations

import io
import json
import re
import tarfile
from typing import Any

from proteinrouter.flow.catalog import (
    Ctx,
    P,
    Result,
    StepError,
    Tool,
    load_structure_pdb,
    slice_pdb,
    structure_format,
)
from proteinrouter.flow.tools import sciai_base as base

MAX_SEQUENCES = 32
MAX_FASTA_BYTES = 1_000_000

# --------------------------------------------------------------------------- helpers


def _bounded(value: Any, name: str, low: float, high: float, kind=int):
    try:
        number = kind(value)
    except (TypeError, ValueError):
        raise StepError(f"{name} must be a number") from None
    if not low <= number <= high:
        raise StepError(f"{name} must be between {low} and {high}")
    return number


def _state(out: base.Outputs) -> str:
    """Last provider state. Native calls report it only inside the result's `operation` object."""
    op = out.op if isinstance(out.op, dict) else {}
    nested = (out.result.get("operation") or {}) if isinstance(out.result, dict) else {}
    state = op.get("state") or op.get("status") or (op.get("operation") or {}).get("status") or nested.get("status")
    return str(state or "").lower()


def _provenance(out: base.Outputs) -> dict[str, Any]:
    return {"job_id": out.job_id, "provider_state": _state(out)}


def fasta_records(text: str) -> list[tuple[str, str]]:
    """(header, sequence) pairs; wrapped sequence lines are joined."""
    records: list[tuple[str, str]] = []
    header, chunks = None, []
    for raw in text[:MAX_FASTA_BYTES].splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">"):
            if header is not None:
                records.append((header, "".join(chunks)))
            header, chunks = line[1:], []
        elif header is not None:
            chunks.append(line)
    if header is not None:
        records.append((header, "".join(chunks)))
    return records


def header_numbers(header: str) -> dict[str, float]:
    """`score=0.76 global_score=0.7 seq_recovery=0.59` -> {name: float}."""
    found: dict[str, float] = {}
    for key, val in re.findall(r"([A-Za-z_]+)=(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)(?=[,\s]|$)", header):
        found[key] = float(val)
    return found


def _tar(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _chains_in(pdb: str) -> set[str]:
    return {line[21] for line in pdb.splitlines() if line.startswith("ATOM") and len(line) > 21}


def _fasta_text(value: str) -> tuple[str, str]:
    """Accept a bare sequence or one FASTA record; return (header, sequence)."""
    records = fasta_records(value) if value.lstrip().startswith(">") else [("target", "".join(value.split()))]
    if len(records) != 1 or not records[0][1]:
        raise StepError("give exactly one protein sequence (bare or as one FASTA record)")
    header, seq = records[0]
    seq = seq.upper()
    if not re.fullmatch(r"[ACDEFGHIKLMNPQRSTVWY]+", seq):
        raise StepError("sequence must use the 20 standard amino-acid letters only")
    return (header.split()[0] if header.split() else "target"), seq


def _native_payload(out: base.Outputs) -> dict[str, Any]:
    """The JSON body of a `*_native` result (it comes as one artifact, not a manifest)."""
    body = out.result.get("result") if isinstance(out.result, dict) else None
    if isinstance(body, dict) and "mfasta" in body:  # small results come inline instead of as an artifact
        return body
    art = (body.get("artifact") if isinstance(body, dict) else None) or {}
    if not art.get("artifact_id"):
        raise StepError(f"{out.job_id} finished but returned no result artifact")
    try:
        return json.loads(base.download(art["artifact_id"]))
    except json.JSONDecodeError:
        raise StepError(f"{out.job_id} result artifact is not JSON") from None


def _structure_target(args: dict, ctx: Ctx, chain: str | None = None, residues: str | None = None) -> str:
    return slice_pdb(load_structure_pdb(str(args["structure"]), ctx), chain, residues)


# ------------------------------------------------------------------- ProteinMPNN


def _proteinmpnn(args: dict, ctx: Ctx) -> Result:
    chain = (args.get("chain") or "").strip() or None
    pdb = _structure_target(args, ctx, chain, args.get("residues"))
    call = {
        "input_pdb": pdb,
        "num_seq_per_target": _bounded(args.get("num_sequences", 8), "num_sequences", 1, MAX_SEQUENCES),
        "sampling_temp": _bounded(args.get("temperature", 0.1), "temperature", 0.01, 1.0, float),
        "random_seed": _bounded(args.get("seed", 1), "seed", 1, 2_147_483_647),
    }
    if chain:
        call["input_pdb_chains"] = [chain]
    out = base.run_native(ctx, "infer_proteinmpnn_native", call, timeout_s=900)
    raw = _native_payload(out)
    records = fasta_records(str(raw.get("mfasta", "")))
    designed = records[1:]  # the first record is the native input sequence
    if not designed:
        raise StepError("ProteinMPNN returned no designed sequences")
    sequences = [seq for _, seq in designed]
    scores = [float(x) for x in (raw.get("scores") or [])]
    if len(scores) != len(sequences):  # fall back to the FASTA headers
        scores = [header_numbers(h).get("score") for h, _ in designed]
        if any(s is None for s in scores):
            raise StepError("ProteinMPNN scores do not line up with the sequences")
    recovery = [header_numbers(h).get("seq_recovery") for h, _ in designed]
    fasta = "".join(f">mpnn_{i + 1}\n{s}\n" for i, s in enumerate(sequences))
    return Result(
        {
            "sequences": sequences,
            "scores": scores,
            "seq_recovery": recovery,
            "count": len(sequences),
            "native": records[0][1],
            **_provenance(out),
        },
        {"designs.fasta": fasta},
    )


# ------------------------------------------------------- AntiFold and ESM-IF1


def _inverse_fold(model_id: str, args: dict, ctx: Ctx) -> Result:
    pdb = _structure_target(args, ctx)
    nanobody = (args.get("nanobody_chain") or "").strip()
    heavy = (args.get("heavy_chain") or "").strip()
    light = (args.get("light_chain") or "").strip()
    antigen = (args.get("antigen_chain") or "").strip()
    if nanobody and (heavy or light):
        raise StepError("give nanobody_chain, or heavy_chain (and light_chain), not both")
    if not nanobody and not heavy:
        raise StepError("give nanobody_chain (a VHH) or heavy_chain (and light_chain) of the antibody to redesign")
    present = _chains_in(pdb)
    for label, chain in (("nanobody_chain", nanobody), ("heavy_chain", heavy), ("light_chain", light), ("antigen_chain", antigen)):
        if chain and chain not in present:
            raise StepError(f"{label} {chain} is not in the structure (chains: {', '.join(sorted(present))})")
    params: dict[str, Any] = {
        "pdb_file": "complex.pdb",
        "nanobody_mode": bool(nanobody),
        "regions": str(args.get("regions") or "CDR1 CDR2 CDR3"),
        "num_seq_per_target": _bounded(args.get("num_sequences", 8), "num_sequences", 1, MAX_SEQUENCES),
        "sampling_temp": f"{_bounded(args.get('temperature', 0.2), 'temperature', 0.01, 2.0, float):.2f}",
        "seed": _bounded(args.get("seed", 42), "seed", 0, 4_294_967_295),
    }
    if not re.fullmatch(r"(CDR[123]|FWH?[1-4]|FWL?[1-4])( (CDR[123]|FWH?[1-4]|FWL?[1-4]))*", params["regions"]):
        raise StepError("regions must be space-separated names like 'CDR1 CDR2 CDR3'")
    for key, chain in (("nanobody_chain", nanobody), ("heavy_chain", heavy), ("light_chain", light), ("antigen_chain", antigen)):
        if chain:
            params[key] = chain
    out = base.run_batch(
        ctx, model_id, "inverse-fold", params,
        [("workload", "inverse-folding-tar/v1", "application/x-tar", _tar({"complex.pdb": pdb}))],
        timeout_s=2400,
    )
    fasta_name = next((n for n, data in out.files.items() if data.lstrip().startswith(b">")), None)
    if fasta_name is None:
        raise StepError(f"{out.job_id} returned no FASTA file (artifacts: {', '.join(sorted(out.files)) or 'none'})")
    records = fasta_records(out.text(fasta_name))
    native = next((seq for h, seq in records if "sample=" not in h), "")
    designed = [(h, seq) for h, seq in records if "sample=" in h]
    if not designed:
        raise StepError(f"{model_id} returned no designed sequences")
    numbers = [header_numbers(h) for h, _ in designed]
    muts = [m.group(1).split(",") if (m := re.search(r"mutations=(\S*)", h)) and m.group(1) else [] for h, _ in designed]
    files = {"designs.fasta": "".join(f">{model_id}_{i + 1}\n{s}\n" for i, (_, s) in enumerate(designed))}
    csv_name = next((n for n, data in out.files.items() if data.startswith(b"pdb_posins,")), None)
    if csv_name:
        files["log_probs.csv"] = out.text(csv_name)
    data = {
        "sequences": [seq for _, seq in designed],
        "scores": [n.get("score") for n in numbers],
        "global_scores": [n.get("global_score") for n in numbers],
        "seq_recovery": [n.get("seq_recovery") for n in numbers],
        "mutations": muts,
        "count": len(designed),
        "native": native,
        **_provenance(out),
    }
    if csv_name:
        data["log_probs_file"] = ctx.rel("log_probs.csv")
    return Result(data, files)


def _antifold(args: dict, ctx: Ctx) -> Result:
    return _inverse_fold("antifold", args, ctx)


def _esm_if1(args: dict, ctx: Ctx) -> Result:
    return _inverse_fold("esm-if1", args, ctx)


# ------------------------------------------------------------------ RFdiffusion


def _rfdiffusion(args: dict, ctx: Ctx) -> Result:
    contigs = " ".join(str(args["contigs"]).split())
    if not re.fullmatch(r"[A-Za-z0-9/-]+( [A-Za-z0-9/-]+)*", contigs) or len(contigs) > 256:
        raise StepError("contigs must look like '50-50' or 'B1-115/0 60-60'")
    hotspots = [str(h).strip() for h in (args.get("hotspots") or [])]
    for h in hotspots:
        if not re.fullmatch(r"[A-Za-z][0-9]{1,5}", h):
            raise StepError(f"hotspot {h!r} must look like B30 (chain letter then residue number)")
    params: dict[str, Any] = {
        "schema": "fs2-serve.nebius.ai/rfdiffusion-parameters/v1",
        "contigs": [contigs],
        "num_designs": _bounded(args.get("num_designs", 1), "num_designs", 1, 8),
        "seed": _bounded(args.get("seed", 1), "seed", 0, 1_000_000),
        "diffuser_T": _bounded(args.get("diffuser_T", 50), "diffuser_T", 1, 200),
    }
    if args.get("structure"):
        pdb = _structure_target(args, ctx, (args.get("chain") or "").strip() or None)
        if not hotspots:
            raise StepError("this Nebius tool needs hotspots when a target structure is given, e.g. [\"B30\", \"B50\"]")
        data = pdb.encode()
        entry = ("target_structure", "protein-structure-pdb/v1", "chemical/x-pdb", data)
        try:  # the contract wants the uploaded artifact's id in the parameters; identical bytes give the same id
            ref = base.sciai.upload(base.client(), "rfdiffusion", data, "chemical/x-pdb")
        except base.sciai.SciAIError as exc:
            raise StepError(f"target upload failed: {str(exc)[:300]}") from None
        params.update(operation="scaffold-motif", input_pdb_artifact_id=ref["artifact_id"], hotspot_residues=hotspots)
    else:
        if hotspots:
            raise StepError("hotspots only make sense with a target structure")
        entry = ("design_constraint", "rfdiffusion-design-constraint/v1", "text/plain", b"unconditional design\n")
        params["operation"] = "design-backbone"
    out = base.run_batch(ctx, "rfdiffusion", params["operation"], params, [entry], timeout_s=2400)
    structures = sorted(
        (n for n in out.files if re.fullmatch(r"design-\d+-structure", n)), key=lambda n: int(n.split("-")[1])
    )
    if not structures:
        raise StepError(f"{out.job_id} returned no design structures (artifacts: {', '.join(sorted(out.files)) or 'none'})")
    files = {f"design_{i}.pdb": out.text(n) for i, n in enumerate(structures)}
    info: dict[str, Any] = {}
    first_result = next((n for n in out.files if re.fullmatch(r"design-\d+-result", n)), None)
    if first_result:
        info = out.json(first_result)
    design = info.get("design") or {}
    return Result(
        {
            "structure_file": ctx.rel("design_0.pdb"),
            "structure_format": structure_format(files["design_0.pdb"]),
            "structure_files": [ctx.rel(n) for n in files],
            "n_designs": len(files),
            "residue_count": design.get("residue_count"),
            "chains": design.get("chains"),
            "motif_ca_rmsd": design.get("motif_ca_rmsd_angstrom"),
            "checkpoint": (info.get("checkpoint") or {}).get("artifact_id"),
            "model_seconds": info.get("model_ready_seconds"),
            **_provenance(out),
        },
        files,
    )


# ------------------------------------------------------------------------- RFD4


def _glycine_cif(length: int) -> str:
    from proteinrouter.nvidia_rfd4 import glycine_backbone_cif

    return glycine_backbone_cif(length)


def _rfd4(args: dict, ctx: Ctx) -> Result:
    cif = args.get("annotated_cif")
    if cif:
        text = base_text = str(cif)
        if "_atom_site" not in text:
            raise StepError("annotated_cif must be mmCIF text with an _atom_site loop")
        if len(text) > 5_000_000:
            raise StepError("annotated_cif is over 5 MB")
    else:
        text = _glycine_cif(_bounded(args.get("length", 60), "length", 20, 300))
    params = {
        "num_replicates": _bounded(args.get("num_replicates", 1), "num_replicates", 1, 8),
        "batch_size": 1,
        "nsteps": 60,
        "seed": _bounded(args.get("seed", 1), "seed", 0, 4_294_967_295),
    }
    if args.get("recycle_strategy"):
        params["recycle_strategy"] = str(args["recycle_strategy"])
    out = base.run_batch(
        ctx, "rfd4-proteina", "generate", params,
        [("annotated-cif", "rfd4-proteina-annotated-cif/v1", "chemical/x-cif", text.encode())],
        timeout_s=3600,
    )
    return _parse_generic_designs(out, ctx)


def _parse_generic_designs(out: base.Outputs, ctx: Ctx) -> Result:
    """Structures and sequences from an output manifest whose layout we only know by content."""
    files: dict[str, str] = {}
    structures: list[str] = []
    sequences: list[str] = []
    for name, data in sorted(out.files.items()):
        if len(data) > 8_000_000:
            continue
        try:
            text = data.decode()
        except UnicodeDecodeError:
            continue
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)
        head = text.lstrip()[:200]
        if "_atom_site" in text[:200000] or head.startswith("data_"):
            fname = safe if safe.endswith((".cif", ".mmcif")) else safe + ".cif"
            files[fname] = text
            structures.append(fname)
        elif text.startswith("ATOM") or "\nATOM  " in text[:2000]:
            fname = safe if safe.endswith(".pdb") else safe + ".pdb"
            files[fname] = text
            structures.append(fname)
        elif head.startswith(">"):
            files[safe if "." in safe else safe + ".fasta"] = text
            sequences += [seq for _, seq in fasta_records(text)]
        else:
            files[safe if "." in safe else safe + ".json"] = text
            try:
                found = json.loads(text)
            except json.JSONDecodeError:
                continue
            sequences += _sequences_in_json(found)
    if not structures and not sequences:
        raise StepError(f"{out.job_id} returned nothing we can parse (artifacts: {', '.join(sorted(out.files)) or 'none'})")
    data: dict[str, Any] = {"n_designs": len(structures), **_provenance(out)}
    if structures:
        data["structure_file"] = ctx.rel(structures[0])
        data["structure_format"] = structure_format(files[structures[0]])
        data["structure_files"] = [ctx.rel(n) for n in structures]
    if sequences:
        data["sequences"] = sequences
    return Result(data, files)


def _sequences_in_json(node: Any, depth: int = 0) -> list[str]:
    if depth > 6:
        return []
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, str) and key.lower() in {"sequence", "binder_sequence", "seq"} and re.fullmatch(r"[A-Z]{10,2000}", value):
                found.append(value)
            else:
                found += _sequences_in_json(value, depth + 1)
    elif isinstance(node, list):
        for item in node[:500]:
            found += _sequences_in_json(item, depth + 1)
    return found


# ----------------------------------------------------------------------- Mosaic


def _mosaic(args: dict, ctx: Ctx) -> Result:
    header, seq = _fasta_text(str(args["target_sequence"]))
    hotspots = args["hotspots"]
    if not isinstance(hotspots, list) or not hotspots:
        raise StepError("hotspots must be a non-empty list of 1-based target positions")
    spots = sorted({_bounded(h, "hotspot", 1, len(seq)) for h in hotspots})
    params = {
        "schema": "fs2-serve.nebius.ai/mosaic-boltz2-proteinmpnn-parameters/v1",
        "shard_count": _bounded(args.get("shard_count", 1), "shard_count", 1, 8),
        "base_seed": _bounded(args.get("seed", 1), "seed", 0, 2_147_483_647),
        "hotspots": spots,
        "binder_length": _bounded(args.get("binder_length", 60), "binder_length", 40, 200),
        "optimizer_steps": _bounded(args.get("optimizer_steps", 20), "optimizer_steps", 20, 500),
    }
    out = base.run_batch(
        ctx, "mosaic", "design-binder", params,
        [("target_sequence", "protein-sequence-fasta/v1", "text/x-fasta", f">{header}\n{seq}\n".encode())],
        timeout_s=3600,
    )
    return _parse_generic_designs(out, ctx)


# -------------------------------------------------------------------- the tools

_STRUCTURE = (
    "`pdb:7DJN` (also 8Z8V, 8OI2; any other PDB id: run `local.crop_structure` first, it fetches ANY id from RCSB for free and its `structure_file` is passed on as `file:<path>`), "
    "`file:<path inside this run>`, or inline PDB/mmCIF text"
)
_FOLD_PARAMS = (
    P("structure", "structure", "complex structure (" + _STRUCTURE + ") holding the antibody/VHH and, if given, its antigen", required=True),
    P("nanobody_chain", "string", "chain id of the VHH to redesign, e.g. B (use this OR heavy_chain)"),
    P("heavy_chain", "string", "chain id of an antibody heavy chain to redesign"),
    P("light_chain", "string", "chain id of the paired light chain"),
    P("antigen_chain", "string", "chain id of the antigen, used as context"),
    P("regions", "string", "regions to redesign, space separated", default="CDR1 CDR2 CDR3"),
    P("num_sequences", "integer", "sequences to sample", default=8, maximum=MAX_SEQUENCES),
    P("temperature", "number", "sampling temperature", default=0.2),
    P("seed", "integer", "random seed", default=42),
)
_FOLD_RETURNS = {
    "sequences": "list of designed full-chain sequences (redesigned regions only differ from the input)",
    "scores": "list aligned with sequences: model `score` over the redesigned regions; lower is better (a mean negative log-likelihood, so native-like sequences score high; inferred from the output, not documented)",
    "global_scores": "list aligned with sequences: `global_score` over the whole chain, same direction as scores",
    "seq_recovery": "list aligned with sequences: fraction of residues equal to the input, 0 to 1",
    "mutations": "list aligned with sequences: list of changes like H:S36N",
    "count": "number designed",
    "native": "input chain sequence",
    "log_probs_file": "run-relative CSV of per-residue log-probabilities",
    "job_id": "Nebius operation id",
    "provider_state": "last operation state reported",
}

TOOLS = [
    Tool(
        "sciai.proteinmpnn",
        "ProteinMPNN on Nebius (native endpoint): design sequences for an existing backbone. Same inputs and outputs as nvidia.proteinmpnn, so either can be used in a spec.",
        "ok",
        (
            P("structure", "structure", _STRUCTURE + "; mmCIF (for example a Boltz-2 model) is converted", required=True),
            P("chain", "string", "keep and redesign only this chain, e.g. A"),
            P("residues", "string", "keep only this residue range, e.g. 4-60"),
            P("num_sequences", "integer", "sequences to design", default=8, maximum=MAX_SEQUENCES),
            P("temperature", "number", "sampling temperature, 0.01 to 1", default=0.1),
            P("seed", "integer", "random seed", default=1),
        ),
        {
            "sequences": "list of designed sequences",
            "scores": "list of ProteinMPNN scores aligned with sequences (lower is better)",
            "seq_recovery": "list aligned with sequences: fraction of the native sequence kept, 0 to 1",
            "count": "number designed",
            "native": "native sequence of the input",
            "job_id": "Nebius operation id",
            "provider_state": "last operation state reported",
        },
        handler=_proteinmpnn,
        note="Pick a chain or residue range for big structures. No `soluble` switch on this route. Prefer nvidia.proteinmpnn when soluble design matters (it has the `soluble` switch; set `soluble: true`).",
    ),
    Tool(
        "sciai.antifold",
        "AntiFold: inverse folding for antibodies and nanobodies. Redesigns the CDRs of a VHH (or Fv) given its structure, optionally with the antigen as context.",
        "ok",
        _FOLD_PARAMS,
        _FOLD_RETURNS,
        handler=_antifold,
        cost_usd=0.0,
        note="Run live on a VHH (nanobody_chain) in about 2 minutes. The heavy_chain/light_chain (Fv) mode is wired but not yet run. Uses the antibody-specific AntiFold weights; good for CDR variants of a known binder, not for de novo binder design.",
    ),
    Tool(
        "sciai.esm_if1",
        "ESM-IF1 inverse folding (via the AntiFold harness): redesigns chains of a nanobody/antibody structure. Same inputs and outputs as sciai.antifold.",
        "ok",
        _FOLD_PARAMS,
        _FOLD_RETURNS,
        handler=_esm_if1,
        note="General (not antibody-tuned) ESM-IF1 weights run through the AntiFold pipeline, so it still needs a VHH or antibody chain id and IMGT-numberable input.",
    ),
    Tool(
        "sciai.rfdiffusion",
        "RFdiffusion v1.1 backbone design on Nebius. With a target structure it designs a binder backbone against hotspot residues; without one it makes an unconditional backbone. Output is backbone only (glycine placeholders): follow with sciai.proteinmpnn.",
        "ok",
        (
            P("contigs", "string", "contig string, e.g. '50-50' (unconditional) or 'B1-115/0 60-60' (keep target chain B, design 60 residues)", required=True),
            P("structure", "structure", "target structure to bind (" + _STRUCTURE + "); omit for an unconditional backbone"),
            P("chain", "string", "keep only this target chain, e.g. B"),
            P("hotspots", "list", "target hotspot residues like [\"B30\", \"B50\"], required with a structure"),
            P("num_designs", "integer", "backbones to generate", default=1, maximum=8),
            P("diffuser_T", "integer", "diffusion steps (more is slower)", default=50, maximum=200),
            P("seed", "integer", "random seed", default=1),
        ),
        {
            "structure_file": "run-relative path of the first backbone (PDB)",
            "structure_format": "pdb",
            "structure_files": "list of run-relative paths, one per design",
            "n_designs": "backbones returned",
            "residue_count": "residues in the first design file (target included when one was given)",
            "chains": "chain ids in the design file; with a target the target keeps its chain and the binder gets a new one (A when the target is B)",
            "motif_ca_rmsd": "CA RMSD of the kept target to the input in angstrom, null without a target",
            "checkpoint": "RFdiffusion checkpoint artifact used",
            "model_seconds": "model time of the first design",
            "job_id": "Nebius operation id",
            "provider_state": "last operation state reported",
        },
        handler=_rfdiffusion,
        note="A cold start can take 5 to 10 minutes. No sequence or score is returned: backbone only.",
    ),
    Tool(
        "sciai.rfd4",
        "RFD4-Proteina generation on Nebius (RFdiffusion4 with Proteina). By default makes an unconditional monomer backbone and sequence of a given length; a pre-annotated CIF can carry conditioning.",
        "untested",
        (
            P("length", "integer", "residues of an unconditional monomer (used when annotated_cif is not given)", default=60, maximum=300),
            P("annotated_cif", "string", "native annotated CIF text with conditioning annotations"),
            P("num_replicates", "integer", "designs to generate", default=1, maximum=8),
            P("recycle_strategy", "string", "upstream recycling preset", choices=("thinking_low", "thinking_medium", "thinking_high")),
            P("seed", "integer", "random seed", default=1),
        ),
        {
            "structure_file": "run-relative path of the first generated structure",
            "structure_format": "pdb or mmcif",
            "structure_files": "list of run-relative structure paths",
            "sequences": "designed sequences found in the output, if any",
            "n_designs": "structures returned",
            "job_id": "Nebius operation id",
            "provider_state": "last operation state reported",
        },
        handler=_rfd4,
        risk="high",
        risk_reason="never started: both ops (2 h smoke, 42 min through this handler) sat QUEUED at stage generate-main on 27 Nov and were cancelled; the rfd4-proteina GPU pool looks unavailable.",
        note="Submit and input are accepted (glycine placeholder CIF passes verify), but no run has finished: on 27 Nov ops op-5b41b58ba25d9091 (smoke, 2 h) and op-8a1c91435ff4d3b2 (through this handler, 42 min) both stayed state running with stage generate-main QUEUED, never started, and were cancelled by us. Other models started within 1 to 2 minutes at the same time, so the rfd4-proteina GPU pool looks unavailable. Output layout is parsed by content and unconfirmed.",
    ),
    Tool(
        "sciai.mosaic",
        "Mosaic binder design on Nebius (Boltz-2 plus ProteinMPNN optimisation) against a target sequence and hotspot positions.",
        "untested",
        (
            P("target_sequence", "string", "target protein sequence, bare or one FASTA record", required=True),
            P("hotspots", "list", "1-based positions in the target sequence, e.g. [8, 44]", required=True),
            P("binder_length", "integer", "binder length, 40 to 200", default=60),
            P("optimizer_steps", "integer", "optimiser steps, 20 to 500", default=20, maximum=500),
            P("shard_count", "integer", "parallel shards", default=1, maximum=8),
            P("seed", "integer", "base seed", default=1),
        ),
        {
            "structure_file": "run-relative path of the first designed complex, if returned",
            "structure_format": "pdb or mmcif",
            "sequences": "binder sequences found in the output, if any",
            "n_designs": "structures returned",
            "job_id": "Nebius operation id",
            "provider_state": "last operation state reported",
        },
        handler=_mosaic,
        risk="high",
        risk_reason="never started: both ops (2 h smoke, 32 min through this handler) sat QUEUED at design-shard-000 and aggregate-main on 27 Nov and were cancelled; the mosaic GPU pool looks unavailable.",
        note="Submit and input are accepted but no run has finished: on 27 Nov ops op-d0cf53a9c9fffd99 (smoke, 2 h) and op-af59f842797b561d (through this handler, 32 min) both stayed state running with stages design-shard-000 and aggregate-main QUEUED, never started, and were cancelled by us. Other models started within 1 to 2 minutes at the same time, so the mosaic GPU pool looks unavailable. Output layout is parsed by content and unconfirmed.",
    ),
    Tool("sciai.bindcraft", "BindCraft binder design.", "blocked",
         note="Submit accepted but admission never completes. Op op-879d5f295c08aee1 sat in SCIENTIFIC_STAGE_ADMISSION_PENDING (admission_slot_held, stages NOT_SUBMITTED) for over an hour on 27 Nov and was cancelled by us. Same asset as pyrosetta_interface (bindcraft-tree), which is not granted to tenant nucleate-hackathon."),
    Tool("sciai.pyrosetta_interface", "Interface scoring (PyRosetta).", "blocked",
         note="Admission fails (retried 27 Nov, op op-0c20f4ee88ce186a): SCIENTIFIC_STAGE_ADMISSION_BLOCKED, \"assets: 'bindcraft-tree' is not granted to tenant 'nucleate-hackathon'\"."),
    Tool("sciai.boltzgen", "BoltzGen binder design.", "blocked",
         note="Retried 27 Nov with three more archive layouts ('./' prefixes, inputs/ subdir with a dir entry, and a ligand-only design.yaml with no structure file at all, protocol protein-small_molecule). verify-inputs passes, then stage configure fails every time: EXECUTION_FAILED, \"scientific artifact leaves its authorized tree\" (ops op-879d72cac33f6a90, op-c858bc9f7ddc7ba1, op-f8f16d8befaca1c5; earlier op-bbcd5d2e7a162347, op-886aac9e38b5a6c9). Failing even for a yaml-only input points at the configure stage image, not our archive. Cancelled by us."),
    Tool("sciai.proteina_complexa", "Proteina-Complexa binder design.", "blocked",
         note="Retried 27 Nov, op op-bbce7ddcfbc1daf9: HTTP 502 SCIENTIFIC_STAGE_ADMISSION_PENDING, \"kubernetes (eu-south1): private input copy: Forbidden\"."),
    Tool("sciai.openfold2", "OpenFold2 folding.", "blocked",
         note="Retried 27 Nov: HTTP 502 SERVERLESS_REQUEST_FAILED, \"kubernetes (eu-south1): trust ConfigMap tenant-nucleate-hackathon/fleet-trust: Forbidden\" (request 8a43c1bc-a84e-475d-9238-8eb900d6eab1)."),
]
