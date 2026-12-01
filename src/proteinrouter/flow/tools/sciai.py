"""Nebius Scientific AI: structure prediction and scoring tools. Plumbing: tools/sciai_base.py.

Every structure tool returns the same field names (docs/flow-conventions.md): `structure_file`
(run-relative), `structure_format`, `ptm`, `iptm`, `plddt` (0..1 or null), `job_id`,
`provider_state`. `sciai.boltz2` and `sciai.msa_search` use the field names of nvidia.boltz2 and
nvidia.msa_search so a spec can switch provider by changing the tool name.

Input recipes (manifest entry names, semantic types, tar layouts) are the ones that passed in
scripts/sciai_smoke.py. Each handler is small: build the request, call run_batch/run_native,
parse the artifacts into the shared field names.
"""

from __future__ import annotations

import csv
import io
import json
import re
import struct
from typing import Any

from proteinrouter.flow.catalog import Ctx, P, Result, StepError, Tool
from proteinrouter.flow.tools import sciai_base as base

MAX_SEQ = 2048
MAX_ESM_SEQS = 500
MAX_CHAINS = 8
MAX_A3M_BYTES = 8 * 1024 * 1024
AA = re.compile(r"^[ACDEFGHIKLMNPQRSTVWY]+$")
AA_X = re.compile(r"^[ACDEFGHIKLMNPQRSTVWYX]+$")
CHAIN_ID = re.compile(r"^[A-Za-z0-9]{1,4}$")


# ----------------------------------------------------------------------- input helpers


def _clean_seq(value: Any, label: str, *, allow_x: bool = False, max_len: int = MAX_SEQ) -> str:
    if not isinstance(value, str):
        raise StepError(f"{label} must be a string of amino-acid letters")
    seq = "".join(value.split()).upper()
    if not seq:
        raise StepError(f"{label} is empty")
    if len(seq) > max_len:
        raise StepError(f"{label} has {len(seq)} residues, the limit is {max_len}")
    if not (AA_X if allow_x else AA).match(seq):
        bad = sorted(set(seq) - set("ACDEFGHIKLMNPQRSTVWY" + ("X" if allow_x else "")))
        raise StepError(f"{label} has characters that are not amino acids: {''.join(bad)}")
    return seq


def _chains(args: dict, *, allow_x: bool = False) -> list[tuple[str, str]]:
    chains = args.get("chains")
    if not isinstance(chains, dict) or not chains:
        raise StepError('chains must be an object like {"A": "SEQUENCE"}')
    if len(chains) > MAX_CHAINS:
        raise StepError(f"at most {MAX_CHAINS} chains, got {len(chains)}")
    out = []
    for cid, seq in chains.items():
        if not CHAIN_ID.match(str(cid)):
            raise StepError(f"chain id {str(cid)[:12]!r} must be 1 to 4 letters or digits")
        out.append((str(cid), _clean_seq(seq, f"chain {cid}", allow_x=allow_x)))
    return out


def _msas(args: dict, chains: list[tuple[str, str]]) -> dict[str, str]:
    msas = args.get("msas")
    if not msas:
        return {}
    if not isinstance(msas, dict):
        raise StepError('msas must be an object like {"A": "<a3m text>"}')
    known = {cid for cid, _ in chains}
    out = {}
    for cid, text in msas.items():
        if str(cid) not in known:
            raise StepError(f"msas has chain {cid!r} which is not in chains")
        if not isinstance(text, str) or not text.lstrip().startswith(">"):
            raise StepError(f"msas[{cid}] must be A3M text starting with '>'")
        if len(text) > MAX_A3M_BYTES:
            raise StepError(f"msas[{cid}] is over {MAX_A3M_BYTES} bytes")
        out[str(cid)] = text
    return out


def _timeout(args: dict, default_min: float) -> float:
    return 60.0 * float(args.get("timeout_minutes") or default_min)


_TIMEOUT = P("timeout_minutes", "integer", "give up (and cancel the job) after this many minutes; cold starts take 10 or more", maximum=360)


# ------------------------------------------------------------------------ output helpers


def _unit(value: Any, *, percent: bool = False) -> float | None:
    """0..1 float or None. `percent` marks a model that reports 0..100."""
    if value is None or isinstance(value, bool):
        return None
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    if percent:
        x /= 100.0
    return round(x, 4) if 0.0 <= x <= 1.0 else None


def _first(value: Any) -> Any:
    while isinstance(value, list):
        if not value:
            return None
        value = value[0]
    return value


