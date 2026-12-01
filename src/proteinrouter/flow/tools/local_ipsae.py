"""local.ipsae: the ipSAE interface score (Dunbrack) of a binder/target complex, computed on this machine, no cost.

Ported from the author's reference script, DunbrackLab/IPSAE `ipsae.py` (version 4, January 2026, MIT licence;
preprint https://www.biorxiv.org/content/10.1101/2025.02.10.637595v2), read from
https://raw.githubusercontent.com/DunbrackLab/IPSAE/main/ipsae.py. Nothing here is written from memory of the formula; where the
reference does something odd (two different d0 functions, a strict `<` PAE cutoff, a mean over the other chain's residues that pass
the cutoff, a maximum over the aligned residues) this module does the same and says so. The deliberate differences from the
reference are listed in `_NOTE`.

The score, for aligned residue i of chain 1 and scored chain 2 (PAE[i][j] is the error of residue j when the model is aligned on i):

    ptm(x, d0)  = 1 / (1 + (x / d0)^2)
    byres(i)    = mean of ptm(PAE[i][j], d0) over the residues j of chain 2 with PAE[i][j] < pae_cutoff   (0 if there is none)
    ipSAE(1->2) = max over the residues i of chain 1 of byres(i)
    ipSAE       = max(ipSAE(1->2), ipSAE(2->1))

The three variants of the reference differ only in the length L that sets d0 = 1.24 (L - 15)^(1/3) - 1.8 (minimum 1.0):
    d0chn  L = residues of chain 1 + chain 2
    d0dom  L = residues of chain 1 and chain 2 that have at least one PAE < cutoff partner (the interface "domain")
    d0res  L = residues of chain 2 with PAE < cutoff for this residue i (one d0 per row)    <- the reference's headline `ipSAE`
"""

from __future__ import annotations

import ast
import io
import json
import math
import struct
import zipfile
from dataclasses import dataclass, field
from typing import Any, Sequence

from proteinrouter.flow.catalog import Ctx, P, Result, StepError, Tool, _cif_atom_rows, is_mmcif, load_structure

MAX_TOKENS = 2500  # JapanFold folds up to 1920 tokens; 2500 x 2500 floats is 6M numbers in pure Python
MAX_FILE_BYTES = 150_000_000
MAX_NPY_BYTES = 120_000_000
PDOCKQ_CUTOFF = 8.0  # reference: pDockQ_cutoff
LIS_CUTOFF = 12.0  # reference: LIS uses PAE < 12

_AMINO = frozenset("ALA ARG ASN ASP CYS GLN GLU GLY HIS ILE LEU LYS MET PHE PRO SER THR TRP TYR VAL".split())
_NUCLEIC = frozenset({"DA", "DC", "DT", "DG", "A", "C", "U", "G"})
_RESIDUE_SET = _AMINO | _NUCLEIC  # the reference's residue_set

_ACCEPTED_PAE = (
    "accepted PAE inputs: (1) an .npz archive with a 2-D `pae` array (JapanFold write_pae `<name>_pae.npz`, Boltz-2 `pae_*.npz`, "
    "NVIDIA Boltz-2 NIM write_full_pae); (2) a JSON object with an N x N list under `pae` (AlphaFold 3 `confidences.json` / `*_full_data_*.json`, "
    "ColabFold AF2 scores json) or under `predicted_aligned_error` (AF2 / AlphaFold DB); (3) a bare N x N JSON list. "
    "Give a `file:<run path>` of such a file or the JSON text itself"
)


# ------------------------------------------------------------------ the maths (reference functions, one for one)


def _ptm(x: float, d0: float) -> float:
    """reference ptm_func"""
    return 1.0 / (1.0 + (x / d0) ** 2.0)


def _d0_scalar(length: float) -> float:
    """reference calc_d0 (protein pairs): used for d0chn and d0dom. 1.0 up to and including L = 27."""
    length = float(length)
    d0 = 1.24 * (length - 15) ** (1.0 / 3.0) - 1.8 if length > 27 else 1.0
    return max(1.0, d0)


