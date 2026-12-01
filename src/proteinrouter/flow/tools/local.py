"""Local tools: no cost. The only network use is crop_structure's free RCSB download of a `pdb:<id>` that is not bundled."""

from __future__ import annotations

import operator
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, NamedTuple

from proteinrouter.flow.catalog import REPO, Ctx, P, Result, StepError, Tool, _cif_atom_rows, is_mmcif, load_structure, slice_pdb

MAX_LIST = 500
MAX_SEQ = 5000
_SEQ_RE = re.compile(r"^[A-Za-z]+$")


def _parse_fasta(args: dict, ctx: Ctx) -> Result:
    records: list[dict[str, str]] = []
    header, chunks = None, []
    for raw in str(args["text"]).splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">"):
            if header is not None:
                records.append({"id": header, "sequence": "".join(chunks)})
            header, chunks = (line[1:].split()[0] if line[1:].split() else "unnamed"), []
        else:
            if header is None:
                header = "unnamed"
            chunks.append(line)
    if header is not None:
        records.append({"id": header, "sequence": "".join(chunks)})
    if not records:
        raise StepError("no FASTA records found")
    return Result(
        {
            "records": records,
            "ids": [r["id"] for r in records],
            "sequences": [r["sequence"] for r in records],
            "count": len(records),
        }
    )


def _qc(args: dict, ctx: Ctx) -> Result:
    from proteinrouter.qc import inspect_sequence

    report = inspect_sequence(str(args["sequence"]))
    data = {
        "ok": report.ok,
        "length": report.length,
        "cysteine_count": report.cysteine_count,
        "illegal": list(report.illegal),
        "notes": list(report.notes),
    }
    if not report.ok and args.get("must_pass", True):
        raise StepError("sequence QC failed: " + "; ".join(report.notes))
    return Result(data)


def _metric_number(value: Any) -> float | None:
    """A measured number, including zero. A blank or a not_measured/failed metric is None, never zero."""
    from proteinrouter.flow.provenance import read_metric

    reading = read_metric(value)
    if reading["state"] != "measured":
        return None
    return float(reading["value"])


def _score_of(item: Any, key: str | None) -> float | None:
    """The number to rank or filter an item by; None for failed items, blanks, and unmeasured metrics."""
    if isinstance(item, dict):
        return None if "_error" in item or not key else _metric_number(item.get(key))
    return _metric_number(item)


def _list_arg(args: dict, name: str) -> list:
    value = args[name]
    if not isinstance(value, list):
        raise StepError(f"{name} must be a list")
    if len(value) > MAX_LIST:
        raise StepError(f"{name} has {len(value)} entries, the limit is {MAX_LIST}")
    return value


def _sequences_arg(args: dict) -> list[str]:
    seqs = _list_arg(args, "sequences")
    for i, seq in enumerate(seqs):
        if not isinstance(seq, str) or not _SEQ_RE.match(seq) or len(seq) > MAX_SEQ:
            raise StepError(f"sequences[{i}] must be letters only, at most {MAX_SEQ} residues")
    return [s.upper() for s in seqs]


def _ids_arg(args: dict, n: int, prefix: str = "seq") -> list[str]:
    ids = args.get("ids")
    if ids is None:
        return [f"{prefix}_{i + 1}" for i in range(n)]
    if not isinstance(ids, list) or len(ids) != n:
        raise StepError(f"ids must be a list with one entry per sequence ({n})")
    return [re.sub(r"[^A-Za-z0-9_.-]", "_", str(i))[:64] or "x" for i in ids]


def _selection(items: list, picked: list[int], key: str | None) -> dict[str, Any]:
    chosen = [items[i] for i in picked]
    return {
        "items": chosen,
        "indices": picked,
        "values": [_score_of(x, key) for x in chosen],
        "sequences": [x["sequence"] for x in chosen if isinstance(x, dict) and isinstance(x.get("sequence"), str)],
        "count": len(chosen),
    }


