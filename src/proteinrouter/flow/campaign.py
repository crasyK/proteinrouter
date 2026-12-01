"""Calibration sets, versioned panel snapshots, and the display-name alias table.

JSON under runs/campaigns and runs/_aliases is the record. An alias is stored for a
candidate_id, and the index join uses that id rather than the label.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any

from proteinrouter.flow.provenance import (
    SETTING_KEYS,
    candidate_id,
    normal_sequence,
    panel_refusal,
    read_metric,
)

_SLUG = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_CANDIDATE_ID = re.compile(r"^seq_[0-9a-f]{16}$")
_GATE_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_VERSION_TOKEN = re.compile(r"^v([1-9][0-9]*)$")
_VERSION_FILE = re.compile(r"^v([1-9][0-9]*)\.json$")
_OPS = {
    ">=": lambda left, right: left >= right,
    "<=": lambda left, right: left <= right,
    ">": lambda left, right: left > right,
    "<": lambda left, right: left < right,
    "==": lambda left, right: left == right,
}
_CONTROL_FIELDS = {"sequence", "candidate_id", "label", "expected"}
_GATE_FIELDS = {"name", "metric", "op", "threshold", "on_missing"}
_SELECT_FIELDS = {"calibration_set_id", "rule_version", "candidate_settings", "candidates"}
_ALIAS_FIELDS = {"sequence", "candidate_id", "namespace", "label"}
_CANDIDATE_FIELDS = {"sequence", "candidate_id", "metrics"}
_WRITE = threading.Lock()


class CampaignRefused(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__(errors[0] if errors else "campaign request refused")
        self.errors = errors


def create_calibration_set(root: Path, slug: str, body: dict, author: str) -> dict[str, Any]:
    """Store a named positive and negative control list and the settings they were scored with."""
    slug = _write_slug(slug, "campaign")
    if not isinstance(body, dict):
        raise CampaignRefused(["body must be a JSON object"])
    errors: list[str] = []
    for key in sorted(set(body) - {"id", "positives", "negatives", "settings"}):
        errors.append(f"unknown field {key!r}")
    set_id = body.get("id")
    if not isinstance(set_id, str) or not _SLUG.fullmatch(set_id):
        errors.append("id must be a slug of lowercase letters, digits, underscore or dash")
        set_id = ""
    if "positives" not in body:
        errors.append("positives is required")
        positives: list[dict[str, Any]] = []
    else:
        positives = _controls(body.get("positives"), "positives", errors)
    if "negatives" not in body:
        errors.append("negatives is required")
        negatives: list[dict[str, Any]] = []
    else:
        negatives = _controls(body.get("negatives"), "negatives", errors)
    if "settings" not in body:
        errors.append("settings is required")
        settings: dict[str, Any] = {}
    else:
        settings = _take_settings(body.get("settings"), "settings", errors)
    seen: set[str] = set()
    for row in positives + negatives:
        cid = row.get("candidate_id") or ""
        if not cid:
            continue
        if cid in seen:
            errors.append(f"candidate {cid} is listed twice")
        seen.add(cid)
    if "positives" in body and "negatives" in body and not positives and not negatives and not any(
        item.startswith("positives") or item.startswith("negatives") for item in errors
    ):
        errors.append("a calibration set needs a positive or a negative control")
    _refuse(errors)
    record = {
        "id": set_id,
        "campaign": slug,
        "positives": positives,
        "negatives": negatives,
        "settings": settings,
        "author": author,
        "created_at": _now(),
    }
    path = _campaign(root, slug) / "calibration_sets" / f"{set_id}.json"
    with _WRITE:
        if path.exists():
            raise CampaignRefused([f"calibration set {set_id} already exists"])
        _write_json(path, record)
    return record


def read_calibration_set(root: Path, slug: str, set_id: str) -> dict[str, Any]:
    slug = _read_slug(slug)
    set_id = _read_slug(set_id)
    path = _campaign(root, slug) / "calibration_sets" / f"{set_id}.json"
    record = _read_record(path, set_id)
    if record.get("id") != set_id:
        raise KeyError(set_id)
    return record


def create_rule(root: Path, slug: str, body: dict, author: str) -> dict[str, Any]:
    """Append the next gate-rule version. Versions are not rewritten."""
    slug = _write_slug(slug, "campaign")
    if not isinstance(body, dict):
        raise CampaignRefused(["body must be a JSON object"])
    errors: list[str] = []
    for key in sorted(set(body) - {"gates"}):
        errors.append(f"unknown field {key!r}")
    gates = _gates(body.get("gates"), errors)
    _refuse(errors)
    directory = _campaign(root, slug) / "rules"
    with _WRITE:
        version = _next_version(directory)
        record = {
            "version": version,
            "campaign": slug,
            "gates": gates,
            "author": author,
            "created_at": _now(),
        }
        _write_json(directory / f"v{version}.json", record)
    return record


def select_version(root: Path, slug: str, body: dict, author: str) -> dict[str, Any]:
    """Write the next immutable panel snapshot, or refuse when the cited controls do not match."""
    slug = _write_slug(slug, "campaign")
    if not isinstance(body, dict):
        raise CampaignRefused(["body must be a JSON object"])
    errors: list[str] = []
    for key in sorted(set(body) - _SELECT_FIELDS):
        errors.append(f"unknown field {key!r}")
    set_id = body.get("calibration_set_id")
    if "calibration_set_id" not in body or set_id in ("", None):
        errors.append("cited controls are missing")
        set_id = ""
    elif not isinstance(set_id, str) or not _SLUG.fullmatch(set_id):
        errors.append("calibration_set_id must be a slug")
        set_id = ""
    rule_version = body.get("rule_version")
    if type(rule_version) is not int or rule_version < 1:
        errors.append("rule_version must be an integer starting at 1")
        rule_version = 0
    if "candidate_settings" not in body:
        errors.append("candidate_settings is required")
        candidate_settings: dict[str, Any] = {}
    else:
        candidate_settings = _take_settings(body.get("candidate_settings"), "candidate_settings", errors)
    candidates = _pool(body.get("candidates"), errors)
    _refuse(errors)
    with _WRITE:
        calibration = _load_calibration(root, slug, str(set_id))
        reason = panel_refusal(candidate_settings, calibration.get("settings") if isinstance(calibration.get("settings"), dict) else None)
        if reason:
            raise CampaignRefused([reason])
        gates = _load_rule(root, slug, int(rule_version))
        kept, failed, passed = _evaluate(gates, candidates)
        directory = _campaign(root, slug) / "panels"
        version = _next_version(directory)
        previous = _previous_ids(directory, version)
        diff = _diff(previous, kept, failed, passed)
        record = {
            "version": version,
            "campaign": slug,
            "candidate_ids": kept,
            "calibration_set_id": set_id,
            "rule_version": rule_version,
            "candidate_settings": candidate_settings,
            "diff": diff,
            "author": author,
            "created_at": _now(),
        }
        _write_json(directory / f"v{version}.json", record)
    return record


def read_panel(root: Path, slug: str, version_token: str) -> dict[str, Any]:
    slug = _read_slug(slug)
    match = _VERSION_TOKEN.fullmatch(version_token) if isinstance(version_token, str) else None
    if not match:
        raise KeyError(version_token)
    version = int(match.group(1))
    path = _campaign(root, slug) / "panels" / f"v{version}.json"
    record = _read_record(path, version_token)
    if record.get("version") != version:
        raise KeyError(version_token)
    return record


def add_alias(root: Path, index: Any, body: dict, author: str) -> dict[str, Any]:
    """Attach a display label to a candidate_id. One label in a namespace names one sequence."""
    if not isinstance(body, dict):
        raise CampaignRefused(["body must be a JSON object"])
    errors: list[str] = []
    for key in sorted(set(body) - _ALIAS_FIELDS):
        errors.append(f"unknown field {key!r}")
    namespace, label = _alias_name(body, errors)
    cid, _sequence = _identity(body, "alias", errors)
    _refuse(errors)
    with _WRITE:
        owner = _alias_owner(root, namespace, label)
        indexed = _indexed_owner(index, namespace, label)
        if (owner is not None and owner != cid) or (indexed is not None and indexed != cid):
            raise CampaignRefused([f"label {label} in namespace {namespace} already names a different sequence"])
        path = Path(root) / "_aliases" / f"{cid}.json"
        record = _alias_record(path, cid)
        aliases = record["aliases"]
        if not any(item.get("namespace") == namespace and item.get("label") == label for item in aliases):
            aliases.append({"namespace": namespace, "label": label, "created_at": _now(), "author": author})
            _write_json(path, record)
        index.remember_alias(cid, namespace, label)
    return {"candidate_id": cid, "aliases": list(record["aliases"])}


def resolve_alias(root: Path, namespace: str, label: str) -> dict[str, Any]:
    """Return the canonical candidate_id and every alias stored for it."""
    namespace = namespace.strip() if isinstance(namespace, str) else ""
    label = label.strip() if isinstance(label, str) else ""
    if not _SLUG.fullmatch(namespace) or not _LABEL.fullmatch(label):
        raise KeyError((namespace, label))
    owner = _alias_owner(root, namespace, label)
    if owner is None:
        raise KeyError((namespace, label))
    record = _read_record(Path(root) / "_aliases" / f"{owner}.json", owner)
    if record.get("candidate_id") != owner:
        raise KeyError(owner)
    return {"candidate_id": owner, "aliases": list(record.get("aliases") or [])}


def list_campaigns(root: Path) -> list[str]:
    """Directory names under runs/campaigns. Hidden names and symlinks are skipped."""
    directory = Path(root) / "campaigns"
    if directory.is_symlink() or not directory.is_dir():
        return []
    names = []
    for path in directory.iterdir():
        if path.name.startswith(".") or path.is_symlink() or not path.is_dir():
            continue
        names.append(path.name)
    return sorted(names)


def list_calibration_sets(root: Path, slug: str) -> list[str]:
    """Json stems in the campaign's calibration set folder."""
    return _json_stems(_existing_campaign(root, slug) / "calibration_sets")


