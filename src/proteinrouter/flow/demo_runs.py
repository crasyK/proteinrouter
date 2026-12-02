"""Synthetic demo runs: the single source of every demo fixture. Standard library only, no side effects on import.

Nine finished, failed or cancelled runs, flagged `demo: true`, that show the dashboard's versatility without any tool,
model or provider being called. Their specs are the REAL spec files (designs/hsa_replication/*.spec.json and
designs/run_kinds/*.spec.json, read at build time, so edits to those files flow in); every step output has the shape the
real tool produces, filled with deterministic made-up numbers. Derived fields (QC, diversity, zip, filter, select_top,
calibration) are computed by calling the real local.* handlers, so their wording and rules are the real ones.

    build_demo_runs(now=None) -> list[dict]       pure and deterministic, in memory: everything needed to serve a run
    write_demo_runs(runs_dir, clear=False)        store-compatible run directories (what engine.RunStore reads)
    state_json(run) / listed_files(run) / file_body(run, rel)   the pieces the mock server and the writer share

Each run dict has: key, id, name, kind, demo, spec, inputs, status, error, created/started/finished (ISO strings),
submitted_by ("demo"), budget_usd, spent_usd, est_cost_usd, calls, approved, warnings, steps (the per-step state the
dashboard reads), outs (step id -> the step's output data; a map step: {"items": [...], "count": n}; absent when the
real engine would have written none), files (run-relative artifact path -> text or bytes), outputs (outputs.json content
or None), log (list of "<iso> <message>" lines), cancel (True for the cancelled run).

Timestamps are relative to `now` (fixed offsets, so the list sorts sensibly when written); every other value depends on
nothing but the spec files.
"""

from __future__ import annotations

import io
import json
import math
import random
import re
import shutil
import struct
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SPEC_DIR = ROOT / "designs" / "hsa_replication"
KINDS_DIR = ROOT / "designs" / "run_kinds"
REFERENCE_NOW = 1795000000.0  # build_demo_runs() without `now`: a fixed instant, so the result is reproducible

DEMO_IDS = {
    "validation": "r-d3a0c0000001", "generation": "r-d3a0c0000002", "comparison": "r-d3a0c0000003", "metal": "r-d3a0c0000004",
    "calfail": "r-d3a0c0000005", "ipsae": "r-d3a0c0000006", "comparison3": "r-d3a0c0000007", "failed": "r-d3a0c0000008", "cancelled": "r-d3a0c0000009",
}
DEMO_KINDS = {
    "validation": "validation", "generation": "generation-cycle", "comparison": "generator-comparison", "metal": "metal-site",
    "calfail": "validation", "ipsae": "validation", "comparison3": "generator-comparison", "failed": "generation-cycle", "cancelled": "validation",
}
DEMO_NAMES = {
    "validation": "hsa-binder-validation",
    "generation": "hsa-site1-rfd4-cycle",
    "comparison": "rfd4 vs rfd3+proteinmpnn",
    "metal": "zinc site A: arms with and without Zn",
    "calfail": "validation: calibration fails",
    "ipsae": "ipTM looks fine, ipSAE collapsed",
    "comparison3": "rfd4 vs rfd3+mpnn vs bindcraft",
    "failed": "generation cycle: fold too long",
    "cancelled": "validation: cancelled mid-fold",
}
# Who ran it, and which run it was forked or cloned from. The demo flag stays on the record; the name does not say "demo".
LINEAGE = {
    "generation": {"by": "alex"},
    "comparison": {"by": "blair", "parent": "generation", "branch": "rfd3", "intent": "same_question_swap_generator"},
    "comparison3": {"by": "casey", "parent": "comparison", "branch": "bindcraft", "intent": "same_question_add_arm"},
    "failed": {"by": "blair", "parent": "generation", "branch": "long-sequence", "intent": "same_question_swap_input"},
    "metal": {"by": "drew", "parent": "generation", "branch": "zinc-site", "intent": "clone"},
    "validation": {"by": "alex"},
    "calfail": {"by": "casey", "parent": "validation", "branch": "weak-controls", "intent": "same_question_swap_controls"},
    "ipsae": {"by": "eden", "parent": "validation", "branch": "ipsae", "intent": "same_target_extra_score"},
    "cancelled": {"by": "blair", "parent": "validation", "branch": "fcrn", "intent": "same_question_add_control"},
}
DEMO_SPEC_FILES = {
    "validation": SPEC_DIR / "validation.spec.json", "generation": SPEC_DIR / "generation.spec.json",
    "comparison": KINDS_DIR / "generator_comparison.spec.json", "metal": KINDS_DIR / "metal_site.spec.json",
    "calfail": SPEC_DIR / "validation.spec.json", "ipsae": SPEC_DIR / "validation.spec.json",
    "comparison3": KINDS_DIR / "generator_comparison_3arm.spec.json", "failed": SPEC_DIR / "generation.spec.json",
    "cancelled": SPEC_DIR / "validation.spec.json",
}
# how long before `now` each run finished (seconds); the list therefore sorts newest-first in id order, with the long ones further back
ENDED_AGO_S = {"validation": 1500, "generation": 3300, "comparison": 5400, "metal": 7800, "calfail": 10800, "ipsae": 14400,
               "comparison3": 18000, "failed": 21600, "cancelled": 25200}

AA_NO_CYS = "ADEFGHIKLMNPQRSTVWY"
NOT_PROVE_NOTE = "SYNTHETIC DEMO DATA: made up by proteinrouter.flow.demo_runs in the shape of the real tool outputs; no tool, model or provider was called"
TOOL_COST = {"japanfold.fold": 0.01, "japanfold.design_rfd4": 0.05, "japanfold.design_rfd3": 0.02}  # per call, as the catalog reserves it
LOCAL_ITEM_SECONDS = {"local.aggregation": 2.0, "local.ipsae": 1.5, "local.self_consistency": 1.2}
HSA_PLACEHOLDER = "MOCK_HSA_SEQUENCE_561_RESIDUES"
NOW_FMT = "%Y-%m-%dT%H:%M:%S+00:00"


def iso(t: float | None) -> str | None:
    return None if t is None else datetime.fromtimestamp(t, timezone.utc).strftime(NOW_FMT)


# ---------------------------------------------------------------------------------------------
# the real local.* handlers, imported on first use (so importing this module costs nothing)
# ---------------------------------------------------------------------------------------------

def _real():
    from proteinrouter.flow.tools import local, local_geometry

    return local, local_geometry


def _run(fn, args: dict) -> dict:
    return fn(args, None).data


def t_parse_fasta(text: str) -> dict:
    return _run(_real()[0]._parse_fasta, {"text": text})


def t_qc(seq: str) -> dict:
    return _run(_real()[0]._qc, {"sequence": seq, "must_pass": False})


def t_diversity(seqs: list[str], ids: list[str] | None, cutoff: float) -> dict:
    args = {"sequences": seqs, "cutoff": cutoff}
    if ids:
        args["ids"] = ids
    return _run(_real()[0]._diversity, args)


def t_zip_fields(fields: dict) -> dict:
    return _run(_real()[0]._zip_fields, {"fields": fields})


def t_select_top(items: list, key: str, n: int) -> dict:
    return _run(_real()[0]._select_top, {"items": items, "key": key, "n": n})


def t_filter(items: list, key: str, op: str, threshold: float) -> dict:
    return _run(_real()[0]._filter, {"items": items, "key": key, "op": op, "threshold": threshold})


def t_calibrate(refs: list[dict], cands: list[dict], higher: bool, threshold: float | None) -> dict:
    args = {"references": refs, "candidates": cands, "higher_is_better": higher}
    if threshold is not None:
        args["threshold"] = threshold
    return _run(_real()[1]._calibrate, args)


# ---------------------------------------------------------------------------------------------
# small generators
# ---------------------------------------------------------------------------------------------

def _rand_seq(rng: random.Random, n: int) -> str:
    return "".join(rng.choice(AA_NO_CYS) for _ in range(n))


def _mutate(rng: random.Random, seq: str, frac: float) -> str:
    out = list(seq)
    for i in rng.sample(range(len(seq)), round(frac * len(seq))):
        out[i] = rng.choice([a for a in AA_NO_CYS if a != out[i]])
    return "".join(out)


def _with_cys(seq: str, positions: list[int]) -> str:
    out = list(seq)
    for p in positions:
        out[p] = "C"
    return "".join(out)