def _select_top(args: dict, ctx: Ctx) -> Result:
    items = _list_arg(args, "items")
    key = args.get("key")
    if any(isinstance(x, dict) for x in items) and not key:
        raise StepError("key is required when items are objects")
    n = int(args.get("n", 1))
    if n < 1:
        raise StepError("n must be at least 1")
    desc = args.get("order", "desc") == "desc"
    scored = [(i, v) for i, x in enumerate(items) if (v := _score_of(x, key)) is not None]
    if not scored:
        raise StepError("no item has a numeric value to rank by" + (f" `{key}`" if key else ""))
    scored.sort(key=lambda t: (-t[1] if desc else t[1], t[0]))
    out = _selection(items, [i for i, _ in scored[:n]], key)
    out["skipped"] = len(items) - len(scored)
    return Result(out)


_OPS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le, "==": operator.eq, "!=": operator.ne}


def _filter(args: dict, ctx: Ctx) -> Result:
    items = _list_arg(args, "items")
    key = args.get("key")
    if any(isinstance(x, dict) for x in items) and not key:
        raise StepError("key is required when items are objects")
    op = _OPS[args.get("op", ">=")]
    threshold = float(args["threshold"])
    picked = [i for i, x in enumerate(items) if (v := _score_of(x, key)) is not None and op(v, threshold)]
    out = _selection(items, picked, key)
    out["dropped"] = len(items) - len(picked)
    return Result(out)


def _zip_fields(args: dict, ctx: Ctx) -> Result:
    fields = args["fields"]
    if not isinstance(fields, dict) or not fields:
        raise StepError("fields must be an object of name -> list")
    lengths = {}
    for name, values in fields.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,31}", str(name)):
            raise StepError(f"field name {name!r} must be letters, digits, underscore")
        if not isinstance(values, list):
            raise StepError(f"field `{name}` must be a list")
        lengths[name] = len(values)
    if len(set(lengths.values())) != 1:
        raise StepError(f"lists must have the same length, got {lengths}")
    n = next(iter(lengths.values()))
    if n == 0 or n > MAX_LIST:
        raise StepError(f"lists must have 1 to {MAX_LIST} entries")
    items = [{name: fields[name][i] for name in fields} for i in range(n)]
    return Result({"items": items, "count": n})


def _to_fasta(args: dict, ctx: Ctx) -> Result:
    seqs = _sequences_arg(args)
    ids = _ids_arg(args, len(seqs), str(args.get("prefix", "seq")))
    fasta = "".join(f">{i}\n{s}\n" for i, s in zip(ids, seqs))
    return Result({"fasta": fasta, "fasta_file": ctx.rel("sequences.fasta"), "ids": ids, "count": len(seqs)}, {"sequences.fasta": fasta})


def _diversity(args: dict, ctx: Ctx) -> Result:
    from proteinrouter.panel import IDENTITY_CUTOFF, global_identity

    seqs = _sequences_arg(args)
    if len(seqs) > 60 or any(len(s) > 600 for s in seqs):
        raise StepError("diversity compares every pair in pure Python: at most 60 sequences of at most 600 residues")
    ids = _ids_arg(args, len(seqs))
    cutoff = float(args.get("cutoff", IDENTITY_CUTOFF))
    pairs, redundant, drop = [], [], set()
    for i in range(len(seqs)):
        for j in range(i + 1, len(seqs)):
            ident = global_identity(seqs[i], seqs[j])
            pairs.append({"left": ids[i], "right": ids[j], "identity": round(ident, 4)})
            if ident >= cutoff:
                redundant.append(pairs[-1])
                if i not in drop:
                    drop.add(j)  # keep the earlier sequence of a redundant pair
    return Result(
        {
            "ok": not redundant,
            "cutoff": cutoff,
            "max_identity": max((p["identity"] for p in pairs), default=0.0),
            "redundant_pairs": redundant,
            "pairs": pairs,
            "unique_indices": [i for i in range(len(seqs)) if i not in drop],
            "unique_sequences": [s for i, s in enumerate(seqs) if i not in drop],
            "count": len(seqs),
        }
    )

# ------------------------------------------------------------------ crop_structure

_CROP_CHAIN = re.compile(r"[A-Za-z0-9]{1,4}")
_CROP_RANGE = re.compile(r"(\d{1,5})(?:-(\d{1,5}))?")
MAX_CROP_CHARS = 50_000_000
MAX_GAP_LISTED = 200


class _Atom(NamedTuple):
    name: str
    comp: str
    chain: str
    num: int
    icode: str
    x: float
    y: float
    z: float
    occ: float
    bfac: float
    element: str


