"""Substrate bundle, clone, and merge.

These are workspace operations on JSON records and content-addressed bytes.
They do not call Git, and the server does not either. A branch is a fork that
carries a slug. A bundle is a campaign plus the runs and CAS objects it cites.
A merge stores an explicit resolution; it does not choose a metric value.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import secrets
from pathlib import Path
from typing import Any

from proteinrouter.flow.engine import RUN_ID_RE, now
from proteinrouter.flow.provenance import normal_sequence, read_metric

_CAMPAIGN_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_CANDIDATE_RE = re.compile(r"^seq_[0-9a-f]{16}$")
_METRIC_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_RUN_ID_TEXT = re.compile(r"r-[0-9a-f]{12}(?![0-9a-f])")
_PANEL_RE = re.compile(r"v(\d+)\.json$")
_CAS_ARC = re.compile(r"^cas/sha256/([0-9a-f]{2})/([0-9a-f]{64})$")
_CAS_PATH = re.compile(r"sha256/([0-9a-f]{2})/([0-9a-f]{64})")
_CAS_COLON = re.compile(r"(?<![A-Za-z0-9_])sha256:([0-9a-f]{64})")
_DECISION_ID = re.compile(r"^d-[0-9a-f]{8,16}$")
_MERGE_ID = re.compile(r"^m-[0-9a-f]{12}$")


class BundleError(ValueError):
    """The bundle, clone, or merge cannot be completed."""


def history(store, run_id: str) -> list[dict[str, Any]]:
    """Follow parent_run_id from this run back to the root.

    The first item is the run itself. The last item is the root, which has no parent.
    A missing parent stops the walk. A cycle stops the walk.
    """
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    current: str | None = run_id
    while isinstance(current, str) and current not in seen:
        state = store.state(current)
        seen.add(current)
        row: dict[str, Any] = {"id": current}
        parent = state.get("parent_run_id")
        if isinstance(parent, str) and parent:
            row["parent_run_id"] = parent
        branch = state.get("branch")
        if isinstance(branch, str) and branch:
            row["branch"] = branch
        chain.append(row)
        if not isinstance(parent, str) or not parent or parent in seen:
            break
        try:
            store.path(parent)
        except KeyError:
            break
        current = parent
    return chain


def export_bundle(runs_dir: str | Path, campaign: str, out: str | Path) -> None:
    """Write a self-checking zip of one campaign workspace."""
    runs = Path(runs_dir)
    slug = _campaign_slug(campaign)
    campaign_dir = runs / "campaigns" / slug
    if not campaign_dir.is_dir():
        raise BundleError(f"campaign directory not found: {campaign_dir}")

    files: dict[str, bytes] = {}
    for path in _json_files(campaign_dir):
        rel = path.relative_to(campaign_dir).as_posix()
        files[f"campaign/{rel}"] = path.read_bytes()

    run_ids = _closure(runs, files)
    for run_id in sorted(run_ids):
        for path in _json_files(runs / run_id):
            rel = path.relative_to(runs / run_id).as_posix()
            files[f"runs/{run_id}/{rel}"] = path.read_bytes()

    for digest in sorted(_cited_cas(files)):
        raw = _read_cas(runs, digest)
        files[f"cas/sha256/{digest[:2]}/{digest}"] = raw

    rows = _candidate_rows(files)
    files["candidates.csv"] = _candidates_csv(rows)
    notes: list[str] = []
    panels = _panel_fastas(campaign_dir)
    if panels:
        for version, raw in panels:
            files[f"panel_v{version}.fasta"] = raw
    else:
        files["panel_v0.fasta"] = b""
        notes.append("no panel file; wrote an empty panel_v0.fasta")
    files["METHODS_AND_DECISIONS.md"] = _methods(campaign_dir, slug).encode("utf-8")

    manifest: dict[str, Any] = {
        "format": 1,
        "campaign": slug,
        "files": {name: hashlib.sha256(raw).hexdigest() for name, raw in sorted(files.items())},
    }
    if notes:
        manifest["notes"] = notes
    _write_zip(Path(out), manifest, files)


def clone_bundle(bundle: str | Path, runs_dir: str | Path) -> dict[str, str]:
    """Import a bundle into another runs directory.

    Checksums are verified before anything is written. Run ids are new.
    parent_run_id and other run ids in the imported JSON point at those new ids.
    CAS bytes are stored by their sha256. Existing destination files are left in place.
    After those writes, the destination index is rebuilt from the files on disk.
    """
    dest = Path(runs_dir)
    manifest, payloads = _read_verified(Path(bundle))
    slug = manifest.get("campaign")
    if not isinstance(slug, str) or not _CAMPAIGN_RE.fullmatch(slug):
        raise BundleError("bundle manifest has no campaign slug")
    present = _cas_payloads(payloads)
    missing = sorted(_cited_cas(payloads) - set(present))
    if missing:
        raise BundleError(f"cited CAS object {missing[0]} is missing")

    old_ids = sorted({name.split("/", 2)[1] for name in payloads if name.startswith("runs/") and _safe_run_arc(name)})
    for run_id in old_ids:
        if not RUN_ID_RE.fullmatch(run_id):
            raise BundleError(f"bundle has a run path that is not a run id: {run_id}")
    taken = set(old_ids)
    if dest.is_dir():
        taken.update(path.name for path in dest.iterdir() if path.is_dir() and RUN_ID_RE.fullmatch(path.name))
    mapping = {run_id: _fresh_run_id(taken) for run_id in old_ids}

    planned: list[tuple[Path, bytes]] = []
    for name, raw in sorted(payloads.items()):
        if name.startswith("campaign/"):
            rel = name[len("campaign/") :]
            target = dest / "campaigns" / slug / rel
            planned.append((target, _rewrite_ids(raw, mapping)))
        elif name.startswith("runs/") and _safe_run_arc(name):
            _prefix, run_id, rel = name.split("/", 2)
            target = dest / mapping[run_id] / rel
            planned.append((target, _rewrite_ids(raw, mapping)))

    _refuse_clobber(planned)
    _refuse_cas_clobber(dest, present)
    for path, raw in planned:
        _write_bytes(path, raw)
    for digest, raw in present.items():
        path = _cas_file(dest, digest)
        if not path.is_file():
            _write_bytes(path, raw)
    from proteinrouter.flow.index import reindex

    reindex(dest)
    return mapping


def merge_runs(runs_dir: str | Path, left: str, right: str, resolution: dict) -> dict[str, Any]:
    """Store a merge record that names both parents and an explicit resolution.

    A measured value that differs for the same candidate and metric must be named
    in the resolution. This function does not choose which value wins.
    """
    runs = Path(runs_dir)
    left_dir = _require_run(runs, left)
    right_dir = _require_run(runs, right)
    if left == right:
        raise BundleError("merge needs two different runs")
    kept, who, named = _parse_resolution(resolution)
    actual = _metric_conflicts(_metrics(left_dir), _metrics(right_dir))
    omitted = [item for item in actual if (item["candidate_id"], item["metric"]) not in named]
    if omitted:
        item = omitted[0]
        raise BundleError(
            "merge refused: "
            f"{left} and {right} report different measured {item['metric']} for {item['candidate_id']} "
            f"({item['left_value']} and {item['right_value']}) and the resolution does not name that conflict"
        )
    record = {
        "id": _fresh_merge_id(runs),
        "left": left,
        "right": right,
        "kept": kept,
        "resolved_by": who,
        "conflicts": actual,
        "created": now(),
    }
    _write_json(runs / "_merges" / f"{record['id']}.json", record)
    return record


def _campaign_slug(campaign: str) -> str:
    if not isinstance(campaign, str) or not _CAMPAIGN_RE.fullmatch(campaign):
        raise BundleError(f"campaign slug is not valid: {campaign!r}")
    return campaign


def _json_files(root: Path) -> list[Path]:
    found: list[Path] = []
    if not root.is_dir():
        return found
    for path in sorted(root.rglob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        if any(part.startswith(".") or part == "__pycache__" for part in path.relative_to(root).parts):
            continue
        found.append(path)
    return found


def _closure(runs: Path, files: dict[str, bytes]) -> set[str]:
    """Run ids cited by the campaign, plus each parent's parent, until the root."""
    seen: set[str] = set()
    pending = _run_ids_in(files)
    while pending:
        run_id = pending.pop()
        if run_id in seen:
            continue
        run_dir = runs / run_id
        if not run_dir.is_dir():
            raise BundleError(f"campaign cites {run_id}, which is not in the store")
        seen.add(run_id)
        blobs = {path.relative_to(run_dir).as_posix(): path.read_bytes() for path in _json_files(run_dir)}
        pending.update(_run_ids_in(blobs) - seen)
    return seen


