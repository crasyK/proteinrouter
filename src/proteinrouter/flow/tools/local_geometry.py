"""Local geometry and statistics tools, no cost: self-consistency, calibration, Ramachandran, and Smith–Waterman.
Pure Python, no third-party dependencies.

Imports only from catalog (never from local.py, which would be circular); the lead registers TOOLS."""

from __future__ import annotations

import math
import re
from typing import Any

from proteinrouter.flow.catalog import Ctx, P, Result, StepError, Tool, _cif_atom_rows, is_mmcif, load_structure

Point = tuple[float, float, float]

# --------------------------------------------------------------------------- Kabsch (Horn's quaternion method)

_ATOM_SETS = {"CA": ("CA",), "backbone": ("N", "CA", "C", "O")}
MAX_ALIGN_CELLS = 4_000_000  # dynamic-programming cells for one chain alignment (about 2000 x 2000 residues)
MIN_ATOMS_FOR_FIT = 3

_AA3 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C", "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P", "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M",
}


def _centroid(points: list[Point]) -> Point:
    n = len(points)
    return (sum(p[0] for p in points) / n, sum(p[1] for p in points) / n, sum(p[2] for p in points) / n)


def _jacobi_eigen(a: list[list[float]]) -> tuple[list[float], list[list[float]]]:
    """Eigenvalues and eigenvectors (columns of v) of a small symmetric matrix by cyclic Jacobi rotations."""
    n = len(a)
    a = [row[:] for row in a]
    v = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    scale = sum(abs(a[i][j]) for i in range(n) for j in range(n)) or 1.0
    for _ in range(100):
        off = sum(a[i][j] ** 2 for i in range(n) for j in range(i + 1, n))
        if off <= (1e-30 * scale) ** 2:
            break
        for p in range(n - 1):
            for q in range(p + 1, n):
                if abs(a[p][q]) < 1e-300:
                    continue
                theta = (a[q][q] - a[p][p]) / (2.0 * a[p][q])
                t = (1.0 if theta >= 0 else -1.0) / (abs(theta) + math.sqrt(theta * theta + 1.0))
                c = 1.0 / math.sqrt(t * t + 1.0)
                s = t * c
                for k in range(n):  # a <- a J
                    akp, akq = a[k][p], a[k][q]
                    a[k][p], a[k][q] = c * akp - s * akq, s * akp + c * akq
                for k in range(n):  # a <- J^T a
                    apk, aqk = a[p][k], a[q][k]
                    a[p][k], a[q][k] = c * apk - s * aqk, s * apk + c * aqk
                for k in range(n):
                    vkp, vkq = v[k][p], v[k][q]
                    v[k][p], v[k][q] = c * vkp - s * vkq, s * vkp + c * vkq
    return [a[i][i] for i in range(n)], v


def kabsch(mobile: list[Point], ref: list[Point]) -> tuple[list[list[float]], Point]:
    """Least-squares rigid superposition (proper rotation, never a reflection) of `mobile` onto `ref`.

    Returns (R, t) such that R * p + t maps a mobile point onto the reference frame. Horn's closed form: the best rotation is
    the eigenvector of the largest eigenvalue of a symmetric 4x4 matrix built from the 3x3 covariance of the centred points
    (no SVD, no numpy)."""
    if len(mobile) != len(ref) or not mobile:
        raise StepError("superposition needs two equal, non-empty coordinate lists")
    cm, cr = _centroid(mobile), _centroid(ref)
    s = [[0.0] * 3 for _ in range(3)]
    for p, q in zip(mobile, ref):
        for i in range(3):
            pi = p[i] - cm[i]
            for j in range(3):
                s[i][j] += pi * (q[j] - cr[j])
    sxx, sxy, sxz = s[0]
    syx, syy, syz = s[1]
    szx, szy, szz = s[2]
    n = [
        [sxx + syy + szz, syz - szy, szx - sxz, sxy - syx],
        [syz - szy, sxx - syy - szz, sxy + syx, szx + sxz],
        [szx - sxz, sxy + syx, -sxx + syy - szz, syz + szy],
        [sxy - syx, szx + sxz, syz + szy, -sxx - syy + szz],
    ]
    values, vectors = _jacobi_eigen(n)
    best = max(range(4), key=lambda i: values[i])
    w, x, y, z = (vectors[k][best] for k in range(4))
    norm = math.sqrt(w * w + x * x + y * y + z * z) or 1.0
    w, x, y, z = w / norm, x / norm, y / norm, z / norm
    r = [
        [w * w + x * x - y * y - z * z, 2 * (x * y - w * z), 2 * (x * z + w * y)],
        [2 * (x * y + w * z), w * w - x * x + y * y - z * z, 2 * (y * z - w * x)],
        [2 * (x * z - w * y), 2 * (y * z + w * x), w * w - x * x - y * y + z * z],
    ]
    t = (cr[0] - sum(r[0][j] * cm[j] for j in range(3)), cr[1] - sum(r[1][j] * cm[j] for j in range(3)),
         cr[2] - sum(r[2][j] * cm[j] for j in range(3)))
    return r, t


def apply_transform(r: list[list[float]], t: Point, p: Point) -> Point:
    return (r[0][0] * p[0] + r[0][1] * p[1] + r[0][2] * p[2] + t[0],
            r[1][0] * p[0] + r[1][1] * p[1] + r[1][2] * p[2] + t[1],
            r[2][0] * p[0] + r[2][1] * p[1] + r[2][2] * p[2] + t[2])