def _fmt(text: str) -> str:
    """Structure format from content: mmCIF or PDB."""
    head = text.lstrip()[:200]
    if head.startswith("data_") or "\nloop_" in text[:5000] or "_atom_site." in text[:20000]:
        return "mmcif"
    return "pdb"


def _atom_rows(cif: str):
    """Yield dicts of the _atom_site loop of an mmCIF (whitespace-separated rows only)."""
    cols: list[str] = []
    in_loop = False
    for line in cif.splitlines():
        if line.startswith("_atom_site."):
            cols.append(line.strip().split(".", 1)[1])
            in_loop = True
        elif in_loop and (line.startswith("ATOM") or line.startswith("HETATM")):
            parts = line.split()
            if len(parts) >= len(cols):
                yield dict(zip(cols, parts))
        elif in_loop and cols and (line.startswith("#") or line.startswith("loop_") or line.startswith("_")):
            if line.startswith("#"):
                break


def _mean_ca_bfactor(text: str) -> float | None:
    """Mean B-factor over CA atoms, for models that store a per-residue score there. None if no CA."""
    vals: list[float] = []
    if _fmt(text) == "mmcif":
        for row in _atom_rows(text):
            if row.get("label_atom_id") == "CA" or row.get("auth_atom_id") == "CA":
                try:
                    vals.append(float(row["B_iso_or_equiv"]))
                except (KeyError, ValueError):
                    pass
    else:
        for line in text.splitlines():
            if line.startswith("ATOM") and line[12:16].strip() == "CA":
                try:
                    vals.append(float(line[60:66]))
                except ValueError:
                    pass
    return sum(vals) / len(vals) if vals else None


def _npy_floats(data: bytes) -> list[float]:
    """Flat float values of a little-endian float32/float64 .npy file (no numpy needed)."""
    if data[:6] != b"\x93NUMPY":
        raise StepError("not a .npy file")
    major = data[6]
    if major == 1:
        hlen, start = struct.unpack("<H", data[8:10])[0], 10
    else:
        hlen, start = struct.unpack("<I", data[8:12])[0], 12
    header = data[start : start + hlen].decode("latin1")
    code = "f" if "<f4" in header else "d" if "<f8" in header else None
    if code is None:
        raise StepError(f"unsupported .npy dtype in {header[:60]!r}")
    body = data[start + hlen :]
    size = struct.calcsize("<" + code)
    n = len(body) // size
    return list(struct.unpack("<" + code * n, body[: n * size]))


def _name_by_path(out: base.Outputs) -> dict[str, str]:
    """Manifest entry name for each native file path the result lists."""
    native = out.result.get("native_result") or {}
    return {str(f["file"]["path"]): str(f["name"]) for f in native.get("files", []) if isinstance(f, dict) and "file" in f}


def _entry_for(out: base.Outputs, suffix: str) -> str | None:
    for path, name in _name_by_path(out).items():
        if path.endswith(suffix) and name in out.files:
            return name
    return None


def _save_models(ctx: Ctx, texts: list[str]) -> tuple[dict[str, str], str, str]:
    """Name artifacts model_<i>.cif|pdb. Returns (files, run-relative path of model 0, its format)."""
    if not texts:
        raise StepError("the provider returned no structure")
    fmt = _fmt(texts[0])
    ext = "cif" if fmt == "mmcif" else "pdb"
    files = {f"model_{i}.{ext}": t for i, t in enumerate(texts)}
    return files, ctx.rel(f"model_0.{ext}"), fmt


def _models(fn):
    """Handler decorator: add `structure_files` (every saved model, run-relative) to the result."""

    def wrapper(args: dict, ctx: Ctx) -> Result:
        res = fn(args, ctx)
        res.data["structure_files"] = [ctx.rel(n) for n in res.files if n.startswith("model_")]
        return res

    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


def _provider(out: base.Outputs) -> dict[str, Any]:
    return {"job_id": out.job_id, "provider_state": out.state or "succeeded"}


def _find_numbers(obj: Any, key: str, depth: int = 0) -> list[float]:
    """Every numeric value stored under `key` anywhere in a JSON object (used for confidence JSON of unseen shape)."""
    found: list[float] = []
    if depth > 6:
        return found
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                x = _first(v)
                if isinstance(x, (int, float)) and not isinstance(x, bool):
                    found.append(float(x))
            else:
                found += _find_numbers(v, key, depth + 1)
    elif isinstance(obj, list):
        for v in obj[:50]:
            found += _find_numbers(v, key, depth + 1)
    return found


