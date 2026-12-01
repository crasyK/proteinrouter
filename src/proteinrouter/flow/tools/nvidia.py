"""Hosted NVIDIA BioNeMo endpoints (free tier, rate limited)."""

from __future__ import annotations

import re
from typing import Any

from proteinrouter.flow.catalog import Ctx, P, Result, StepError, Tool, load_structure_pdb, slice_pdb


def _msa_search(args: dict, ctx: Ctx) -> Result:
    from proteinrouter import nvidia_nim

    db = args.get("database", "Uniref30_2302")
    found = nvidia_nim.msa_search(str(args["sequence"]), (db,))
    a3m = found.get(db)
    if not a3m:
        raise StepError(f"MSA search returned no alignment for {db}")
    return Result(
        {"a3m": a3m, "a3m_file": ctx.rel("msa.a3m"), "depth": a3m.count(">"), "database": db},
        {"msa.a3m": a3m},
    )


def _proteinmpnn(args: dict, ctx: Ctx) -> Result:
    from proteinrouter import nvidia_nim

    pdb = slice_pdb(load_structure_pdb(str(args["structure"]), ctx), args.get("chain"), args.get("residues"))
    ctx.step_dir.mkdir(parents=True, exist_ok=True)
    path = ctx.step_dir / "input.pdb"
    path.write_text(pdb)
    raw = nvidia_nim.proteinmpnn_design(
        path,
        num_sequences=int(args.get("num_sequences", 8)),
        temperature=float(args.get("temperature", 0.1)),
        soluble=bool(args.get("soluble", False)),
    )
    records, header, chunks = [], None, []
    for line in str(raw.get("mfasta", "")).splitlines():
        if line.startswith(">"):
            if header is not None:
                records.append((header, "".join(chunks)))
            header, chunks = line[1:], []
        elif line.strip():
            chunks.append(line.strip())
    if header is not None:
        records.append((header, "".join(chunks)))
    designed = records[1:]  # the first record is the native input sequence
    if not designed:
        raise StepError("ProteinMPNN returned no designed sequences")
    sequences = [s for _, s in designed]
    scores = [float(x) for x in (raw.get("scores") or [])]
    if len(scores) != len(sequences):  # fall back to `score=0.59` in the FASTA headers
        scores = []
        for head, _ in designed:
            m = re.search(r"\bscore=([-0-9.eE]+)", head)
            scores.append(float(m.group(1)) if m else None)
    fasta = "".join(f">mpnn_{i + 1}\n{s}\n" for i, s in enumerate(sequences))
    return Result(
        {"sequences": sequences, "scores": scores, "count": len(sequences), "native": records[0][1]},
        {"designs.fasta": fasta},
    )


MAX_LIGANDS = 20  # NIM Boltz-2 limit on `ligands` per request
_CCD = re.compile(r"[A-Z0-9]{1,5}")
_SMILES = re.compile(r"[A-Za-z0-9@+\-\[\]\(\)=#$%/\\.:*]+")
_LIGAND_KEYS = {"ccd", "smiles", "id"}