def rmsd_of(a: list[Point], b: list[Point]) -> float:
    """Root mean square deviation of two equally long coordinate lists, no fitting."""
    if len(a) != len(b) or not a:
        raise StepError("RMSD needs two equal, non-empty coordinate lists")
    return math.sqrt(sum((p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 + (p[2] - q[2]) ** 2 for p, q in zip(a, b)) / len(a))


# --------------------------------------------------------------------------- structure reading


class _Residue:
    __slots__ = ("label", "comp", "aa", "atoms")

    def __init__(self, label: str, comp: str):
        self.label = label  # residue number as written, with the insertion code if any
        self.comp = comp
        self.aa = _AA3.get(comp, "X")
        self.atoms: dict[str, Point] = {}


def _residues_by_chain(text: str) -> dict[str, list[_Residue]]:
    """Chain id -> protein residues (those with a CA) in file order. First model, first alt-loc, ATOM records only.
    mmCIF uses auth_asym_id / auth_seq_id, like the PDB-style chain ids the other tools take."""
    chains: dict[str, dict[tuple[str, str], _Residue]] = {}

    def add(chain: str, num: str, icode: str, comp: str, atom: str, xyz: Point) -> None:
        res = chains.setdefault(chain, {}).get((num, icode))
        if res is None:
            res = chains[chain][(num, icode)] = _Residue(num + icode, comp)
        res.atoms.setdefault(atom, xyz)

    if is_mmcif(text):
        cols, rows = _cif_atom_rows(text)
        ix = {c: n for n, c in enumerate(cols)}

        def col(row: list[str], *names: str, default: str = "") -> str:
            for name in names:
                n = ix.get(name)
                if n is not None and row[n] not in ("?", "."):
                    return row[n]
            return default

        model = None
        for row in rows:
            if col(row, "group_PDB", default="ATOM") != "ATOM":
                continue
            model = model or col(row, "pdbx_PDB_model_num", default="1")
            if col(row, "pdbx_PDB_model_num", default="1") != model or col(row, "label_alt_id") not in ("", "A"):
                continue
            try:
                xyz = tuple(float(col(row, f"Cartn_{a}")) for a in "xyz")
            except ValueError:
                raise StepError("mmCIF atom line has a missing or bad coordinate") from None
            add(col(row, "auth_asym_id", "label_asym_id", default="A"), col(row, "auth_seq_id", "label_seq_id", default="0"),
                col(row, "pdbx_PDB_ins_code"), col(row, "label_comp_id", "auth_comp_id", default="UNK"),
                col(row, "label_atom_id", "auth_atom_id", default="X"), xyz)  # type: ignore[arg-type]
    else:
        for line in text.splitlines():
            if line.startswith("ENDMDL"):
                break
            if not line.startswith("ATOM") or len(line) < 54 or line[16] not in " A":
                continue
            try:
                xyz = (float(line[30:38]), float(line[38:46]), float(line[46:54]))
            except ValueError:
                raise StepError("PDB ATOM line has a bad coordinate") from None
            add(line[21], line[22:26].strip(), line[26].strip(), line[17:20].strip(), line[12:16].strip(), xyz)
    out = {c: [r for r in res.values() if "CA" in r.atoms] for c, res in chains.items()}
    out = {c: r for c, r in out.items() if r}
    if not out:
        raise StepError("no protein ATOM records with CA atoms found in the structure")
    return out


# --------------------------------------------------------------------------- residue matching


def _global_alignment(a: str, b: str) -> list[tuple[int, int]]:
    """Needleman-Wunsch (match +2, mismatch -1, linear gap -2): aligned index pairs (i in a, j in b), gaps left out."""
    n, m = len(a), len(b)
    if (n + 1) * (m + 1) > MAX_ALIGN_CELLS:
        raise StepError(f"chains of {n} and {m} residues are too long to align by sequence; give both structures the same residues")
    gap = -2
    prev = [j * gap for j in range(m + 1)]
    trace = bytearray((n + 1) * (m + 1))  # 0 diagonal, 1 up (gap in b), 2 left (gap in a)
    for j in range(1, m + 1):
        trace[j] = 2
    for i in range(1, n + 1):
        cur = [i * gap] + [0] * m
        trace[i * (m + 1)] = 1
        ai = a[i - 1]
        for j in range(1, m + 1):
            diag = prev[j - 1] + (2 if ai == b[j - 1] and ai != "X" else -1)
            up, left = prev[j] + gap, cur[j - 1] + gap
            if diag >= up and diag >= left:
                cur[j], trace[i * (m + 1) + j] = diag, 0
            elif up >= left:
                cur[j], trace[i * (m + 1) + j] = up, 1
            else:
                cur[j], trace[i * (m + 1) + j] = left, 2
        prev = cur
    pairs: list[tuple[int, int]] = []
    i, j = n, m
    while i > 0 or j > 0:
        move = trace[i * (m + 1) + j]
        if i > 0 and j > 0 and move == 0:
            pairs.append((i - 1, j - 1))
            i, j = i - 1, j - 1
        elif i > 0 and (move == 1 or j == 0):
            i -= 1
        else:
            j -= 1
    pairs.reverse()
    return pairs


def _match_chain(role: str, design: list[_Residue], pred: list[_Residue], min_fraction: float, min_identity: float) -> tuple[list[tuple[_Residue, _Residue]], dict[str, Any]]:
    seq_d, seq_p = "".join(r.aa for r in design), "".join(r.aa for r in pred)
    if seq_d == seq_p:
        pairs, method = [(i, i) for i in range(len(design))], "residue order (sequences identical)"
    else:
        pairs, method = _global_alignment(seq_d, seq_p), "global alignment"
    same = sum(1 for i, j in pairs if seq_d[i] == seq_p[j] and seq_d[i] != "X")
    identity = same / len(pairs) if pairs else 0.0
    info = {"method": method, "design_length": len(design), "prediction_length": len(pred), "aligned": len(pairs), "identity": round(identity, 4)}
    fraction = len(pairs) / len(design)
    if len(pairs) < MIN_ATOMS_FOR_FIT:
        raise StepError(f"{role}: only {len(pairs)} residues matched between design ({len(design)}) and prediction ({len(pred)}), need at least {MIN_ATOMS_FOR_FIT}")
    if fraction < min_fraction:
        raise StepError(f"{role}: only {len(pairs)} of {len(design)} design residues matched the prediction ({fraction:.0%}, need {min_fraction:.0%}); "
                        f"the chains are probably not the same molecule (prediction has {len(pred)} residues)")
    if identity < min_identity:
        raise StepError(f"{role}: sequence identity of the matched residues is only {identity:.0%} (need {min_identity:.0%}); the chain ids probably point at different molecules")
    return [(design[i], pred[j]) for i, j in pairs], info


def _atom_pairs(matched: list[tuple[_Residue, _Residue]], atoms: tuple[str, ...]) -> tuple[list[tuple[_Residue, _Residue, list[Point], list[Point]]], int]:
    """Residue pairs that have every requested atom on both sides: (design residue, prediction residue, design xyz, prediction xyz)."""
    kept, dropped = [], 0
    for d, p in matched:
        if all(a in d.atoms for a in atoms) and all(a in p.atoms for a in atoms):
            kept.append((d, p, [d.atoms[a] for a in atoms], [p.atoms[a] for a in atoms]))
        else:
            dropped += 1
    return kept, dropped


# --------------------------------------------------------------------------- local.self_consistency


def _structure_arg(args: dict, name: str, ctx: Ctx) -> str:
    value = args.get(name)
    if not isinstance(value, str) or not value.strip():
        raise StepError(f"{name} is required: `file:<run path>` (a structure_file from an earlier step) or inline PDB/mmCIF text")
    return load_structure(value.strip() if "\n" not in value else value, ctx)


def _chain_pair(spec: Any, role: str, default: str) -> tuple[str, str]:
    if spec is None:
        return default, default
    if isinstance(spec, str) and spec.strip():
        return spec.strip(), spec.strip()
    if isinstance(spec, list) and len(spec) == 2 and all(isinstance(c, str) and c.strip() for c in spec):
        return spec[0].strip(), spec[1].strip()
    raise StepError(f"chains.{role} must be a chain id like \"B\" (same id in both) or [design id, prediction id]")


def _fraction_arg(args: dict, name: str, default: float) -> float:
    value = args.get(name)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise StepError(f"{name} must be a number between 0 and 1")
    return float(value)


def _self_consistency(args: dict, ctx: Ctx) -> Result:
    atoms_name = args.get("atoms") or "CA"
    if atoms_name not in _ATOM_SETS:
        raise StepError("atoms must be CA or backbone")
    atoms = _ATOM_SETS[atoms_name]
    align_on = args.get("align_on") or "target"
    if align_on not in ("target", "binder", "complex"):
        raise StepError("align_on must be target (default), binder or complex")
    min_fraction = _fraction_arg(args, "min_matched_fraction", 0.5)
    min_identity = _fraction_arg(args, "min_identity", 0.5)
    mapping = args.get("chains")
    if mapping is None:
        mapping = {}
    if not isinstance(mapping, dict) or set(mapping) - {"binder", "target"}:
        raise StepError("chains must be an object with optional keys binder and target, e.g. {\"binder\": \"B\", \"target\": \"A\"}")
    roles = {"target": _chain_pair(mapping.get("target"), "target", "A"), "binder": _chain_pair(mapping.get("binder"), "binder", "B")}
    if roles["target"][0] == roles["binder"][0] or roles["target"][1] == roles["binder"][1]:
        raise StepError("binder and target must be different chains")

    design = _residues_by_chain(_structure_arg(args, "design", ctx))
    pred = _residues_by_chain(_structure_arg(args, "prediction", ctx))
    for label, chains in (("design", design), ("prediction", pred)):
        for role, pair in roles.items():
            cid = pair[0] if label == "design" else pair[1]
            if cid not in chains:
                raise StepError(f"{role} chain {cid} is not in the {label} structure (chains: {', '.join(sorted(chains))}); set `chains`")

    matched: dict[str, list] = {}
    dropped: dict[str, int] = {}
    alignment: dict[str, Any] = {}
    for role, (d_id, p_id) in roles.items():
        pairs, info = _match_chain(role, design[d_id], pred[p_id], min_fraction, min_identity)
        usable, dropped[role] = _atom_pairs(pairs, atoms)
        if len(usable) < MIN_ATOMS_FOR_FIT:
            raise StepError(f"{role}: only {len(usable)} matched residues have all of {','.join(atoms)} in both structures, need at least {MIN_ATOMS_FOR_FIT}")
        matched[role], alignment[role] = usable, info

    def points(roles_in: tuple[str, ...]) -> tuple[list[Point], list[Point]]:
        d_pts, p_pts = [], []
        for role in roles_in:
            for _, _, dxyz, pxyz in matched[role]:
                d_pts.extend(dxyz)
                p_pts.extend(pxyz)
        return d_pts, p_pts

    fit_roles = ("target", "binder") if align_on == "complex" else (align_on,)
    fit_d, fit_p = points(fit_roles)
    rot, shift = kabsch(fit_p, fit_d)  # the prediction is moved onto the design
    moved = lambda pts: [apply_transform(rot, shift, p) for p in pts]  # noqa: E731
    aligned_rmsd = rmsd_of(moved(fit_p), fit_d)
    bind_d, bind_p = points(("binder",))
    targ_d, targ_p = points(("target",))
    binder_rmsd = rmsd_of(moved(bind_p), bind_d)
    target_rmsd = rmsd_of(moved(targ_p), targ_d)
    all_d, all_p = points(("target", "binder"))
    r_all, t_all = kabsch(all_p, all_d)
    complex_rmsd = rmsd_of([apply_transform(r_all, t_all, p) for p in all_p], all_d)
    r_b, t_b = kabsch(bind_p, bind_d)
    binder_fit_rmsd = rmsd_of([apply_transform(r_b, t_b, p) for p in bind_p], bind_d)

    per_residue = []
    for d, p, dxyz, pxyz in matched["binder"]:
        dev = rmsd_of(moved(pxyz), dxyz)
        per_residue.append({
            "design_number": int(d.label) if d.label.lstrip("-").isdigit() else d.label,
            "prediction_number": int(p.label) if p.label.lstrip("-").isdigit() else p.label,
            "design_residue": d.comp,
            "prediction_residue": p.comp,
            "deviation": round(dev, 3),
        })
    devs = [r["deviation"] for r in per_residue]
    data = {
        "aligned_on": align_on,
        "atoms": atoms_name,
        "chains": {role: {"design": pair[0], "prediction": pair[1]} for role, pair in roles.items()},
        "aligned_rmsd": round(aligned_rmsd, 3),
        "binder_rmsd": round(binder_rmsd, 3),
        "target_rmsd": round(target_rmsd, 3),
        "complex_rmsd": round(complex_rmsd, 3),
        "binder_fit_rmsd": round(binder_fit_rmsd, 3),
        "max_binder_deviation": max(devs),
        "binder_residues": per_residue,
        "matched": {role: len(matched[role]) for role in ("target", "binder")},
        "atom_counts": {"aligned": len(fit_d), "binder": len(bind_d), "complex": len(all_d)},
        "dropped_missing_atoms": dropped,
        "alignment": alignment,
        "rotation": [[round(v, 6) for v in row] for row in rot],
        "translation": [round(v, 4) for v in shift],
        "note": "binder_rmsd superposes the PREDICTION onto the DESIGN using only the aligned_on atoms, then measures the binder without refitting "
                "(the standard binder-design self-consistency number). complex_rmsd is a separate best fit over every matched target and binder atom; "
                "binder_fit_rmsd refits the binder alone (fold agreement ignoring placement). This compares two models; it does not measure binding.",
    }
    return Result(data)


# --------------------------------------------------------------------------- local.calibrate

MAX_CAL_ITEMS = 10_000
MAD_SCALE = 1.4826  # makes MAD comparable to a standard deviation for normal data
WEAK_REFERENCES = 5
NOT_PROVE = "This calibrates a score against reference values; it does not prove binding."


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _entries(args: dict, name: str, prefix: str, *, required: bool) -> tuple[list[tuple[str, float]], list[dict[str, Any]]]:
    raw = args.get(name)
    if raw is None and not required:
        return [], []
    if not isinstance(raw, list):
        raise StepError(f"{name} must be a list of {{name, value}} objects")
    if len(raw) > MAX_CAL_ITEMS:
        raise StepError(f"{name} has {len(raw)} entries, the limit is {MAX_CAL_ITEMS}")
    good: list[tuple[str, float]] = []
    skipped: list[dict[str, Any]] = []
    for i, item in enumerate(raw):
        label = f"{prefix}_{i + 1}"
        if isinstance(item, dict):
            label = str(item["name"]) if item.get("name") not in (None, "") else label
            if "_error" in item:  # a failed map item: report it, do not score it
                skipped.append({"list": name, "index": i, "name": label, "reason": str(item["_error"])[:200]})
                continue
            value = _finite(item.get("value"))
        else:
            value = _finite(item)
        if value is None:
            raise StepError(f"{name}[{i}] ({label}) needs a finite numeric value (got {item!r})")
        good.append((label, value))
    return good, skipped


def _quantile(sorted_values: list[float], q: float) -> float:
    pos = q * (len(sorted_values) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def _calibrate(args: dict, ctx: Ctx) -> Result:
    higher = args.get("higher_is_better")
    if not isinstance(higher, bool):
        raise StepError("higher_is_better is required and must be true or false: say which direction of this score is better")
    kind = args.get("references_are") or "binders"
    if kind not in ("binders", "nonbinders"):
        raise StepError("references_are must be binders or nonbinders")
    threshold = args.get("threshold")
    if threshold is not None:
        threshold = _finite(threshold)
        if threshold is None:
            raise StepError("threshold must be a finite number")
    refs, skipped = _entries(args, "references", "reference", required=True)
    cands, skipped_c = _entries(args, "candidates", "candidate", required=False)
    skipped += skipped_c
    if not refs:
        raise StepError("references has no usable scores: run the SAME scorer over known binders (or known non-binders) and pass those results")

    values = sorted(v for _, v in refs)
    n = len(values)
    median = _quantile(values, 0.5)
    mad = _quantile(sorted(abs(v - median) for v in values), 0.5)
    mean = sum(values) / n
    std = math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1)) if n > 1 else 0.0
    sign = 1.0 if higher else -1.0

    def passes(v: float) -> bool:
        return v >= threshold if higher else v <= threshold  # type: ignore[operator]

    control_passed = sum(1 for v in values if passes(v)) if threshold is not None else None
    control_rate = control_passed / n if control_passed is not None else None
    if control_rate is None:
        calibrated = None
    elif kind == "binders":
        calibrated = control_rate >= 0.5
    else:
        calibrated = control_rate <= 0.5

    best, worst = (values[-1], values[0]) if higher else (values[0], values[-1])
    out_cands = []
    for label, v in cands:
        better = sum(1 for r in values if (r > v if higher else r < v))
        worse = sum(1 for r in values if (r < v if higher else r > v))
        ties = n - better - worse
        if mad > 0:
            z, method = sign * (v - median) / (MAD_SCALE * mad), "mad"
        elif std > 0:
            z, method = sign * (v - mean) / std, "std"
        else:
            z, method = None, "none"
        beyond_best = v > best if higher else v < best
        beyond_worst = v < worst if higher else v > worst
        entry: dict[str, Any] = {
            "name": label,
            "value": v,
            "rank": 1 + better,
            "of": n + 1,
            "percentile": round(100.0 * (worse + 0.5 * ties) / n, 2),
            "robust_z": None if z is None else round(z, 6),
            "z_method": method,
            "inside_reference_range": values[0] <= v <= values[-1],
            "position": "better than every reference" if beyond_best else "worse than every reference" if beyond_worst else "within the reference range",
        }
        if threshold is not None:
            entry["raw_passes_threshold"] = passes(v)
            entry["passes_threshold"] = passes(v) if calibrated else None  # withheld when the control says the threshold means nothing here
        out_cands.append(entry)

    what = "known binders" if kind == "binders" else "known non-binders"
    direction = "higher" if higher else "lower"
    verdict = [NOT_PROVE]
    if n < WEAK_REFERENCES:
        verdict.append(f"Only {n} reference score{'s' if n != 1 else ''} (fewer than {WEAK_REFERENCES}): the calibration is weak, percentiles and z-scores are not stable. Add more {what}.")
    if mad == 0 and std == 0:
        verdict.append("The reference scores have no spread (all equal), so z-scores are not defined and percentiles only say above, equal or below.")
    elif mad == 0:
        verdict.append("More than half of the reference scores are equal (MAD is 0), so the z-score uses mean and standard deviation instead of median and MAD.")
    if threshold is None:
        verdict.append("No threshold given, so the control pass rate is not computed; pass the literature cut-off to check that it is meaningful for this scorer and target.")
    elif kind == "binders":
        pct = f"{control_passed}/{n} ({control_rate:.0%})"
        if calibrated:
            verdict.append(f"Control: {pct} of {what} pass the threshold ({direction} is better, cut-off {threshold:g}), so the threshold is at least not rejecting known binders.")
        else:
            verdict.append(f"WARNING: only {pct} of {what} pass the threshold ({direction} is better, cut-off {threshold:g}). This scorer/threshold is not calibrated "
                           "for this target: candidate pass/fail must not be used (passes_threshold is withheld). Use the percentile and z-score "
                           "against the reference distribution instead, or pick a scorer that known binders pass.")
    else:
        pct = f"{control_passed}/{n} ({control_rate:.0%})"
        if calibrated:
            verdict.append(f"Control: only {pct} of {what} pass the threshold ({direction} is better, cut-off {threshold:g}), so the threshold separates them from candidates that pass.")
        else:
            verdict.append(f"WARNING: {pct} of {what} pass the threshold ({direction} is better, cut-off {threshold:g}). The threshold does not discriminate on this target: "
                           "candidate pass/fail must not be used (passes_threshold is withheld).")
    if kind == "nonbinders" and out_cands:
        verdict.append("References are non-binders: a candidate better than every reference stands out from them, but that still does not make it a binder.")
    if kind == "binders" and out_cands:
        verdict.append("References are binders: a candidate inside their range scores like known binders, which does not make it one.")

    data = {
        "references_are": kind,
        "higher_is_better": higher,
        "threshold": threshold,
        "control_pass_rate": None if control_rate is None else round(control_rate, 6),
        "control_passed": control_passed,
        "calibrated": calibrated,
        "reference_summary": {
            "n": n, "min": values[0], "q25": _quantile(values, 0.25), "median": median, "q75": _quantile(values, 0.75), "max": values[-1],
            "mean": round(mean, 6), "std": round(std, 6), "mad": round(mad, 6),
        },
        "candidates": out_cands,
        "skipped": skipped,
        "verdict": verdict,
        "note": "Calibrates a score against reference scores from the same scorer. It does not prove binding: a score inside the known-binder range is "
                "not measured affinity, and a score outside it is not evidence of non-binding.",
    }
    return Result(data)