def _crop_ranges(value: Any) -> list[tuple[int, int]]:
    if not isinstance(value, str) or not value.strip():
        raise StepError("residues must be a string like '192-353' or '10-50,60-90'")
    out = []
    for part in value.split(","):
        m = _CROP_RANGE.fullmatch(part.strip())
        if not m or int(m.group(1)) > int(m.group(2) or m.group(1)):
            raise StepError(f"residues must be ranges like '192-353' or '10-50,60-90' with start <= end, got {value!r}")
        out.append((int(m.group(1)), int(m.group(2) or m.group(1))))
    return out


def _crop_atoms(text: str, numbering: str) -> list[_Atom]:
    """Protein ATOM records of the first model, first alt-loc only. Chain and number follow `numbering` for mmCIF input."""
    atoms: list[_Atom] = []
    if is_mmcif(text):
        cols, rows = _cif_atom_rows(text)
        ix = {c: n for n, c in enumerate(cols)}

        def col(row: list[str], *names: str, default: str = "") -> str:
            for name in names:
                n = ix.get(name)
                if n is not None and row[n] not in ("?", "."):
                    return row[n]
            return default

        chain_cols = ("label_asym_id",) if numbering == "label" else ("auth_asym_id", "label_asym_id")
        seq_cols = ("label_seq_id",) if numbering == "label" else ("auth_seq_id", "label_seq_id")
        model = None
        for row in rows:
            if col(row, "group_PDB", default="ATOM") != "ATOM":
                continue
            model = model or col(row, "pdbx_PDB_model_num", default="1")
            if col(row, "pdbx_PDB_model_num", default="1") != model or col(row, "label_alt_id") not in ("", "A"):
                continue
            try:
                num = int(col(row, *seq_cols))
                xyz = [float(col(row, f"Cartn_{a}")) for a in "xyz"]
                occ, bfac = float(col(row, "occupancy", default="1")), float(col(row, "B_iso_or_equiv", default="0"))
            except ValueError:
                raise StepError("mmCIF atom line has a missing or bad residue number or coordinate") from None
            name = col(row, "label_atom_id", "auth_atom_id", default="X")
            atoms.append(_Atom(name, col(row, "label_comp_id", "auth_comp_id", default="UNK"), col(row, *chain_cols, default="A"), num,
                               col(row, "pdbx_PDB_ins_code"), *xyz, occ, bfac, col(row, "type_symbol", default=name[:1]).upper()))
    else:
        for line in text.splitlines():
            if line.startswith("ENDMDL"):
                break
            if not line.startswith("ATOM") or len(line) < 54 or line[16] not in " A":
                continue
            try:
                num = int(line[22:26])
                x, y, z = (float(line[i:i + 8]) for i in (30, 38, 46))
                occ = float(line[54:60]) if line[54:60].strip() else 1.0
                bfac = float(line[60:66]) if line[60:66].strip() else 0.0
            except ValueError:
                raise StepError("PDB ATOM line has a bad residue number or coordinate") from None
            name = line[12:16].strip()
            atoms.append(_Atom(name, line[17:20].strip(), line[21], num, line[26].strip(), x, y, z, occ, bfac,
                               (line[76:78].strip() if len(line) >= 78 else "").upper() or name[:1]))
    if not atoms:
        raise StepError("no protein ATOM records found in the structure")
    return atoms


def _span(a: str, b: str) -> str:
    return a if a == b else f"{a}-{b}"


def _compress(numbers: list[int]) -> str:
    out, i = [], 0
    while i < len(numbers):
        j = i
        while j + 1 < len(numbers) and numbers[j + 1] == numbers[j] + 1:
            j += 1
        out.append(_span(str(numbers[i]), str(numbers[j])))
        i = j + 1
    return ",".join(out)