def _run_ids_in(files: dict[str, bytes]) -> set[str]:
    found: set[str] = set()
    for raw in files.values():
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        found.update(_RUN_ID_TEXT.findall(text))
    return found


def _cited_cas(files: dict[str, bytes]) -> set[str]:
    found: set[str] = set()
    for name, raw in files.items():
        if not (name.startswith("campaign/") or name.startswith("runs/")) or not name.endswith(".json"):
            continue
        try:
            node = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise BundleError(f"{name} is not JSON") from exc
        _walk_cas(node, found)
    return found


def _walk_cas(node: Any, found: set[str]) -> None:
    if isinstance(node, dict):
        digest = node.get("sha256")
        if isinstance(digest, str) and _SHA_RE.fullmatch(digest) and ("cas" in node or "bytes" in node or "name" in node):
            found.add(digest)
        for value in node.values():
            if isinstance(value, str):
                _cas_strings(value, found)
            else:
                _walk_cas(value, found)
    elif isinstance(node, list):
        for item in node:
            _walk_cas(item, found)
    elif isinstance(node, str):
        _cas_strings(node, found)


def _cas_strings(text: str, found: set[str]) -> None:
    for prefix, digest in _CAS_PATH.findall(text):
        if digest[:2] == prefix:
            found.add(digest)
    found.update(_CAS_COLON.findall(text))