def _load_json_files(out: base.Outputs) -> list[Any]:
    docs = []
    for name, data in out.files.items():
        if data[:1] in (b"{", b"[") or out.semantic.get(name, "").endswith("json/v1") or name.endswith(".json"):
            try:
                docs.append(json.loads(data))
            except ValueError:
                pass
    return docs


def _generic_structures(out: base.Outputs) -> list[str]:
    """Structure texts among an output set, in manifest order: files whose content is mmCIF or PDB."""
    texts = []
    for name, data in out.files.items():
        sem = out.semantic.get(name, "")
        if "structure" in sem or name.endswith((".cif", ".pdb")) or data.lstrip()[:5] == b"data_":
            try:
                text = data.decode()
            except UnicodeDecodeError:
                continue
            if "_atom_site." in text or "\nATOM" in text or text.startswith("ATOM"):
                texts.append(text)
    return texts


# ------------------------------------------------------------------------------- ESM2


def _esm2(args: dict, ctx: Ctx) -> Result:
    raw = args["sequences"]
    if not isinstance(raw, list) or not raw:
        raise StepError("sequences must be a non-empty list of strings")
    if len(raw) > MAX_ESM_SEQS:
        raise StepError(f"at most {MAX_ESM_SEQS} sequences per call, got {len(raw)}")
    seqs = [_clean_seq(s, f"sequences[{i}]", allow_x=True, max_len=4096) for i, s in enumerate(raw)]
    fasta = "".join(f">s{i}\n{s}\n" for i, s in enumerate(seqs))
    out = base.run_batch(
        ctx, "esm2-650m", "score-sequences",
        {"fasta_file": "seqs.fasta", "strategy": "pseudo-log-likelihood"},
        [("workload", "protein-sequence-scoring-tar/v1", "application/x-tar", base.tar_of({"seqs.fasta": fasta}))],
        timeout_s=_timeout(args, 30),
        want=lambda n, s: n in ("scores", "result"),
    )
    if "scores" not in out.files:
        raise StepError(f"{out.job_id}: ESM2 returned no score table")
    rows = {r["id"]: r for r in csv.DictReader(io.StringIO(out.text("scores")))}
    totals, means, lengths = [], [], []
    for i in range(len(seqs)):
        row = rows.get(f"s{i}")
        if row is None or row.get("score") in (None, ""):
            raise StepError(f"{out.job_id}: no score returned for sequence {i}")
        totals.append(round(float(row["score"]), 4))
        means.append(round(float(row["mean_score"]), 4))
        lengths.append(int(row["residues_scored"]))
    return Result(
        {
            "sequences": seqs, "scores": totals, "mean_scores": means, "lengths": lengths, "count": len(seqs),
            "scores_file": ctx.rel("scores.csv"), **_provider(out),
        },
        {"scores.csv": out.text("scores")},
    )


# ------------------------------------------------------------------------------ Chai-1


@_models
def _chai1(args: dict, ctx: Ctx) -> Result:
    chains = _chains(args)
    samples = int(args.get("num_samples", 1))
    fasta = "".join(f">protein|name={cid}\n{seq}\n" for cid, seq in chains)
    out = base.run_batch(
        ctx, "chai1", "predict",
        {"fasta_file": "input.fasta", "use_msa_server": False, "use_templates_server": False, "num_diffn_samples": samples},
        [("complex", "chai1-complex-tar/v1", "application/x-tar", base.tar_of({"input.fasta": fasta}))],
        timeout_s=_timeout(args, 40),
    )
    info = out.json("result") if "result" in out.files else {}
    preds = info.get("predictions") or {}
    ranked = []  # (aggregate_score, cif name, scores) best first
    for fname, p in preds.items():
        entry = _entry_for(out, fname)
        if entry:
            sc = p.get("scores") or {}
            ranked.append((_first(sc.get("aggregate_score")) or 0.0, entry, fname, sc))
    ranked.sort(key=lambda r: -r[0])
    if not ranked:
        raise StepError(f"{out.job_id}: Chai-1 returned no structure")
    files, structure_file, fmt = _save_models(ctx, [out.text(r[1]) for r in ranked])
    best = ranked[0]
    plddt = None
    model_idx = re.search(r"model_idx_(\d+)", best[2])
    pl_entry = _entry_for(out, "plddt.npy")
    if pl_entry and len(ranked) == 1:  # the .npy is not labelled per model; only trust it for a single sample
        vals = _npy_floats(out.files[pl_entry])
        plddt = _unit(sum(vals) / len(vals)) if vals else None
    if plddt is None:
        b = _mean_ca_bfactor(out.text(best[1]))
        plddt = _unit(b, percent=True) if b is not None and b > 1.0 else _unit(b)
    return Result(
        {
            "structure_file": structure_file, "structure_format": fmt,
            "ptm": _unit(_first(best[3].get("ptm"))), "iptm": _unit(_first(best[3].get("iptm"))) if len(chains) > 1 else None,
            "plddt": plddt, "aggregate_score": _unit(best[0]) if best[0] else None,
            "n_structures": len(ranked), "model_index": int(model_idx.group(1)) if model_idx else None,
            **_provider(out),
        },
        files,
    )