def _crop_cif(chains: dict[str, list[list[_Atom]]]) -> str:
    cols = ("group_PDB id type_symbol label_atom_id label_alt_id label_comp_id label_asym_id label_entity_id label_seq_id pdbx_PDB_ins_code "
            "Cartn_x Cartn_y Cartn_z occupancy B_iso_or_equiv auth_seq_id auth_comp_id auth_asym_id auth_atom_id pdbx_PDB_model_num").split()
    out = ["data_cropped", "#", "loop_", *(f"_atom_site.{c}" for c in cols)]
    serial = 0
    for entity, (chain, residues) in enumerate(chains.items(), 1):
        for seq, atoms in enumerate(residues, 1):
            for a in atoms:
                serial += 1
                name = f'"{a.name}"' if re.search(r"['\s]", a.name) else a.name
                out.append(f"ATOM {serial} {a.element or a.name[:1]} {name} . {a.comp} {chain} {entity} {seq} ? {a.x:.3f} {a.y:.3f} {a.z:.3f} "
                           f"{a.occ:.2f} {a.bfac:.2f} {seq} {a.comp} {chain} {name} 1")
    return "\n".join(out) + "\n#\n"


def _crop_pdb(chains: dict[str, list[list[_Atom]]]) -> str:
    out, serial = [], 0
    for chain, residues in chains.items():
        if len(chain) != 1:
            raise StepError(f"PDB output needs one-character chain ids; chain {chain} needs format 'mmcif'")
        if len(residues) > 9999:
            raise StepError(f"chain {chain} keeps {len(residues)} residues; PDB output holds at most 9999 per chain (use format 'mmcif')")
        for seq, atoms in enumerate(residues, 1):
            for a in atoms:
                serial += 1
                aname = f" {a.name:<3}" if len(a.element) == 1 and len(a.name) < 4 else f"{a.name:<4}"[:4]
                out.append(f"ATOM  {serial % 100000:5d} {aname} {a.comp[:3]:>3} {chain}{seq:4d}    {a.x:8.3f}{a.y:8.3f}{a.z:8.3f}{a.occ:6.2f}{a.bfac:6.2f}"
                           f"          {a.element[:2]:>2}")
        out.append("TER")
    return "\n".join(out) + "\nEND\n"


_PDB_ID = re.compile(r"[0-9][A-Za-z0-9]{3}")
RCSB_HOST = "files.rcsb.org"
RCSB_MAX_BYTES = 12_000_000
RCSB_TIMEOUT = 20


class _RcsbRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only when it stays on https://files.rcsb.org."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urllib.parse.urlsplit(newurl)
        if parts.scheme != "https" or parts.hostname != RCSB_HOST:
            raise urllib.error.URLError("redirect away from files.rcsb.org refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _rcsb_open(url: str, timeout: float):
    """The one HTTP call (tests replace it). HTTPS to files.rcsb.org only, generic User-Agent, no credentials."""
    if not url.startswith(f"https://{RCSB_HOST}/download/"):
        raise urllib.error.URLError("only https://files.rcsb.org/download/ is allowed")
    opener = urllib.request.build_opener(_RcsbRedirects)
    opener.addheaders = [("User-Agent", "python-urllib")]
    return opener.open(url, timeout=timeout)


def _rcsb_download(pdb_id: str, ctx: Ctx) -> str:
    """mmCIF text for a PDB id, from the run-dir cache or RCSB. The id is validated and upper-cased before it reaches the URL."""
    if not _PDB_ID.fullmatch(pdb_id):
        raise StepError(f"`pdb:{pdb_id[:20]}` is not a PDB id: expected four characters, a digit then three letters or digits, e.g. pdb:7DJN")
    pid = pdb_id.upper()
    cache = ctx.step_dir / "source.cif"
    if cache.is_file():
        return cache.read_text()
    url = f"https://{RCSB_HOST}/download/{pid}.cif"
    try:
        with _rcsb_open(url, RCSB_TIMEOUT) as resp:
            declared = resp.headers.get("Content-Length")
            if declared and declared.strip().isdigit() and int(declared) > RCSB_MAX_BYTES:
                raise StepError(f"RCSB file for {pid} is too large ({int(declared):,} bytes, limit {RCSB_MAX_BYTES:,}); use a bundled structure or pass a cropped file")
            raw = resp.read(RCSB_MAX_BYTES + 1)
    except StepError:
        raise
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise StepError(f"PDB id {pid} not found at RCSB (HTTP 404); check the id") from None
        raise StepError(f"RCSB download of {pid} failed with HTTP {e.code}") from None
    except (socket.timeout, TimeoutError):
        raise StepError(f"RCSB download of {pid} timed out after {RCSB_TIMEOUT} s") from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.timeout, TimeoutError)):
            raise StepError(f"RCSB download of {pid} timed out after {RCSB_TIMEOUT} s") from None
        raise StepError(f"RCSB download of {pid} failed: network error ({type(e.reason).__name__})") from None
    except OSError as e:
        raise StepError(f"RCSB download of {pid} failed: network error ({type(e).__name__})") from None
    if len(raw) > RCSB_MAX_BYTES:
        raise StepError(f"RCSB file for {pid} is too large (over {RCSB_MAX_BYTES:,} bytes); use a bundled structure or pass a cropped file")
    text = raw.decode("utf-8", errors="replace")
    if "_atom_site." not in text:
        raise StepError(f"RCSB returned no mmCIF atom_site table for {pid}")
    try:
        ctx.step_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_name("source.cif.part")
        tmp.write_text(text)
        os.chmod(tmp, 0o444)
        os.replace(tmp, cache)
    except OSError:
        pass  # caching is an optimisation only
    return text


