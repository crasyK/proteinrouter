"""local.aggregation: free, local, pure-Python aggregation-propensity PREDICTOR (not a measured aggregation result).

Two methods, both published, both re-implemented here without third-party code (the module only imports the catalog helpers; the lead
registers TOOLS):

1. "aggrescan1d" (sequence only). AGGRESCAN, Conchillo-Sole et al., BMC Bioinformatics 2007, 8:65 (doi 10.1186/1471-2105-8-65).
   - Per-residue intrinsic scale a3v: de Groot et al., BMC Struct Biol 2005, 5:18 (from in vivo Abeta42 mutagenesis, FEBS J 2006, 273:658).
     The 20 values were read from the BSD-2 reimplementation `psico.aggrescanning` (Thomas Holder), whose table cites that paper; the paper's
     own table is in a PDF supplement that could not be fetched. 16 of the 20 values were cross-checked against the Aggrescan3D package's
     matrix (they differ by one constant, +0.0916, in 16 residues; K, R, E, D are only in the psico table).
   - From the 2007 paper (text, checked): a4v = mean of a3v over a sliding window assigned to its central residue; window 5/7/9/11 for
     length <=75 / <=175 / <=300 / >300; a virtual residue 0 with a3v = mean(K, R) before the N-terminus and a virtual residue n+1 with a3v =
     mean(D, E) after the C-terminus; the first window (virtual residue 0 .. window end) is assigned to its centre and the off-centre residues
     before that take the first centre's value, the same at the C-terminus; a hot spot is >= 5 sequentially continuous residues with a4v > HST
     and no proline; HST is the SwissProt-frequency-weighted mean of the a3v.
   - HST = -0.02: the numeric value is not in the paper text; it is the web server's value as used by psico. (Recomputed with the 2026_04
     Swiss-Prot composition the weighted mean is -0.034; the composition has drifted since 2007.)
   - Not published as formulas (so only approximated here): the area terms. This module reports the trapezoidal area above HST across each hot
     spot (`area`), and Na4vSS / NnHS as the value per 100 residues (sum / n * 100).
   - The psico author found the web tool's terminal virtual-residue values swapped relative to the paper text; this module follows the paper text.

2. "a3d" (structure). Aggrescan3D, Zambrano et al., Nucleic Acids Res 2015, 43:W306 (doi 10.1093/nar/gkv359), and the authors' Aggrescan3D 1.0.2
   PyPI package (source read for the constants and procedure; licence of that package: free for non-commercial use, no code copied):
     agg_sup(i) = scale[aa_i] * 0.0599 * exp(0.0521 * min(RSA_i, 55))   if RSA_i >= 10 (percent), else 0
     A3D(i)     = agg_sup(i) + sum over residues j != i with CA-CA distance < radius of agg_sup(j) * 1.2915 * exp(-2.56 / radius * dist)
                  (only evaluated when agg_sup(i) != 0, else 0)
   The paper text gives alpha = 0.0599, gamma = 1.291, delta = -0.256 (radius 10 A, optionally 5 A), RSA >= 10 counted, RSA >= 55 fully exposed
   (weight 1, matching 0.0599*exp(0.0521*55) = 1.05 and 0.1 at RSA 10). The paper prints beta = 0.512, which does not reproduce those weights; the
   package's 0.0521 does, and is used. The A3D matrix is a3v + 0.0916 for 16 residues with changed K, R, E, D (package file aggrescan.mat).
   Relative SASA: NACCESS radii and Ala-X-Ala reference total areas from the freesasa 2.0.1 sources bundled in that package, probe 1.4 A,
   heteroatoms and hydrogens ignored. The authors use freesasa's Lee-Richards (100 slices); this module uses a Shrake-Rupley sphere-point sum
   (deterministic golden-spiral points), which converges to the same analytic surface but is not bit-identical, so RSA near the 10 % cut-off can
   differ by a few points. The authors' FoldX minimisation before scoring is NOT done.

Both are propensity predictors from single sequences or static structures. They say nothing about solubility in your assay.
"""

from __future__ import annotations

import math
import re
from typing import Any

from proteinrouter.flow.catalog import Ctx, P, Result, StepError, Tool, load_structure_pdb

MAX_SEQ = 5000
MAX_BATCH = 500
MIN_SEQ = 5
MAX_ATOMS = 12000  # Shrake-Rupley cost bound for pure Python
SASA_POINTS = 400
PROBE = 1.4
HOTSPOT_MIN_LEN = 5
TOP_REGIONS = 5
TOP_RESIDUES = 10