# --------------------------------------------------------------------------- catalog entries

# --------------------------------------------------------------------------- Ramachandran and Smith–Waterman


def _vsub(a: Point, b: Point) -> Point:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vdot(a: Point, b: Point) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vcross(a: Point, b: Point) -> Point:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _vscale(a: Point, s: float) -> Point:
    return (a[0] * s, a[1] * s, a[2] * s)


def _unit(a: Point) -> Point | None:
    n = math.sqrt(_vdot(a, a))
    if n < 1e-8:
        return None
    return _vscale(a, 1.0 / n)


def dihedral(p0: Point, p1: Point, p2: Point, p3: Point) -> float | None:
    """Signed torsion p0-p1-p2-p3 in degrees, or None when a bond has no length."""
    b0 = _vsub(p0, p1)
    b1 = _unit(_vsub(p2, p1))
    b2 = _vsub(p3, p2)
    if b1 is None:
        return None
    v = _vsub(b0, _vscale(b1, _vdot(b0, b1)))
    w = _vsub(b2, _vscale(b1, _vdot(b2, b1)))
    x = _vdot(v, w)
    y = _vdot(_vcross(b1, v), w)
    if abs(x) < 1e-12 and abs(y) < 1e-12:
        return None
    return math.degrees(math.atan2(y, x))