def _crop_source(source: str, ctx: Ctx) -> str:
    """load_structure, plus `pdb:<id>` for ids that are not bundled in data/structures (downloaded from RCSB)."""
    one_line = source.strip() if "\n" not in source else ""
    if one_line[:4].lower() == "pdb:":
        pid = one_line[4:]
        if not _PDB_ID.fullmatch(pid) or not (REPO / "data" / "structures" / f"{pid.upper()}.pdb").is_file():
            return _rcsb_download(pid, ctx)
    return load_structure(source.strip() if "\n" not in source else source, ctx)


def _crop_structure(args: dict, ctx: Ctx) -> Result:
    source = args.get("structure")
    if not isinstance(source, str) or not source.strip():
        raise StepError("structure is required: `pdb:<id>` (any PDB id), `file:<run path>`, or inline PDB/mmCIF text")
    fmt = args.get("format", "mmcif")
    if fmt not in ("mmcif", "pdb"):
        raise StepError("format must be 'mmcif' or 'pdb'")
    numbering = args.get("numbering", "auth")
    if numbering not in ("auth", "label"):
        raise StepError("numbering must be 'auth' or 'label'")
    chain = args.get("chain")
    if chain is not None and (not isinstance(chain, str) or not _CROP_CHAIN.fullmatch(chain)):
        raise StepError("chain must be a chain id of one to four letters or digits, e.g. A")
    ranges = _crop_ranges(args["residues"]) if args.get("residues") not in (None, "") else None
    text = _crop_source(source, ctx)
    if len(text) > MAX_CROP_CHARS:
        raise StepError(f"structure text is above {MAX_CROP_CHARS:,} characters")

    atoms = _crop_atoms(text, numbering)
    present = list(dict.fromkeys(a.chain for a in atoms))
    if chain is not None and chain not in present:
        raise StepError(f"chain {chain} is not in the structure (chains: {', '.join(present)})")
    if ranges and chain is None and len(present) > 1:
        raise StepError(f"residues needs `chain` when the structure has several chains ({', '.join(present)})")
    wanted = [chain] if chain else present

    kept: dict[str, list[list[_Atom]]] = {}
    nums: dict[str, list[tuple[int, str]]] = {}
    for a in atoms:
        if a.chain not in wanted or (ranges and not any(lo <= a.num <= hi for lo, hi in ranges)):
            continue
        residues, keys = kept.setdefault(a.chain, []), nums.setdefault(a.chain, [])
        if not keys or keys[-1] != (a.num, a.icode):
            keys.append((a.num, a.icode))
            residues.append([])
        residues[-1].append(a)
    if not kept:
        raise StepError(f"no residues left after selecting chain {chain or 'all'} residues {args.get('residues') or 'all'}; "
                        "check the range against the structure's numbering (numbering: auth or label)")

    numbering_map: dict[str, list[dict[str, str]]] = {}
    gaps: list[dict[str, Any]] = []
    contigs: dict[str, str] = {}
    summary: list[dict[str, Any]] = []
    for ch, keys in nums.items():
        segs: list[list[Any]] = []  # [orig_start, orig_end, written_start, written_end, missing_before]
        for w, (num, icode) in enumerate(keys, 1):
            label = f"{num}{icode}"
            prev = keys[w - 2][0] if w > 1 else None
            if segs and prev is not None and 0 <= num - prev <= 1:
                segs[-1][1], segs[-1][3] = label, w
            else:
                segs.append([label, label, w, w, num - prev - 1 if prev is not None and num - prev > 1 else 0])
        numbering_map[ch] = [{"original": _span(s[0], s[1]), "written": _span(str(s[2]), str(s[3]))} for s in segs]
        parts: list[list[Any]] = []  # [written_start, written_end] per contig range, or [spacer length]
        for i, s in enumerate(segs):
            if i and s[4] > 0:
                p, n = keys[s[2] - 2][0], keys[s[2] - 1][0]
                gaps.append({"chain": ch, "after_original": p, "before_original": n, "missing": list(range(p + 1, min(n, p + 1 + MAX_GAP_LISTED))),
                             "count": s[4], "after_written": s[2] - 1, "before_written": s[2]})
                parts.append([s[4]])
                parts.append([s[2], s[3]])
            elif parts and len(parts[-1]) == 2:  # touching in the written file, e.g. after a numbering jump: one range
                parts[-1][1] = s[3]
            else:
                parts.append([s[2], s[3]])
        contigs[ch] = ", ".join(str(p[0]) if len(p) == 1 else ch + _span(str(p[0]), str(p[1])) for p in parts)
        item: dict[str, Any] = {"chain": ch, "residues": len(keys), "atoms": sum(len(r) for r in kept[ch]), "original_first": segs[0][0],
                                "original_last": segs[-1][1], "written_first": 1, "written_last": len(keys), "gap_count": sum(1 for s in segs[1:] if s[4] > 0)}
        if ranges:
            have = {n for n, _ in keys}
            item["missing_requested"] = _compress([n for lo, hi in sorted(set(ranges)) for n in range(lo, hi + 1) if n not in have])
        summary.append(item)

    name = "cropped.cif" if fmt == "mmcif" else "cropped.pdb"
    body = _crop_cif(kept) if fmt == "mmcif" else _crop_pdb(kept)
    data: dict[str, Any] = {
        "structure_file": ctx.rel(name),
        "structure_format": fmt,
        "size_chars": len(body),
        "chains": list(kept),
        "residue_count": sum(len(r) for r in kept.values()),
        "atom_count": sum(len(r) for res in kept.values() for r in res),
        "chain_summary": summary,
        "numbering": numbering_map,
        "gaps": gaps,
        "contigs": contigs,
        "renumbered": True,
        "note": "Residues are renumbered from 1 per chain in file order and written with that numbering (chain ids unchanged); "
                "use the written numbers in contigs, hotspots and residue ranges. `gaps` are unresolved residues between kept residues: "
                "the contig gives each as a designed spacer.",
    }
    if len(kept) == 1:
        data["contig"] = next(iter(contigs.values()))
    return Result(data, {name: body})