def list_rules(root: Path, slug: str) -> list[int]:
    """Integer rule versions from v<N>.json, ascending."""
    return _versions(_existing_campaign(root, slug) / "rules")


def list_panels(root: Path, slug: str) -> list[str]:
    """Panel version tokens from v<N>.json, ascending."""
    return [f"v{number}" for number in _versions(_existing_campaign(root, slug) / "panels")]


def list_aliases(root: Path, candidate_id: str | None = None) -> list[dict[str, str]]:
    """Display labels stored in runs/_aliases/seq_*.json. A candidate_id keeps only that id."""
    directory = Path(root) / "_aliases"
    if directory.is_symlink() or not directory.is_dir():
        return []
    wanted = candidate_id if isinstance(candidate_id, str) else None
    rows: list[dict[str, str]] = []
    for path in sorted(directory.glob("seq_*.json")):
        if path.name.startswith(".") or path.is_symlink() or not path.is_file():
            continue
        if not _CANDIDATE_ID.fullmatch(path.stem):
            continue
        if wanted is not None and path.stem != wanted:
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(record, dict) or record.get("candidate_id") != path.stem:
            continue
        aliases = record.get("aliases")
        if not isinstance(aliases, list):
            continue
        for alias in aliases:
            if not isinstance(alias, dict):
                continue
            namespace = alias.get("namespace")
            label = alias.get("label")
            if not isinstance(namespace, str) or not isinstance(label, str):
                continue
            rows.append({"candidate_id": path.stem, "namespace": namespace, "label": label})
    return rows