def _d0_array(length: float) -> float:
    """reference calc_d0_array (protein pairs): used for d0res. L is clamped up to 26 first, so the minimum is exactly 1.0
    (fixed in the reference on 2026-01-03; it used to be 1.04). Differs from `_d0_scalar` only for L = 27 (1.0389 here, 1.0 there)."""
    length = max(26.0, float(length))
    return max(1.0, 1.24 * (length - 15) ** (1.0 / 3.0) - 1.8)


# ------------------------------------------------------------------ structure


@dataclass
class _Residue:
    chain: str
    resnum: int
    name: str
    ca: tuple[float, float, float]
    bfactor: float  # of the CA atom
    cb: tuple[float, float, float] | None = None  # CB, or CA for glycine (the reference's distance atom)
    cb_bfactor: float | None = None

    @property
    def label(self) -> str:
        return f"{self.name} {self.chain} {self.resnum}"


@dataclass
class _Atom:
    group: str
    name: str
    resname: str
    chain: str
    resnum: int | None  # None: ligand atom (no polymer sequence position)
    xyz: tuple[float, float, float]
    bfactor: float


@dataclass
class _Model:
    residues: list[_Residue] = field(default_factory=list)
    token_mask: list[int] = field(default_factory=list)


def _cif_atoms(text: str) -> list[_Atom]:
    cols, rows = _cif_atom_rows(text)
    ix = {c: n for n, c in enumerate(cols)}
    for need in ("label_atom_id", "label_comp_id", "Cartn_x", "Cartn_y", "Cartn_z"):
        if need not in ix:
            raise StepError(f"mmCIF is missing _atom_site.{need}")
    chain_col = ix.get("auth_asym_id", ix.get("label_asym_id"))  # the reference: auth_asym_id if present, else label_asym_id
    seq_col = ix.get("label_seq_id", ix.get("auth_seq_id"))
    if chain_col is None or seq_col is None:
        raise StepError("mmCIF needs _atom_site.auth_asym_id or label_asym_id, and label_seq_id or auth_seq_id")
    atoms: list[_Atom] = []
    model = None
    for row in rows:
        if "pdbx_PDB_model_num" in ix:
            m = row[ix["pdbx_PDB_model_num"]]
            model = model or m
            if m != model:
                continue  # first model only
        alt = row[ix["label_alt_id"]] if "label_alt_id" in ix else "."
        if alt not in (".", "?", "A"):
            continue
        seq = row[seq_col]
        try:
            resnum = None if seq in (".", "?") else int(seq)
            xyz = (float(row[ix["Cartn_x"]]), float(row[ix["Cartn_y"]]), float(row[ix["Cartn_z"]]))
            bfac = float(row[ix["B_iso_or_equiv"]]) if "B_iso_or_equiv" in ix and row[ix["B_iso_or_equiv"]] not in (".", "?") else 0.0
        except ValueError:
            raise StepError("mmCIF atom line has a bad number") from None
        group = row[ix["group_PDB"]] if "group_PDB" in ix else "ATOM"
        atoms.append(_Atom(group, row[ix["label_atom_id"]], row[ix["label_comp_id"]], row[chain_col], resnum, xyz, bfac))
    return atoms


def _pdb_atoms(text: str) -> list[_Atom]:
    atoms: list[_Atom] = []
    for line in text.splitlines():
        if line.startswith("ENDMDL"):
            break  # first model only
        if not (line.startswith("ATOM") or line.startswith("HETATM")):
            continue
        if line[16:17] not in (" ", "A", ""):
            continue  # alternate location other than the first
        resname = line[17:20].strip()
        if resname == "LIG":
            atoms.append(_Atom("HETATM", line[12:16].strip(), resname, line[21:22].strip(), None, (0.0, 0.0, 0.0), 0.0))
            continue  # the reference skips Boltz's LIG ligand atoms (they count as a non-residue token)
        try:
            atoms.append(
                _Atom(
                    "HETATM" if line.startswith("HETATM") else "ATOM",
                    line[12:16].strip(),
                    resname,
                    line[21:22].strip(),
                    int(line[22:26]),
                    (float(line[30:38]), float(line[38:46]), float(line[46:54])),
                    float(line[60:66]) if line[60:66].strip() else 0.0,
                )
            )
        except ValueError:
            raise StepError(f"PDB atom line has a bad number: {line[:54]!r}") from None
    return atoms


