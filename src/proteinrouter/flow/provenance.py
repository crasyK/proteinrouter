"""What a finished step actually ran, kept beside the step in the run state.

A metric is measured, not_measured, or failed. A blank is not_measured. It is never stored as zero.
A structure and a confidence matrix are one sample only when they name the same sample rank.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any

METRIC_STATES = ("measured", "not_measured", "failed")
SETTING_KEYS = ("model", "diffusion_samples", "recycling_steps", "sampling_steps", "use_msa")
MAX_ARGS_BYTES = 4096
_RANK = re.compile(r"(?:model|pae|sample)_(\d+)\.[A-Za-z0-9]+$")


class PairingError(ValueError):
    """A structure and a confidence matrix were offered as one sample and their ranks disagree."""


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def read_metric(value: Any) -> dict[str, Any]:
    """A number is measured, including zero. None, a blank, and a non-finite number are not_measured."""
    if isinstance(value, dict) and value.get("state") in METRIC_STATES:
        if value["state"] != "measured":
            return {"state": value["state"], "value": None}
        value = value.get("value")
    if value is None or value == "":
        return {"state": "not_measured", "value": None}
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        return {"state": "not_measured", "value": None}
    return {"state": "measured", "value": value if isinstance(value, int) else float(value)}


def artifact_record(name: str, raw: bytes) -> dict[str, Any]:
    return {
        "name": name,
        "sha256": sha256_bytes(raw),
        "bytes": len(raw),
        "kind": _kind(name),
        "rank": _rank(name),
    }


def _kind(name: str) -> str:
    low = name.lower()
    if "pae" in low or low.endswith(".npz"):
        return "pae"
    if low.endswith((".cif", ".pdb", ".mmcif")) or low.startswith("model"):
        return "structure"
    return "other"


def _rank(name: str) -> int | None:
    match = _RANK.search(Path(name).name)
    return int(match.group(1)) if match else None


def _claimed_rank(data: dict, field: str) -> int | None:
    value = data.get(field)
    if not isinstance(value, str):
        return None
    return _rank(value)


def bind_samples(artifacts: list[dict[str, Any]], data: dict | None = None) -> list[dict[str, Any]]:
    """Pair structure files with confidence matrices by sample rank.

    One structure and one matrix, neither ranked, are sample 0. Several files are paired only
    where the ranks are written in the names. A matrix whose rank has no structure is refused,
    and so is an output that names a structure and a matrix of different ranks as one result.
    """
    data = data or {}
    structure_rank = _claimed_rank(data, "structure_file")
    pae_rank = _claimed_rank(data, "pae_file")
    if structure_rank is not None and pae_rank is not None and structure_rank != pae_rank:
        raise PairingError(
            f"structure sample {structure_rank} is named with confidence matrix sample {pae_rank}; "
            "a sample keeps its own structure and its own matrix"
        )
    structures = [a for a in artifacts if a.get("kind") == "structure"]
    matrices = [a for a in artifacts if a.get("kind") == "pae"]
    if not structures and not matrices:
        return []
    if (len(structures) > 1 or len(matrices) > 1) and any(a.get("rank") is None for a in structures + matrices):
        raise PairingError("several structures or matrices have no sample rank in the file name; they are not paired by list order")
    ranks = {a["rank"] for a in structures + matrices if a.get("rank") is not None}
    if not ranks:
        sample = {"rank": 0, "structure": _file_ref(structures[0]) if structures else {"state": "not_measured"}, "pae": _file_ref(matrices[0]) if matrices else {"state": "not_measured"}}
        if len(structures) > 1 or len(matrices) > 1:
            raise PairingError("several structures or matrices have no sample rank in the file name; they are not paired by list order")
        return [sample]
    by_structure = {a["rank"]: a for a in structures if a.get("rank") is not None}
    by_matrix = {a["rank"]: a for a in matrices if a.get("rank") is not None}
    missing = sorted(set(by_matrix) - set(by_structure))
    if missing:
        raise PairingError(f"confidence matrix sample {missing[0]} has no structure of the same rank")
    samples = []
    for rank in sorted(set(by_structure) | set(by_matrix)):
        samples.append({
            "rank": rank,
            "structure": _file_ref(by_structure[rank]) if rank in by_structure else {"state": "not_measured"},
            "pae": _file_ref(by_matrix[rank]) if rank in by_matrix else {"state": "not_measured"},
        })
    return samples


def _file_ref(artifact: dict[str, Any]) -> dict[str, Any]:
    return {"name": artifact["name"], "sha256": artifact["sha256"], "bytes": artifact["bytes"]}


def call_provenance(tool_name: str, tool_version: str, args: dict, data: dict, stored: dict, index: int | None) -> dict[str, Any]:
    body = canonical(args)
    record: dict[str, Any] = {
        "index": index,
        "tool": tool_name,
        "tool_version": tool_version,
        "resolved_args_sha256": sha256_bytes(body.encode("utf-8")),
        "job_id": data.get("job_id") if isinstance(data.get("job_id"), str) else None,
        "artifacts": stored["artifacts"],
        "samples": stored["samples"],
    }
    if len(body.encode("utf-8")) <= MAX_ARGS_BYTES:
        record["resolved_args"] = args
    else:
        record["resolved_args_omitted"] = True
    return record


def normal_sequence(sequence: str) -> str:
    return re.sub(r"\s+", "", sequence).upper()


def candidate_id(sequence: str) -> str:
    return "seq_" + sha256_bytes(normal_sequence(sequence).encode("utf-8"))[:16]


def labels_with_two_sequences(rows: list[dict[str, str]]) -> list[str]:
    """Display labels that point at more than one sequence. The same sequence may keep one label."""
    seen: dict[str, set[str]] = {}
    for row in rows:
        seen.setdefault(str(row.get("label", "")), set()).add(candidate_id(str(row.get("sequence", ""))))
    return sorted(label for label, ids in seen.items() if len(ids) > 1)


def panel_refusal(candidate_settings: dict | None, control_settings: dict | None) -> str | None:
    """None when an official panel may be written. Exploratory runs do not call this."""
    if not control_settings:
        return "an official panel needs controls scored with the same settings"
    left = candidate_settings or {}
    for key in SETTING_KEYS:
        if left.get(key) != control_settings.get(key):
            return f"controls have {key}={control_settings.get(key)!r} and the candidates were scored with {key}={left.get(key)!r}"
    return None


_FOLD_MARKERS = ("boltz", "fold_monomer", "fold_complex", "ipsae")
_BOLTZ_DEFAULTS = {"recycling_steps": 10, "diffusion_samples": 5, "sampling_steps": 50}
_RANGE = re.compile(r"(\d+)\s*-\s*(\d+)")
_PANEL_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_CANDIDATE_ID = re.compile(r"^seq_[0-9a-f]{16}$")
PANEL_ID_RE = re.compile(r"p-[0-9a-f]{12}")


class PanelRefused(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__(errors[0] if errors else "panel refused")
        self.errors = errors


def preflight_warnings(spec: dict) -> list[str]:
    """Warnings for a spec that is otherwise valid. They do not stop an exploratory run."""
    steps = [step for step in spec.get("steps") or [] if isinstance(step, dict)]
    warnings: list[str] = []
    crops = [step for step in steps if _is_crop(step)]
    folds = [step for step in steps if _is_fold(step)]
    if crops:
        crop_ids = {step.get("id") for step in crops if isinstance(step.get("id"), str)}
        if not folds or all(_uses_crop(step, crop_ids) for step in folds):
            names = ", ".join(str(step.get("id")) for step in crops)
            warnings.append(f"crop-only validation in {names} has no full-chain follow-up")
    for step in folds:
        args = step.get("args") if isinstance(step.get("args"), dict) else {}
        for key, default in _BOLTZ_DEFAULTS.items():
            value = args.get(key)
            if type(value) is int and value < default:
                warnings.append(f"step {step.get('id')} sets Boltz-2 {key} to {value}; the catalog default is {default}")
    for step in crops:
        args = step.get("args") if isinstance(step.get("args"), dict) else {}
        residues = args.get("residues")
        if isinstance(residues, str) and _range_skips(residues):
            warnings.append(f"step {step.get('id')} residue ranges are not contiguous; confirm the skip is not an unresolved gap")
    controls = [step for step in folds if _is_control(step)]
    others = [step for step in folds if step not in controls]
    if controls and others:
        candidate = _explicit_settings(others[0])
        control = _explicit_settings(controls[0])
        if candidate and control:
            reason = panel_refusal(candidate, control)
            if reason:
                warnings.append(f"step {others[0].get('id')} and step {controls[0].get('id')}: {reason}")
    return warnings


def prepare_panel(body: dict, author: str) -> dict[str, Any]:
    """Check an official-panel request. Raises PanelRefused. Does not write a file."""
    if not isinstance(body, dict):
        raise PanelRefused(["body must be a JSON object"])
    errors: list[str] = []
    unknown = sorted(set(body) - {"name", "candidate_settings", "control_settings", "candidates"})
    for key in unknown:
        errors.append(f"unknown field {key!r}")
    name = body.get("name")
    if not isinstance(name, str) or not _PANEL_NAME.fullmatch(name.strip()):
        errors.append("name must be a slug of lowercase letters, digits, underscore or dash")
        name = ""
    else:
        name = name.strip()
    candidate_settings = _panel_settings(body.get("candidate_settings"), "candidate_settings", errors)
    control_settings = _panel_settings(body.get("control_settings"), "control_settings", errors)
    candidates = _panel_candidates(body.get("candidates"), errors)
    if not errors:
        reason = panel_refusal(candidate_settings, control_settings)
        if reason:
            errors.append(reason)
    if errors:
        raise PanelRefused(errors)
    return {
        "name": name,
        "author": author or "anonymous",
        "official": True,
        "candidate_settings": candidate_settings,
        "control_settings": control_settings,
        "candidates": candidates,
    }


def _is_crop(step: dict) -> bool:
    return "crop" in _step_name(step)


def _is_fold(step: dict) -> bool:
    name = _step_name(step)
    return "crop" not in name and any(marker in name for marker in _FOLD_MARKERS)


def _step_name(step: dict) -> str:
    return str(step.get("tool") or step.get("capability") or "")


def _uses_crop(step: dict, crop_ids: set) -> bool:
    blob = json.dumps(step.get("args") or {}, default=str)
    return any(f"steps.{crop_id}" in blob for crop_id in crop_ids)


def _range_skips(residues: str) -> bool:
    ranges = sorted((int(start), int(end)) for start, end in _RANGE.findall(residues))
    return any(nxt > prev + 1 for (_, prev), (nxt, _) in zip(ranges, ranges[1:]))


def _is_control(step: dict) -> bool:
    return "control" in str(step.get("arm") or "") or "control" in str(step.get("id") or "")


def _explicit_settings(step: dict) -> dict[str, Any]:
    args = step.get("args") if isinstance(step.get("args"), dict) else {}
    return {key: args[key] for key in SETTING_KEYS if key in args}


def _panel_settings(value: Any, label: str, errors: list[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        errors.append(f"{label} must be an object")
        return {}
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


def _panel_candidates(value: Any, errors: list[str]) -> list[dict[str, str]]:
    if not isinstance(value, list) or not value:
        errors.append("candidates must name at least one candidate")
        return []
    if len(value) > 64:
        errors.append("candidates has more than 64 entries")
        return []
    out = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            errors.append(f"candidates[{index}] must be an object")
            continue
        cid = item.get("candidate_id")
        if not isinstance(cid, str) or not _CANDIDATE_ID.fullmatch(cid):
            errors.append(f"candidates[{index}].candidate_id must look like seq_ and 16 hex characters")
            continue
        if cid in seen:
            errors.append(f"candidates[{index}] repeats {cid}")
            continue
        seen.add(cid)
        row = {"candidate_id": cid}
        label = item.get("label")
        if label is not None:
            if not isinstance(label, str) or not label.strip() or len(label.strip()) > 80:
                errors.append(f"candidates[{index}].label must be short text")
                continue
            row["label"] = label.strip()
        out.append(row)
    return out