def _cas_file(runs: Path, digest: str) -> Path:
    return runs / "_cas" / "sha256" / digest[:2] / digest


def _read_cas(runs: Path, digest: str) -> bytes:
    path = _cas_file(runs, digest)
    if not path.is_file():
        raise BundleError(f"cited CAS object {digest} is missing")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise BundleError(f"CAS object {digest} does not match its bytes")
    return raw


def _candidate_rows(files: dict[str, bytes]) -> list[dict[str, str]]:
    rows: dict[str, dict[str, str]] = {}
    for name, raw in sorted(files.items()):
        if not name.startswith("campaign/") or not name.endswith(".json"):
            continue
        try:
            node = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise BundleError(f"{name} is not JSON") from exc
        _walk_candidates(node, rows)
    return [rows[key] for key in sorted(rows)]


def _walk_candidates(node: Any, rows: dict[str, dict[str, str]]) -> None:
    if isinstance(node, dict):
        cid = node.get("candidate_id")
        if isinstance(cid, str) and _CANDIDATE_RE.fullmatch(cid):
            row = rows.setdefault(cid, {"candidate_id": cid, "label": "", "sequence": ""})
            label = node.get("label")
            if isinstance(label, str) and label.strip() and not row["label"]:
                row["label"] = " ".join(label.split())
            sequence = node.get("sequence")
            if isinstance(sequence, str) and sequence.strip() and not row["sequence"]:
                row["sequence"] = normal_sequence(sequence)
        for value in node.values():
            _walk_candidates(value, rows)
    elif isinstance(node, list):
        for item in node:
            _walk_candidates(item, rows)