def _wrap180(angle: float) -> float:
    return (angle + 180.0) % 360.0 - 180.0


def ramachandran_class(phi: float, psi: float, aa: str) -> str:
    """Box classifier, not a MolProbity contour. Glycine is wide. Proline keeps a narrow phi."""
    phi, psi = _wrap180(phi), _wrap180(psi)
    if aa == "G":
        return "outlier" if abs(phi) < 40 and abs(psi) < 40 else "favored"
    if aa == "P":
        helix = -90 <= phi <= -30 and -80 <= psi <= 40
        sheet = -90 <= phi <= -30 and (80 <= psi <= 180 or -180 <= psi <= -150)
        if helix or sheet:
            return "favored"
        return "allowed" if -120 <= phi <= -20 else "outlier"

    def helix(pad: float) -> bool:
        return (-140 - pad) <= phi <= (-30 + pad) and (-90 - pad) <= psi <= (45 + pad)

    def sheet(pad: float) -> bool:
        return phi <= (-40 + pad) and ((80 - pad) <= psi <= 180 or -180 <= psi <= (-160 + pad))

    if helix(0) or sheet(0):
        return "favored"
    if helix(20) or sheet(20):
        return "allowed"
    return "outlier"


def _ramachandran(args: dict, ctx: Ctx) -> Result:
    """Phi and psi from backbone N, CA, C. A residue is scored only when both angles exist."""
    text = _structure_arg(args, "structure", ctx)
    chains = _residues_by_chain(text)
    wanted = args.get("chain")
    if wanted is not None:
        if not isinstance(wanted, str) or not wanted.strip() or wanted.strip() not in chains:
            have = ", ".join(chains)
            raise StepError(f"chain must be one of: {have}")
        chains = {wanted.strip(): chains[wanted.strip()]}
    per = args.get("per_residue", True)
    if not isinstance(per, bool):
        raise StepError("per_residue must be true or false")
    rows: list[dict[str, Any]] = []
    counts = {"favored": 0, "allowed": 0, "outlier": 0}
    n_residues = 0
    for chain, residues in chains.items():
        n_residues += len(residues)
        for i, res in enumerate(residues):
            prev_c = residues[i - 1].atoms.get("C") if i else None
            nxt_n = residues[i + 1].atoms.get("N") if i + 1 < len(residues) else None
            n, ca, c = res.atoms.get("N"), res.atoms.get("CA"), res.atoms.get("C")
            phi = dihedral(prev_c, n, ca, c) if prev_c and n and ca and c else None
            psi = dihedral(n, ca, c, nxt_n) if n and ca and c and nxt_n else None
            if phi is None or psi is None:
                continue
            klass = ramachandran_class(phi, psi, res.aa)
            counts[klass] += 1
            if per:
                rows.append({"id": f"{chain}:{res.label}", "aa": res.aa, "phi": round(phi, 1), "psi": round(psi, 1), "class": klass})
    scored = sum(counts.values())
    if scored == 0:
        raise StepError("no residue has both phi and psi; the chain needs N, CA and C on at least three consecutive residues")
    data: dict[str, Any] = {
        "chains": list(chains),
        "n_residues": n_residues,
        "n_scored": scored,
        "n_favored": counts["favored"],
        "n_allowed": counts["allowed"],
        "n_outlier": counts["outlier"],
        "outlier_fraction": round(counts["outlier"] / scored, 4),
        "note": "Box classifier of phi and psi, not a MolProbity contour. Terminal residues without both angles are not scored.",
    }
    if per:
        data["residues"] = rows
    return Result(data)


