"""Citation-checked decision records. The JSON file is the source of truth."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

DECISION_ID_RE = re.compile(r"d-[0-9a-f]{12}")
PHASE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
HARNESS_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,31}$")
RUN_REF_RE = re.compile(r"^run:(r-[0-9a-f]{12})$")
STEP_REF_RE = re.compile(r"^step:(r-[0-9a-f]{12})/([a-z][a-z0-9_]{0,31})$")
CAND_REF_RE = re.compile(r"^cand:(seq_[0-9a-f]{16})$")
CAL_REF_RE = re.compile(r"^cal:(c-[0-9a-f]{12})$")

RULE_KINDS = {"campaign_decision", "provider_quirk"}
FIELDS = {"phase", "choice", "reason", "alternatives_skipped", "citations", "rule_kind", "ttl_days", "agent_harness"}
CITATION_FIELDS = {"ref", "contribution"}
SKIPPED_FIELDS = {"option", "why_skipped"}
TEXT_LIMIT = 400
REASON_LIMIT = 2000
MAX_CITATIONS = 16
MAX_SKIPPED = 16
QUIRK_TTL_MAX = 90

Scrub = Callable[[str], str]
RunStatus = Callable[[str], str]
StepStatus = Callable[[str, str], str]


class DecisionRejected(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__(errors[0] if errors else "decision refused")
        self.errors = errors


def cited_run(ref: str) -> str | None:
    """The run id a citation depends on, when the reference names one."""
    match = RUN_REF_RE.match(ref) or STEP_REF_RE.match(ref)
    return match.group(1) if match else None


def prepare(body: dict, author: str, run_status: RunStatus, step_status: StepStatus, scrub: Scrub) -> dict[str, Any]:
    """Check a decision body and return the fields to store. Raises DecisionRejected."""
    errors: list[str] = []
    if not isinstance(body, dict):
        raise DecisionRejected(["body must be a JSON object"])
    unknown = sorted(set(body) - FIELDS)
    if "author" in body:
        errors.append("author is recorded from the token, not the body")
        unknown = [key for key in unknown if key != "author"]
    for key in unknown:
        errors.append(f"unknown field {key!r}")

    phase, phase_error = _phrase(body.get("phase"), "phase", 64)
    if phase_error:
        errors.append(phase_error)
    elif not PHASE_RE.fullmatch(phase):
        errors.append("phase must be a short name of lowercase letters, digits and underscores")

    choice, choice_error = _phrase(body.get("choice"), "choice", TEXT_LIMIT)
    if choice_error:
        errors.append(choice_error)
    reason, reason_error = _phrase(body.get("reason"), "reason", REASON_LIMIT)
    if reason_error:
        errors.append(reason_error)

    harness = body.get("agent_harness")
    harness_text = None
    if harness is not None:
        harness_text, harness_error = _phrase(harness, "agent_harness", 32)
        if harness_error:
            errors.append(harness_error)
        elif not HARNESS_RE.fullmatch(harness_text):
            errors.append("agent_harness must be a short name")

    rule_kind = body.get("rule_kind", "campaign_decision")
    if rule_kind not in RULE_KINDS:
        errors.append("rule_kind must be campaign_decision or provider_quirk")
        rule_kind = "campaign_decision"
    ttl = body.get("ttl_days", None)
    if rule_kind == "provider_quirk":
        if type(ttl) is not int or not 1 <= ttl <= QUIRK_TTL_MAX:
            errors.append(f"a provider_quirk needs ttl_days between 1 and {QUIRK_TTL_MAX}")
            ttl = None
    elif ttl is not None:
        errors.append("ttl_days is only for a provider_quirk")
        ttl = None

    skipped, skipped_errors = _skipped(body.get("alternatives_skipped", []))
    errors.extend(skipped_errors)
    citations, citation_errors = _citations(body.get("citations"), run_status, step_status)
    errors.extend(citation_errors)
    if errors:
        raise DecisionRejected(errors)

    record = {
        "author": author or "anonymous",
        "phase": phase,
        "choice": scrub(choice),
        "reason": scrub(reason),
        "alternatives_skipped": [{"option": scrub(item["option"]), "why_skipped": scrub(item["why_skipped"])} for item in skipped],
        "citations": [{"ref": item["ref"], "contribution": scrub(item["contribution"])} for item in citations],
        "rule_kind": rule_kind,
        "ttl_days": ttl,
    }
    if harness_text is not None:
        record["agent_harness"] = harness_text
    return record


def check_reason(value: Any, scrub: Scrub) -> str:
    text, error = _phrase(value, "reason", TEXT_LIMIT)
    if error:
        raise ValueError(error)
    return scrub(text)


def iter_records(root: Path):
    directory = Path(root) / "_decisions"
    if not directory.is_dir():
        return
    for path in sorted(directory.glob("d-*.json")):
        if not DECISION_ID_RE.fullmatch(path.stem):
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("id") == path.stem:
            yield record


def _phrase(value: Any, label: str, limit: int) -> tuple[str, str | None]:
    if not isinstance(value, str):
        return "", f"{label} must be text"
    text = value.strip()
    if not text:
        return "", f"{label} must be text"
    if len(text) > limit:
        return "", f"{label} is longer than {limit} characters"
    return text, None


def _skipped(value: Any) -> tuple[list[dict[str, str]], list[str]]:
    if value is None:
        return [], []
    if not isinstance(value, list):
        return [], ["alternatives_skipped must be a list"]
    if len(value) > MAX_SKIPPED:
        return [], [f"alternatives_skipped has more than {MAX_SKIPPED} entries"]
    out = []
    errors = []
    for i, item in enumerate(value):
        if not isinstance(item, dict):
            errors.append(f"alternatives_skipped[{i}] must be an object with option and why_skipped")
            continue
        unknown = sorted(set(item) - SKIPPED_FIELDS)
        for key in unknown:
            errors.append(f"alternatives_skipped[{i}] has an unknown field {key!r}")
        option, option_error = _phrase(item.get("option"), f"alternatives_skipped[{i}].option", TEXT_LIMIT)
        why, why_error = _phrase(item.get("why_skipped"), f"alternatives_skipped[{i}].why_skipped", TEXT_LIMIT)
        if option_error:
            errors.append(option_error)
        if why_error:
            errors.append(why_error)
        if not option_error and not why_error:
            out.append({"option": option, "why_skipped": why})
    return out, errors


def _citations(value: Any, run_status: RunStatus, step_status: StepStatus) -> tuple[list[dict[str, str]], list[str]]:
    if not isinstance(value, list) or not value:
        return [], ["citations must name at least one record"]
    if len(value) > MAX_CITATIONS:
        return [], [f"citations has more than {MAX_CITATIONS} entries"]
    out = []
    errors = []
    for i, item in enumerate(value):
        label = f"citations[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{label} must be an object with ref and contribution")
            continue
        for key in sorted(set(item) - CITATION_FIELDS):
            errors.append(f"{label} has an unknown field {key!r}")
        ref = item.get("ref")
        contribution, contribution_error = _phrase(item.get("contribution"), f"{label}.contribution", TEXT_LIMIT)
        if contribution_error:
            errors.append("citations must include a contribution" if item.get("contribution") is None else contribution_error)
        if not isinstance(ref, str):
            errors.append(f"{label}.ref must be run:<id>, step:<id>/<step>, cand:<id>, or cal:<id>")
            continue
        problem = _ref_problem(ref, run_status, step_status)
        if problem:
            errors.append(f"{label} cites {ref}, {problem}")
            continue
        if not contribution_error:
            out.append({"ref": ref, "contribution": contribution})
    return out, errors


def _ref_problem(ref: str, run_status: RunStatus, step_status: StepStatus) -> str | None:
    run = RUN_REF_RE.match(ref)
    if run:
        return _status_problem(run_status(run.group(1)))
    step = STEP_REF_RE.match(ref)
    if step:
        return _status_problem(step_status(step.group(1), step.group(2)))
    if CAND_REF_RE.match(ref) or CAL_REF_RE.match(ref):
        return "which is not in the index"
    return "which is not a run, step, candidate, or calibration reference"


def _status_problem(status: str) -> str | None:
    if status == "ok":
        return None
    if status == "stale":
        return "which is marked stale"
    return "which is not in the index"