def _ligands(value: Any, chain_ids: set[str]) -> list[dict[str, str]]:
    """Validate `ligands` into NIM Boltz-2 entries: {"id", "ccd"} or {"id", "smiles"}."""
    if value is None or value == []:
        return []
    if not isinstance(value, list):
        raise StepError("ligands must be a list like [{\"ccd\": \"ZN\"}] or [{\"smiles\": \"CC(=O)O\"}]")
    if len(value) > MAX_LIGANDS:
        raise StepError(f"ligands: at most {MAX_LIGANDS} per request, got {len(value)}")
    out: list[dict[str, str]] = []
    used = set(chain_ids)
    for i, item in enumerate(value, 1):
        if not isinstance(item, dict):
            raise StepError(f"ligand {i} must be an object like {{\"ccd\": \"ZN\"}}")
        extra = sorted(set(item) - _LIGAND_KEYS)
        if extra:
            raise StepError(f"ligand {i}: unknown key(s) {', '.join(map(str, extra))}; allowed: ccd, smiles, id")
        if ("ccd" in item) == ("smiles" in item):
            raise StepError(f"ligand {i}: give exactly one of ccd or smiles")
        entry: dict[str, str] = {}
        if "id" in item:
            lid = item["id"]
            if not isinstance(lid, str) or not lid.strip():
                raise StepError(f"ligand {i}: id must be a non-empty string")
            entry["id"] = lid.strip()
        else:
            entry["id"] = f"L{i}"
        if entry["id"] in used:
            raise StepError(f"ligand {i}: id {entry['id']!r} is already used by a chain or another ligand")
        used.add(entry["id"])
        if "ccd" in item:
            code = item["ccd"].strip().upper() if isinstance(item["ccd"], str) else ""
            if not _CCD.fullmatch(code):
                raise StepError(f"ligand {i}: ccd must be 1 to 5 letters or digits, like ZN or ATP")
            entry["ccd"] = code
        else:
            smiles = item["smiles"].strip() if isinstance(item["smiles"], str) else ""
            if not smiles or len(smiles) > 400 or not _SMILES.fullmatch(smiles):
                raise StepError(f"ligand {i}: SMILES looks wrong: {str(item['smiles'])[:40]!r}")
            entry["smiles"] = smiles
        out.append(entry)
    return out


def _boltz2_with_ligands(chains: dict[str, str], msas: dict | None, ligands: list[dict[str, str]], sampling: int, recycling: int, samples: int) -> Any:
    # nvidia_nim.boltz2_predict has no ligands parameter, so build the same body here and add them.
    from proteinrouter import nvidia_nim

    polymers = []
    for chain_id, sequence in chains.items():
        polymer: dict[str, Any] = {"id": chain_id, "molecule_type": "protein", "sequence": sequence}
        if msas and chain_id in msas:
            polymer["msa"] = {"msa_search": {"a3m": {"alignment": msas[chain_id], "format": "a3m", "rank": 0}}}
        polymers.append(polymer)
    return nvidia_nim.post(
        nvidia_nim.ENDPOINTS["boltz2"][0],
        {"polymers": polymers, "ligands": ligands, "recycling_steps": recycling, "sampling_steps": sampling, "diffusion_samples": samples},
    )


def _boltz2(args: dict, ctx: Ctx) -> Result:
    from proteinrouter import nvidia_nim

    chains = args["chains"]
    if not isinstance(chains, dict) or not chains:
        raise StepError("chains must be an object like {\"A\": \"SEQUENCE\"}")
    chain_map = {str(k): str(v) for k, v in chains.items()}
    ligands = _ligands(args.get("ligands"), set(chain_map))
    sampling, recycling, samples = (int(args.get("sampling_steps", 50)), int(args.get("recycling_steps", 10)), int(args.get("diffusion_samples", 5)))
    if ligands:
        raw = _boltz2_with_ligands(chain_map, args.get("msas") or None, ligands, sampling, recycling, samples)
    else:
        raw = nvidia_nim.boltz2_predict(
            chain_map,
            msas=args.get("msas") or None,
            sampling_steps=sampling,
            recycling_steps=recycling,
            diffusion_samples=samples,
        )
    structures = raw.get("structures") or []
    if not structures:
        raise StepError("Boltz-2 returned no structure")

    def first(key: str):
        values = raw.get(key) or []
        return values[0] if values else None

    files = {f"model_{i}.cif": s["structure"] for i, s in enumerate(structures)}
    return Result(
        {
            "ptm": first("ptm_scores"),
            "iptm": first("iptm_scores"),
            "plddt": first("complex_plddt_scores"),
            "confidence": first("confidence_scores"),
            "n_structures": len(structures),
            "structure_file": ctx.rel("model_0.cif"),
            "structure_files": [ctx.rel(name) for name in files],
            "structure_format": "mmcif",
        },
        files,
    )