def _parse_structure(text: str) -> _Model:
    """Residues = one per CA atom, in file order, exactly the reference's rule; plus its token mask (1 per CA, 0 per ligand atom and
    per non-CA atom of a residue that is not one of the 28 standard names), used to cut ligand tokens out of a PAE matrix."""
    atoms = _cif_atoms(text) if is_mmcif(text) else _pdb_atoms(text)
    model = _Model()
    by_key: dict[tuple[str, int], _Residue] = {}
    for a in atoms:
        if a.resnum is None:
            model.token_mask.append(0)
            continue
        if a.resname in _NUCLEIC:
            raise StepError(
                f"chain {a.chain} holds nucleic acid residues ({a.resname}); local.ipsae handles protein chains only "
                "(the reference uses a different d0 minimum for nucleic acids and this port does not implement it)"
            )
        if a.name == "CA" and not (a.group == "HETATM" and a.resname == "CA"):  # HETATM CA/CA is a calcium ion, not a residue
            res = _Residue(a.chain, a.resnum, a.resname, a.xyz, a.bfactor)
            model.residues.append(res)
            by_key[(a.chain, a.resnum)] = res
            model.token_mask.append(1)
            if a.resname == "GLY":
                res.cb, res.cb_bfactor = a.xyz, a.bfactor
            continue
        if a.name == "CB":
            res = by_key.get((a.chain, a.resnum))
            if res is not None:
                res.cb, res.cb_bfactor = a.xyz, a.bfactor
        if a.name != "CA" and a.resname not in _RESIDUE_SET:
            model.token_mask.append(0)
    for res in model.residues:  # distance atom missing (stripped model): fall back to CA rather than shifting every later residue
        if res.cb is None:
            res.cb, res.cb_bfactor = res.ca, res.bfactor
    if not model.residues:
        raise StepError("no protein residues (CA atoms) found in the structure")
    return model


# ------------------------------------------------------------------ PAE input


def _read_npy(blob: bytes) -> tuple[tuple[int, ...], list[float]]:
    if blob[:6] != b"\x93NUMPY" or len(blob) < 12:
        raise StepError("the `pae` entry of the .npz is not a numpy array")
    major = blob[6]
    if major == 1:
        hlen, off = struct.unpack("<H", blob[8:10])[0], 10
    elif major in (2, 3):
        hlen, off = struct.unpack("<I", blob[8:12])[0], 12
    else:
        raise StepError(f"unsupported numpy format version {major}")
    try:
        header = ast.literal_eval(blob[off : off + hlen].decode("latin1"))
        descr, fortran, shape = header["descr"], bool(header["fortran_order"]), tuple(int(n) for n in header["shape"])
    except (ValueError, SyntaxError, KeyError, TypeError):
        raise StepError("the numpy header of the `pae` array could not be read") from None
    if not isinstance(descr, str) or len(descr) < 3 or descr[1] != "f" or descr[2:] not in ("2", "4", "8"):
        raise StepError(f"the `pae` array has dtype {descr!r}; a float array (float16, float32 or float64) is expected")
    order = ">" if descr[0] == ">" else "<"
    size = int(descr[2:])
    code = {2: "e", 4: "f", 8: "d"}[size]
    if len(shape) != 2 or shape[0] != shape[1]:
        raise StepError(f"the `pae` array has shape {shape}; a square 2-D N x N matrix is expected")
    n = shape[0]
    if n < 2 or n > MAX_TOKENS:
        raise StepError(f"the PAE matrix is {n} x {n}; this tool takes 2 to {MAX_TOKENS} tokens")
    body = blob[off + hlen :]
    if len(body) != n * n * size:
        raise StepError("the `pae` array is truncated")
    flat = struct.unpack(f"{order}{n * n}{code}", body)
    if fortran:
        flat = tuple(flat[c * n + r] for r in range(n) for c in range(n))
    return shape, list(flat)


def _matrix_from_npz(blob: bytes) -> list[Sequence[float]]:
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            names = zf.namelist()
            if "pae.npy" not in names:
                raise StepError(f"the .npz has no `pae` array (it holds {', '.join(n[:-4] if n.endswith('.npy') else n for n in names[:8]) or 'nothing'}); {_ACCEPTED_PAE}")
            if zf.getinfo("pae.npy").file_size > MAX_NPY_BYTES:
                raise StepError("the `pae` array is too large")
            _, flat = _read_npy(zf.read("pae.npy"))
    except zipfile.BadZipFile:
        raise StepError(f"the PAE file is not a valid .npz archive; {_ACCEPTED_PAE}") from None
    n = int(math.isqrt(len(flat)))
    return [flat[r * n : (r + 1) * n] for r in range(n)]