# AGGRESCAN a3v (see the module docstring for the source and what was cross-checked).
A3V = {
    "I": 1.822, "F": 1.754, "V": 1.594, "L": 1.380, "Y": 1.159, "W": 1.037, "M": 0.910, "C": 0.604, "A": -0.036, "T": -0.159,
    "S": -0.294, "P": -0.334, "G": -0.535, "K": -0.931, "H": -1.033, "Q": -1.231, "R": -1.240, "N": -1.302, "E": -1.412, "D": -1.836,
}
HST = -0.02
N_TERM_VIRTUAL = (A3V["K"] + A3V["R"]) / 2  # virtual residue 0
C_TERM_VIRTUAL = (A3V["D"] + A3V["E"]) / 2  # virtual residue n + 1

# Aggrescan3D intrinsic scale (aggrescan/data/matrices/aggrescan.mat of the Aggrescan3D 1.0.2 package).
A3D_SCALE = {
    "I": 1.9136, "F": 1.8456, "V": 1.6856, "L": 1.4716, "Y": 1.2506, "W": 1.1286, "M": 1.0016, "C": 0.6956, "A": 0.0556, "T": -0.0674,
    "S": -0.2024, "P": -0.2424, "G": -0.4434, "K": -1.6164, "H": -0.9414, "Q": -1.1394, "R": -1.7534, "N": -1.2104, "E": -1.7304, "D": -1.7014,
}
A3D_ALPHA = 0.0599
A3D_BETA = 0.0521
A3D_GAMMA = 1.2915
A3D_DELTA = 2.56  # divided by the sphere radius
A3D_RSA_MIN = 10.0
A3D_RSA_MAX = 55.0

AA3 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C", "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P", "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
}

# NACCESS atom radii (freesasa 2.0.1 classifier_naccess.c): backbone/shared atoms, then side-chain atoms per residue.
_RADIUS_ANY = {"N": 1.65, "CA": 1.87, "C": 1.76, "O": 1.40, "CB": 1.87, "OXT": 1.40}
_RADIUS_RES = {
    "ALA": {},
    "ARG": {"CG": 1.87, "CD": 1.87, "NE": 1.65, "CZ": 1.76, "NH1": 1.65, "NH2": 1.65},
    "ASN": {"CG": 1.76, "OD1": 1.40, "ND2": 1.65},
    "ASP": {"CG": 1.76, "OD1": 1.40, "OD2": 1.40},
    "CYS": {"SG": 1.85},
    "GLN": {"CG": 1.87, "CD": 1.76, "OE1": 1.40, "NE2": 1.65},
    "GLU": {"CG": 1.87, "CD": 1.76, "OE1": 1.40, "OE2": 1.40},
    "GLY": {},
    "HIS": {"CG": 1.76, "ND1": 1.65, "CD2": 1.76, "CE1": 1.76, "NE2": 1.65},
    "ILE": {"CG1": 1.87, "CG2": 1.87, "CD1": 1.87},
    "LEU": {"CG": 1.87, "CD1": 1.87, "CD2": 1.87},
    "LYS": {"CG": 1.87, "CD": 1.87, "CE": 1.87, "NZ": 1.50},
    "MET": {"CG": 1.87, "SD": 1.85, "CE": 1.87},
    "PHE": {"CG": 1.76, "CD1": 1.76, "CD2": 1.76, "CE1": 1.76, "CE2": 1.76, "CZ": 1.76},
    "PRO": {"CG": 1.87, "CD": 1.87},
    "SER": {"OG": 1.40},
    "THR": {"OG1": 1.40, "CG2": 1.87},
    "TRP": {"CG": 1.76, "CD1": 1.76, "CD2": 1.76, "NE1": 1.65, "CE2": 1.76, "CE3": 1.76, "CZ2": 1.76, "CZ3": 1.76, "CH2": 1.76},
    "TYR": {"CG": 1.76, "CD1": 1.76, "CD2": 1.76, "CE1": 1.76, "CE2": 1.76, "CZ": 1.76, "OH": 1.40},
    "VAL": {"CG1": 1.87, "CG2": 1.87},
}
# Fallback by element (Mantina et al. 2009 vdW radii, as freesasa guesses unknown atoms).
_RADIUS_ELEMENT = {"C": 1.70, "N": 1.55, "O": 1.52, "S": 1.80, "P": 1.80, "SE": 1.90}
# Total reference SASA (A^2) of each residue, freesasa naccess classifier, the denominator of RSA.
REF_TOTAL_AREA = {
    "ALA": 102.31, "ARG": 232.08, "ASN": 137.97, "ASP": 134.50, "CYS": 127.09, "GLN": 172.15, "GLU": 166.09, "GLY": 71.50, "HIS": 173.15,
    "ILE": 166.62, "LEU": 159.40, "LYS": 192.51, "MET": 185.85, "PHE": 193.15, "PRO": 131.26, "SER": 109.82, "THR": 131.81, "TRP": 226.33,
    "TYR": 206.14, "VAL": 146.03,
}