def _fasta(ids: list[str], seqs: list[str], note: str) -> str:
    return "".join(f">{i} len={len(s)} {note}\n{s}\n" for i, s in zip(ids, seqs))


def _npz_bytes() -> bytes:
    """A tiny valid .npz (key `pae`, 4 x 4 float32): a placeholder for the PAE matrix of a synthetic fold."""
    body = struct.pack("<16f", *[2.0 + 3.0 * abs(i // 4 - i % 4) for i in range(16)])
    header = "{'descr': '<f4', 'fortran_order': False, 'shape': (4, 4), }"
    header += " " * (63 - len(header) % 64) + "\n"
    npy = b"\x93NUMPY\x01\x00" + struct.pack("<H", len(header)) + header.encode("latin-1") + body
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        info = zipfile.ZipInfo("pae.npy", date_time=(2026, 1, 1, 0, 0, 0))
        zf.writestr(info, npy)
    return buf.getvalue()


def _stub(rel: str) -> str:
    return f"data_synthetic_demo\n# SYNTHETIC DEMO DATA: placeholder for {rel}, no coordinates\n"


def _add_models(files: dict, base: str, n: int = 5, ext: str = "cif") -> list[str]:
    paths = []
    for k in range(n):
        rel = f"{base}/model_{k}.{ext}"
        files[rel] = _stub(rel)
        paths.append(rel)
    return paths


# ---------------------------------------------------------------------------------------------
# tool-shaped step outputs filled with made-up numbers
# ---------------------------------------------------------------------------------------------

def _settings(lane: str) -> dict:
    if lane == "japanfold.fold":
        return {"diffusion_samples": 5, "recycling_steps": 10, "use_msa": False, "model": "boltz2"}
    return {"diffusion_samples": 5, "recycling_steps": 10, "sampling_steps": 50}  # nvidia.boltz2 (the capability's defaults)


def route_record(lane: str, seconds: float, attempts: list[dict] | None = None, failed_over: bool = False, capability: str = "fold_complex",
                 settings: dict | None = None) -> dict:
    if settings is None:
        settings = _settings(lane) if capability != "msa" else {"database": "Uniref30_2302"}
    return {"capability": capability, "lane": lane, "attempts": attempts or [{"lane": lane, "status": "ok", "seconds": seconds}],
            "failed_over": failed_over, "settings": settings}


def _pair_matrix(rng: random.Random, n: int, strong: dict[tuple[int, int], float]) -> dict:
    """chain-pair ipTM matrix keyed by chain index strings, symmetric."""
    m = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i, n):
            v = strong.get((i, j)) or (0.9 + rng.uniform(-0.03, 0.03) if i == j else 0.15 + rng.uniform(0, 0.2))
            m[i][j] = m[j][i] = round(v, 4)
    return {str(i): {str(j): m[i][j] for j in range(n)} for i in range(n)}


def japanfold_item(rng: random.Random, files: dict, base: str, tag: str, iptm: float, n_chains: int = 2, pae: bool = False, strong: dict | None = None,
                   secs_range: tuple[float, float] = (38, 95)) -> dict:
    """What japanfold.fold returns (key order of the handler); `base` is the step/item directory its artifacts land in."""
    ptm = round(min(0.98, 0.62 + 0.35 * iptm + rng.uniform(-0.03, 0.03)), 4)
    paths = _add_models(files, base)
    if pae:
        files[f"{base}/pae.npz"] = _npz_bytes()
    item = {"structure_file": paths[0], "structure_format": "mmcif", "ptm": ptm, "iptm": iptm, "plddt": round(0.70 + 0.22 * iptm + rng.uniform(-0.03, 0.03), 4),
            "confidence": round(0.8 * iptm + 0.2 * ptm, 4), "n_structures": 5, "n_chains": n_chains, "pae_file": f"{base}/pae.npz" if pae else None, "model": "boltz2",
            "job_id": f"demo-job-{tag}", "provider_state": "succeeded", "billed_usd": 0.005, "seconds": round(rng.uniform(*secs_range), 3)}
    if strong is not None:
        item["pair_chains_iptm"] = _pair_matrix(rng, n_chains, strong)
    return item


def nvidia_item(rng: random.Random, files: dict, base: str, iptm: float, route: dict) -> dict:
    """What nvidia.boltz2 returns, with the engine's `route` record; `base` is the item directory."""
    ptm = round(min(0.98, 0.62 + 0.35 * iptm + rng.uniform(-0.03, 0.03)), 4)
    paths = _add_models(files, base)
    return {"ptm": ptm, "iptm": iptm, "plddt": round(0.70 + 0.22 * iptm + rng.uniform(-0.03, 0.03), 4), "confidence": round(0.8 * iptm + 0.2 * ptm, 4),
            "n_structures": 5, "structure_file": paths[0], "structure_files": paths, "structure_format": "mmcif", "route": route}


def routed_fold_items(rng: random.Random, files: dict, sid: str, iptms: list[float], failover_at: int | None = None, pinned: bool = True,
                      secs_range: tuple[float, float] = (40, 160), fail_error: str = "japanfold.fold: HTTP 503 upstream timeout") -> list[dict]:
    """The items of a fold_complex step. pin:nvidia.boltz2 means one attempt on nvidia.boltz2 and no failover; an unpinned step
    runs on japanfold.fold first, and one item may fail over to nvidia.boltz2."""
    items = []
    for i, iptm in enumerate(iptms):
        secs = round(rng.uniform(*secs_range), 3)
        base = f"steps/{sid}/{i}"
        if pinned:
            items.append(nvidia_item(rng, files, base, iptm, route_record("nvidia.boltz2", secs)))
        elif i == failover_at:
            route = route_record("nvidia.boltz2", secs, [{"lane": "japanfold.fold", "status": "failed", "seconds": 61.204, "error": fail_error},
                                                         {"lane": "nvidia.boltz2", "status": "ok", "seconds": secs}], True)
            items.append(nvidia_item(rng, files, base, iptm, route))
        else:
            item = japanfold_item(rng, files, base, f"{sid}-{i:02d}", iptm, secs_range=secs_range)
            item["route"] = route_record("japanfold.fold", item["seconds"])
            items.append(item)
    return items


def agg_items(rng: random.Random, seqs: list[str], mean_center: float) -> list[dict]:
    out = []
    for s in seqs:
        mean = round(rng.gauss(mean_center, 0.22), 4)
        out.append({"mean_score": mean, "total_score": round(mean * len(s), 4), "max_score": round(rng.uniform(0.9, 3.1), 4), "n_hot_spots": rng.choice([0, 0, 1, 1, 2, 3]),
                    "n_residues": len(s), "method": "a3d", "chain": "B", "in_complex": True, "radius": 10.0})
    return out


def _d0(length: float) -> float:
    return max(1.0, 1.24 * (length - 15) ** (1.0 / 3.0) - 1.8) if length > 27 else 1.0


def ipsae_item(rng: random.Random, ipsae_min: float, iptm: float, binder_len: int, target_len: int = 561) -> dict:
    """What local.ipsae returns. ipsae_min 0.0 means no binder/target residue pair came under the PAE cutoff (the score collapsed)."""
    collapsed = ipsae_min <= 0.0
    hi = 0.0 if collapsed else round(min(0.97, ipsae_min + rng.uniform(0.02, 0.12)), 6)
    b2t, t2b = (hi, ipsae_min) if rng.random() < 0.5 else (ipsae_min, hi)
    scale = rng.uniform(0.85, 0.95)

    def trio(key: str, factor: float, floor: float = 0.0) -> dict:
        x, y = round(max(floor, b2t * factor), 6), round(max(floor, t2b * factor), 6)
        return {key: max(x, y), f"{key}_binder_to_target": x, f"{key}_target_to_binder": y}

    n_b, n_t = (0, 0) if collapsed else (rng.randint(14, 30), rng.randint(16, 34))
    n_dom = n_b + n_t
    res_b2t, res_t2b = (0, 0) if collapsed else (rng.randint(20, 40), rng.randint(18, 36))
    pdockq = round(0.05 + 0.5 * max(0.0, iptm - 0.5) + rng.uniform(0.0, 0.05), 6)
    pq2_b, pq2_t = round(pdockq * rng.uniform(0.7, 0.95), 6), round(pdockq * rng.uniform(0.7, 0.95), 6)
    lis_b, lis_t = (0.0, 0.0) if collapsed else (round(b2t * rng.uniform(0.5, 0.7), 6), round(t2b * rng.uniform(0.5, 0.7), 6))
    d = {"ipsae": max(b2t, t2b), "ipsae_binder_to_target": b2t, "ipsae_target_to_binder": t2b, "ipsae_min": round(ipsae_min, 6),
         "ipsae_best_direction": "binder_to_target" if b2t >= t2b else "target_to_binder"}
    d.update(trio("ipsae_d0chn", scale * 0.8))
    d.update(trio("ipsae_d0dom", min(1.2, scale * 1.15)))
    pae_based = round(max(0.12, iptm * scale * 0.9), 6)
    d.update({"iptm_d0chn": pae_based, "iptm_d0chn_binder_to_target": round(pae_based * rng.uniform(0.97, 1.03), 6), "iptm_d0chn_target_to_binder": round(pae_based * rng.uniform(0.97, 1.03), 6)})
    d["d0"] = {"n0chn": binder_len + target_len, "d0chn": round(_d0(binder_len + target_len), 6),
               "binder_to_target": {"n0dom": n_dom, "d0dom": round(_d0(n_dom), 6), "n0res": res_b2t, "d0res": round(_d0(max(26, res_b2t)), 6)},
               "target_to_binder": {"n0dom": n_dom, "d0dom": round(_d0(n_dom), 6), "n0res": res_t2b, "d0res": round(_d0(max(26, res_t2b)), 6)}}
    d["interface_residues"] = {
        "binder_to_target": {"binder": n_b, "target": n_t, "binder_within_dist": n_b + 4 if n_b else 0, "target_within_dist": n_t + 5 if n_t else 0},
        "target_to_binder": {"target": n_t, "binder": n_b, "target_within_dist": n_t + 5 if n_t else 0, "binder_within_dist": n_b + 4 if n_b else 0}}
    peak = lambda v: None if v <= 0 else f"{rng.choice(['LEU', 'ILE', 'TRP', 'PHE', 'ARG', 'GLU'])} B {rng.randint(3, binder_len - 2)}"  # noqa: E731
    d["peak_residue"] = {"binder_to_target": peak(b2t), "target_to_binder": peak(t2b)}
    d.update({"pdockq": pdockq, "pdockq2_binder_to_target": pq2_b, "pdockq2_target_to_binder": pq2_t, "pdockq2": max(pq2_b, pq2_t),
              "lis_binder_to_target": lis_b, "lis_target_to_binder": lis_t, "lis": round((lis_b + lis_t) / 2.0, 6), "plddt_source": "structure B-factor column",
              "binder_chain": "B", "target_chain": "A", "binder_residues": binder_len, "target_residues": target_len, "pae_tokens": binder_len + target_len,
              "pae_format": "npz", "pae_cutoff": 10.0, "dist_cutoff": 15.0,
              "variant": "headline `ipsae` is the reference's d0res (its `ipSAE` column); d0chn and d0dom are reported beside it",
              "metric_note": "ipSAE is a predicted-confidence score derived from the model's own PAE, not a measured binding affinity or a measured interface"})
    return d


def rfd_design_out(rng: random.Random, files: dict, sid: str, seqs: list[str], motif: list[float], billed: float, seconds: float) -> dict:
    """japanfold.design_rfd4 / design_rfd3 output: ranked designs, binder sequences cut out, motif_rmsd scores."""
    designs = []
    for i in range(len(seqs)):
        rel = f"steps/{sid}/design_{i}.cif"
        files[rel] = _stub(rel)
        designs.append({"rank": i + 1, "id": f"design_{i}", "structure_file": rel, "sequence": seqs[i], "binder_split": True, "motif_rmsd": motif[i]})
    return {"structure_file": designs[0]["structure_file"], "structure_format": "mmcif", "structure_files": [d["structure_file"] for d in designs], "sequences": seqs,
            "count": len(seqs), "designs": designs, "scores": motif, "job_id": f"demo-job-{sid}", "provider_state": "succeeded", "billed_usd": billed,
            "seconds": seconds, "ptm": None, "iptm": None, "plddt": None, "full_sequences": seqs}


def crop_out(files: dict) -> dict:
    files["steps/crop/cropped.cif"] = _stub("steps/crop/cropped.cif")
    return {"structure_file": "steps/crop/cropped.cif", "structure_format": "mmcif", "size_chars": 118432, "chains": ["A"], "residue_count": 160, "atom_count": 1286,
            "chain_summary": [{"chain": "A", "residues": 160, "atoms": 1286, "original_first": 192, "original_last": 353, "written_first": 1, "written_last": 160, "gap_count": 1}],
            "gaps": [{"chain": "A", "after": 107, "missing": 2}], "contigs": {"A": "A1-107, 2, A108-160"}, "renumbered": True, "contig": "A1-107, 2, A108-160",
            "note": "Residues are renumbered from 1 per chain in file order and written with that numbering (synthetic demo)."}


def msa_out(files: dict, hsa: str, depth: int = 3, seconds: float = 12.9) -> dict:
    a3m = f">query\n{hsa}\n" + "".join(f">hit_{i} synthetic\n{hsa}\n" for i in range(1, depth))
    files["steps/msa/msa.a3m"] = a3m
    return {"a3m": a3m, "a3m_file": "steps/msa/msa.a3m", "depth": a3m.count(">"), "database": "Uniref30_2302",
            "route": route_record("nvidia.msa_search", seconds, capability="msa")}


def bindcraft_out(rng: random.Random, files: dict, seqs: list[str], iptm: list[float]) -> dict:
    designs, rows = [], []
    for i, (seq, v) in enumerate(zip(seqs, iptm)):
        rank, name = i + 1, f"HSA_l{len(seq)}_s{rng.randint(100000, 999999)}"
        rel = f"steps/design_bindcraft/design_{rank}.pdb"
        files[rel] = f"REMARK SYNTHETIC DEMO DATA: placeholder for {rel}, no coordinates\n"
        d = {"rank": rank, "design": name, "sequence": seq, "length": len(seq), "plddt": round(0.84 + 0.1 * v - 0.08 + rng.uniform(-0.02, 0.02), 4), "ptm": round(0.7 + 0.2 * v + rng.uniform(-0.02, 0.02), 4),
             "iptm": v, "pae": round(0.12 + 0.1 * (1 - v) + rng.uniform(0, 0.02), 4), "i_pae": round(0.14 + 0.2 * (1 - v) + rng.uniform(0, 0.02), 4),
             "i_plddt": round(0.78 + 0.15 * v - 0.1 + rng.uniform(-0.02, 0.02), 4), "dg": round(-45 - 30 * v + rng.uniform(-4, 4), 2), "dsasa": round(1180 + 400 * v + rng.uniform(-60, 60), 2),
             "shape_complementarity": round(0.62 + 0.12 * v + rng.uniform(-0.02, 0.02), 4), "interface_residues": ",".join(f"A{n}" for n in sorted(rng.sample(range(20, 140), 8))) + "," + ",".join(f"B{n}" for n in sorted(rng.sample(range(2, len(seq)), 8))),
             "n_interface_hbonds": float(rng.randint(5, 11)), "n_interface_unsat_hbonds": float(rng.randint(1, 4)), "relaxed_clashes": 0.0, "structure_file": rel}
        designs.append(d)
        rows.append(f"{rank},{name},{seq},{len(seq)},{d['plddt']},{d['ptm']},{d['iptm']},{d['i_pae']},{d['dg']}")
    files["steps/design_bindcraft/final_design_stats.csv"] = "Rank,Design,Sequence,Length,Average_pLDDT,Average_pTM,Average_i_pTM,Average_i_pAE,Average_dG\n" + "\n".join(rows) + "\n"
    files["steps/design_bindcraft/trajectory_stats.csv"] = "Design,Result\n# SYNTHETIC DEMO DATA: 15 trajectories started, 9 past AF2, 4 accepted\n"
    best = designs[0]
    return {"sequences": seqs, "scores": [d["iptm"] for d in designs], "count": len(designs), "designs": designs, "structure_file": best["structure_file"],
            "structure_files": [d["structure_file"] for d in designs], "structure_format": "pdb", "binder_chain": "B", "iptm": best["iptm"], "ptm": best["ptm"], "plddt": best["plddt"],
            "stats_file": "steps/design_bindcraft/final_design_stats.csv", "trajectory_stats_file": "steps/design_bindcraft/trajectory_stats.csv",
            "job_id": "demo-bindcraft-0001", "provider_state": "finished"}


# ---------------------------------------------------------------------------------------------
# reference resolution (${inputs.x}, ${steps.sid.a.0.b}, ${steps.sid.items.*.field}); ${item...} is left alone
# ---------------------------------------------------------------------------------------------

_REF = re.compile(r"\$\{([^}]+)\}")


def _dig(cur, parts):
    if not parts:
        return cur
    head, rest = parts[0], parts[1:]
    if head == "*":
        return [_dig(x, rest) for x in cur]
    return _dig(cur[int(head)] if isinstance(cur, list) else cur[head], rest)


def resolve_refs(value, inputs: dict, outs: dict):
    if isinstance(value, dict):
        return {k: resolve_refs(v, inputs, outs) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_refs(v, inputs, outs) for v in value]
    if isinstance(value, str):
        m = _REF.fullmatch(value)
        if m:
            parts = m.group(1).split(".")
            if parts[0] == "inputs":
                return _dig(inputs, parts[1:])
            if parts[0] == "steps":
                return _dig(outs, parts[1:])
    return value


def step_refs(step: dict) -> set[str]:
    """step ids a spec step reads through ${steps.<id>...}, from args, map_over and needs."""
    text = json.dumps([step.get("args"), step.get("map_over")])
    return set(re.findall(r"\$\{steps\.([A-Za-z0-9_]+)", text)) | set(step.get("needs") or [])


def load_spec(path: Path, name: str, kind: str) -> dict:
    spec = json.loads(path.read_text())
    spec["name"] = name
    spec["kind"] = kind  # the file may or may not carry it; the served spec always does
    return spec


def valid_spec(spec: dict) -> dict:
    """The spec as a real run would be submitted: the demo's display name has characters a real run name may not (parentheses, colon, plus)."""
    out = dict(spec)
    out["name"] = re.sub(r"[^A-Za-z0-9._ -]+", "", spec["name"]).strip()[:64] or "demo"
    return out


# ---------------------------------------------------------------------------------------------
# the drafts: spec + inputs + step outputs (+ how the run ended)
# ---------------------------------------------------------------------------------------------

def _draft(key: str, spec: dict, inputs: dict, outs: dict, files: dict, **extra) -> dict:
    return {"key": key, "spec": spec, "inputs": inputs, "outs": outs, "files": files, **extra}


GEN_INPUTS = {"hsa_sequence": HSA_PLACEHOLDER, "hotspots": ["A36", "A38", "A39", "A79", "A128"], "binder_length": "55-78", "seed": 7001, "iptm_threshold": 0.6}
_LENS20 = [66, 61, 64, 70, 68, 72, 66, 69, 63, 64, 67, 62, 74, 78, 70, 71, 60, 65, 76, 69]
_REF_LENS = [54, 55, 126, 112, 118, 142, 120, 124, 125, 121, 118, 119, 120, 117, 121, 123, 118, 121, 122, 116, 117, 118]
CAND_IPTM_20 = [0.9231, 0.9114, 0.8873, 0.4120, 0.9402, 0.9356, 0.9078, 0.8911, 0.9511, 0.9260, 0.8946, 0.3472, 0.9328, 0.9015, 0.9449, 0.8795, 0.9123, 0.9244, 0.4863, 0.9187]
REF_IPTM_22 = [0.9021, 0.8874, 0.4210, 0.8563, 0.9142, 0.3815, 0.8328, 0.8791, 0.9387, 0.4402, 0.8465, 0.2917, 0.9056, 0.8209, 0.8917, 0.3576, 0.8642, 0.9233, 0.4318, 0.8114, 0.8776, 0.3369]


def _ipsae_from_iptm(rng: random.Random, iptms: list[float], high: float = 0.8) -> list[float]:
    """ipSAE_min that follows ipTM: the confident folds land at 0.6-0.88, the weak ones at 0-0.24 (some at exactly 0)."""
    out = []
    for v in iptms:
        if v >= high:
            out.append(round(min(0.88, max(0.58, 0.63 + (v - 0.84) * 1.4 + rng.uniform(-0.03, 0.03))), 4))
        else:
            out.append(rng.choice([0.0, 0.0, 0.09, 0.17, 0.24]))
    return out


def _validation_draft(key: str, seed: int, cand_iptm: list[float], ref_iptm: list[float], cand_ipsae: list[float] | None = None, ref_ipsae: list[float] | None = None,
                      ipsae_from=None, hsa: str = HSA_PLACEHOLDER) -> dict:
    """The 23-step validation run: candidates against 22 known albumin binders, scored by ipTM, ipSAE and A3D, then the FcRn control."""
    spec = load_spec(SPEC_DIR / "validation.spec.json", DEMO_NAMES[key], "validation")
    rng = random.Random(seed)
    n_c, n_r = len(cand_iptm), len(ref_iptm)
    seqs = [_rand_seq(rng, _LENS20[i % 20]) for i in range(n_c)]
    if n_c == 20:
        seqs[1] = _mutate(rng, seqs[0], 0.08)    # family A: 0 -> 1 (~0.92), 2 (~0.78)
        seqs[2] = _mutate(rng, seqs[0], 0.22)
        seqs[6] = _mutate(rng, seqs[5], 0.40)    # family B: 5 -> 6 (~0.60, below the cutoff), 7 (~0.90)
        seqs[7] = _mutate(rng, seqs[5], 0.10)
        seqs[10] = _mutate(rng, seqs[9], 0.12)   # family C: 9 -> 10 (~0.88), 11 (~0.55)
        seqs[11] = _mutate(rng, seqs[9], 0.45)
        seqs[15] = _mutate(rng, seqs[14], 0.25)  # family D: 14 -> 15 (~0.75)
        seqs[3] = _with_cys(seqs[3], [20])           # one cysteine: fails qc
        seqs[12] = _with_cys(seqs[12], [10, 33, 50])  # three cysteines: fails qc
        seqs[8] = _with_cys(seqs[8], [12, 41])        # two cysteines: passes, with a note
    else:
        seqs[1] = _with_cys(seqs[1], [18])           # one cysteine: fails qc
    cand_ids = [f"demo_cand_{i + 1:02d}" for i in range(n_c)]
    ref_ids = [f"demo_ref_{i + 1:02d}" for i in range(n_r)]
    ref_seqs = [_rand_seq(rng, n) for n in _REF_LENS[:n_r]]
    inputs = {"binders_fasta": _fasta(cand_ids, seqs, "synthetic"), "reference_fasta": _fasta(ref_ids, ref_seqs, "synthetic"), "hsa_sequence": hsa,
              "fcrn_sequence": "MOCK_FCRN_P51_SEQUENCE", "b2m_sequence": "MOCK_B2M_SEQUENCE", "iptm_threshold": 0.6, "ipsae_threshold": 0.5}
    if cand_ipsae is None:
        cand_ipsae, ref_ipsae = ipsae_from(rng, cand_iptm), ipsae_from(rng, ref_iptm)

    files: dict = {}
    o: dict[str, dict] = {}
    o["cands"] = t_parse_fasta(inputs["binders_fasta"])
    o["refs"] = t_parse_fasta(inputs["reference_fasta"])
    o["qc"] = {"items": [t_qc(s) for s in seqs], "count": n_c}
    o["diversity"] = t_diversity(seqs, cand_ids, 0.7)
    o["fold_c"] = {"items": [japanfold_item(rng, files, f"steps/fold_c/{i}", f"fold_c-{i:02d}", v, pae=True) for i, v in enumerate(cand_iptm)], "count": n_c}
    o["fold_r"] = {"items": [japanfold_item(rng, files, f"steps/fold_r/{i}", f"fold_r-{i:02d}", v, pae=True) for i, v in enumerate(ref_iptm)], "count": n_r}
    o["z_iptm_c"] = t_zip_fields({"name": o["cands"]["ids"], "value": [x["iptm"] for x in o["fold_c"]["items"]]})
    o["z_iptm_r"] = t_zip_fields({"name": o["refs"]["ids"], "value": [x["iptm"] for x in o["fold_r"]["items"]]})
    o["cal_iptm"] = t_calibrate(o["z_iptm_r"]["items"], o["z_iptm_c"]["items"], True, inputs["iptm_threshold"])
    o["ipsae_c"] = {"items": [ipsae_item(rng, ipsae, x["iptm"], len(seqs[i])) for i, (ipsae, x) in enumerate(zip(cand_ipsae, o["fold_c"]["items"]))], "count": n_c}
    o["ipsae_r"] = {"items": [ipsae_item(rng, ipsae, x["iptm"], len(ref_seqs[i])) for i, (ipsae, x) in enumerate(zip(ref_ipsae, o["fold_r"]["items"]))], "count": n_r}
    o["z_ipsae_c"] = t_zip_fields({"name": o["cands"]["ids"], "value": [x["ipsae_min"] for x in o["ipsae_c"]["items"]]})
    o["z_ipsae_r"] = t_zip_fields({"name": o["refs"]["ids"], "value": [x["ipsae_min"] for x in o["ipsae_r"]["items"]]})
    o["cal_ipsae"] = t_calibrate(o["z_ipsae_r"]["items"], o["z_ipsae_c"]["items"], True, inputs["ipsae_threshold"])
    o["agg_c"] = {"items": agg_items(rng, seqs, -1.0), "count": n_c}
    o["agg_r"] = {"items": agg_items(rng, ref_seqs, -0.7), "count": n_r}
    o["z_agg_c"] = t_zip_fields({"name": o["cands"]["ids"], "value": [x["mean_score"] for x in o["agg_c"]["items"]]})
    o["z_agg_r"] = t_zip_fields({"name": o["refs"]["ids"], "value": [x["mean_score"] for x in o["agg_r"]["items"]]})
    o["cal_agg"] = t_calibrate(o["z_agg_r"]["items"], o["z_agg_c"]["items"], False, None)
    o["z_rank"] = t_zip_fields({"id": o["cands"]["ids"], "sequence": o["cands"]["sequences"], "iptm": [x["iptm"] for x in o["fold_c"]["items"]]})
    o["top"] = t_select_top(o["z_rank"]["items"], "iptm", 5)
    o["fcrn_ctrl"] = japanfold_item(rng, files, "steps/fcrn_ctrl", "fcrn_ctrl", 0.7412, n_chains=3, strong={(0, 1): 0.6128, (1, 2): 0.9017})
    fcrn = [japanfold_item(rng, files, f"steps/fcrn/{k}", f"fcrn-{k:02d}", round(0.52 + 0.04 * k + rng.uniform(-0.04, 0.04), 4), n_chains=4,
                           strong={(0, 1): round(0.86 - 0.02 * k, 4), (1, 2): 0.6 + 0.01 * k, (2, 3): 0.9}) for k in range(o["top"]["count"])]
    o["fcrn"] = {"items": fcrn, "count": len(fcrn)}
    return _draft(key, spec, inputs, o, files)


def _spread(rng: random.Random, n: int, lo: float, hi: float) -> list[float]:
    return [round(rng.uniform(lo, hi), 4) for _ in range(n)]


def build_validation_demo() -> dict:
    """hsa-binder-validation: 20 candidates, 22 known binders; the calibration holds (15/22 pass ipTM 0.6, 15/22 pass ipSAE_min 0.5)."""
    d = _validation_draft("validation", 20261128, CAND_IPTM_20, REF_IPTM_22, ipsae_from=_ipsae_from_iptm)
    return d


def build_calfail_demo() -> dict:
    """The same spec, but only 9 of the 22 known binders pass ipTM 0.6 (41%): the threshold is not calibrated for this target, pass/fail is withheld."""
    ref = [0.71, 0.64, 0.83, 0.62, 0.78, 0.69, 0.88, 0.66, 0.74, 0.58, 0.52, 0.47, 0.41, 0.55, 0.36, 0.49, 0.44, 0.31, 0.53, 0.38, 0.57, 0.28]
    cand = [0.81, 0.77, 0.69, 0.52, 0.86, 0.74, 0.63, 0.91, 0.58, 0.72, 0.66, 0.45, 0.79, 0.83, 0.61, 0.54, 0.76, 0.68, 0.49, 0.71]
    # ipSAE_min follows ipTM but sits lower: 7 of the 22 known binders reach 0.5
    ref_ipsae = [0.54, 0.43, 0.61, 0.0, 0.57, 0.46, 0.66, 0.38, 0.51, 0.0, 0.0, 0.0, 0.0, 0.12, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.21, 0.0]
    cand_ipsae = [0.59, 0.52, 0.41, 0.0, 0.64, 0.5, 0.44, 0.69, 0.0, 0.47, 0.36, 0.0, 0.55, 0.6, 0.0, 0.0, 0.53, 0.39, 0.0, 0.48]
    d = _validation_draft("calfail", 20261201, cand, ref, cand_ipsae, ref_ipsae)
    d["log_notes"] = ["SYNTHETIC DEMO DATA, not evidence: only 9 of 22 known binders pass ipTM 0.6, so local.calibrate withholds passes_threshold for every candidate"]
    return d


def build_ipsae_demo() -> dict:
    """Four candidates whose ipTM (0.94, 0.95, 0.91, 0.69) looks fine while ipSAE_min is 0.68, 0.74, 0.00, 0.00; the references show the same split."""
    ref_iptm = [0.93, 0.91, 0.95, 0.88, 0.92, 0.90, 0.94, 0.89, 0.87, 0.92, 0.91, 0.86, 0.93, 0.90, 0.88, 0.96, 0.72, 0.66, 0.52, 0.47, 0.38, 0.61]
    ref_ipsae = [0.71, 0.60, 0.66, 0.0, 0.74, 0.0, 0.69, 0.53, 0.62, 0.0, 0.0, 0.58, 0.77, 0.0, 0.65, 0.0, 0.55, 0.51, 0.0, 0.0, 0.0, 0.0]
    d = _validation_draft("ipsae", 20261202, [0.94, 0.95, 0.91, 0.69], ref_iptm, [0.68, 0.74, 0.0, 0.0], ref_ipsae)
    d["log_notes"] = ["SYNTHETIC DEMO DATA, not evidence: ipTM passes 19 of 22 known binders, ipSAE_min 0.5 only 12; 7 known binders with a passing ipTM have ipSAE_min 0, like candidates 3 and 4"]
    return d


def build_cancelled_demo() -> dict:
    """Four candidates, 22 references; cancelled while fold_r was at 9/22. The engine leaves the running step as it was and the pending steps pending."""
    ref_iptm = REF_IPTM_22
    d = _validation_draft("cancelled", 20261203, [0.9231, 0.9114, 0.8873, 0.9402], ref_iptm, ipsae_from=_ipsae_from_iptm)
    o = d["outs"]
    done = ["cands", "refs", "qc", "diversity", "fold_c", "z_iptm_c", "ipsae_c", "z_ipsae_c", "agg_c", "z_agg_c", "z_rank", "top"]
    partial = {"fold_r": (9, 22)}
    status = {}
    for s in d["spec"]["steps"]:
        sid = s["id"]
        status[sid] = "done" if sid in done else "running" if sid in partial else "pending"
    d["outs"] = {sid: o[sid] for sid in done}
    d["outs"]["fold_r"] = {"items": o["fold_r"]["items"][:9], "count": 9}
    d["files"] = {rel: body for rel, body in d["files"].items() if _file_kept(rel, d["outs"], d["spec"])}
    d.update(status="cancelled", error="cancelled by request", step_status=status, partial=partial, inflight={"fold_r": (2, TOOL_COST["japanfold.fold"])}, cancel=True,
             seconds={"fold_r": 410}, log_tail="run cancelled: cancelled by request",
             log_notes=["SYNTHETIC DEMO DATA: cancelled while fold_r was at 9/22 (2 more items were in flight and were charged); the engine leaves the running step as it was"])
    return d


def _file_kept(rel: str, outs: dict, spec: dict) -> bool:
    """A file belongs to a step only if that step wrote an output (a map step: the item the file sits in)."""
    parts = rel.split("/")
    sid = parts[1] if len(parts) > 1 else ""
    out = outs.get(sid)
    if out is None:
        return False
    if isinstance(out, dict) and "items" in out and len(parts) > 3 and parts[2].isdigit():
        return int(parts[2]) < len(out["items"])
    return True


def _generation_core(key: str, seed: int, hsa: str, fail: bool) -> dict:
    """hsa-site1-rfd4-cycle: 8 RFD4 designs, folded on nvidia.boltz2 (pinned), self-consistency checked, filtered by ipTM >= 0.6."""
    spec = load_spec(SPEC_DIR / "generation.spec.json", DEMO_NAMES[key], "generation-cycle")
    rng = random.Random(seed)
    files: dict = {}
    inputs = dict(GEN_INPUTS, hsa_sequence=hsa, seed=seed)
    lens = [62, 71, 58, 66, 74, 69, 55, 78]
    seqs = [_rand_seq(rng, n) for n in lens]
    seqs[2] = _with_cys(seqs[2], [15])  # one cysteine: fails qc
    o: dict[str, dict] = {}
    o["crop"] = crop_out(files)
    motif = [0.41, 0.58, 0.36, 0.77, 0.49, 0.62, 0.88, 0.53]
    o["design"] = rfd_design_out(rng, files, "design", seqs, motif, 0.05, 212.4)
    o["qc"] = {"items": [t_qc(s) for s in seqs], "count": 8}
    o["diversity"] = t_diversity(seqs, None, 0.7)
    o["msa"] = msa_out(files, hsa)
    iptm = [0.8123, 0.7345, 0.4412, 0.6671, 0.5238, 0.8870, 0.3926, 0.7590]
    items = routed_fold_items(rng, files, "fold", iptm)
    o["fold"] = {"items": items, "count": 8}
    o["pairs"] = t_zip_fields({"sequence": seqs, "design_file": o["design"]["structure_files"], "pred": items})
    cons = []
    for i, it in enumerate(items):
        fit, pose = round(0.6 + 2.2 * (1 - iptm[i]) + rng.uniform(0, 0.4), 3), round(0.9 + 6.5 * (1 - iptm[i]) + rng.uniform(0, 0.8), 3)
        cons.append({"aligned_on": "target", "atoms": "CA", "chains": {"target": {"design": "A", "prediction": "A"}, "binder": {"design": "B", "prediction": "B"}},
                     "aligned_rmsd": round(0.31 + rng.uniform(0, 0.2), 3), "binder_rmsd": pose, "target_rmsd": round(0.31 + rng.uniform(0, 0.2), 3),
                     "complex_rmsd": round(pose * 0.55 + 0.3, 3), "binder_fit_rmsd": fit, "max_binder_deviation": round(pose * 1.8, 3),
                     "matched": {"target": 160, "binder": len(seqs[i])}, "note": "binder_rmsd superposes the PREDICTION onto the DESIGN using only the aligned_on atoms (synthetic demo)."})
    o["consistency"] = {"items": cons, "count": 8}
    o["agg"] = {"items": agg_items(rng, seqs, -0.9), "count": 8}
    o["scored"] = t_zip_fields({"sequence": seqs, "iptm": iptm})
    o["hits"] = t_filter(o["scored"]["items"], "iptm", ">=", inputs["iptm_threshold"])
    draft = _draft(key, spec, inputs, o, files)
    if not fail:
        return draft
    done = ["crop", "design", "qc", "diversity", "msa"]
    status = {s["id"]: "done" if s["id"] in done else "failed" if s["id"] == "fold" else "skipped" for s in spec["steps"]}
    draft["outs"] = {sid: o[sid] for sid in done}
    draft["files"] = {rel: body for rel, body in files.items() if _file_kept(rel, draft["outs"], spec)}
    draft.update(status="failed", step_status=status, errors={"fold": "sequence too long: 1412 > 1024"}, error="step fold: sequence too long: 1412 > 1024", partial={"fold": (0, 8)},
                 inflight={"fold": (2, 0.0)}, seconds={"fold": 9},
                 log_notes=["SYNTHETIC DEMO DATA: the hsa_sequence input holds 1350 residues (two copies pasted by mistake), so the first complex is 1350 + 62 = 1412 residues, over the 1024 limit"])
    return draft


def build_generation_demo() -> dict:
    return _generation_core("generation", 7001, HSA_PLACEHOLDER, False)


def build_failed_demo() -> dict:
    return _generation_core("failed", 7008, "MOCK_HSA_SEQUENCE_1350_RESIDUES_TWO_COPIES_PASTED_BY_MISTAKE", True)


def map_seconds(step: dict, items: list[dict]) -> int:
    """wall-clock of a map step: item seconds (a failed first attempt counts too) over its concurrency."""
    total = 0.0
    for it in items:
        route = it.get("route") if isinstance(it, dict) else None
        if route:
            total += sum(a["seconds"] for a in route["attempts"])
        elif isinstance(it, dict) and isinstance(it.get("seconds"), (int, float)):
            total += it["seconds"]
        else:
            total += LOCAL_ITEM_SECONDS.get(step.get("tool"), 20.0 if step.get("tool") == "nvidia.proteinmpnn" else 0.5)
    return max(1, round(total / max(1, min(int(step.get("concurrency", 1)), 4))))


def _comparison_draft(key: str, seed: int, spec_path: Path, kind: str, bindcraft: bool) -> dict:
    """Two (or three) generators from the same crop, refolded on nvidia.boltz2 (pinned) and filtered the same way."""
    spec = load_spec(spec_path, DEMO_NAMES[key], kind)
    rng = random.Random(seed)
    files: dict = {}
    inputs = dict(GEN_INPUTS)
    o: dict[str, dict] = {}
    o["crop"] = crop_out(files)
    o["msa"] = msa_out(files, HSA_PLACEHOLDER)
    # arm rfd4: 8 sequenced designs, 6 pass ipTM >= 0.6
    seqs4 = [_rand_seq(rng, n) for n in [62, 71, 58, 66, 74, 69, 55, 78]]
    o["design_rfd4"] = rfd_design_out(rng, files, "design_rfd4", seqs4, [0.38, 0.52, 0.44, 0.71, 0.47, 0.60, 0.83, 0.55], 0.05, 171.6)
    iptm4 = [0.9183, 0.8467, 0.7752, 0.4521, 0.8890, 0.7124, 0.5236, 0.6812]
    o["refold_rfd4"] = {"items": routed_fold_items(rng, files, "refold_rfd4", iptm4), "count": 8}
    o["scored_rfd4"] = t_zip_fields({"sequence": seqs4, "iptm": iptm4})
    o["hits_rfd4"] = t_filter(o["scored_rfd4"]["items"], "iptm", ">=", 0.6)
    # arm rfd3_mpnn: 5 backbones, ProteinMPNN x4 each, only the best (first) sequence of each is refolded, 2 pass
    lens3 = [64, 59, 72, 67, 61]
    native3 = [_rand_seq(rng, n) for n in lens3]
    o["design_rfd3"] = rfd_design_out(rng, files, "design_rfd3", native3, [0.0] * 5, 0.02, 96.3)
    mpnn = []
    for i, n in enumerate(lens3):
        scores = sorted(round(rng.uniform(0.55, 1.15), 4) for _ in range(4))
        seqs = [_rand_seq(rng, n) for _ in range(4)]
        files[f"steps/mpnn/{i}/designs.fasta"] = "".join(f">mpnn_{k + 1}\n{s}\n" for k, s in enumerate(seqs))
        mpnn.append({"sequences": seqs, "scores": scores, "count": 4, "native": native3[i]})
    o["mpnn"] = {"items": mpnn, "count": 5}
    o["best_seqs"] = t_zip_fields({"sequence": [m["sequences"][0] for m in mpnn]})
    iptm3 = [0.7342, 0.5518, 0.4127, 0.3365, 0.6483]
    o["refold_rfd3"] = {"items": routed_fold_items(rng, files, "refold_rfd3", iptm3), "count": 5}
    o["scored_rfd3"] = t_zip_fields({"sequence": [x["sequence"] for x in o["best_seqs"]["items"]], "iptm": iptm3})
    o["hits_rfd3"] = t_filter(o["scored_rfd3"]["items"], "iptm", ">=", 0.6)
    seconds = {}
    notes = ["SYNTHETIC DEMO DATA, not evidence: the ipTM values of every arm are made up; this demo does not show that one generator beats another."]
    if bindcraft:
        seqsb = [_rand_seq(rng, n) for n in [71, 66, 74, 63]]
        iptmb = [0.8840, 0.8312, 0.7406, 0.5527]  # BindCraft's own AF2 i_pTM, descending
        o["design_bindcraft"] = bindcraft_out(rng, files, seqsb, [0.9120, 0.8870, 0.8650, 0.8410])
        refold_b = [0.8840, 0.8312, 0.7406, 0.5527]
        o["refold_bindcraft"] = {"items": routed_fold_items(rng, files, "refold_bindcraft", refold_b), "count": 4}
        o["scored_bindcraft"] = t_zip_fields({"sequence": seqsb, "iptm": iptmb})
        o["hits_bindcraft"] = t_filter(o["scored_bindcraft"]["items"], "iptm", ">=", 0.6)
        seconds["design_bindcraft"] = 11160  # 3 h 6 min on the shared H100: the slow arm
        notes.append("SYNTHETIC DEMO DATA: arm bindcraft is the slow one (3 h 6 min on the shared H100 for 4 accepted designs, about 1 in 4 trajectories passes)")
    return _draft(key, spec, inputs, o, files, seconds=seconds, log_notes=notes)


def build_comparison_demo() -> dict:
    return _comparison_draft("comparison", 7003, KINDS_DIR / "generator_comparison.spec.json", "generator-comparison", False)


def build_comparison3_demo() -> dict:
    return _comparison_draft("comparison3", 7007, KINDS_DIR / "generator_comparison_3arm.spec.json", "generator-comparison", True)


METAL_HOTSPOTS = ["A64", "A65", "A68", "A96", "A100", "A243"]
METAL_ARMS = ("zn_hot", "zn_free", "nozn_hot", "nozn_free")
METAL_IPTM = {"zn_hot": [0.8561, 0.7120, 0.5233], "zn_free": [0.7648, 0.6015, 0.4318], "nozn_hot": [0.4981, 0.3712, 0.2276], "nozn_free": [0.4412, 0.3054, 0.1912]}


def build_metal_demo() -> dict:
    """The zinc Site A run: four RFD4 arms (Zn chain present or not, hotspots or not), 3 designs each, refolded Zn-free (the refold step is not pinned)."""
    spec = load_spec(KINDS_DIR / "metal_site.spec.json", DEMO_NAMES["metal"], "metal-site")
    rng = random.Random(7004)
    inputs = {"target": "MOCK_HSA_SEQUENCE_1_385",
              "zn_cif": "(mmCIF text left out of this demo: designs/zn_signal/siteA_zn.cif, 342348 characters, HSA 3-385 + Zn as chain Z)",
              "nozn_cif": "(mmCIF text left out of this demo: designs/zn_signal/siteA_nozn.cif, 342254 characters, the same without the Zn)",
              "hotspots": METAL_HOTSPOTS, "seed": 42}
    files: dict = {}
    o: dict[str, dict] = {}
    for arm in METAL_ARMS:
        seqs = [_rand_seq(rng, n) for n in rng.sample(range(70, 81), 3)]
        o[f"design_{arm}"] = rfd_design_out(rng, files, f"design_{arm}", seqs, [round(rng.uniform(0.3, 0.9), 2) for _ in range(3)], 0.04, round(rng.uniform(60, 120), 1))
        items = routed_fold_items(rng, files, f"refold_{arm}", METAL_IPTM[arm], failover_at=1 if arm == "zn_free" else None, pinned=False,
                                  fail_error="japanfold.fold: HTTP 429 provider busy, job queue full")
        o[f"refold_{arm}"] = {"items": items, "count": 3}
    note = ("SYNTHETIC DEMO DATA, not evidence: every ipTM in this run is made up (first-run shape: Zn arms 0.43-0.86, no-Zn arms 0.19-0.50). "
            "In the real experiment a later re-fold with 5 samples shrank the gap to 0.73 vs 0.59 and there were 0 site contacts; "
            "the refold cannot hold the Zn, so the gap is not evidence of metal-assisted binding")
    return _draft("metal", spec, inputs, o, files, log_notes=[note])


DEMO_BUILDERS = {"validation": build_validation_demo, "generation": build_generation_demo, "comparison": build_comparison_demo, "metal": build_metal_demo,
                 "calfail": build_calfail_demo, "ipsae": build_ipsae_demo, "comparison3": build_comparison3_demo, "failed": build_failed_demo, "cancelled": build_cancelled_demo}


# ---------------------------------------------------------------------------------------------
# assembling a run: step states, timeline, log, outputs
# ---------------------------------------------------------------------------------------------

def _route_summary(capability: str, items: list[dict]) -> dict:
    lanes: dict[str, int] = {}
    failover = failures = 0
    for it in items:
        route = it.get("route") or {}
        if route.get("lane"):
            lanes[route["lane"]] = lanes.get(route["lane"], 0) + 1
        failover += 1 if route.get("failed_over") else 0
        failures += sum(1 for a in route.get("attempts") or [] if a.get("status") == "failed")
    return {"capability": capability, "lanes": lanes, "failover_items": failover, "attempt_failures": failures}


def _cost_calls(step: dict, out) -> tuple[float, int]:
    """What the engine reserved for a step: every call (a routed call: every lane attempt that started) at its tool's price."""
    if out is None:
        return 0.0, 0
    items = out["items"] if "map_over" in step else [out]
    cost, calls = 0.0, 0
    for it in items:
        route = it.get("route") if isinstance(it, dict) else None
        if "capability" in step and route:
            for a in route["attempts"]:
                if a["status"] in ("ok", "failed"):
                    cost += TOOL_COST.get(a["lane"], 0.0)
                    calls += 1
        else:
            cost += TOOL_COST.get(step.get("tool"), 0.0)
            calls += 1
    return cost, calls


def _duration(step: dict, out, override: dict) -> float:
    if step["id"] in override:
        return float(override[step["id"]])
    if out is None:
        return 1.0
    if "map_over" in step:
        return float(map_seconds(step, out["items"]))
    route = out.get("route") if isinstance(out, dict) else None
    if route:
        return float(sum(a["seconds"] for a in route["attempts"]))
    if isinstance(out.get("seconds"), (int, float)):
        return float(out["seconds"])
    return 1.0


def _assemble(d: dict, now: float) -> dict:
    spec, outs = d["spec"], d["outs"]
    key = d["key"]
    status_of = d.get("step_status", {})
    ids = [s["id"] for s in spec["steps"]]
    unmapped = [sid for sid in ids if sid not in outs and status_of.get(sid, "done") == "done"]
    if unmapped:
        raise ValueError(f"demo {key}: the spec {DEMO_SPEC_FILES[key].name} has step(s) {unmapped} that demo_runs.py has no fixture for; update the fixture")
    extra = [sid for sid in outs if sid not in ids]
    if extra:
        raise ValueError(f"demo {key}: fixtures for step(s) {extra} that the spec {DEMO_SPEC_FILES[key].name} no longer has; update the fixture")
    partial, inflight, errors, override = d.get("partial", {}), d.get("inflight", {}), d.get("errors", {}), d.get("seconds", {})
    start: dict[str, float] = {}
    finish: dict[str, float] = {}
    for s in spec["steps"]:  # a step starts when everything it reads has finished
        sid = s["id"]
        if status_of.get(sid, "done") in ("pending", "skipped"):
            continue
        start[sid] = max([finish[x] for x in step_refs(s) if x in finish], default=1.0) + 0.4
        finish[sid] = start[sid] + _duration(s, outs.get(sid), override)
    total = max(finish.values()) + 1.0
    run_finished = now - ENDED_AGO_S[key]
    run_started = run_finished - total
    created = run_started - 2.0
    t = lambda sec: iso(run_started + sec)  # noqa: E731
    steps: dict[str, dict] = {}
    spent, calls_total = 0.0, 0
    for s in spec["steps"]:
        sid, out = s["id"], outs.get(s["id"])
        status = status_of.get(sid, "done")
        st: dict = {"status": status, "tool": s.get("tool"), "map": "map_over" in s}
        if "capability" in s:
            st["capability"] = s["capability"]
        if status in ("pending", "skipped"):
            steps[sid] = st
            continue
        st.update(started=t(start[sid]), error=errors.get(sid))
        cost, calls = _cost_calls(s, out)
        n_in, c_in = inflight.get(sid, (0, 0.0))
        cost, calls = cost + n_in * c_in, calls + n_in
        st["cost_usd"] = round(cost, 4)
        if status in ("done", "failed"):
            st["finished"] = t(finish[sid])
        if "map_over" in s:
            done_n, total_n = partial.get(sid, (out["count"], out["count"]) if out else (0, 0))
            st.update(items_total=total_n, items_done=done_n, item_failures=[], item_failure_count=0)
            if "capability" in s:
                st["route"] = _route_summary(s["capability"], out["items"] if out else [])
                if status == "failed":
                    st["route"]["attempt_failures"] += inflight.get(sid, (0, 0.0))[0]
        elif "capability" in s and isinstance(out, dict) and out.get("route"):
            st.update(route=out["route"], lane=out["route"]["lane"])
        steps[sid] = st
        spent += cost
        calls_total += calls
    spent = round(spent, 4)
    status = d.get("status", "succeeded")
    run = {"key": key, "id": DEMO_IDS[key], "name": spec["name"], "kind": spec.get("kind"), "demo": True, "spec": spec, "inputs": d["inputs"], "status": status,
           "error": d.get("error"), "created": iso(created), "started": iso(run_started), "finished": iso(run_finished), "submitted_by": "demo",
           "budget_usd": spec["budget"]["usd_max"], "spent_usd": spent, "est_cost_usd": round(max(spent, 0.01) * 1.3, 2), "calls": calls_total, "approved": [], "warnings": [],
           "steps": steps, "outs": outs, "files": d["files"], "cancel": bool(d.get("cancel"))}
    run["outputs"] = _finite(resolve_refs(spec.get("outputs", {}), d["inputs"], outs)) if status == "succeeded" else None
    run["log"] = _log_lines(run, d, spec, start, finish, run_started, run_finished)
    return run


def _finite(value):
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, list):
        return [_finite(v) for v in value]
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    return value


def _log_lines(run: dict, d: dict, spec: dict, start: dict, finish: dict, run_started: float, run_finished: float) -> list[str]:
    rows: list[tuple[float, int, str]] = [(run_started, 0, "run started"), (run_started, 1, NOT_PROVE_NOTE)]
    rows += [(run_started, 2, note) for note in d.get("log_notes", [])]
    for s in spec["steps"]:
        sid, st = s["id"], run["steps"][s["id"]]
        if st["status"] in ("pending", "skipped"):
            continue
        label = f"capability:{s['capability']}" if "capability" in s else s["tool"]
        rows.append((run_started + start[sid], 3, f"step {sid} ({label}) started"))
        out = run["outs"].get(sid)
        if "capability" in s and "map_over" in s and out:
            for i, it in enumerate(out["items"]):
                attempts = it["route"]["attempts"]
                for a, nxt in zip(attempts, attempts[1:]):
                    if a["status"] == "failed":
                        rows.append((run_started + start[sid] + 1 + i, 3, f"step {sid}: {a['lane']} failed ({a['error'][:160]}); trying {nxt['lane']}"))
        if st["status"] == "done":
            fin = run_started + finish[sid]
            if st.get("item_failure_count"):
                rows.append((fin, 4, f"step {sid}: {st['item_failure_count']} item(s) failed and were skipped"))
            rows.append((fin, 5, f"step {sid} done"))
        elif st["status"] == "failed":
            rows.append((run_started + finish[sid], 5, f"step {sid} failed: {st['error']}"))
    rows.sort(key=lambda r: (r[0], r[1]))
    lines = [f"{iso(ts)} {text}" for ts, _, text in rows]
    if run["status"] == "succeeded":
        lines.append(f"{iso(run_finished)} run succeeded")
    else:
        lines.append(f"{iso(run_finished)} run {run['status']}: {run['error']}")
    return lines


def _attach_lineage(run: dict) -> dict:
    """Different people, and a fork or clone back to a parent run. Roots stay unmarked."""
    meta = LINEAGE[run["key"]]
    run["submitted_by"] = meta["by"]
    parent = meta.get("parent")
    if not parent:
        return run
    parent_id = DEMO_IDS[parent]
    run["parent_run_id"] = parent_id
    run["branch"] = meta["branch"]
    run["fork_intent"] = meta["intent"]
    run["spec"]["parent_run_id"] = parent_id
    run["spec"]["branch"] = meta["branch"]
    run["spec"]["fork_intent"] = meta["intent"]
    return run


def build_demo_runs(now: float | None = None) -> list[dict]:
    """The nine demo runs, in id order. Pure and deterministic for a given `now` (default: a fixed instant)."""
    t = REFERENCE_NOW if now is None else float(now)
    return [_attach_lineage(_assemble(build(), t)) for build in DEMO_BUILDERS.values()]


# ---------------------------------------------------------------------------------------------
# what a store holds for a run
# ---------------------------------------------------------------------------------------------

def state_json(run: dict) -> dict:
    """state.json as the engine writes it (the key order the server serves), `demo` right after `kind`."""
    body = {"id": run["id"], "name": run["name"], "kind": run["kind"], "demo": True, "status": run["status"], "submitted_by": run["submitted_by"], "created": run["created"],
            "started": run["started"], "finished": run["finished"], "error": run["error"], "spent_usd": run["spent_usd"], "calls": run["calls"], "budget_usd": run["budget_usd"],
            "est_cost_usd": run["est_cost_usd"], "approved": run["approved"], "steps": run["steps"], "warnings": run["warnings"]}
    for key in ("parent_run_id", "fork_intent", "branch"):
        if run.get(key):
            body[key] = run[key]
    return body


def _step_files(run: dict) -> dict[str, str | bytes]:
    """Every file under steps/, as RunStore.files() lists them: output.json (single step), items/<n>.json (map step) and the artifacts."""
    out: dict[str, str | bytes] = dict(run["files"])
    for sid, data in run["outs"].items():
        if data is None:
            continue
        if sid in {s["id"] for s in run["spec"]["steps"] if "map_over" in s}:
            for i, item in enumerate(data["items"]):
                out[f"steps/{sid}/items/{i}.json"] = json.dumps(item, indent=1)
        else:
            out[f"steps/{sid}/output.json"] = json.dumps(data, indent=1)
    return out


def listed_files(run: dict) -> list[str]:
    return sorted(_step_files(run))


def file_body(run: dict, rel: str) -> bytes | None:
    body = _step_files(run).get(rel)
    return None if body is None else (body if isinstance(body, bytes) else body.encode("utf-8"))


def step_output(run: dict, sid: str):
    """What GET /runs/<id>/steps/<sid> serves (RunStore.step_output), or None for 404."""
    return run["outs"].get(sid)


def _dump(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=1), encoding="utf-8")