def _checked_matrix(rows: Any, where: str) -> list[Sequence[float]]:
    if not isinstance(rows, list) or not rows or not all(isinstance(r, list) for r in rows):
        raise StepError(f"{where} is not a list of lists; {_ACCEPTED_PAE}")
    n = len(rows)
    if n < 2 or n > MAX_TOKENS:
        raise StepError(f"the PAE matrix is {n} rows; this tool takes 2 to {MAX_TOKENS} tokens")
    out: list[Sequence[float]] = []
    for i, r in enumerate(rows):
        if len(r) != n:
            raise StepError(f"{where} is not square: row {i} has {len(r)} values, there are {n} rows; {_ACCEPTED_PAE}")
        for v in r:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
                raise StepError(f"{where} holds a value that is not a finite non-negative number (PAE in Angstrom): {v!r}; {_ACCEPTED_PAE}")
        out.append([float(v) for v in r])
    return out


def _matrix_from_json(data: Any) -> list[Sequence[float]]:
    if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
        data = data[0]  # AlphaFold DB wraps its object in a one-element list
    if isinstance(data, dict):
        for key in ("pae", "predicted_aligned_error"):  # the reference's lookup order for AF2 json
            if key in data:
                return _checked_matrix(data[key], f"`{key}`")
        if "arrays" in data:
            raise StepError(
                "this JSON is the JapanFold PAE sidecar (it only lists the arrays). Give the matrix itself, the `<name>_pae.npz` next to it; " + _ACCEPTED_PAE
            )
        raise StepError(f"the JSON object has no `pae` or `predicted_aligned_error` key (its keys: {', '.join(sorted(map(str, data))[:8])}); {_ACCEPTED_PAE}")
    return _checked_matrix(data, "the JSON")


def _read_pae(value: Any, ctx: Ctx) -> tuple[list[Sequence[float]], str]:
    """The PAE matrix and a short name of the shape it came in."""
    if isinstance(value, (dict, list)):
        return _matrix_from_json(value), "json"
    if not isinstance(value, str) or not value.strip():
        raise StepError(f"`pae` is required; {_ACCEPTED_PAE}")
    text = value.strip()
    if text[0] in "{[":
        try:
            return _matrix_from_json(json.loads(text)), "json"
        except json.JSONDecodeError:
            raise StepError(f"`pae` looks like JSON but does not parse; {_ACCEPTED_PAE}") from None
    if "\n" in text or len(text) >= 512:
        raise StepError(f"`pae` is neither JSON nor a file path; {_ACCEPTED_PAE}")
    rel = text[5:] if text.startswith("file:") else text
    try:
        path = (ctx.run_dir / rel).resolve()
    except (ValueError, OSError, RuntimeError):
        raise StepError("file: paths must point at a file inside this run") from None
    if ctx.run_dir.resolve() not in path.parents or not path.is_file():
        raise StepError("file: paths must point at a file inside this run")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise StepError("the PAE file is too large")
    blob = path.read_bytes()
    if blob[:2] == b"PK":
        return _matrix_from_npz(blob), "npz"
    try:
        return _matrix_from_json(json.loads(blob.decode("utf-8"))), "json"
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise StepError(f"{rel} is neither an .npz nor a JSON file; {_ACCEPTED_PAE}") from None