# --------------------------------------------------------------------------- input checks


def _clean_sequence(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise StepError(f"{label} must be a string of one-letter amino-acid codes")
    seq = re.sub(r"\s+", "", value).upper()
    if not seq:
        raise StepError(f"{label} is empty")
    bad = sorted({c for c in seq if c not in A3V})
    if bad:
        first = next(i for i, c in enumerate(seq) if c not in A3V)
        raise StepError(f"{label} has letters that are not one of the 20 standard amino acids: {', '.join(bad)} (first at position {first + 1}); "
                        "AGGRESCAN has no value for them")
    if len(seq) > MAX_SEQ:
        raise StepError(f"{label} has {len(seq)} residues, the limit is {MAX_SEQ}")
    if len(seq) < MIN_SEQ:
        raise StepError(f"{label} has {len(seq)} residues, at least {MIN_SEQ} are needed (a hot spot is {HOTSPOT_MIN_LEN} residues)")
    return seq


def window_for(n: int) -> int:
    """AGGRESCAN window by sequence length (2007 paper, Methods)."""
    return 5 if n <= 75 else 7 if n <= 175 else 9 if n <= 300 else 11


# --------------------------------------------------------------------------- AGGRESCAN 1D


def aggrescan_1d(seq: str, window: int | None = None) -> dict[str, Any]:
    n = len(seq)
    w = window or window_for(n)
    h = w // 2
    if n < w - 2:
        raise StepError(f"a window of {w} needs at least {w - 2} residues, the sequence has {n}")
    a3v = [A3V[c] for c in seq]
    padded = [N_TERM_VIRTUAL] + a3v + [C_TERM_VIRTUAL]  # index 0 .. n+1; residue i (1-based) is padded[i]
    prefix = [0.0]
    for v in padded:
        prefix.append(prefix[-1] + v)
    first_centre, last_centre = h, n + 1 - h
    centre = {c: (prefix[c + h + 1] - prefix[c - h]) / w for c in range(first_centre, last_centre + 1)}
    a4v = [centre[min(max(i, first_centre), last_centre)] for i in range(1, n + 1)]

    hot_spots: list[dict[str, Any]] = []
    i = 0
    while i < n:
        if a4v[i] > HST and seq[i] != "P":
            j = i
            while j + 1 < n and a4v[j + 1] > HST and seq[j + 1] != "P":
                j += 1
            if j - i + 1 >= HOTSPOT_MIN_LEN:
                vals = [v - HST for v in a4v[i:j + 1]]
                peak = max(range(i, j + 1), key=lambda k: a4v[k])
                hot_spots.append({
                    "start": i + 1,
                    "end": j + 1,
                    "length": j - i + 1,
                    "sequence": seq[i:j + 1],
                    "mean_a4v": round(sum(a4v[i:j + 1]) / (j - i + 1), 4),
                    "peak_a4v": round(a4v[peak], 4),
                    "peak_position": peak + 1,
                    "area": round(sum(vals) - 0.5 * (vals[0] + vals[-1]), 4),
                })
            i = j + 1
        else:
            i += 1

    total = sum(a4v)
    in_hot = sum(h_["length"] for h_ in hot_spots)
    worst = sorted(hot_spots, key=lambda h_: (-h_["area"], h_["start"]))[:TOP_REGIONS]
    summary = {
        "a4vSS": round(total, 4),
        "Na4vSS": round(total / n * 100, 4),
        "a3vSA": round(sum(a3v) / n, 4),
        "mean_a4v": round(total / n, 4),
        "max_a4v": round(max(a4v), 4),
        "max_position": a4v.index(max(a4v)) + 1,
        "nHS": len(hot_spots),
        "NnHS": round(len(hot_spots) / n * 100, 4),
        "THSA": round(sum(h_["area"] for h_ in hot_spots), 4),
        "hot_spot_residues": in_hot,
        "hot_spot_fraction": round(in_hot / n, 4),
        "hst": HST,
        "window": w,
    }
    return {
        "method": "aggrescan1d",
        "n_residues": n,
        "sequence": seq,
        "window": w,
        "hst": HST,
        "a3v": [round(v, 4) for v in a3v],
        "a4v": [round(v, 4) for v in a4v],
        "total_score": summary["a4vSS"],
        "mean_score": summary["mean_a4v"],
        "max_score": summary["max_a4v"],
        "n_hot_spots": len(hot_spots),
        "hot_spots": hot_spots,
        "worst_regions": worst,
        "summary": summary,
    }


# --------------------------------------------------------------------------- structure reading


class _Res:
    __slots__ = ("chain", "number", "icode", "name", "atoms", "ca")

    def __init__(self, chain: str, number: int, icode: str, name: str):
        self.chain, self.number, self.icode, self.name = chain, number, icode, name
        self.atoms: list[tuple[str, float, float, float, str]] = []
        self.ca: tuple[float, float, float] | None = None

    @property
    def label(self) -> str:
        return f"{self.chain}:{self.number}{self.icode}"


def _read_residues(text: str) -> tuple[list[_Res], list[str]]:
    """Protein ATOM residues of the first model in file order, plus the names of ATOM residues that are not standard amino acids."""
    residues: dict[tuple[str, int, str], _Res] = {}
    skipped: list[str] = []
    seen_skipped: set[tuple[str, int, str]] = set()
    for line in text.splitlines():
        if line.startswith("ENDMDL"):
            break
        if not line.startswith("ATOM"):
            continue
        if len(line) < 54:
            continue
        alt = line[16]
        if alt not in (" ", "A", "1"):
            continue
        name = line[17:20].strip()
        try:
            key = (line[21], int(line[22:26]), line[26].strip())
            xyz = (float(line[30:38]), float(line[38:46]), float(line[46:54]))
        except ValueError:
            raise StepError("structure has an ATOM line with a bad residue number or coordinate") from None
        if name not in AA3:
            if key not in seen_skipped:
                seen_skipped.add(key)
                skipped.append(f"{name} {key[0]}:{key[1]}{key[2]}")
            continue
        atom = line[12:16].strip()
        element = line[76:78].strip().upper() if len(line) >= 78 else ""
        if element in ("H", "D") or (not element and re.match(r"^\d?H", line[12:16].strip())):
            continue
        res = residues.get(key)
        if res is None:
            res = residues[key] = _Res(key[0], key[1], key[2], name)
        if any(a[0] == atom for a in res.atoms):  # a second alt-loc or duplicate line
            continue
        res.atoms.append((atom, xyz[0], xyz[1], xyz[2], element))
        if atom == "CA":
            res.ca = xyz
    return list(residues.values()), skipped


def _chains(residues: list[_Res]) -> list[str]:
    out: list[str] = []
    for r in residues:
        if r.chain not in out:
            out.append(r.chain)
    return out


def _chain_sequence(residues: list[_Res], chain: str) -> tuple[str, list[str]]:
    rs = [r for r in residues if r.chain == chain and r.ca is not None]
    return "".join(AA3[r.name] for r in rs), [r.label for r in rs]


# --------------------------------------------------------------------------- pure-Python SASA (Shrake-Rupley)

_POINT_CACHE: dict[int, list[tuple[float, float, float]]] = {}


def _sphere_points(n: int) -> list[tuple[float, float, float]]:
    pts = _POINT_CACHE.get(n)
    if pts is None:
        golden = math.pi * (3.0 - math.sqrt(5.0))
        pts = []
        for k in range(n):
            z = 1.0 - (2.0 * k + 1.0) / n
            r = math.sqrt(max(0.0, 1.0 - z * z))
            phi = golden * k
            pts.append((r * math.cos(phi), r * math.sin(phi), z))
        _POINT_CACHE[n] = pts
    return pts


def _atom_radius(resname: str, atom: str, element: str) -> float:
    r = _RADIUS_RES.get(resname, {}).get(atom) or _RADIUS_ANY.get(atom)
    if r:
        return r
    return _RADIUS_ELEMENT.get(element or atom[:1], 1.70)


def sasa_per_atom(atoms: list[tuple[float, float, float, float]], probe: float = PROBE, n_points: int = SASA_POINTS) -> list[float]:
    """Solvent-accessible area (A^2) of each atom (x, y, z, vdW radius), Shrake-Rupley with `n_points` per atom."""
    pts = _sphere_points(n_points)
    big = [(x, y, z, r + probe) for x, y, z, r in atoms]
    if not big:
        return []
    cell = 2.0 * max(b[3] for b in big)
    grid: dict[tuple[int, int, int], list[int]] = {}
    for i, (x, y, z, _) in enumerate(big):
        grid.setdefault((int(x // cell), int(y // cell), int(z // cell)), []).append(i)
    areas = [0.0] * len(big)
    for i, (x, y, z, ri) in enumerate(big):
        cx, cy, cz = int(x // cell), int(y // cell), int(z // cell)
        near: list[tuple[float, float, float, float]] = []
        for gx in (cx - 1, cx, cx + 1):
            for gy in (cy - 1, cy, cy + 1):
                for gz in (cz - 1, cz, cz + 1):
                    for j in grid.get((gx, gy, gz), ()):
                        if j == i:
                            continue
                        xj, yj, zj, rj = big[j]
                        d2 = (xj - x) ** 2 + (yj - y) ** 2 + (zj - z) ** 2
                        if d2 < (ri + rj) ** 2:
                            near.append((d2, xj, yj, zj, rj * rj))  # type: ignore[arg-type]
        near.sort()
        nb = [(a, b, c, d) for _, a, b, c, d in near]  # type: ignore[misc]
        free = 0
        first = 0
        for ux, uy, uz in pts:
            px, py, pz = x + ri * ux, y + ri * uy, z + ri * uz
            hit = False
            if nb:
                nx, ny, nz, nr2 = nb[first]
                if (px - nx) ** 2 + (py - ny) ** 2 + (pz - nz) ** 2 < nr2:
                    continue
                for k, (nx, ny, nz, nr2) in enumerate(nb):
                    if (px - nx) ** 2 + (py - ny) ** 2 + (pz - nz) ** 2 < nr2:
                        first = k
                        hit = True
                        break
            if not hit:
                free += 1
        areas[i] = 4.0 * math.pi * ri * ri * free / n_points
    return areas


def relative_sasa(residues: list[_Res], n_points: int = SASA_POINTS) -> list[float]:
    """Total-residue relative SASA in percent (all atoms, Ala-X-Ala reference), for each residue in `residues`."""
    flat: list[tuple[float, float, float, float]] = []
    owner: list[int] = []
    for ri, res in enumerate(residues):
        for atom, x, y, z, element in res.atoms:
            flat.append((x, y, z, _atom_radius(res.name, atom, element)))
            owner.append(ri)
    if len(flat) > MAX_ATOMS:
        raise StepError(f"structure has {len(flat):,} protein atoms in scope, the limit is {MAX_ATOMS:,}; crop it or pick a single `chain`")
    per = sasa_per_atom(flat, n_points=n_points)
    total = [0.0] * len(residues)
    for a, ri in zip(per, owner):
        total[ri] += a
    return [100.0 * total[i] / REF_TOTAL_AREA[res.name] for i, res in enumerate(residues)]


# --------------------------------------------------------------------------- Aggrescan3D score


def a3d_scores(aas: list[str], coords: list[tuple[float, float, float]], rsa: list[float], radius: float = 10.0) -> list[float]:
    """A3D score per residue from one-letter codes, CA coordinates and RSA in percent (formula in the module docstring)."""
    sup = []
    for aa, r in zip(aas, rsa):
        if r < A3D_RSA_MIN:
            sup.append(0.0)
        else:
            sup.append(A3D_SCALE[aa] * A3D_ALPHA * math.exp(A3D_BETA * min(r, A3D_RSA_MAX)))
    decay = -A3D_DELTA / radius
    r2 = radius * radius
    active = [j for j, s in enumerate(sup) if s != 0.0]
    out = []
    for i, s in enumerate(sup):
        if s == 0.0:
            out.append(0.0)
            continue
        xi, yi, zi = coords[i]
        acc = 0.0
        for j in active:
            if j == i:
                continue
            xj, yj, zj = coords[j]
            d2 = (xi - xj) ** 2 + (yi - yj) ** 2 + (zi - zj) ** 2
            if 0.0 < d2 < r2:
                acc += sup[j] * A3D_GAMMA * math.exp(decay * math.sqrt(d2))
        out.append(s + acc)
    return out


def _a3d_from_structure(residues: list[_Res], chain: str | None, in_complex: bool, radius: int, skipped: list[str]) -> dict[str, Any]:
    chains = _chains(residues)
    if chain is not None and chain not in chains:
        raise StepError(f"chain {chain} is not in the structure (chains: {', '.join(chains) or 'none'})")
    if chain is None and len(chains) > 1 and not in_complex:
        raise StepError(f"structure has several chains ({', '.join(chains)}): pass `chain`, or set in_complex=true to score all of them in the complex")
    scope = residues if in_complex or chain is None else [r for r in residues if r.chain == chain]
    scored = [r for r in scope if r.ca is not None]
    if not scored:
        raise StepError("no protein residues with a CA atom to score")
    rsa = relative_sasa(scope)
    rsa_by_id = {id(r): v for r, v in zip(scope, rsa)}
    rsa_s = [rsa_by_id[id(r)] for r in scored]
    aas = [AA3[r.name] for r in scored]
    scores = a3d_scores(aas, [r.ca for r in scored], rsa_s, radius)  # type: ignore[misc]
    keep = [i for i, r in enumerate(scored) if chain is None or r.chain == chain]
    labels = [scored[i].label for i in keep]
    seq = "".join(aas[i] for i in keep)
    sc = [scores[i] for i in keep]
    n = len(keep)
    total = sum(sc)
    runs: list[dict[str, Any]] = []
    i = 0
    while i < n:
        if sc[i] > 0:
            j = i
            while j + 1 < n and sc[j + 1] > 0 and scored[keep[j + 1]].chain == scored[keep[i]].chain:
                j += 1
            runs.append({
                "start": labels[i], "end": labels[j], "length": j - i + 1, "sequence": seq[i:j + 1],
                "sum_score": round(sum(sc[i:j + 1]), 4), "max_score": round(max(sc[i:j + 1]), 4),
            })
            i = j + 1
        else:
            i += 1
    worst_regions = sorted(runs, key=lambda r: -r["sum_score"])[:TOP_REGIONS]
    order = sorted(range(n), key=lambda k: -sc[k])[:TOP_RESIDUES]
    summary = {
        "total": round(total, 4),
        "mean": round(total / n, 4),
        "max": round(max(sc), 4),
        "min": round(min(sc), 4),
        "n_scored_nonzero": sum(1 for s in sc if s != 0.0),
        "n_positive": sum(1 for s in sc if s > 0),
        "n_negative": sum(1 for s in sc if s < 0),
        "n_exposed_rsa_ge_10": sum(1 for k in keep if rsa_s[k] >= A3D_RSA_MIN),
        "radius": radius,
    }
    out = {
        "method": "a3d",
        "n_residues": n,
        "sequence": seq,
        "residue_ids": labels,
        "rsa": [round(rsa_s[k], 2) for k in keep],
        "residue_scores": [round(s, 4) for s in sc],
        "radius": radius,
        "in_complex": bool(in_complex),
        "total_score": summary["total"],
        "mean_score": summary["mean"],
        "max_score": summary["max"],
        "n_positive_runs": len(runs),
        "worst_regions": worst_regions,
        "worst_residues": [{"id": labels[k], "aa": seq[k], "score": round(sc[k], 4), "rsa": round(rsa_s[k], 2)} for k in order],
        "summary": summary,
        "skipped_non_standard_residues": skipped[:20],
    }
    if chain is not None:
        out["chain"] = chain
    return out


# --------------------------------------------------------------------------- handler


def _bool_arg(args: dict, name: str, default: bool) -> bool:
    value = args.get(name)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise StepError(f"{name} must be true or false")
    return value


def _window_arg(args: dict) -> int | None:
    value = args.get("window")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value not in (5, 7, 9, 11):
        raise StepError("window must be 5, 7, 9 or 11 (the AGGRESCAN window sizes); leave it out to choose by length")
    return value


def _trim(result: dict[str, Any], per_residue: bool) -> dict[str, Any]:
    if per_residue:
        return result
    return {k: v for k, v in result.items() if k not in ("a3v", "a4v", "rsa", "residue_scores", "residue_ids")}


def _aggregation(args: dict, ctx: Ctx) -> Result:
    given = [k for k in ("sequence", "sequences", "structure") if args.get(k) not in (None, "", [])]
    if len(given) != 1:
        raise StepError("pass exactly one of `sequence` (one sequence), `sequences` (a list) or `structure`" + (f"; got {', '.join(given)}" if given else ""))
    per_residue = _bool_arg(args, "per_residue", True)
    window = _window_arg(args)
    method = args.get("method") or ("a3d" if given[0] == "structure" else "aggrescan1d")
    if method not in ("aggrescan1d", "a3d"):
        raise StepError("method must be aggrescan1d or a3d")

    if given[0] == "sequence":
        if method == "a3d":
            raise StepError("method a3d needs a `structure`; a sequence alone only supports aggrescan1d")
        return Result(_trim(aggrescan_1d(_clean_sequence(args["sequence"], "sequence"), window), per_residue))

    if given[0] == "sequences":
        if method == "a3d":
            raise StepError("method a3d needs a `structure`; sequences only support aggrescan1d")
        seqs = args["sequences"]
        if not isinstance(seqs, list):
            raise StepError("sequences must be a list of strings")
        if len(seqs) > MAX_BATCH:
            raise StepError(f"sequences has {len(seqs)} entries, the limit is {MAX_BATCH}")
        results = [_trim(aggrescan_1d(_clean_sequence(s, f"sequences[{i}]"), window), per_residue) for i, s in enumerate(seqs)]
        ids = args.get("ids")
        if ids is not None:
            if not isinstance(ids, list) or len(ids) != len(results):
                raise StepError(f"ids must be a list with one entry per sequence ({len(results)})")
            for r, i in zip(results, ids):
                r["id"] = str(i)[:64]
        return Result({
            "method": "aggrescan1d",
            "count": len(results),
            "results": results,
            "mean_scores": [r["mean_score"] for r in results],
            "n_hot_spots": [r["n_hot_spots"] for r in results],
        })

    source = args["structure"]
    if not isinstance(source, str):
        raise StepError("structure must be a string: `file:<run path>`, `pdb:<id>` or inline PDB/mmCIF text")
    text = load_structure_pdb(source.strip() if "\n" not in source else source, ctx)
    residues, skipped = _read_residues(text)
    if not residues:
        raise StepError("no protein ATOM records found in the structure")
    chain = args.get("chain")
    if chain is not None:
        if not isinstance(chain, str) or not chain.strip():
            raise StepError("chain must be a chain id such as A")
        chain = chain.strip()
    in_complex = _bool_arg(args, "in_complex", False)
    radius = args.get("radius", 10)
    if radius not in (5, 10) or isinstance(radius, bool):
        raise StepError("radius must be 10 (default) or 5 (Angstrom)")

    if method == "a3d":
        return Result(_trim(_a3d_from_structure(residues, chain, in_complex, int(radius), skipped), per_residue))

    chains = _chains(residues)
    if chain is None:
        if len(chains) != 1:
            raise StepError(f"structure has several chains ({', '.join(chains)}): pass `chain`")
        chain = chains[0]
    if chain not in chains:
        raise StepError(f"chain {chain} is not in the structure (chains: {', '.join(chains)})")
    seq, labels = _chain_sequence(residues, chain)
    out = aggrescan_1d(_clean_sequence(seq, f"chain {chain} sequence"), window)
    out["chain"] = chain
    out["residue_ids"] = labels
    return Result(_trim(out, per_residue))


TOOLS = [
    Tool(
        "local.aggregation",
        "Aggregation-propensity PREDICTOR, free and local (pure Python, no GPU, no network). Not a measured aggregation or solubility result. "
        "From a sequence (or a chain of a structure) it runs the AGGRESCAN sequence method (Conchillo-Sole 2007: per-residue a3v scale of "
        "de Groot 2005, window-averaged a4v profile, hot spots = >=5 consecutive residues above HST -0.02 without proline). From a structure "
        "(method a3d, the default for a structure) it runs Aggrescan3D (Zambrano 2015: scale x exposure x neighbours within 10 A) with a pure-Python "
        "Shrake-Rupley relative SASA; no FoldX minimisation first. Returns per-residue scores, headline total/mean/max, hot spots or the worst "
        "regions, and a summary. Use it to rank or filter designs; higher score = more aggregation-prone. Free.",
        "untested",
        (
            P("sequence", "string", "one amino-acid sequence (20 standard letters, 5 to 5000 residues); use `sequences` for a batch or `structure` for a model"),
            P("sequences", "list", "list of sequences scored in one call (at most 500); gives `results`, one entry per sequence, and `mean_scores`"),
            P("structure", "structure", "source: `file:<run path>` / a `structure_file` value from an earlier step, `pdb:<id>` of a bundled structure, or inline PDB/mmCIF text; ATOM records of the first model only (ligands, waters, hydrogens ignored)"),
            P("chain", "string", "chain to score (needed when the structure has several chains, unless in_complex is true)"),
            P("method", "string", "aggrescan1d (sequence profile; default for a sequence) or a3d (structure-based; default for a structure)", choices=("aggrescan1d", "a3d")),
            P("in_complex", "boolean", "a3d only: compute exposure and neighbours with every chain present, so interface residues count as buried; default false scores the chain alone, as a free protein", default=False),
            P("radius", "integer", "a3d only: sphere radius in Angstrom (10 is the Aggrescan3D default, 5 isolates individual residues)", default=10, choices=(5, 10)),
            P("window", "integer", "aggrescan1d only: sliding window 5, 7, 9 or 11; default by length (<=75: 5, <=175: 7, <=300: 9, else 11)", choices=(5, 7, 9, 11)),
            P("ids", "list", "with `sequences`: one id per sequence, echoed as `id` in each result"),
            P("per_residue", "boolean", "include the per-residue arrays (a3v/a4v or rsa/scores); false keeps only the summaries", default=True),
        ),
        {
            "method": "aggrescan1d or a3d",
            "n_residues": "residues scored",
            "sequence": "the sequence scored (for a structure, the residues with a CA atom in the chain)",
            "total_score": "aggrescan1d: sum of a4v over the sequence (a4vSS); a3d: sum of the A3D scores",
            "mean_score": "total_score / residues (use this to compare designs of different length; higher = more aggregation-prone)",
            "max_score": "highest per-residue a4v (aggrescan1d) or A3D score",
            "n_hot_spots": "aggrescan1d: number of hot spots (>=5 consecutive residues with a4v above HST, no proline)",
            "hot_spots": "aggrescan1d: list of {start, end, length, sequence, mean_a4v, peak_a4v, peak_position, area}, positions 1-based",
            "worst_regions": "aggrescan1d: up to 5 hot spots by area; a3d: up to 5 runs of consecutive residues with score > 0 by summed score, as {start, end, length, sequence, sum_score, max_score} with residue ids like A:12",
            "worst_residues": "a3d: up to 10 highest-scoring residues {id, aa, score, rsa}",
            "a3v": "aggrescan1d, per residue: intrinsic scale value",
            "a4v": "aggrescan1d, per residue: window-averaged profile",
            "residue_ids": "per-residue ids (chain:number) for a structure input",
            "rsa": "a3d, per residue: relative accessible surface in percent",
            "residue_scores": "a3d, per residue: A3D score",
            "summary": "aggrescan1d: a4vSS, Na4vSS (per 100 residues), a3vSA, mean/max a4v, nHS, NnHS, THSA, hot_spot_residues, hst, window; a3d: total, mean, max, min, counts, radius",
            "results": "with `sequences`: one result per sequence in the same shape; `count`, `mean_scores` and `n_hot_spots` are parallel lists",
        },
        handler=_aggregation,
        note="A propensity PREDICTOR from published scales, never a measurement. No reference output (web server or Aggrescan3D run) was available to "
        "compare against, so absolute numbers are unverified; compare designs against each other, not against thresholds. aggrescan1d: the a3v values "
        "come from the psico reimplementation (16 of 20 cross-checked against the Aggrescan3D matrix); HST -0.02 is the web server's value. a3d: SASA is a "
        "Shrake-Rupley approximation of the authors' Lee-Richards (a few RSA points off near the 10 % cut-off) and no FoldX repair is applied; a structure "
        "with more than 12,000 protein atoms in scope is refused. Non-standard residues are skipped. A chain of a complex is scored as a free protein "
        "unless in_complex is true.",
        risk="low",
        risk_reason="pure local arithmetic on its inputs; no network or provider; formulas re-implemented from published constants but not compared against a reference output",
    ),
]