# ---------------------------------------------------------------------- NanoBodyBuilder2


@_models
def _nbb2(args: dict, ctx: Ctx) -> Result:
    seq = _clean_seq(args["sequence"], "sequence", max_len=300)
    out = base.run_batch(
        ctx, "nanobodybuilder2", "predict", {},
        [("sequence", "nanobody-fasta/v1", "text/x-fasta", f">H\n{seq}\n".encode())],
        timeout_s=_timeout(args, 30),
    )
    entry = _entry_for(out, "final_model.pdb") or next((n for n in out.files if n.startswith("native-")), None)
    if not entry:
        raise StepError(f"{out.job_id}: NanoBodyBuilder2 returned no structure")
    pdb = out.text(entry)
    info = out.json("result") if "result" in out.files else {}
    modelled = ((info.get("structures") or {}).get("final_model.pdb") or {}).get("sequence")
    spread = _mean_ca_bfactor(pdb)
    return Result(
        {
            "structure_file": ctx.rel("model_0.pdb"), "structure_format": "pdb",
            "ptm": None, "iptm": None, "plddt": None,
            "uncertainty_angstrom": round(spread, 3) if spread is not None else None,
            "modelled_sequence": modelled, "residues": (info.get("structures") or {}).get("final_model.pdb", {}).get("residues"),
            **_provider(out),
        },
        {"model_0.pdb": pdb},
    )


# --------------------------------------------------------------------------- Protenix


@_models
def _protenix(args: dict, ctx: Ctx) -> Result:
    chains = _chains(args)
    samples = int(args.get("sample_count", 1))
    seed = int(args.get("seed", 101))
    payload = json.dumps([{"name": "job", "sequences": [{"proteinChain": {"count": 1, "sequence": s}} for _, s in chains]}]).encode()
    out = base.run_batch(
        ctx, "protenix-v2", "predict-complex-structure",
        {"checkpoint": "protenix-v2", "msa_mode": "none", "sample_count": samples, "model_seeds": [seed]},
        [("protenix-input", "protenix-input-json/v1", "application/json", payload)],
        timeout_s=_timeout(args, 40),
    )
    conf = out.json("confidence") if "confidence" in out.files else {}
    results = conf.get("results") or []
    names = _name_by_path(out)
    ranked = []
    for r in results:
        fname = (r.get("structure") or {}).get("filename", "")
        entry = next((n for p, n in names.items() if fname and p.endswith(fname) and n in out.files), None)
        if entry:
            ranked.append((r.get("metrics") or {}, entry))
    if not ranked:  # fall back to whatever structure files came back
        ranked = [({}, n) for n, s in out.semantic.items() if "mmcif" in s and n in out.files]
    ranked.sort(key=lambda r: -(r[0].get("ranking_score") or 0.0))
    if not ranked:
        raise StepError(f"{out.job_id}: Protenix returned no structure")
    files, structure_file, fmt = _save_models(ctx, [out.text(n) for _, n in ranked])
    m = ranked[0][0]
    return Result(
        {
            "structure_file": structure_file, "structure_format": fmt,
            "ptm": _unit(m.get("ptm")), "iptm": _unit(m.get("iptm")) if len(chains) > 1 else None,
            "plddt": _unit(m.get("plddt"), percent=True), "ranking_score": _unit(m.get("ranking_score")),
            "n_structures": len(ranked), **_provider(out),
        },
        files,
    )


# --------------------------------------------------------------------------- ESMFold2