def _chain_residues(pdb: str) -> dict[str, list[str]]:
    chains: dict[str, dict[tuple[str, str], str]] = {}
    for line in pdb.splitlines():
        if line.startswith("ATOM") and len(line) > 26:
            chains.setdefault(line[21], {})[(line[22:26], line[26])] = line[17:20].strip()
    return {c: list(res.values()) for c, res in chains.items()}


def _rfdiffusion_binder(args: dict, ctx: Ctx) -> Result:
    from proteinrouter import nvidia_nim

    pdb = slice_pdb(load_structure_pdb(str(args["target"]), ctx), args.get("chain"), None)
    ctx.step_dir.mkdir(parents=True, exist_ok=True)
    path = ctx.step_dir / "target.pdb"
    path.write_text(pdb)
    hotspots = args.get("hotspots") or []
    if not isinstance(hotspots, list):
        raise StepError("hotspots must be a list like [\"A56\", \"A59\"], or left out")
    ctx.log("submitting RFdiffusion binder job")
    raw = nvidia_nim.rfdiffusion_binder(
        path,
        str(args["contigs"]),
        [str(h) for h in hotspots],
        int(args.get("diffusion_steps", 50)),
    )
    model = raw.get("output_pdb") if isinstance(raw, dict) else None
    if not isinstance(model, str) or "ATOM" not in model:
        raise StepError("RFdiffusion returned no structure (keys: " + (", ".join(sorted(raw)) if isinstance(raw, dict) else type(raw).__name__) + ")")
    chains = _chain_residues(model)
    # The designed binder is backbone only (every residue GLY); the target keeps its residue names.
    glycine = [c for c, res in chains.items() if res and all(r == "GLY" for r in res)]
    binder = glycine[0] if len(glycine) == 1 else None
    data = {
        "structure_file": ctx.rel("binder_complex.pdb"),
        "structure_format": "pdb",
        "binder_chain": binder,
        "binder_length": len(chains[binder]) if binder else None,
        "target_chain": next((c for c in chains if c != binder), None) if binder else None,
        "chains": {c: len(r) for c, r in chains.items()},
        "elapsed_ms": raw.get("elapsed_ms"),
    }
    return Result(data, {"binder_complex.pdb": model})