def _is_demo_dir(run_dir: Path) -> bool:
    try:
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(state, dict) and state.get("demo") is True and state.get("id") == run_dir.name


def clear_demo_dirs(runs_dir: Path) -> list[str]:
    """Remove only the run directories whose state.json is readable and says demo true; return their ids."""
    removed = []
    try:
        entries = sorted(p for p in Path(runs_dir).iterdir() if re.fullmatch(r"r-[0-9a-f]{12}", p.name) and p.is_dir() and not p.is_symlink())
    except OSError:
        return removed
    for run_dir in entries:
        if _is_demo_dir(run_dir):
            shutil.rmtree(run_dir, ignore_errors=True)
            removed.append(run_dir.name)
    return removed


def write_demo_runs(runs_dir, clear: bool = False, now: float | None = None) -> list[str]:
    """Write the nine runs as store-compatible directories under runs_dir and return their ids.

    spec.json, inputs.json, state.json (demo true), run.log, outputs.json (succeeded runs) and steps/<sid>/... exactly as the
    engine lays them out. It writes no global event log and nothing under _events or _health. With clear=True the previously
    written demo run directories (state.json says demo true) are removed first; nothing else is touched. A demo run that is
    already there is replaced; a directory with a demo id whose state.json is not a demo run is never overwritten (FileExistsError).
    """
    root = Path(runs_dir)
    root.mkdir(parents=True, exist_ok=True)
    if clear:
        clear_demo_dirs(root)
    ids = []
    for run in build_demo_runs(time.time() if now is None else now):
        target = root / run["id"]
        if target.exists() and not _is_demo_dir(target):
            raise FileExistsError(f"{target} exists and is not a demo run; refusing to overwrite it")
        tmp = root / f".tmp-{run['id']}"  # not a run id, so a server that is already running never sees it half written
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir()
        _dump(tmp / "spec.json", run["spec"])
        _dump(tmp / "inputs.json", run["inputs"])
        for rel, body in _step_files(run).items():
            path = tmp / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(body, bytes):
                path.write_bytes(body)
            else:
                path.write_text(body, encoding="utf-8")
        if run["outputs"] is not None:
            _dump(tmp / "outputs.json", run["outputs"])
        (tmp / "run.log").write_text("\n".join(run["log"]) + "\n", encoding="utf-8")
        if run["cancel"]:
            (tmp / "CANCEL").write_text(run["finished"], encoding="utf-8")
        _dump(tmp / "state.json", state_json(run))
        if target.exists():
            shutil.rmtree(target)
        tmp.rename(target)
        ids.append(run["id"])
    return ids