def _controls(value: Any, label: str, errors: list[str]) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        errors.append(f"{label} must be a list")
        return []
    if len(value) > 64:
        errors.append(f"{label} has more than 64 entries")
        return []
    out = []
    for index, item in enumerate(value):
        where = f"{label}[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where} must be an object")
            continue
        for key in sorted(set(item) - _CONTROL_FIELDS):
            errors.append(f"{where} has unknown field {key!r}")
        cid, sequence = _identity(item, where, errors)
        expected = item.get("expected")
        if not isinstance(expected, str) or not expected.strip() or len(expected.strip()) > 80:
            errors.append(f"{where}.expected must be short text")
            continue
        if not cid:
            continue
        row: dict[str, Any] = {"candidate_id": cid, "expected": expected.strip()}
        if sequence:
            row["sequence"] = sequence
        text = item.get("label")
        if text is not None:
            if not isinstance(text, str) or not _LABEL.fullmatch(text.strip()):
                errors.append(f"{where}.label must be short text")
                continue
            row["label"] = text.strip()
        out.append(row)
    return out


def _identity(item: dict, where: str, errors: list[str]) -> tuple[str, str]:
    sequence = item.get("sequence")
    given = item.get("candidate_id")
    if sequence is None and given is None:
        errors.append(f"{where} needs a sequence or a candidate_id")
        return "", ""
    normalized = ""
    if sequence is not None:
        if not isinstance(sequence, str):
            errors.append(f"{where}.sequence must be text")
        else:
            normalized = normal_sequence(sequence)
            if not normalized:
                errors.append(f"{where}.sequence is empty")
    cid = ""
    if given is not None:
        if not isinstance(given, str) or not _CANDIDATE_ID.fullmatch(given):
            errors.append(f"{where}.candidate_id must look like seq_ and 16 hex characters")
        else:
            cid = given
    if normalized:
        hashed = candidate_id(normalized)
        if cid and cid != hashed:
            errors.append(f"{where} sequence does not match {cid}")
            return "", ""
        cid = hashed
    return cid, normalized