def _clean_aa(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise StepError(f"{name} must be an amino-acid sequence")
    seq = re.sub(r"\s+", "", value).upper()
    if not seq or len(seq) > 2000 or not re.fullmatch(r"[ACDEFGHIKLMNPQRSTVWY]+", seq):
        raise StepError(f"{name} must be 1 to 2000 letters from the 20 standard amino acids")
    return seq


def smith_waterman(query: str, target: str) -> dict[str, Any]:
    """Local alignment. Match +2, mismatch -1, linear gap -2. Identity is matches over alignment columns."""
    n, m = len(query), len(target)
    if n * m > MAX_ALIGN_CELLS:
        raise StepError(f"sequences of {n} and {m} residues are too long to align")
    match, mismatch, gap = 2, -1, -2
    score = [[0] * (m + 1) for _ in range(n + 1)]
    trace = bytearray((n + 1) * (m + 1))
    best = bi = bj = 0
    width = m + 1
    for i in range(1, n + 1):
        ai = query[i - 1]
        row, prev = score[i], score[i - 1]
        for j in range(1, m + 1):
            diag = prev[j - 1] + (match if ai == target[j - 1] else mismatch)
            up, left = prev[j] + gap, row[j - 1] + gap
            val, move = diag, 1
            if up > val:
                val, move = up, 2
            if left > val:
                val, move = left, 3
            if val <= 0:
                val, move = 0, 0
            row[j] = val
            trace[i * width + j] = move
            if val > best:
                best, bi, bj = val, i, j
    if best == 0:
        return {"score": 0, "matches": 0, "alignment_length": 0, "identity": 0.0,
                "query_start": 0, "query_end": 0, "target_start": 0, "target_end": 0,
                "query_aligned": "", "target_aligned": ""}
    qa: list[str] = []
    ta: list[str] = []
    i, j, end_i, end_j = bi, bj, bi, bj
    while i > 0 and j > 0 and trace[i * width + j]:
        move = trace[i * width + j]
        if move == 1:
            qa.append(query[i - 1])
            ta.append(target[j - 1])
            i, j = i - 1, j - 1
        elif move == 2:
            qa.append(query[i - 1])
            ta.append("-")
            i -= 1
        else:
            qa.append("-")
            ta.append(target[j - 1])
            j -= 1
    qa.reverse()
    ta.reverse()
    matches = sum(1 for left, right in zip(qa, ta) if left == right)
    length = len(qa)
    return {
        "score": best,
        "matches": matches,
        "alignment_length": length,
        "identity": round(matches / length, 4) if length else 0.0,
        "query_start": i + 1,
        "query_end": end_i,
        "target_start": j + 1,
        "target_end": end_j,
        "query_aligned": "".join(qa),
        "target_aligned": "".join(ta),
    }


def _identity(args: dict, ctx: Ctx) -> Result:
    query = _clean_aa(args.get("query"), "query")
    target = _clean_aa(args.get("target"), "target")
    aligned = smith_waterman(query, target)
    aligned["query_length"] = len(query)
    aligned["target_length"] = len(target)
    aligned["note"] = "Smith–Waterman local alignment (match +2, mismatch -1, gap -2). Identity is matches over the aligned columns, including gaps."
    return Result(aligned)


TOOLS = [
    Tool(
        "local.ramachandran",
        "Backbone Ramachandran check from N, CA and C. Each scored residue is favored, allowed, or an outlier. Free, and not a MolProbity contour.",
        "ok",
        (
            P("structure", "structure", "PDB or mmCIF: `file:<run path>`, a structure_file from an earlier step, or inline text", required=True),
            P("chain", "string", "score only this chain; omit to score every protein chain"),
            P("per_residue", "boolean", "include phi, psi and class for each scored residue", default=True),
        ),
        {
            "chains": "chain ids scored",
            "n_residues": "protein residues with a CA",
            "n_scored": "residues with both phi and psi",
            "n_favored": "residues in a favored box",
            "n_allowed": "residues in the wider allowed box",
            "n_outlier": "residues outside both boxes",
            "outlier_fraction": "n_outlier / n_scored",
            "residues": "per residue: {id, aa, phi, psi, class}; omitted when per_residue is false",
            "note": "what the boxes are and are not",
        },
        handler=_ramachandran,
        note="Phi is C(previous)-N-CA-C and psi is N-CA-C-N(next). A residue without both angles is not scored. "
             "The boxes are a simple favored/allowed split, wider for glycine and narrower in phi for proline. They are not MolProbity.",
    ),
    Tool(
        "local.identity",
        "Smith–Waterman local alignment of two protein sequences. Reports the aligned identity, not a global identity. Free.",
        "ok",
        (
            P("query", "string", "one amino-acid sequence, 1 to 2000 residues", required=True),
            P("target", "string", "the sequence to align it against, 1 to 2000 residues", required=True),
        ),
        {
            "identity": "matches / alignment columns, 0 to 1",
            "matches": "identical columns",
            "alignment_length": "columns in the local alignment, including gaps",
            "score": "Smith–Waterman score (match +2, mismatch -1, gap -2)",
            "query_start": "first query residue in the alignment, 1-based",
            "query_end": "last query residue in the alignment, 1-based",
            "target_start": "first target residue in the alignment, 1-based",
            "target_end": "last target residue in the alignment, 1-based",
            "query_aligned": "query side of the alignment, gaps as -",
            "target_aligned": "target side of the alignment, gaps as -",
            "query_length": "query residues",
            "target_length": "target residues",
            "note": "local alignment, not global",
        },
        handler=_identity,
        note="Local alignment only. A shared motif scores high even when the rest of the two sequences disagree. "
             "Identity counts a gap column, so a gappy alignment is lower than the same matches over a gap-free span.",
    ),
    Tool(
        "local.self_consistency",
        "Design-vs-prediction self-consistency: superpose a refolded (predicted) complex on the designed complex using the target chain, then "
        "report the binder RMSD without refitting, the whole-complex RMSD after a global fit, and per-residue binder deviations. Pure local "
        "geometry (Kabsch superposition, sequence alignment when numbering differs). Free.",
        "ok",
        (
            P("design", "structure", "the designed model: `file:<run path>` / a `structure_file` value from the design step, or inline PDB/mmCIF text", required=True),
            P("prediction", "structure", "the predicted model (refold of the designed sequence): `file:<run path>` / `structure_file`, or inline PDB/mmCIF text", required=True),
            P("chains", "json", "optional chain mapping, default {\"binder\": \"B\", \"target\": \"A\"} in both files. Each value is one chain id (same in both) "
                                "or [design id, prediction id], e.g. {\"binder\": [\"B\", \"L\"], \"target\": [\"A\", \"H\"]}"),
            P("align_on", "string", "which atoms the prediction is superposed on before the binder is measured: the target chain (default, the standard protocol), "
                                    "the binder, or the whole complex", default="target", choices=("target", "binder", "complex")),
            P("atoms", "string", "atoms compared: CA (default) or the backbone N, CA, C, O", default="CA", choices=("CA", "backbone")),
            P("min_matched_fraction", "number", "fail if fewer than this fraction of a design chain's residues match the prediction (default 0.5)", default=0.5),
            P("min_identity", "number", "fail if the matched residues of a chain are less identical than this fraction (default 0.5): guards against wrong chain ids", default=0.5),
        ),
        {
            "binder_rmsd": "the key number: binder RMSD in angstrom after superposing on `aligned_on` (default target), without refitting the binder",
            "aligned_rmsd": "RMSD of the atoms used for the superposition, after the fit",
            "target_rmsd": "target RMSD under the same transform (useful when align_on is binder)",
            "complex_rmsd": "RMSD over all matched target and binder atoms after their own global best fit",
            "binder_fit_rmsd": "binder RMSD after refitting the binder alone (fold agreement ignoring where the binder sits)",
            "max_binder_deviation": "largest per-residue binder deviation",
            "binder_residues": "per binder residue: {design_number, prediction_number, design_residue, prediction_residue, deviation} (deviation in angstrom, RMS over the atoms compared)",
            "matched": "{target, binder}: residue pairs used",
            "atom_counts": "{aligned, binder, complex}: atoms entering each RMSD",
            "dropped_missing_atoms": "{target, binder}: matched residues left out because an atom was missing in either file",
            "alignment": "per role: {method, design_length, prediction_length, aligned, identity}; method says whether residues were paired by order (identical sequences) or by global alignment",
            "chains": "chain ids used per role in each file",
            "aligned_on": "align_on used",
            "atoms": "atoms compared",
            "rotation": "3x3 rotation that moves the prediction onto the design (align_on fit)",
            "translation": "translation that goes with it",
            "note": "how to read the numbers",
        },
        handler=_self_consistency,
        note="Compares two models; it does not measure binding. The first model of each file, protein ATOM records and the first alt-loc are used; mmCIF "
             "chains and numbers follow auth_*. Residues are paired by order when the two chains have identical sequences, otherwise by a global "
             "alignment (match +2, mismatch -1, gap -2); the step fails when too few residues match or the matched residues are not similar enough. "
             "Typical use: refold the designed sequence with a predictor, then pass the design step's structure_file and the refold's model here.",
    ),
    Tool(
        "local.calibrate",
        "Calibrate a confidence score before trusting a threshold: place candidate scores within the scores of the SAME scorer on known binders (or "
        "known non-binders), report rank, percentile and a robust z-score, and the control pass rate (the share of known binders that pass the "
        "threshold). If known binders mostly fail the threshold, candidate pass/fail is withheld. It calibrates a score; it does not prove binding. Free.",
        "ok",
        (
            P("references", "list", "scores of the same scorer on known binders or known non-binders: a list of {name, value} (a map step over the reference set gives this)", required=True),
            P("candidates", "list", "the scores to place: a list of {name, value}"),
            P("higher_is_better", "boolean", "true if a higher score is better (e.g. ipTM), false if lower is better (e.g. interface PAE); no default, you must say", required=True),
            P("threshold", "number", "the literature cut-off in use; needed for the control pass rate and pass/fail"),
            P("references_are", "string", "what the reference set is: known binders (default) or known non-binders", default="binders", choices=("binders", "nonbinders")),
        ),
        {
            "control_pass_rate": "fraction of the references that pass the threshold (null without a threshold); for binders this should be high",
            "calibrated": "true when the control supports using the threshold (at least half of known binders pass, or at most half of known non-binders), false when it does not, null without a threshold",
            "candidates": "per candidate: {name, value, rank (1 = better than every reference), of, percentile (0-100, ties count half, oriented so high = better), "
                          "robust_z (positive = better; median/MAD, or mean/std when MAD is 0), z_method, inside_reference_range, position, raw_passes_threshold, "
                          "passes_threshold (null when not calibrated)}",
            "reference_summary": "{n, min, q25, median, q75, max, mean, std, mad}",
            "verdict": "plain-language findings, including warnings",
            "skipped": "entries with an `_error` (failed map items), not scored",
            "references_are": "binders or nonbinders",
            "note": "what this does and does not show",
        },
        handler=_calibrate,
        note="Calibrates a score; it does not prove binding. Use it as a control: score known binders with the same scorer, then pass them as `references`. "
             "If known binders fail the literature threshold, that threshold is meaningless for this target and candidate pass/fail must not be used. "
             "Fewer than 5 references give a weak calibration.",
    ),
]