# ------------------------------------------------------------------ the score


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _dist(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def _direction(res: list[_Residue], pae: list[Sequence[float]], idx1: list[int], idx2: list[int], pae_cutoff: float, dist_cutoff: float) -> dict[str, Any]:
    """Everything the reference computes for the ordered chain pair chain1 -> chain2 (chain1 = the aligned chain)."""
    n0chn = len(idx1) + len(idx2)
    d0chn = _d0_scalar(n0chn)
    valid_by_row: dict[int, list[int]] = {}
    dom1: set[int] = set()  # resnums, as in the reference
    dom2: set[int] = set()
    dist1: set[int] = set()
    dist2: set[int] = set()
    for i in idx1:
        row = pae[i]
        valid = [j for j in idx2 if row[j] < pae_cutoff]  # strict, as the reference
        valid_by_row[i] = valid
        if valid:
            dom1.add(res[i].resnum)
            dom2.update(res[j].resnum for j in valid)
            near = [j for j in valid if _dist(res[i].cb, res[j].cb) < dist_cutoff]  # type: ignore[arg-type]
            if near:
                dist1.add(res[i].resnum)
                dist2.update(res[j].resnum for j in near)
    n0dom = len(dom1) + len(dom2)
    d0dom = _d0_scalar(n0dom)

    iptm_by: dict[int, float] = {}
    chn_by: dict[int, float] = {}
    dom_by: dict[int, float] = {}
    res_by: dict[int, float] = {}
    d0res_by: dict[int, float] = {}
    for i in idx1:
        row, valid = pae[i], valid_by_row[i]
        iptm_by[i] = _mean([_ptm(row[j], d0chn) for j in idx2])  # no PAE cutoff
        chn_by[i] = _mean([_ptm(row[j], d0chn) for j in valid])
        dom_by[i] = _mean([_ptm(row[j], d0dom) for j in valid])
        d0res_by[i] = _d0_array(len(valid))
        res_by[i] = _mean([_ptm(row[j], d0res_by[i]) for j in valid])

    def peak(values: dict[int, float]) -> tuple[float, int | None]:
        best, at = 0.0, None
        for i in idx1:  # first maximum, like numpy argmax
            if values[i] > best:
                best, at = values[i], i
        return best, at

    iptm_v, _ = peak(iptm_by)
    chn_v, _ = peak(chn_by)
    dom_v, _ = peak(dom_by)
    res_v, res_at = peak(res_by)
    n0res = len(valid_by_row[res_at]) if res_at is not None else 0
    d0res = d0res_by[res_at] if res_at is not None else _d0_array(0)
    return {
        "ipsae": res_v,
        "ipsae_d0chn": chn_v,
        "ipsae_d0dom": dom_v,
        "iptm_d0chn": iptm_v,
        "n0chn": n0chn,
        "d0chn": d0chn,
        "n0dom": n0dom,
        "d0dom": d0dom,
        "n0res": n0res,
        "d0res": d0res,
        "peak_residue": res[res_at].label if res_at is not None else None,
        "aligned_residues": len(dom1),
        "scored_residues": len(dom2),
        "aligned_residues_dist": len(dist1),
        "scored_residues_dist": len(dist2),
    }


def _cb_plddt(res: list[_Residue]) -> list[float] | None:
    """pLDDT of each residue's distance atom, from the structure's B-factor column (the reference reads it from the model's confidence file,
    the same numbers for AF2/AF3 and, scaled by 100 when the maximum is <= 1, as the reference itself does for Boltz). None if the column
    does not look like pLDDT."""
    values = [r.cb_bfactor if r.cb_bfactor is not None else r.bfactor for r in res]
    top = max(values)
    if top <= 1.0:
        values = [100.0 * v for v in values]
        top *= 100.0
    if top > 100.0 or top <= 0.0 or min(values) < 0.0 or max(values) - min(values) < 1e-9:
        return None
    return values


def _pdockq_family(res: list[_Residue], pae: list[Sequence[float]], idx1: list[int], idx2: list[int], plddt: list[float] | None) -> dict[str, Any]:
    """pDockQ (Bryant 2022), pDockQ2 (Zhu 2023) and LIS (Kim 2024) as written in the reference, for chain1 -> chain2."""
    npairs = 0
    unique: set[int] = set()
    ptm_sum = 0.0
    for i in idx1:
        near = [j for j in idx2 if _dist(res[i].cb, res[j].cb) <= PDOCKQ_CUTOFF]  # type: ignore[arg-type]
        if near:
            npairs += len(near)
            unique.add(i)
            unique.update(near)
            ptm_sum += sum(_ptm(pae[i][j], 10.0) for j in near)
    pdockq = pdockq2 = None
    if plddt is not None:
        if npairs > 0:
            mean_plddt = _mean([plddt[k] for k in unique])
            pdockq = 0.724 / (1 + math.exp(-0.052 * (mean_plddt * math.log10(npairs) - 152.611))) + 0.018
            pdockq2 = 1.31 / (1 + math.exp(-0.075 * (mean_plddt * (ptm_sum / npairs) - 84.733))) + 0.005
        else:
            pdockq = pdockq2 = 0.0
    block = [pae[i][j] for i in idx1 for j in idx2 if pae[i][j] < LIS_CUTOFF]
    lis = _mean([(LIS_CUTOFF - v) / LIS_CUTOFF for v in block])
    return {"pdockq": pdockq, "pdockq2": pdockq2, "lis": lis, "contact_pairs": npairs}


def _r(x: float | None) -> float | None:
    return None if x is None else round(float(x), 6)


def _number_arg(args: dict, name: str, default: float, low: float, high: float) -> float:
    value = args.get(name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low < value <= high:
        raise StepError(f"`{name}` must be a number above {low:g} and at most {high:g}")
    return float(value)


def _chain_arg(args: dict, name: str, default: str) -> str:
    value = args.get(name, default)
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 4:
        raise StepError(f"`{name}` must be a chain id of one to four characters, e.g. {default}")
    return value.strip()


def _ipsae(args: dict, ctx: Ctx) -> Result:
    binder = _chain_arg(args, "binder_chain", "B")
    target = _chain_arg(args, "target_chain", "A")
    if binder == target:
        raise StepError("`binder_chain` and `target_chain` must be different chains")
    pae_cutoff = _number_arg(args, "pae_cutoff", 10.0, 0.0, 100.0)
    dist_cutoff = _number_arg(args, "dist_cutoff", 15.0, 0.0, 1000.0)
    source = args.get("structure")
    if not isinstance(source, str) or not source.strip():
        raise StepError("structure is required: `file:<run path>` / a `structure_file` value from the fold step, or inline mmCIF/PDB text")
    model = _parse_structure(load_structure(source.strip() if "\n" not in source else source, ctx))
    res = model.residues
    chains = list(dict.fromkeys(r.chain for r in res))
    for role, c in (("binder_chain", binder), ("target_chain", target)):
        if c not in chains:
            raise StepError(f"{role} {c} is not a protein chain of the structure (chains: {', '.join(chains)})")
    pae_full, shape = _read_pae(args.get("pae"), ctx)
    n = len(pae_full)
    if n == len(res):
        pae = pae_full
    elif n == len(model.token_mask) and sum(model.token_mask) == len(res):
        keep = [t for t, m in enumerate(model.token_mask) if m]  # drop ligand and PTM-atom tokens, as the reference does for AF3 and Boltz
        pae = [[pae_full[a][b] for b in keep] for a in keep]
    else:
        raise StepError(
            f"the PAE matrix is {n} x {n} but the structure has {len(res)} protein residues ({len(model.token_mask)} tokens counting ligand atoms). "
            "The PAE must come from the same prediction as the structure, with one row per residue (ligand atoms may add rows after or between chains)"
        )
    idx_b = [i for i, r in enumerate(res) if r.chain == binder]
    idx_t = [i for i, r in enumerate(res) if r.chain == target]
    b2t = _direction(res, pae, idx_b, idx_t, pae_cutoff, dist_cutoff)
    t2b = _direction(res, pae, idx_t, idx_b, pae_cutoff, dist_cutoff)
    plddt = _cb_plddt(res)
    f_b2t = _pdockq_family(res, pae, idx_b, idx_t, plddt)
    f_t2b = _pdockq_family(res, pae, idx_t, idx_b, plddt)

    def both(key: str) -> dict[str, Any]:
        return {
            key: _r(max(b2t[key], t2b[key])),
            f"{key}_binder_to_target": _r(b2t[key]),
            f"{key}_target_to_binder": _r(t2b[key]),
        }

    pdockq = f_b2t["pdockq"]
    data: dict[str, Any] = {}
    data.update(both("ipsae"))
    data["ipsae_min"] = _r(min(b2t["ipsae"], t2b["ipsae"]))
    data["ipsae_best_direction"] = "binder_to_target" if b2t["ipsae"] >= t2b["ipsae"] else "target_to_binder"
    data.update(both("ipsae_d0chn"))
    data.update(both("ipsae_d0dom"))
    data.update(both("iptm_d0chn"))
    data["d0"] = {
        "n0chn": b2t["n0chn"],
        "d0chn": _r(b2t["d0chn"]),
        "binder_to_target": {k: (_r(b2t[k]) if k.startswith("d0") else b2t[k]) for k in ("n0dom", "d0dom", "n0res", "d0res")},
        "target_to_binder": {k: (_r(t2b[k]) if k.startswith("d0") else t2b[k]) for k in ("n0dom", "d0dom", "n0res", "d0res")},
    }
    data["interface_residues"] = {
        "binder_to_target": {
            "binder": b2t["aligned_residues"],
            "target": b2t["scored_residues"],
            "binder_within_dist": b2t["aligned_residues_dist"],
            "target_within_dist": b2t["scored_residues_dist"],
        },
        "target_to_binder": {
            "target": t2b["aligned_residues"],
            "binder": t2b["scored_residues"],
            "target_within_dist": t2b["aligned_residues_dist"],
            "binder_within_dist": t2b["scored_residues_dist"],
        },
    }
    data["peak_residue"] = {"binder_to_target": b2t["peak_residue"], "target_to_binder": t2b["peak_residue"]}
    data["pdockq"] = _r(pdockq)
    data["pdockq2_binder_to_target"] = _r(f_b2t["pdockq2"])
    data["pdockq2_target_to_binder"] = _r(f_t2b["pdockq2"])
    data["pdockq2"] = _r(max(f_b2t["pdockq2"], f_t2b["pdockq2"])) if plddt is not None else None
    data["lis_binder_to_target"] = _r(f_b2t["lis"])
    data["lis_target_to_binder"] = _r(f_t2b["lis"])
    data["lis"] = _r((f_b2t["lis"] + f_t2b["lis"]) / 2.0)
    data["plddt_source"] = "structure B-factor column" if plddt is not None else "unavailable: the B-factor column does not look like pLDDT (pdockq and pdockq2 left null)"
    data.update(
        {
            "binder_chain": binder,
            "target_chain": target,
            "binder_residues": len(idx_b),
            "target_residues": len(idx_t),
            "pae_tokens": n,
            "pae_format": shape,
            "pae_cutoff": pae_cutoff,
            "dist_cutoff": dist_cutoff,
            "variant": "headline `ipsae` is the reference's d0res (its `ipSAE` column); d0chn and d0dom are reported beside it",
            "metric_note": "ipSAE is a predicted-confidence score derived from the model's own PAE, not a measured binding affinity or a measured interface",
        }
    )
    return Result(data)


_NOTE = (
    "A predicted-confidence metric, not measured binding: it scores how sure the structure predictor is about the relative placement of the two chains. "
    "Port of DunbrackLab/IPSAE ipsae.py v4 (Dunbrack 2025, bioRxiv 10.1101/2025.02.10.637595), pure Python, no GPU, no network. "
    "ipsae(1->2) is the largest, over aligned residues i of chain 1, of the mean of 1/(1+(PAE[i][j]/d0)^2) over the residues j of chain 2 with PAE[i][j] < pae_cutoff (strict); "
    "d0 = 1.24 (L-15)^(1/3) - 1.8 with a minimum of 1.0, where L (the reference's three variants) is the chain-pair size (d0chn), the number of interface residues of both chains (d0dom), "
    "or, per aligned residue, the number of chain-2 residues under the cutoff (d0res, the reference's headline ipSAE). PAE is read as the reference reads it: row i = residue j's error when aligned on i, "
    "so the binder->target value uses the binder rows. The reference exposes the three variants side by side rather than as a choice, so this tool does the same; the PAE cutoff (10) and "
    "distance cutoff (15 A, used only for the `*_within_dist` interface counts) are its two command-line numbers. pDockQ, pDockQ2 and LIS follow the reference formulas; the reference reads pLDDT from the "
    "model's confidence file, this tool from the B-factor column of the structure (the same numbers for AF2/AF3 files; for Boltz the reference multiplies by 100 when the maximum is <= 1, so does this tool), "
    "and returns null for pdockq/pdockq2 when the column does not look like pLDDT. `ipsae_min` (smaller of the two directions) is NOT in the reference; it is added because panel rules quote an ipSAE_min. "
    "Where this differs from the reference: protein chains only (a nucleic-acid chain is refused), first model and first alt-loc only, a residue without CB uses its CA for distances, and the ipTM from the "
    "predictor's own summary file is not an input (the `iptm_d0chn` here is the reference's PAE-based ipTM, no cutoff). "
    "The PAE and the structure must come from the same prediction. A PAE with ligand-atom rows is cut to the residues the way the reference does (one token per CA; ligand atoms dropped). "
    "japanfold.fold with `write_pae: true` (boltz2) now returns `pae_file`, which this tool reads as `file:<pae_file>`; that path is still untested live, no real PAE file has been run through the flow engine yet."
)

TOOLS = [
    Tool(
        "local.ipsae",
        "ipSAE interface score (Dunbrack) of a binder/target complex from the predictor's PAE matrix and structure: ipsae in both directions and their max, "
        "d0chn/d0dom variants, PAE-based ipTM, interface residue counts, pDockQ, pDockQ2 and LIS. Free, CPU only. A confidence score, not measured binding.",
        "untested",
        (
            P("structure", "structure", "the predicted complex: `file:<run path>` / a `structure_file` value from the fold step (mmCIF or PDB), or inline text", required=True),
            P(
                "pae",
                "string",
                "the PAE matrix of the SAME prediction: `file:<run path>` of the .npz (JapanFold `<name>_pae.npz`, Boltz-2 `pae_*.npz`; key `pae`, N x N, Angstrom) "
                "or of a JSON file with `pae` / `predicted_aligned_error` (AlphaFold 3, ColabFold, AFDB), or the JSON text itself",
                required=True,
            ),
            P("binder_chain", "string", "chain id of the binder", default="B"),
            P("target_chain", "string", "chain id of the target", default="A"),
            P("pae_cutoff", "number", "PAE cutoff in Angstrom; only residue pairs below it count (reference default 10)", default=10),
            P("dist_cutoff", "number", "distance cutoff in Angstrom for the `*_within_dist` interface counts only (reference default 15)", default=15),
        ),
        {
            "ipsae": "max over both directions of the reference's headline ipSAE (d0res variant), 0 to 1, higher is better",
            "ipsae_binder_to_target": "binder residues aligned, target scored",
            "ipsae_target_to_binder": "target residues aligned, binder scored",
            "ipsae_min": "the smaller of the two directions (not in the reference; the conservative reading)",
            "ipsae_best_direction": "which direction gave `ipsae`",
            "ipsae_d0chn": "d0 from chain 1 + chain 2 residue count; also _binder_to_target and _target_to_binder",
            "ipsae_d0dom": "d0 from the interface residue count; also _binder_to_target and _target_to_binder",
            "iptm_d0chn": "ipTM from PAE with no cutoff and d0chn; also _binder_to_target and _target_to_binder",
            "d0": "n0chn, d0chn and, per direction, n0dom, d0dom, n0res, d0res (the residue counts and d0 values used)",
            "interface_residues": "per direction: residues with at least one PAE-passing partner on each side, and the same also within dist_cutoff of CB",
            "peak_residue": "per direction: the aligned residue that gave the d0res maximum (null when the score is 0)",
            "pdockq": "pDockQ (8 A contacts and pLDDT), null if the structure's B-factors are not pLDDT",
            "pdockq2": "max of the two pDockQ2 directions; also pdockq2_binder_to_target and pdockq2_target_to_binder",
            "lis": "Local Interaction Score, mean of the two directions; also lis_binder_to_target and lis_target_to_binder",
            "plddt_source": "where pDockQ's pLDDT came from",
            "binder_chain": "chain used as binder",
            "target_chain": "chain used as target",
            "binder_residues": "protein residues in the binder chain",
            "target_residues": "protein residues in the target chain",
            "pae_tokens": "rows of the PAE matrix given",
            "pae_format": "npz or json",
            "pae_cutoff": "cutoff used",
            "dist_cutoff": "cutoff used",
            "variant": "which reference variant `ipsae` is",
            "metric_note": "ipSAE is predicted confidence, not measured binding",
        },
        cost_usd=0.0,
        handler=_ipsae,
        note=_NOTE,
        risk="medium",
        risk_reason="formula cross-checked against the Dunbrack reference script on synthetic AF3-style input only; no real JapanFold or Boltz PAE file has been run through the flow engine yet (japanfold.fold with `write_pae: true` now returns `pae_file`, untested live)",
    ),
]