@_models
def _esmfold2(args: dict, ctx: Ctx) -> Result:
    fast = bool(args.get("fast", False))
    chains = args.get("chains")
    if chains is not None:
        pairs = _chains(args, allow_x=True)
        if len(pairs) != 1:
            raise StepError("ESMFold2 folds one chain per call; use map_over for several")
        seq = pairs[0][1]
    else:
        seq = _clean_seq(args.get("sequence"), "sequence", allow_x=True, max_len=4096)
    payload = json.dumps({"sequences": [{"id": "A", "type": "protein", "sequence": seq}]}).encode()
    if fast:
        model, op, entry = "esmfold2-fast", "predict-protein-structure", ("esmfold2-fast-input", "esmfold2-fast-input-json/v1")
    else:
        model, op, entry = "esmfold2", "predict-structure", ("esmfold2-input", "esmfold2-input-json/v1")
    out = base.run_batch(
        ctx, model, op, {"sequence": seq, "mode": "single-sequence", **({"seed": int(args["seed"])} if "seed" in args else {})},
        [(entry[0], entry[1], "application/json", payload)],
        timeout_s=_timeout(args, 60),
    )
    texts = _generic_structures(out)
    if not texts:
        raise StepError(f"{out.job_id}: ESMFold2 returned no structure (files: {', '.join(sorted(out.files))})")
    files, structure_file, fmt = _save_models(ctx, texts[:1])
    docs = _load_json_files(out)
    plddt = next((_to_unit_auto(x) for d in docs for x in _find_numbers(d, "plddt") + _find_numbers(d, "mean_plddt")), None)
    if plddt is None:
        b = _mean_ca_bfactor(texts[0])
        plddt = _to_unit_auto(b) if b is not None else None
    ptm = next((_unit(x) for d in docs for x in _find_numbers(d, "ptm")), None)
    return Result(
        {"structure_file": structure_file, "structure_format": fmt, "ptm": ptm, "iptm": None, "plddt": plddt, "model": model, **_provider(out)},
        files,
    )


def _to_unit_auto(x: float | None) -> float | None:
    """A confidence that may be 0..1 or 0..100 (values above 1 are percentages)."""
    if x is None:
        return None
    return _unit(x / 100.0 if x > 1.0 else x)


# -------------------------------------------------------------------------- OpenFold3


@_models
def _openfold3(args: dict, ctx: Ctx) -> Result:
    chains = _chains(args)
    msas = _msas(args, chains)
    molecules = []
    for cid, seq in chains:
        mol: dict[str, Any] = {"type": "protein", "id": cid, "sequence": seq}
        if cid in msas:
            mol["msa"] = {"main": {"a3m": {"alignment": msas[cid], "format": "a3m"}}}
        molecules.append(mol)
    out = base.run_native(
        ctx, "infer_openfold3_native",
        {"request_id": "jb-" + re.sub(r"[^A-Za-z0-9_-]", "-", ctx.idempotency_key)[-40:].lstrip("-_") or "jb",
         "inputs": [{"input_id": "job", "output_format": "cif", "molecules": molecules}]},
        timeout_s=_timeout(args, 30),
    )
    outputs = out.payload.get("outputs") or []
    scored = [s for o in outputs for s in (o.get("structures_with_scores") or []) if s.get("structure")]
    if not scored:
        raise StepError(f"{out.job_id}: OpenFold3 returned no structure")
    scored.sort(key=lambda s: -(s.get("confidence_score") or 0.0))
    files, structure_file, fmt = _save_models(ctx, [s["structure"] for s in scored])
    best = scored[0]
    return Result(
        {
            "structure_file": structure_file, "structure_format": fmt,
            "ptm": _unit(best.get("ptm_score")), "iptm": _unit(best.get("iptm_score")) if len(chains) > 1 else None,
            "plddt": _unit(best.get("complex_plddt_score"), percent=True), "confidence": _unit(best.get("confidence_score")),
            "n_structures": len(scored), **_provider(out),
        },
        files,
    )


# ----------------------------------------------------------------------- Boltz-2 native