def _wait(args: dict, ctx: Ctx) -> Result:
    total = float(args.get("seconds", 5))
    if not 0.1 <= total <= 60:
        raise StepError("seconds must be between 0.1 and 60")
    message = args.get("message")
    if message:
        ctx.log(str(message)[:200])
    waited, logged = 0.0, 0.0
    while waited < total:
        if ctx.cancelled():
            raise StepError("cancelled")
        piece = min(1.0, total - waited)
        time.sleep(piece)
        waited += piece
        if waited - logged >= 5 and waited < total:
            logged = waited
            ctx.log(f"waited {round(waited)}s of {total:g}s")
    return Result({"waited_s": round(waited, 2)})


TOOLS = [
    Tool(
        "local.wait",
        "Sleep for a few seconds, logging progress and honouring cancel. Free. Use it to demo or health-check live telemetry and cancel.",
        "ok",
        (
            P("seconds", "number", "how long to wait, 0.1 to 60", default=5, maximum=60),
            P("message", "string", "optional line written to the log when the wait starts"),
        ),
        {"waited_s": "seconds actually waited"},
        handler=_wait,
    ),
    Tool(
        "local.parse_fasta",
        "Split FASTA text into records. Use it to turn a pasted FASTA input into a list you can map over.",
        "ok",
        (P("text", "string", "FASTA text, one or more records", required=True),),
        {
            "records": "list of {id, sequence}",
            "ids": "list of record ids",
            "sequences": "list of sequences",
            "count": "number of records",
        },
        handler=_parse_fasta,
    ),
    Tool(
        "local.qc",
        "Challenge sequence check: only the 20 standard amino acids and no unpaired cysteine (odd cysteine count fails).",
        "ok",
        (
            P("sequence", "string", "one amino-acid sequence", required=True),
            P("must_pass", "boolean", "fail the step when QC fails (default true); set false to only record the result", default=True),
        ),
        {"ok": "boolean", "length": "residues", "cysteine_count": "number", "illegal": "list of bad letters", "notes": "list of messages"},
        handler=_qc,
        note="The HSA target itself fails QC (35 cysteines). Only run it on binders, or set must_pass to false.",
    ),
    Tool(
        "local.select_top",
        "Keep the best N of a list. Items are numbers, or objects ranked by `key`. Use it to keep the top designs after scoring.",
        "ok",
        (
            P("items", "list", "list of numbers, or of objects such as the output of local.zip_fields or `${steps.fold.items}`", required=True),
            P("key", "string", "field to rank by; required when items are objects"),
            P("n", "integer", "how many to keep", default=1, maximum=MAX_LIST),
            P("order", "string", "desc keeps the highest, asc the lowest (e.g. ProteinMPNN score)", default="desc", choices=("asc", "desc")),
        ),
        {
            "items": "the kept items, best first",
            "indices": "positions of the kept items in the input list",
            "values": "the ranking value of each kept item",
            "sequences": "the `sequence` field of each kept item that has one",
            "count": "how many were kept",
            "skipped": "items with no numeric value (failed items, missing field)",
        },
        handler=_select_top,
        note="Items without a number (a failed map item, a null score) are skipped, not ranked.",
    ),
    Tool(
        "local.filter",
        "Keep the items whose number passes a threshold, e.g. ptm >= 0.8. Items are numbers or objects.",
        "ok",
        (
            P("items", "list", "list of numbers, or of objects such as `${steps.fold.items}`", required=True),
            P("key", "string", "field to test; required when items are objects"),
            P("op", "string", "comparison", default=">=", choices=(">", ">=", "<", "<=", "==", "!=")),
            P("threshold", "number", "value to compare against", required=True),
        ),
        {
            "items": "the items that pass, in input order",
            "indices": "their positions in the input list",
            "values": "the tested value of each",
            "sequences": "the `sequence` field of each passing item that has one",
            "count": "how many passed",
            "dropped": "how many did not pass or had no number",
        },
        handler=_filter,
        note="An empty result is fine here, but a later map_over or select_top on it will fail.",
    ),
    Tool(
        "local.zip_fields",
        "Combine parallel lists (e.g. sequences and scores) into a list of objects so select_top or filter can rank them.",
        "ok",
        (P("fields", "json", "object of field name to list, all the same length, e.g. {\"sequence\": \"${steps.d.sequences}\", \"score\": \"${steps.d.scores}\"}", required=True),),
        {"items": "list of objects, one per position", "count": "number of items"},
        handler=_zip_fields,
        note="Name the sequence field `sequence` and select_top will also give you a `sequences` list.",
    ),
    Tool(
        "local.to_fasta",
        "Turn a list of sequences (and optional ids) into FASTA text and a FASTA artifact.",
        "ok",
        (
            P("sequences", "list", "list of sequences", required=True),
            P("ids", "list", "one id per sequence (default seq_1, seq_2, ...)"),
            P("prefix", "string", "id prefix when ids are not given", default="seq"),
        ),
        {"fasta": "FASTA text", "fasta_file": "run-relative path of the FASTA artifact", "ids": "ids used", "count": "number of sequences"},
        handler=_to_fasta,
    ),
    Tool(
        "local.crop_structure",
        "Crop a structure to a chain and residue ranges and write it as mmCIF (default) or PDB, renumbered from 1 per chain. Use it to shrink "
        "a target before japanfold.design_rfd4 (which refuses mmCIF above 1,100,000 characters) or h100.bindcraft, and to get a contig "
        "that is valid across unresolved gaps. Free.",
        "ok",
        (
            P("structure", "structure", "source: `pdb:<id>` (any PDB id: downloaded as mmCIF from RCSB, cached in the run; 7DJN, 8OI2 and 8Z8V are bundled and work offline), `file:<run path>` / a `structure_file` value from an earlier step, or inline PDB/mmCIF text", required=True),
            P("chain", "string", "chain to keep, e.g. A (one to four letters or digits); leave out to keep every protein chain"),
            P("residues", "string", "residue ranges to keep in that chain, original numbering, e.g. 192-353 or 10-50,60-90; needs `chain` when the structure has several chains; leave out to keep the whole chain"),
            P("format", "string", "output format; RFD4 accepts mmCIF only", default="mmcif", choices=("mmcif", "pdb")),
            P("numbering", "string", "which numbering and chain ids `chain` and `residues` refer to in an mmCIF source: auth_* (default, as in PDB files) or label_*", default="auth", choices=("auth", "label")),
        ),
        {
            "structure_file": "run-relative path of the cropped file (cropped.cif or cropped.pdb); pass it, or `file:<path>`, as any structure argument",
            "structure_format": "mmcif or pdb",
            "size_chars": "characters in the written file; compare with the consumer's limit",
            "chains": "chain ids kept",
            "residue_count": "residues kept",
            "atom_count": "atoms kept",
            "chain_summary": "per chain: {chain, residues, atoms, original_first, original_last, written_first, written_last, gap_count, missing_requested (requested numbers that are absent, only when `residues` is set)}",
            "numbering": "chain -> list of {original, written} runs; original is the source numbering, written is the number in the output file",
            "gaps": "unresolved residues between kept residues: list of {chain, after_original, before_original, missing (original numbers), count, after_written, before_written}",
            "contigs": "chain -> contig of the kept residues in WRITTEN numbering with gaps as designed spacers, e.g. {\"A\": \"A1-107, 2, A108-160\"}",
            "contig": "the same string, only when exactly one chain was kept",
            "renumbered": "always true: residues are renumbered from 1 per chain",
            "note": "how to read the numbering",
        },
        handler=_crop_structure,
        note="Only protein ATOM records of the first model are kept (waters, ligands and other HETATM are dropped; first alt-loc only). "
        "Use the WRITTEN numbers in RFD4 contigs, hotspots and BindCraft residue ranges for the cropped file. `pdb:<id>` of a bundled "
        "structure (7DJN, 8OI2, 8Z8V) is read from data/structures offline; any other id is downloaded from RCSB (https://files.rcsb.org, 20 s timeout, "
        "12 MB cap) and cached read-only in the step folder. Whole entries can exceed the 1,100,000-character RFD4 limit, so crop first.",
    ),
    Tool(
        "local.diversity",
        "Challenge diversity rule: flag sequence pairs at or above 70% global identity (panel.py). Up to 60 sequences.",
        "ok",
        (
            P("sequences", "list", "list of sequences, at most 60", required=True),
            P("ids", "list", "one id per sequence"),
            P("cutoff", "number", "identity fraction that counts as redundant", default=0.7),
        ),
        {
            "ok": "true when no pair reaches the cutoff",
            "cutoff": "cutoff used",
            "max_identity": "highest pairwise identity, 0 to 1",
            "redundant_pairs": "list of {left, right, identity} at or above the cutoff",
            "pairs": "every pair compared, {left, right, identity}, in row order (first id against all later ones, then the second, ...)",
            "unique_indices": "positions to keep if the later member of each redundant pair is dropped",
            "unique_sequences": "the sequences at those positions",
            "count": "sequences compared",
        },
        handler=_diversity,
        note="Does not fail the step when sequences are redundant; read `ok`. `pairs` lists all n(n-1)/2 comparisons (at most 1,770 for 60 sequences, about 150 KB of JSON), far under the per-step data cap.",
    ),
]


# CPU-only post-processing tools live in their own modules; they import only from proteinrouter.flow.catalog, never from this file.
from .local_aggregation import TOOLS as _AGGREGATION_TOOLS  # noqa: E402
from .local_geometry import TOOLS as _GEOMETRY_TOOLS  # noqa: E402
from .local_ipsae import TOOLS as _IPSAE_TOOLS  # noqa: E402

TOOLS = TOOLS + _AGGREGATION_TOOLS + _IPSAE_TOOLS + _GEOMETRY_TOOLS