def _take_settings(value: Any, label: str, errors: list[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        errors.append(f"{label} must be an object")
        return {}
    for key in sorted(set(value) - set(SETTING_KEYS)):
        errors.append(f"{label} has unknown field {key!r}")
    out: dict[str, Any] = {}
    for key in SETTING_KEYS:
        if key not in value:
            errors.append(f"{label} needs {key}")
            continue
        item = value[key]
        if key == "model":
            if not isinstance(item, str) or not item.strip():
                errors.append(f"{label}.{key} must be text")
            else:
                out[key] = item.strip()
        elif key == "use_msa":
            if not isinstance(item, bool):
                errors.append(f"{label}.{key} must be true or false")
            else:
                out[key] = item
        elif type(item) is int and item >= 0:
            out[key] = item
        else:
            errors.append(f"{label}.{key} must be an integer")
    return out


def _gates(value: Any, errors: list[str]) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        errors.append("gates must name at least one gate")
        return []
    if len(value) > 16:
        errors.append("gates has more than 16 entries")
        return []
    out = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        where = f"gates[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where} must be an object")
            continue
        for key in sorted(set(item) - _GATE_FIELDS):
            errors.append(f"{where} has unknown field {key!r}")
        name = item.get("name")
        if not isinstance(name, str) or not _GATE_NAME.fullmatch(name):
            errors.append(f"{where}.name must be a short name")
            name = ""
        elif name in seen:
            errors.append(f"{where} repeats {name}")
            name = ""
        else:
            seen.add(name)
        metric = item.get("metric")
        if not isinstance(metric, str) or not _GATE_NAME.fullmatch(metric):
            errors.append(f"{where}.metric must be a short name")
            metric = ""
        op = item.get("op")
        if op not in _OPS:
            errors.append(f"{where}.op must be one of >=, <=, >, <, ==")
            op = ""
        threshold = item.get("threshold")
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            errors.append(f"{where}.threshold must be a number")
            threshold = None
        on_missing = item.get("on_missing", "fail")
        if on_missing not in ("fail", "hold"):
            errors.append(f"{where}.on_missing must be hold or fail")
            on_missing = ""
        if name and metric and op and threshold is not None and on_missing:
            out.append({"name": name, "metric": metric, "op": op, "threshold": threshold, "on_missing": on_missing})
    return out


def _pool(value: Any, errors: list[str]) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        errors.append("candidates must name at least one candidate")
        return []
    if len(value) > 64:
        errors.append("candidates has more than 64 entries")
        return []
    out = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        where = f"candidates[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where} must be an object")
            continue
        for key in sorted(set(item) - _CANDIDATE_FIELDS):
            errors.append(f"{where} has unknown field {key!r}")
        cid, _sequence = _identity(item, where, errors)
        metrics = item.get("metrics")
        if not isinstance(metrics, dict):
            errors.append(f"{where}.metrics must be an object")
            continue
        if not cid:
            continue
        if cid in seen:
            errors.append(f"{where} repeats {cid}")
            continue
        seen.add(cid)
        out.append({"candidate_id": cid, "metrics": metrics})
    return out