@_models
def _boltz2(args: dict, ctx: Ctx) -> Result:
    chains = _chains(args)
    msas = _msas(args, chains)
    polymers = []
    for cid, seq in chains:
        a3m = msas.get(cid) or f">query\n{seq}\n"  # the native endpoint insists on an alignment; a one-row A3M means no MSA
        polymers.append({"id": cid, "molecule_type": "protein", "sequence": seq, "msa": {"msa_search": {"a3m": {"alignment": a3m}}}})
    out = base.run_native(
        ctx, "boltz2_predict_native",
        {"polymers": polymers, "diffusion_samples": int(args.get("diffusion_samples", 5)),
         "sampling_steps": int(args.get("sampling_steps", 50)), "recycling_steps": int(args.get("recycling_steps", 10))},
        timeout_s=_timeout(args, 20),
    )
    raw = out.payload
    structures = [s["structure"] for s in raw.get("structures") or [] if isinstance(s, dict) and s.get("structure")]
    if not structures:
        raise StepError(f"{out.job_id}: Boltz-2 returned no structure")
    files, structure_file, fmt = _save_models(ctx, structures)

    def first(key: str):
        values = raw.get(key) or []
        return values[0] if values else None

    plddt = _unit(first("complex_plddt_scores"))
    if plddt is None:  # the native endpoint omits it; Boltz writes per-residue pLDDT (0..100) into the B-factor column
        b = _mean_ca_bfactor(structures[0])
        plddt = _unit(b, percent=True) if b is not None else None
    return Result(
        {
            "structure_file": structure_file, "structure_format": fmt,
            "ptm": _unit(first("ptm_scores")), "iptm": _unit(first("iptm_scores")) if len(chains) > 1 else None,
            "plddt": plddt, "confidence": _unit(first("confidence_scores")),
            "n_structures": len(structures), **_provider(out),
        },
        files,
    )


# -------------------------------------------------------------------------- MSA search


def _msa_search(args: dict, ctx: Ctx) -> Result:
    seq = _clean_seq(args["sequence"], "sequence", max_len=4096)
    if len(seq) < 6:
        raise StepError("sequence must have at least 6 residues")
    out = base.run_native(
        ctx, "msa_search_native",
        {"sequence": seq, "databases": ["pdb70_220313"], "output_alignment_formats": ["a3m"],
         "max_msa_sequences": int(args.get("max_sequences", 500))},
        timeout_s=_timeout(args, 10),
    )
    db = "pdb70_220313"
    a3m = (((out.payload.get("alignments") or {}).get(db) or {}).get("a3m") or {}).get("alignment")
    if not a3m:
        raise StepError(f"{out.job_id}: MSA search returned no alignment for {db}")
    return Result(
        {"a3m": a3m, "a3m_file": ctx.rel("msa.a3m"), "depth": a3m.count(">"), "database": db, **_provider(out)},
        {"msa.a3m": a3m},
    )


# ------------------------------------------------------------------------ AlphaFold 3


@_models
def _alphafold3(args: dict, ctx: Ctx) -> Result:
    chains = _chains(args)
    seed = int(args.get("seed", 1))
    fold = {
        "dialect": "alphafold3", "version": 3, "name": "job", "modelSeeds": [seed],
        "sequences": [{"protein": {"id": cid, "sequence": seq}} for cid, seq in chains],
    }
    out = base.run_batch(
        ctx, "alphafold3", "predict-complex-structure", {"input_mode": "raw"},
        [("fold-input", "alphafold3-fold-input/v1", "application/json", json.dumps(fold).encode())],
        timeout_s=_timeout(args, 180),
    )
    texts = _generic_structures(out)
    if not texts:
        raise StepError(f"{out.job_id}: AlphaFold 3 returned no structure (files: {', '.join(sorted(out.files))})")
    files, structure_file, fmt = _save_models(ctx, texts[:1])
    docs = _load_json_files(out)
    ptm = next((_unit(x) for d in docs for x in _find_numbers(d, "ptm")), None)
    iptm = next((_unit(x) for d in docs for x in _find_numbers(d, "iptm")), None) if len(chains) > 1 else None
    plddt = next((_to_unit_auto(x) for d in docs for x in _find_numbers(d, "plddt") + _find_numbers(d, "mean_plddt")), None)
    return Result(
        {"structure_file": structure_file, "structure_format": fmt, "ptm": ptm, "iptm": iptm, "plddt": plddt, **_provider(out)},
        files,
    )


# ------------------------------------------------------------------------------ catalog

_CHAINS = P("chains", "json", 'object of chain id to sequence, e.g. {"A": "SEQ", "B": "SEQ"}', required=True)
_MSAS = P("msas", "json", "optional object of chain id to A3M text (from sciai.msa_search or nvidia.msa_search)")
_STRUCT_RETURNS = {
    "structure_file": "run-relative path of the best model (model_0.cif or model_0.pdb); pass it to any structure argument",
    "structure_files": "run-relative paths of every saved model, best first",
    "structure_format": "mmcif or pdb",
    "job_id": "provider operation id",
    "provider_state": "last state the provider reported",
}