TOOLS = [
    Tool(
        "nvidia.msa_search",
        "ColabFold MSA search on the hosted NVIDIA endpoint. Returns an A3M alignment. Slow on long chains.",
        "ok",
        (
            P("sequence", "string", "protein sequence", required=True),
            P("database", "string", "alignment database", default="Uniref30_2302", choices=("Uniref30_2302", "colabfold_envdb_202108")),
        ),
        {"a3m": "alignment text", "a3m_file": "run-relative path of the A3M artifact", "depth": "number of sequences", "database": "database used"},
        handler=_msa_search,
    ),
    Tool(
        "nvidia.proteinmpnn",
        "ProteinMPNN: design new sequences for an existing backbone. Takes a PDB, returns designed sequences.",
        "ok",
        (
            P("structure", "structure", "`pdb:7DJN` (also 8Z8V, 8OI2; any other PDB id: `local.crop_structure` (free) fetches ANY id from RCSB and its `structure_file` is passed on as `file:<path>`), a `structure_file` from an earlier step (mmCIF is converted automatically), or inline PDB text", required=True),
            P("chain", "string", "keep only this chain, e.g. A"),
            P("residues", "string", "keep only this residue range, e.g. 4-60"),
            P("num_sequences", "integer", "sequences to design", default=8, maximum=32),
            P("temperature", "number", "sampling temperature", default=0.1),
            P("soluble", "boolean", "use the soluble-protein model", default=False),
        ),
        {"sequences": "list of designed sequences", "scores": "list of ProteinMPNN scores (lower is better)", "count": "number designed", "native": "native sequence of the input"},
        handler=_proteinmpnn,
        note="Pick a chain or residue range for big structures; the whole of 7DJN is 585 residues. Prefer nvidia.proteinmpnn when soluble design matters: it has the `soluble` switch (set `soluble: true`) and sciai.proteinmpnn does not.",
    ),
    Tool(
        "nvidia.boltz2",
        "Boltz-2 complex structure prediction (hosted). Returns confidence scores and saves the model as an mmCIF artifact.",
        "ok",
        (
            P("chains", "json", "object of chain id to sequence, e.g. {\"A\": \"SEQ\", \"B\": \"SEQ\"}", required=True),
            P("msas", "json", "optional object of chain id to A3M text (from nvidia.msa_search)"),
            P("ligands", "list", "optional ligands placed in the complex, at most 20: [{\"ccd\": \"ZN\"}] for a Zn ion or another CCD code, or [{\"smiles\": \"CC(=O)O\"}]; optional \"id\" (default L1, L2, ...)"),
            P("sampling_steps", "integer", "diffusion steps", default=50, maximum=200),
            P("recycling_steps", "integer", "recycling steps", default=10, maximum=10),
            P("diffusion_samples", "integer", "structures to sample", default=5, maximum=5),
        ),
        {
            "ptm": "predicted TM score, 0 to 1",
            "iptm": "interface pTM, 0 to 1 (0 for a single chain)",
            "plddt": "complex pLDDT, 0 to 1",
            "confidence": "overall confidence score, 0 to 1",
            "n_structures": "structures returned",
            "structure_file": "run-relative path of the first model (mmCIF); pass it to any `structure` argument",
            "structure_files": "run-relative paths of every sampled model",
            "structure_format": "\"mmcif\"",
        },
        handler=_boltz2,
        note="Confidence scores are not measured affinity. Passing the run is not a scientific result. "
        "The defaults are diffusion_samples 5 and recycling_steps 10 (about 3x the runtime of diffusion_samples 1 and recycling_steps 3, still fractions of a cent). For a quick check set diffusion_samples 1 and recycling_steps 3, but do not act on a result from those: they are fast and weak. "
        "In one test an approved albumin binder scored ipTM 0.25 at diffusion_samples 1 and recycling_steps 3 and 0.63 at 5 and 10. "
        "Never validate a binder only against a cropped target: one binder scored ipTM 0.70 against a 62-residue crop and 0.32 against the full protein, because it had bound a surface that is buried in the real protein. "
        "Also check where it bound (contacts with the intended site), not just the confidence number.",
    ),
    Tool(
        "nvidia.rfdiffusion_binder",
        "RFdiffusion v1 binder backbones against a target (hosted). Returns the complex as a PDB: a backbone-only binder (no sequence) plus the target. Follow with nvidia.proteinmpnn on the binder chain to get sequences.",
        "ok",
        (
            P("target", "structure", "target structure, e.g. `pdb:7DJN` (bundled: 7DJN, 8Z8V, 8OI2), or a `structure_file` from an earlier step; for any other PDB id `local.crop_structure` (free) fetches it from RCSB and its `structure_file` is passed on as `file:<path>`", required=True),
            P("chain", "string", "keep only this target chain, e.g. A"),
            P("contigs", "string", "contig string, e.g. 'A25-300/0 60-100' (target residues, `/0`, binder length range)", required=True),
            P("hotspots", "list", "optional hotspot residues like [\"A56\", \"A59\"]; leave out to let the model choose the interface"),
            P("diffusion_steps", "integer", "diffusion steps", default=50, maximum=200),
        ),
        {
            "structure_file": "run-relative path of the PDB with the designed binder backbone and the target",
            "structure_format": "\"pdb\"",
            "binder_chain": "chain id of the designed binder (all-glycine backbone), null if it could not be told apart",
            "binder_length": "residues in the binder",
            "target_chain": "chain id of the target in the output (residues renumbered)",
            "chains": "object of chain id to residue count",
            "elapsed_ms": "model time reported by the service",
        },
        handler=_rfdiffusion_binder,
        note="The output has no designed sequence; pass `structure_file` and `chain` = binder_chain to nvidia.proteinmpnn.",
    ),
]