def _candidates_csv(rows: list[dict[str, str]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=("candidate_id", "label", "sequence"), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def _panel_fastas(campaign_dir: Path) -> list[tuple[int, bytes]]:
    panels = campaign_dir / "panels"
    if not panels.is_dir():
        return []
    found: list[tuple[int, bytes]] = []
    seen: set[int] = set()
    for path in sorted(panels.glob("v*.json")):
        match = _PANEL_RE.fullmatch(path.name)
        if match is None or path.is_symlink():
            continue
        version = int(match.group(1))
        if version in seen:
            raise BundleError(f"panel version {version} is listed twice")
        seen.add(version)
        try:
            node = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BundleError(f"panel file is not JSON: {path.name}") from exc
        rows: dict[str, dict[str, str]] = {}
        _walk_candidates(node, rows)
        found.append((version, _fasta(rows)))
    return found


def _fasta(rows: dict[str, dict[str, str]]) -> bytes:
    lines: list[str] = []
    for cid in sorted(rows):
        row = rows[cid]
        sequence = row["sequence"]
        if not sequence:
            continue
        header = cid if not row["label"] else f"{cid} {row['label']}"
        lines.append(">" + header)
        for start in range(0, len(sequence), 60):
            lines.append(sequence[start : start + 60])
    if not lines:
        return b""
    return ("\n".join(lines) + "\n").encode("utf-8")


def _methods(campaign_dir: Path, slug: str) -> str:
    decisions: list[tuple[str, dict]] = []
    rules: list[tuple[str, Any]] = []
    for path in _json_files(campaign_dir):
        rel = path.relative_to(campaign_dir).as_posix()
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BundleError(f"campaign record is not JSON: {rel}") from exc
        if "rules" in path.relative_to(campaign_dir).parts:
            rules.append((rel, doc))
        elif isinstance(doc, dict) and _is_decision(doc):
            decisions.append((rel, doc))
    lines = ["# Methods and decisions", "", f"Campaign `{slug}`.", ""]
    if not decisions:
        lines.extend(["No decision records in this campaign.", ""])
    else:
        lines.extend(["## Decisions", ""])
        for rel, doc in decisions:
            lines.append(f"### {doc.get('id') or rel}")
            lines.append("")
            if doc.get("rule_kind"):
                lines.append(f"- Rule kind: {doc['rule_kind']}")
            if doc.get("author"):
                lines.append(f"- Author: {doc['author']}")
            if doc.get("phase"):
                lines.append(f"- Phase: {doc['phase']}")
            if doc.get("choice"):
                lines.append(f"- Choice: {doc['choice']}")
            if doc.get("reason"):
                lines.append(f"- Reason: {doc['reason']}")
            citations = doc.get("citations")
            if isinstance(citations, list) and citations:
                lines.append("- Citations:")
                for item in citations:
                    if isinstance(item, dict):
                        lines.append(f"  - {item.get('ref')}: {item.get('contribution')}")
            lines.append("")
    if not rules:
        lines.extend(["No rule files in this campaign.", ""])
    else:
        lines.extend(["## Rules", ""])
        for rel, doc in rules:
            lines.append(f"### {rel}")
            lines.append("")
            lines.append("```json")
            lines.append(json.dumps(doc, indent=1))
            lines.append("```")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _is_decision(doc: dict) -> bool:
    decision_id = doc.get("id")
    if isinstance(decision_id, str) and _DECISION_ID.fullmatch(decision_id):
        return True
    return isinstance(doc.get("choice"), str) and isinstance(doc.get("reason"), str)


def _write_zip(out: Path, manifest: dict, files: dict[str, bytes]) -> None:
    import zipfile

    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + f".{secrets.token_hex(4)}.tmp")
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", json.dumps(manifest, indent=1, sort_keys=True) + "\n")
            for name in sorted(files):
                archive.writestr(name, files[name])
        os.replace(tmp, out)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _read_verified(path: Path) -> tuple[dict[str, Any], dict[str, bytes]]:
    import zipfile

    if not path.is_file():
        raise BundleError(f"bundle not found: {path}")
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise BundleError(f"bundle is not a zip: {path}") from exc
    with archive:
        names = []
        seen: set[str] = set()
        for info in archive.infolist():
            if info.is_dir() or info.filename.endswith("/"):
                continue
            _check_arc(info.filename)
            if info.filename in seen:
                raise BundleError(f"duplicate bundle path: {info.filename}")
            seen.add(info.filename)
            names.append(info.filename)
        if "manifest.json" not in seen:
            raise BundleError("bundle has no manifest.json")
        try:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise BundleError("manifest.json is not JSON") from exc
        if not isinstance(manifest, dict) or manifest.get("format") != 1:
            raise BundleError("bundle manifest format is not 1")
        listed = manifest.get("files")
        if not isinstance(listed, dict) or not listed:
            raise BundleError("manifest has no checksums")
        extra = sorted(name for name in names if name != "manifest.json" and name not in listed)
        if extra:
            raise BundleError(f"bundle entry {extra[0]} has no checksum")
        missing = sorted(name for name in listed if name not in seen)
        if missing:
            raise BundleError(f"bundle entry {missing[0]} is missing")
        payloads: dict[str, bytes] = {}
        for name, expected in listed.items():
            if not isinstance(name, str) or not isinstance(expected, str) or not _SHA_RE.fullmatch(expected):
                raise BundleError(f"manifest checksum for {name} is not sha256")
            _check_arc(name)
            raw = archive.read(name)
            got = hashlib.sha256(raw).hexdigest()
            if got != expected:
                raise BundleError(f"checksum mismatch for {name}")
            payloads[name] = raw
    return manifest, payloads


def _check_arc(name: str) -> None:
    path = Path(name)
    if not name or path.is_absolute() or "\\" in name or ".." in path.parts:
        raise BundleError(f"bundle path is not allowed: {name}")


def _cas_payloads(payloads: dict[str, bytes]) -> dict[str, bytes]:
    found: dict[str, bytes] = {}
    for name, raw in payloads.items():
        match = _CAS_ARC.fullmatch(name)
        if match is None:
            continue
        prefix, digest = match.group(1), match.group(2)
        actual = hashlib.sha256(raw).hexdigest()
        if prefix != digest[:2] or actual != digest:
            raise BundleError(f"CAS object {digest} does not match its bytes")
        found[digest] = raw
    return found


def _safe_run_arc(name: str) -> bool:
    parts = name.split("/", 2)
    return len(parts) == 3 and parts[0] == "runs" and RUN_ID_RE.fullmatch(parts[1]) is not None and parts[2] != ""


def _fresh_run_id(taken: set[str]) -> str:
    while True:
        run_id = "r-" + secrets.token_hex(6)
        if run_id not in taken:
            taken.add(run_id)
            return run_id


def _rewrite_ids(raw: bytes, mapping: dict[str, str]) -> bytes:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BundleError("a run record is not UTF-8") from exc

    def replace(match: re.Match[str]) -> str:
        return mapping.get(match.group(0), match.group(0))

    rewritten = _RUN_ID_TEXT.sub(replace, text)
    try:
        json.loads(rewritten)
    except ValueError as exc:
        raise BundleError("rewriting run ids produced invalid JSON") from exc
    return rewritten.encode("utf-8")


def _refuse_clobber(planned: list[tuple[Path, bytes]]) -> None:
    for path, raw in planned:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise BundleError(f"destination already has {path} and it was left in place")
        if path.is_file() and path.read_bytes() != raw:
            raise BundleError(f"destination already has {path} and it differs; nothing was deleted")


def _refuse_cas_clobber(dest: Path, present: dict[str, bytes]) -> None:
    for digest, raw in present.items():
        path = _cas_file(dest, digest)
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise BundleError(f"destination CAS object {digest} was left in place")
        if path.is_file() and path.read_bytes() != raw:
            raise BundleError(f"destination CAS object {digest} differs; nothing was deleted")


def _write_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _require_run(runs: Path, run_id: str) -> Path:
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise BundleError(f"not a run id: {run_id}")
    path = runs / run_id
    if not path.is_dir() or not (path / "state.json").is_file():
        raise BundleError(f"run {run_id} is not in the store")
    return path


def _parse_resolution(body: Any) -> tuple[list[str], str, set[tuple[str, str]]]:
    if not isinstance(body, dict):
        raise BundleError("resolution must be a JSON object")
    kept = body.get("kept")
    if not isinstance(kept, list) or not kept:
        raise BundleError("resolution must name the candidate ids that are kept")
    clean: list[str] = []
    for cid in kept:
        if not isinstance(cid, str) or not _CANDIDATE_RE.fullmatch(cid):
            raise BundleError("resolution kept must be candidate ids")
        if cid not in clean:
            clean.append(cid)
    who = body.get("resolved_by")
    if not isinstance(who, str) or not who.strip() or len(who.strip()) > 80 or any(ch in who for ch in "\n\r"):
        raise BundleError("resolution must name who resolved it")
    raw = body.get("conflicts", [])
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise BundleError("resolution conflicts must be a list")
    named: set[tuple[str, str]] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise BundleError("each conflict must name a candidate_id and a metric")
        cid = item.get("candidate_id")
        metric = item.get("metric")
        if not isinstance(cid, str) or not _CANDIDATE_RE.fullmatch(cid):
            raise BundleError("each conflict must name a candidate_id and a metric")
        if not isinstance(metric, str) or not _METRIC_RE.fullmatch(metric):
            raise BundleError("each conflict must name a candidate_id and a metric")
        named.add((cid, metric))
    return clean, who.strip(), named


def _metrics(run_dir: Path) -> dict[tuple[str, str], Any]:
    found: dict[tuple[str, str], Any] = {}
    for path in _json_files(run_dir):
        try:
            node = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BundleError(f"run record is not JSON: {path.name}") from exc
        _walk_metrics(run_dir.name, node, found)
    return found


def _walk_metrics(run_id: str, node: Any, found: dict[tuple[str, str], Any]) -> None:
    if isinstance(node, dict):
        cid = node.get("candidate_id")
        metrics = node.get("metrics")
        if isinstance(cid, str) and _CANDIDATE_RE.fullmatch(cid) and isinstance(metrics, dict):
            for name, raw in metrics.items():
                if not isinstance(name, str) or not _METRIC_RE.fullmatch(name):
                    continue
                reading = read_metric(raw)
                if reading["state"] != "measured":
                    continue
                key = (cid, name)
                value = reading["value"]
                if key in found and found[key] != value:
                    raise BundleError(f"{run_id} reports more than one measured {name} for {cid}")
                found[key] = value
        for value in node.values():
            _walk_metrics(run_id, value, found)
    elif isinstance(node, list):
        for item in node:
            _walk_metrics(run_id, item, found)


def _metric_conflicts(left: dict[tuple[str, str], Any], right: dict[tuple[str, str], Any]) -> list[dict[str, Any]]:
    rows = []
    for key in sorted(set(left) & set(right)):
        if left[key] == right[key]:
            continue
        cid, metric = key
        rows.append({"candidate_id": cid, "metric": metric, "left_value": left[key], "right_value": right[key]})
    return rows


def _fresh_merge_id(runs: Path) -> str:
    directory = runs / "_merges"
    while True:
        merge_id = "m-" + secrets.token_hex(6)
        if _MERGE_ID.fullmatch(merge_id) and not (directory / f"{merge_id}.json").exists():
            return merge_id


def _write_json(path: Path, value: dict) -> None:
    _write_bytes(path, (json.dumps(value, indent=1) + "\n").encode("utf-8"))