def _returns(**extra: str) -> dict[str, str]:
    return {**_STRUCT_RETURNS, **extra}


TOOLS = [
    Tool(
        "sciai.esm2",
        "ESM2-650M pseudo-log-likelihood of each sequence (Nebius). Higher (closer to 0) means the language model finds the sequence more natural; compare sequences of similar length or use mean_scores.",
        "ok",
        (
            P("sequences", "list", "list of amino-acid sequences to score, in order", required=True),
            _TIMEOUT,
        ),
        {
            "sequences": "the sequences scored, cleaned, in input order",
            "scores": "summed pseudo-log-likelihood per sequence, natural log, higher is better",
            "mean_scores": "scores divided by length, higher is better",
            "lengths": "residues scored per sequence",
            "count": "number of sequences",
            "scores_file": "run-relative path of scores.csv",
            "job_id": "provider operation id",
            "provider_state": "last state the provider reported",
        },
        handler=_esm2,
        note="Scores are model likelihoods, not stability or binding. About 2 minutes for the first call, quicker when warm.",
    ),
    Tool(
        "sciai.chai1",
        "Chai-1 complex structure prediction (Nebius), no MSA. Saves each sampled model as an mmCIF artifact.",
        "ok",
        (
            _CHAINS,
            P("num_samples", "integer", "diffusion samples; models are ranked by Chai-1's aggregate score", default=1, maximum=5),
            _TIMEOUT,
        ),
        _returns(
            ptm="predicted TM score of the best model, 0 to 1",
            iptm="interface pTM, 0 to 1; null for a single chain",
            plddt="mean pLDDT, 0 to 1 (null when more than one sample was requested)",
            aggregate_score="Chai-1 ranking score, 0 to 1",
            n_structures="models returned, best first",
        ),
        handler=_chai1,
        note="Runs without an MSA. Confidence scores are not measured affinity.",
    ),
    Tool(
        "sciai.nanobodybuilder2",
        "NanoBodyBuilder2: VHH structure from sequence (Nebius). Four-model ensemble with OpenMM refinement; PDB output.",
        "ok",
        (
            P("sequence", "string", "VHH amino-acid sequence (one domain, about 120 residues)", required=True),
            _TIMEOUT,
        ),
        _returns(
            ptm="always null (the model does not report it)",
            iptm="always null",
            plddt="always null; see uncertainty_angstrom",
            uncertainty_angstrom="mean CA ensemble coordinate spread in angstrom (lower is more certain), from the B-factor column",
            modelled_sequence="the VHH domain actually modelled (flanking residues may be trimmed)",
            residues="residues in the model",
        ),
        handler=_nbb2,
        note="One VHH per call; use map_over for a list.",
    ),
    Tool(
        "sciai.protenix",
        "Protenix v2 complex structure prediction (Nebius), no-MSA lane only.",
        "ok",
        (
            _CHAINS,
            P("sample_count", "integer", "structures to sample, ranked by Protenix ranking score", default=1, maximum=5),
            P("seed", "integer", "model seed", default=101),
            _TIMEOUT,
        ),
        _returns(
            ptm="predicted TM score, 0 to 1",
            iptm="interface pTM, 0 to 1; null for a single chain",
            plddt="complex pLDDT, 0 to 1",
            ranking_score="Protenix ranking score, 0 to 1",
            n_structures="models returned, best first",
        ),
        handler=_protenix,
        note="First job after idle took 15 minutes (cold start); later ones are quicker. Ubiquitin scores a low pTM without an MSA (0.64); judge relative to other runs.",
    ),
    Tool(
        "sciai.esmfold2",
        "ESMFold2 single-chain structure prediction (Nebius). Set fast=true for ESMFold2-Fast.",
        "untested",
        (
            P("chains", "json", 'one chain as {"A": "SEQ"}; or give `sequence` instead'),
            P("sequence", "string", "amino-acid sequence (alternative to chains)"),
            P("fast", "boolean", "use the ESMFold2-Fast trunk", default=False),
            P("seed", "integer", "optional seed"),
            _TIMEOUT,
        ),
        _returns(
            ptm="pTM, 0 to 1, or null if the model did not report it",
            iptm="always null (single chain)",
            plddt="mean pLDDT, 0 to 1, or null",
            model="esmfold2 or esmfold2-fast",
        ),
        handler=_esmfold2,
        risk="high",
        risk_reason="the ESMFold2 and ESMFold2-Fast jobs sat QUEUED for a GPU for 25 minutes up to the 2 hour deadline on 27 Nov and never started; output parsing is a guess.",
        note="Never ran on our account: the ESMFold2 and ESMFold2-Fast jobs sat QUEUED for a GPU (no stage ever started) for 25 minutes on a fresh job and until the 2 hour deadline on the first smoke jobs. Output parsing is written against a guessed shape. Retry when the provider has capacity.",
    ),
    Tool(
        "sciai.openfold3",
        "OpenFold3 Preview2 complex prediction (Nebius native endpoint, one sample, fixed seed 42). Optional MSAs.",
        "ok",
        (_CHAINS, _MSAS, _TIMEOUT),
        _returns(
            ptm="predicted TM score, 0 to 1",
            iptm="interface pTM, 0 to 1; null for a single chain",
            plddt="complex pLDDT, 0 to 1",
            confidence="overall confidence score, 0 to 1",
            n_structures="models returned (1)",
        ),
        handler=_openfold3,
        note="Native endpoint takes about 25 s warm. Protein chains only.",
    ),
    Tool(
        "sciai.boltz2",
        "Boltz-2 complex structure prediction (Nebius native endpoint). Same inputs and output fields as nvidia.boltz2, so the two are interchangeable.",
        "ok",
        (
            _CHAINS,
            _MSAS,
            P("sampling_steps", "integer", "diffusion steps", default=50, maximum=200),
            P("recycling_steps", "integer", "recycling steps (10 matches nvidia.boltz2; 3 is fast but weak)", default=10, maximum=10),
            P("diffusion_samples", "integer", "structures to sample (5 matches nvidia.boltz2; 1 is fast but weak)", default=5, maximum=5),
            _TIMEOUT,
        ),
        _returns(
            ptm="predicted TM score, 0 to 1",
            iptm="interface pTM, 0 to 1; null for a single chain or when the endpoint omits it",
            plddt="mean CA pLDDT, 0 to 1, read from the model's B-factor column",
            confidence="overall confidence score, 0 to 1",
            n_structures="structures returned",
        ),
        handler=_boltz2,
        note="Defaults are diffusion_samples 5 and recycling_steps 10, the same as nvidia.boltz2, so a router can switch between them without weaker science; 1 and 3 are fast but weak (a known albumin binder scored ipTM 0.25 vs 0.63). Protein only, no ligands or affinity. Without msas a one-row alignment (no MSA) is sent; pass sciai.msa_search output for real alignments.",
    ),
    Tool(
        "sciai.msa_search",
        "MMseqs2 search against the pinned PDB70 database (Nebius native endpoint). Returns an A3M alignment, like nvidia.msa_search.",
        "ok",
        (
            P("sequence", "string", "protein sequence (6 to 4096 residues)", required=True),
            P("max_sequences", "integer", "maximum alignment rows", default=500, maximum=5000),
            _TIMEOUT,
        ),
        {"a3m": "alignment text", "a3m_file": "run-relative path of the A3M artifact", "depth": "number of sequences", "database": "database used (pdb70_220313)", "job_id": "provider operation id", "provider_state": "last provider state"},
        handler=_msa_search,
        note="PDB70 only, so depth is small for novel sequences; nvidia.msa_search has UniRef30.",
    ),
    Tool(
        "sciai.alphafold3",
        "AlphaFold 3 structure prediction (Nebius). Runs a CPU data pipeline first; slow.",
        "untested",
        (_CHAINS, P("seed", "integer", "model seed", default=1), _TIMEOUT),
        _returns(
            ptm="pTM, 0 to 1, or null if not found in the output",
            iptm="interface pTM, 0 to 1; null for a single chain",
            plddt="mean pLDDT, 0 to 1, or null",
        ),
        handler=_alphafold3,
        risk="high",
        risk_reason="the smoke job was still QUEUED for a GPU after 2 hours on 27 Nov and it runs a slow CPU data pipeline first; output parsing is a guess.",
        note="Never seen to finish on our account: the smoke job was still QUEUED for a GPU after 2 hours. Output parsing is written against a guessed shape. Use sciai.openfold3 or sciai.chai1 meanwhile.",
    ),
]