def _passes(gate: dict[str, Any], metrics: dict) -> bool:
    """An unmeasured metric fails the gate unless on_missing is hold. A measured miss still fails."""
    reading = read_metric(metrics.get(gate["metric"]) if isinstance(metrics, dict) else None)
    if reading["state"] != "measured":
        return gate.get("on_missing", "fail") == "hold"
    return bool(_OPS[gate["op"]](float(reading["value"]), float(gate["threshold"])))


def _evaluate(gates: list[dict[str, Any]], candidates: list[dict[str, Any]]) -> tuple[list[str], dict[str, str], dict[str, str]]:
    """Ids that passed every gate, the first gate each failure hit, and the last gate each keeper passed."""
    kept: list[str] = []
    failed: dict[str, str] = {}
    passed: dict[str, str] = {}
    for cand in candidates:
        cid = cand["candidate_id"]
        cause: str | None = None
        last: str | None = None
        for gate in gates:
            if _passes(gate, cand["metrics"]):
                last = str(gate["name"])
            elif cause is None:
                cause = str(gate["name"])
        if cause is None:
            kept.append(cid)
            if last is not None:
                passed[cid] = last
        else:
            failed[cid] = cause
    return kept, failed, passed


def _diff(
    previous: list[str] | None,
    kept: list[str],
    failed: dict[str, str],
    passed: dict[str, str],
) -> dict[str, list[dict[str, str]]]:
    """The first snapshot has an empty diff. Later ones name the last gate passed, or the first gate failed."""
    if previous is None:
        return {"entered": [], "exited": []}
    kept_set = set(kept)
    entered = [{"candidate_id": cid, "gate": passed[cid]} for cid in kept if cid not in set(previous)]
    exited = []
    for cid in previous:
        if cid in kept_set:
            continue
        exited.append({"candidate_id": cid, "gate": failed[cid] if cid in failed else "not_in_pool"})
    return {"entered": entered, "exited": exited}


def _alias_name(body: dict, errors: list[str]) -> tuple[str, str]:
    namespace = body.get("namespace")
    if not isinstance(namespace, str) or not _SLUG.fullmatch(namespace.strip()):
        errors.append("namespace must be a slug of lowercase letters, digits, underscore or dash")
        namespace = ""
    else:
        namespace = namespace.strip()
    label = body.get("label")
    if not isinstance(label, str) or not _LABEL.fullmatch(label.strip()):
        errors.append("label must be short text")
        label = ""
    else:
        label = label.strip()
    return namespace, label


def _load_calibration(root: Path, slug: str, set_id: str) -> dict[str, Any]:
    path = _campaign(root, slug) / "calibration_sets" / f"{set_id}.json"
    if not path.is_file():
        raise CampaignRefused(["cited controls are missing"])
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise CampaignRefused(["cited controls are missing"]) from None
    if not isinstance(record, dict) or record.get("id") != set_id:
        raise CampaignRefused(["cited controls are missing"])
    return record


def _load_rule(root: Path, slug: str, version: int) -> list[dict[str, Any]]:
    path = _campaign(root, slug) / "rules" / f"v{version}.json"
    if not path.is_file():
        raise CampaignRefused([f"rule version {version} is not in this campaign"])
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise CampaignRefused([f"rule version {version} is not in this campaign"]) from None
    gates = record.get("gates") if isinstance(record, dict) else None
    if record.get("version") != version or not isinstance(gates, list) or not gates:
        raise CampaignRefused([f"rule version {version} is not in this campaign"])
    return gates


def _previous_ids(directory: Path, version: int) -> list[str] | None:
    if version == 1:
        return None
    path = directory / f"v{version - 1}.json"
    if not path.is_file():
        raise CampaignRefused([f"panel v{version - 1} is missing"])
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise CampaignRefused([f"panel v{version - 1} is unreadable"]) from None
    ids = record.get("candidate_ids") if isinstance(record, dict) else None
    if not isinstance(ids, list) or any(not isinstance(item, str) for item in ids):
        raise CampaignRefused([f"panel v{version - 1} is unreadable"])
    return ids


def _alias_owner(root: Path, namespace: str, label: str) -> str | None:
    directory = Path(root) / "_aliases"
    if not directory.is_dir():
        return None
    found: str | None = None
    for path in sorted(directory.glob("seq_*.json")):
        if not _CANDIDATE_ID.fullmatch(path.stem):
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("candidate_id") != path.stem:
            continue
        for alias in record.get("aliases") or []:
            if isinstance(alias, dict) and alias.get("namespace") == namespace and alias.get("label") == label:
                if found is not None and found != path.stem:
                    return found
                found = path.stem
    return found


def _alias_record(path: Path, cid: str) -> dict[str, Any]:
    if not path.is_file():
        return {"candidate_id": cid, "aliases": []}
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise CampaignRefused(["alias record is unreadable"]) from None
    if not isinstance(record, dict) or record.get("candidate_id") != cid or not isinstance(record.get("aliases"), list):
        raise CampaignRefused(["alias record is unreadable"])
    return record


def _indexed_owner(index: Any, namespace: str, label: str) -> str | None:
    if namespace == "" or label == "":
        return None
    return index.alias_candidate(namespace, label)


def _next_version(directory: Path) -> int:
    highest = 0
    if directory.is_dir():
        for path in directory.glob("v*.json"):
            match = _VERSION_FILE.fullmatch(path.name)
            if match:
                highest = max(highest, int(match.group(1)))
    return highest + 1


def _campaign(root: Path, slug: str) -> Path:
    return Path(root) / "campaigns" / slug


def _existing_campaign(root: Path, slug: str) -> Path:
    slug = _read_slug(slug)
    path = _campaign(root, slug)
    if path.is_symlink() or not path.is_dir():
        raise KeyError(slug)
    return path


def _json_stems(directory: Path) -> list[str]:
    if directory.is_symlink() or not directory.is_dir():
        return []
    stems = []
    for path in directory.iterdir():
        if path.name.startswith(".") or path.is_symlink() or not path.is_file():
            continue
        if path.suffix == ".json":
            stems.append(path.stem)
    return sorted(stems)


def _versions(directory: Path) -> list[int]:
    if directory.is_symlink() or not directory.is_dir():
        return []
    versions = []
    for path in directory.iterdir():
        if path.name.startswith(".") or path.is_symlink() or not path.is_file():
            continue
        match = _VERSION_FILE.fullmatch(path.name)
        if match:
            versions.append(int(match.group(1)))
    return sorted(versions)


def _read_slug(value: str) -> str:
    if not isinstance(value, str) or not _SLUG.fullmatch(value):
        raise KeyError(value)
    return value


def _write_slug(value: str, label: str) -> str:
    if not isinstance(value, str) or not _SLUG.fullmatch(value):
        raise CampaignRefused([f"{label} must be a slug of lowercase letters, digits, underscore or dash"])
    return value


def _read_record(path: Path, key: object) -> dict[str, Any]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise KeyError(key) from None
    if not isinstance(record, dict):
        raise KeyError(key)
    return record


def _refuse(errors: list[str]) -> None:
    if errors:
        raise CampaignRefused(errors)


def _now() -> str:
    from proteinrouter.flow.engine import now

    return now()


def _write_json(path: Path, value: Any) -> None:
    from proteinrouter.flow.engine import _write_json as write

    write(path, value)
