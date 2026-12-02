"""Run spec: structure, validation, references, and the execution plan.

A spec is plain JSON. Validation never runs anything; it returns every problem
at once so a planner can fix a spec in one pass.

    {
      "spec_version": "0.1",
      "name": "short-slug",
      "inputs":  {"fasta": {"type": "fasta", "required": true}},
      "budget":  {"usd_max": 1.0},
      "steps": [
        {"id": "parse", "tool": "local.parse_fasta", "args": {"text": "${inputs.fasta}"}},
        {"id": "qc", "tool": "local.qc", "map_over": "${steps.parse.sequences}",
         "args": {"sequence": "${item}"}}
      ],
      "outputs": {"qc": "${steps.qc.items.*.ok}"}
    }

References: ${inputs.x}, ${steps.id.field}, ${item}, ${item.field}, ${index}, ${run.id}.
A value that is exactly one reference keeps its type; a reference inside a longer
string is turned into text. In a path, `*` collects that field from every list element.
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, fields
from typing import Any

from proteinrouter.flow import router
from proteinrouter.flow.catalog import PARAM_TYPES, Catalog, Param, Tool

SPEC_VERSION = "0.1"
MAX_STEPS = 50  # defaults; the live values come from Limits (env FLOW_MAX_STEPS, FLOW_MAX_MAP_ITEMS)
MAX_MAP_ITEMS = 200
MAX_OUTPUTS = 100
MAX_REF_PARTS = 16
MAX_INT = 2**63


@dataclass(frozen=True)
class Limits:
    """Every resource limit of the runner. Each field is overridable with env FLOW_<FIELD_NAME_UPPERCASE>."""

    max_steps: int = MAX_STEPS
    max_map_items: int = MAX_MAP_ITEMS
    max_spec_bytes: int = 256 * 1024  # the spec itself; inputs may be larger (up to max_body_bytes)
    max_json_depth: int = 24
    max_arg_bytes: int = 8 * 1024 * 1024  # one step's arguments after ${...} expansion
    max_calls_per_run: int = 500  # tool calls (a map item is one call)
    step_timeout_s: float = 3600.0
    max_step_timeout_s: float = 6 * 3600.0
    cancel_grace_s: float = 15.0  # how long a handler gets to notice cancel/timeout before it is abandoned
    max_run_bytes: int = 512 * 1024 * 1024
    max_artifact_bytes: int = 64 * 1024 * 1024
    max_step_data_bytes: int = 8 * 1024 * 1024
    max_kept_runs: int = 1000  # finished runs kept on disk; the oldest are deleted past this
    max_open_runs_per_token: int = 20  # queued + running + waiting_approval
    max_running_per_token: int = 2
    max_body_bytes: int = 2 * 1024 * 1024
    max_connections: int = 128
    header_timeout_s: float = 20.0  # time to send a full request head once its first byte arrived
    idle_timeout_s: float = 75.0  # keep-alive connection idle time
    body_timeout_s: float = 60.0  # time to send the whole request body
    max_sse: int = 40  # simultaneous Server-Sent-Event streams (429 beyond)
    events_ring: int = 5000  # events kept in memory for live streams
    events_max_bytes: int = 20 * 1024 * 1024  # size of events.jsonl before it rotates (3 rotated files kept)
    max_log_events_per_run: int = 20000  # log events one run may emit (the rest stay in run.log)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Limits":
        env = os.environ if env is None else env
        values: dict[str, Any] = {}
        for f in fields(cls):
            name = "FLOW_" + f.name.upper()
            raw = env.get(name)
            if raw is None or raw.strip() == "":
                continue
            try:
                value = float(raw) if f.type == "float" else int(raw)
            except ValueError:
                raise ValueError(f"{name} must be a number") from None
            if not 0 < value < math.inf:
                raise ValueError(f"{name} must be greater than 0")
            values[f.name] = value
        return cls(**values)


DEFAULT_LIMITS = Limits()
ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,63}$")
# `$` is excluded inside the braces so a string like "${" * 100000 is scanned in linear time
# (with `[^}]*` every `${` rescans to the end of the string: 240 KB took 100 s and froze the server).
REF_RE = re.compile(r"\$\{([^}$]*)\}")
FULL_REF_RE = re.compile(r"^\$\{([^}$]*)\}$")
KIND_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
ARM_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
# Run kinds are display-only labels the dashboard groups and filters by; unknown well-formed slugs are accepted with a warning.
KNOWN_KINDS: dict[str, str] = {
    "generation-cycle": "design binders, refold against the full target, screen",
    "validation": "score candidates against known binders: filters, calibration, co-fold controls",
    "generator-comparison": "two or more design generators run side by side from the same target, hotspots and refold, e.g. RFD4 and RFD3+ProteinMPNN",
    "metal-site": "arms with and without a metal or hotspots, to test metal-assisted binding",
}
STEP_KEYS = {"arm", "id", "tool", "capability", "route", "lane_args", "args", "needs", "map_over", "concurrency", "approval", "est_items", "on_error", "note", "timeout_s"}
TOP_KEYS = {"spec_version", "name", "kind", "description", "inputs", "budget", "steps", "outputs", "parent_run_id", "fork_intent", "branch"}
PARENT_RE = re.compile(r"^r-[0-9a-f]{12}$")
FORK_INTENT_RE = re.compile(r"^[a-z][a-z0-9_-]{1,64}$")
BRANCH_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
INPUT_TYPES = ("string", "integer", "number", "boolean", "json", "list", "fasta")

SPEC_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "proteinrouter run spec",
    "type": "object",
    "required": ["spec_version", "name", "steps"],
    "additionalProperties": False,
    "properties": {
        "spec_version": {"const": SPEC_VERSION},
        "name": {"type": "string", "pattern": NAME_RE.pattern},
        "kind": {
            "type": "string",
            "pattern": KIND_RE.pattern,
            "description": "optional run kind (display only: the dashboard groups runs by it); known kinds: " + "; ".join(f"{k} ({v})" for k, v in KNOWN_KINDS.items()),
            "examples": list(KNOWN_KINDS),
        },
        "description": {"type": "string"},
        "parent_run_id": {"type": "string", "pattern": PARENT_RE.pattern, "description": "run this one was forked from"},
        "fork_intent": {"type": "string", "pattern": FORK_INTENT_RE.pattern, "description": "why the fork exists, for example same_question_swap_model"},
        "branch": {"type": "string", "pattern": BRANCH_RE.pattern, "description": "branch slug for a fork; several branches may share one parent"},
        "inputs": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "required": ["type"],
                "additionalProperties": False,
                "properties": {
                    "type": {"enum": list(INPUT_TYPES)},
                    "required": {"type": "boolean"},
                    "default": {},
                    "description": {"type": "string"},
                },
            },
        },
        "budget": {"type": "object", "properties": {"usd_max": {"type": "number", "minimum": 0}}, "additionalProperties": False},
        "steps": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_STEPS,
            "items": {
                "type": "object",
                "required": ["id"],
                "oneOf": [{"required": ["tool"]}, {"required": ["capability"]}],  # exactly one of the two
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string", "pattern": ID_RE.pattern},
                    "arm": {"type": "string", "pattern": ARM_RE.pattern, "description": "optional parallel arm this step belongs to, e.g. rfd4 (display only: no effect on execution, order or caching; shared steps leave it out)"},
                    "tool": {"type": "string", "description": "a catalog tool, run exactly as named"},
                    "capability": {"type": "string", "description": "what to compute; the router picks the lane (see the capabilities table)"},
                    "route": {"type": "string", "pattern": "^(fast|pin:[A-Za-z0-9_.]+)$", "default": "fast", "description": "with capability: fast (default) or pin:<tool name>"},
                    "lane_args": {"type": "object", "additionalProperties": {"type": "object"}, "description": "with capability: extra arguments for one lane, {tool name: {arg: value}}"},
                    "args": {"type": "object"},
                    "needs": {"type": "array", "items": {"type": "string"}},
                    "map_over": {"type": ["string", "array"]},
                    "concurrency": {"type": "integer", "minimum": 1, "maximum": 4},
                    "approval": {"type": "boolean"},
                    "est_items": {"type": "integer", "minimum": 1, "maximum": MAX_MAP_ITEMS},
                    "on_error": {"enum": ["fail", "continue"]},
                    "note": {"type": "string"},
                    "timeout_s": {"type": "number", "exclusiveMinimum": 0},
                },
            },
        },
        "outputs": {"type": "object"},
    },
}


# ------------------------------------------------------------------ type checks


def check_type(value: Any, type_: str) -> str | None:
    """None if value fits the type, otherwise a short reason."""
    if type_ in ("string", "fasta", "structure"):
        return None if isinstance(value, str) and value != "" else "must be a non-empty string"
    if type_ == "integer":
        if isinstance(value, int) and not isinstance(value, bool):
            return None if abs(value) < MAX_INT else "is out of range"
        return "must be an integer"
    if type_ == "number":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return None if isinstance(value, int) and abs(value) < MAX_INT or isinstance(value, float) and math.isfinite(value) else "is out of range"
        return "must be a number"
    if type_ == "boolean":
        return None if isinstance(value, bool) else "must be true or false"
    if type_ == "list":
        return None if isinstance(value, list) and value else "must be a non-empty list"
    if type_ == "json":
        return None if isinstance(value, (dict, list)) and value else "must be a non-empty object or list"
    return f"unknown type {type_}"


def check_param(value: Any, param: Param) -> str | None:
    reason = check_type(value, param.type)
    if reason:
        return reason
    if param.choices and value not in param.choices:
        return f"must be one of {list(param.choices)}"
    if param.maximum is not None and isinstance(value, (int, float)) and value > param.maximum:
        return f"must be at most {param.maximum:g}"
    return None


# ------------------------------------------------------------------- references


def refs_in(value: Any) -> list[str]:
    """Every ${...} body inside a JSON value."""
    if isinstance(value, str):
        return [m.strip() for m in REF_RE.findall(value)]
    if isinstance(value, list):
        return [r for v in value for r in refs_in(v)]
    if isinstance(value, dict):
        return [r for v in value.values() for r in refs_in(v)]
    return []


def _walk(value: Any, parts: list[str]) -> Any:
    if not parts:
        return value
    head, rest = parts[0], parts[1:]
    if head == "*":
        if not isinstance(value, list):
            raise KeyError("`*` needs a list")
        out = []
        for element in value:
            try:
                out.append(_walk(element, rest))
            except KeyError:
                continue  # a failed item (on_error: continue) has no such field
        return out
    if isinstance(value, dict):
        if head not in value:
            raise KeyError(head)
        return _walk(value[head], rest)
    if isinstance(value, list):
        if not (head.isascii() and head.isdigit()):
            raise KeyError(head)
        try:
            return _walk(value[int(head)], rest)
        except IndexError:
            raise KeyError(head) from None
    raise KeyError(head)


class RefTooLarge(KeyError):
    """${...} expansion produced more bytes than the runner allows for one step's arguments."""


def _est_bytes(value: Any, cap: int) -> int:
    """Rough JSON size of value, stopping once it passes cap."""
    total, stack = 0, [value]
    while stack and total <= cap:
        v = stack.pop()
        if isinstance(v, str):
            total += len(v) + 2
        elif isinstance(v, list):
            total += 2 + len(v)
            stack.extend(v)
        elif isinstance(v, dict):
            total += 2 + 4 * len(v)
            stack.extend(v.keys())
            stack.extend(v.values())
        else:
            total += 8
    return total


def resolve(value: Any, scope: dict[str, Any], max_bytes: int | None = None) -> Any:
    """Replace ${...} in a JSON value using scope = {inputs, steps, item, index, run}.

    Substituted text is never scanned again, so data can contain `${...}` safely.
    With max_bytes, raises RefTooLarge when the expansions add up to more than that.
    """
    left = [max_bytes if max_bytes is not None else -1]

    def charge(n: int) -> None:
        if left[0] >= 0:
            left[0] -= n
            if left[0] < 0:
                raise RefTooLarge(f"references expand to more than {max_bytes} bytes")

    def go(v: Any) -> Any:
        if isinstance(v, str):
            full = FULL_REF_RE.match(v.strip())
            if full:
                got = _lookup(full.group(1).strip(), scope)
                if left[0] >= 0:
                    charge(_est_bytes(got, left[0] + 1))
                return got

            def sub(m: re.Match) -> str:
                got = _lookup(m.group(1).strip(), scope)
                text = got if isinstance(got, str) else json.dumps(got)
                charge(len(text))
                return text

            return REF_RE.sub(sub, v)
        if isinstance(v, list):
            return [go(x) for x in v]
        if isinstance(v, dict):
            return {k: go(x) for k, x in v.items()}
        return v

    return go(value)


def _lookup(path: str, scope: dict[str, Any]) -> Any:
    parts = path.split(".")
    if len(parts) > MAX_REF_PARTS:
        raise KeyError("reference path is too long")
    if parts[0] not in scope:
        raise KeyError(f"unknown reference root in ${{{path}}}")
    try:
        return _walk(scope[parts[0]], parts[1:])
    except KeyError as exc:
        raise KeyError(f"reference ${{{path}}} has no value ({exc.args[0]})") from None


# ------------------------------------------------------------------- validation


def shape_errors(value: Any, limits: Limits = DEFAULT_LIMITS, label: str = "body") -> list[str]:
    """Problems that make a parsed JSON value unsafe to walk: depth, size, NUL, lone surrogates, non-finite numbers.

    Iterative, so a hostile document cannot hit the recursion limit.
    """
    errors: list[str] = []
    stack: list[tuple[Any, int]] = [(value, 1)]
    nodes = 0
    while stack:
        v, depth = stack.pop()
        nodes += 1
        if nodes > 500_000:
            return [f"{label} has too many values"]
        if depth > limits.max_json_depth:
            return [f"{label} is nested more than {limits.max_json_depth} levels deep"]
        if isinstance(v, str):
            if len(v) > limits.max_body_bytes:
                return [f"{label} contains a string longer than {limits.max_body_bytes} characters"]
            if "\x00" in v:
                errors.append(f"{label} contains a NUL character")
            else:
                try:
                    v.encode("utf-8")
                except UnicodeEncodeError:
                    errors.append(f"{label} contains an unpaired surrogate")
        elif isinstance(v, bool) or v is None:
            pass
        elif isinstance(v, int):
            if abs(v) >= MAX_INT:
                errors.append(f"{label} contains an integer beyond +-2^63")
        elif isinstance(v, float):
            if not math.isfinite(v):
                errors.append(f"{label} contains NaN or Infinity")
        elif isinstance(v, list):
            stack.extend((x, depth + 1) for x in v)
        elif isinstance(v, dict):
            for k, x in v.items():
                if not isinstance(k, str) or len(k) > 256 or "\x00" in k:
                    errors.append(f"{label} has a bad key")
                    continue
                stack.append((x, depth + 1))
        else:
            errors.append(f"{label} contains a {type(v).__name__}")
        if len(errors) >= 5:
            break
    return errors[:5]


def validate(spec: Any, catalog: Catalog, inputs: dict[str, Any] | None = None, max_run_usd: float = 5.0, limits: Limits | None = None) -> dict[str, Any]:
    """Return {ok, errors, warnings, plan}. Never raises on a bad spec."""
    lim = limits or DEFAULT_LIMITS
    errors: list[str] = []
    warnings: list[str] = []
    plan: dict[str, Any] = {"order": [], "est_cost_usd": 0.0, "steps": []}

    def fail(msg: str) -> None:
        errors.append(msg)

    def early() -> dict[str, Any]:
        return {"ok": False, "errors": errors, "warnings": warnings, "plan": plan}

    if not isinstance(spec, dict):
        return {"ok": False, "errors": ["spec must be a JSON object"], "warnings": [], "plan": plan}
    errors.extend(shape_errors(spec, lim, "spec"))
    if inputs is not None and not isinstance(inputs, dict):
        fail("inputs must be a JSON object")
    elif inputs:
        errors.extend(shape_errors(inputs, lim, "inputs"))
    if errors:
        return early()
    try:
        spec_bytes = len(json.dumps(spec, separators=(",", ":")))
    except (TypeError, ValueError):
        spec_bytes = 0
        fail("spec is not plain JSON")
    if spec_bytes > lim.max_spec_bytes:
        fail(f"spec is {spec_bytes} bytes, the limit is {lim.max_spec_bytes} (put large data in inputs)")
    if isinstance(spec.get("steps"), list) and len(spec["steps"]) > lim.max_steps:
        fail(f"at most {lim.max_steps} steps")
    if errors:
        return early()
    for key in sorted(set(spec) - TOP_KEYS):
        fail(f"unknown top-level key `{key}`")
    if spec.get("spec_version") != SPEC_VERSION:
        fail(f"spec_version must be \"{SPEC_VERSION}\"")
    name = spec.get("name")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        fail("name must be a short string of letters, digits, space, dot, dash, underscore")

    if "kind" in spec:
        kind = spec["kind"]
        if not isinstance(kind, str) or not KIND_RE.fullmatch(kind):
            fail("kind must be a slug string: lowercase letters, digits, dash, 2-40 characters, starting with a letter (e.g. generation-cycle)")
        elif kind not in KNOWN_KINDS:
            warnings.append(f"kind '{kind}' is not one of the known kinds ({', '.join(KNOWN_KINDS)}); the dashboard uses its generic view")

    if "parent_run_id" in spec and (not isinstance(spec["parent_run_id"], str) or not PARENT_RE.fullmatch(spec["parent_run_id"])):
        fail("parent_run_id must be a run id such as r-0123456789ab")
    if "fork_intent" in spec and (not isinstance(spec["fork_intent"], str) or not FORK_INTENT_RE.fullmatch(spec["fork_intent"])):
        fail("fork_intent must be a slug of lowercase letters, digits, underscore or dash, 1 to 64 characters")
    if "branch" in spec and (not isinstance(spec["branch"], str) or not BRANCH_RE.fullmatch(spec["branch"])):
        fail("branch must be a slug of lowercase letters, digits, underscore or dash, 1 to 64 characters")

    spec_inputs = spec.get("inputs", {})
    if not isinstance(spec_inputs, dict):
        fail("inputs must be an object")
        spec_inputs = {}
    for iname, idef in spec_inputs.items():
        if not ID_RE.fullmatch(iname):
            fail(f"input name `{iname}` must be lowercase letters, digits, underscore")
        if not isinstance(idef, dict) or idef.get("type") not in INPUT_TYPES:
            fail(f"input `{iname}` needs a type from {list(INPUT_TYPES)}")
        elif "required" in idef and not isinstance(idef["required"], bool):
            fail(f"input `{iname}`: required must be true or false")

    budget = spec.get("budget", {})
    usd_max = budget.get("usd_max", 1.0) if isinstance(budget, dict) else None
    if not isinstance(usd_max, (int, float)) or isinstance(usd_max, bool) or not 0 <= usd_max < math.inf:
        fail("budget.usd_max must be a number >= 0")
        usd_max = 0.0
    if usd_max > max_run_usd:
        fail(f"budget.usd_max {usd_max:g} is over this server's per-run cap of {max_run_usd:g}")

    steps = spec.get("steps")
    if not isinstance(steps, list) or not steps:
        fail("steps must be a non-empty list")
        return {"ok": False, "errors": errors, "warnings": warnings, "plan": plan}

    ids: list[str] = []
    for i, step in enumerate(steps):
        sid = step.get("id") if isinstance(step, dict) else None
        if not isinstance(sid, str) or not ID_RE.fullmatch(sid):
            fail(f"step {i}: id must be lowercase letters, digits, underscore, starting with a letter")
        elif sid in ids:
            fail(f"step id `{sid}` is used twice")
        else:
            ids.append(sid)
    by_id = {s["id"]: s for s in steps if isinstance(s, dict) and s.get("id") in ids}

    deps: dict[str, set[str]] = {}
    cost = 0.0
    calls = 0
    for step in steps:
        if not isinstance(step, dict) or step.get("id") not in by_id:
            continue
        sid = step["id"]
        where = f"step `{sid}`"
        for key in sorted(set(step) - STEP_KEYS):
            fail(f"{where}: unknown key `{key}`")
        if "arm" in step and (not isinstance(step["arm"], str) or not ARM_RE.fullmatch(step["arm"])):
            fail(f"{where}: arm must be a slug string: lowercase letters, digits, underscore, dash, 1-32 characters, starting with a letter (e.g. rfd4)")
        rplan: router.RoutePlan | None = None
        tool = None
        if "tool" in step and "capability" in step:
            fail(f"{where}: give exactly one of `tool` and `capability`, not both")
        elif "capability" in step:
            rplan, route_errors = router.plan_for(step, catalog)
            for msg in route_errors:
                fail(f"{where}: {msg}")
        elif "tool" not in step:
            fail(f"{where}: give `tool` (a catalog tool) or `capability` (what to compute)")
        else:
            tool = catalog.get(step["tool"]) if isinstance(step.get("tool"), str) else None
            if "route" in step or "lane_args" in step:
                fail(f"{where}: `route` and `lane_args` only go with `capability`")
            if tool is None:
                fail(f"{where}: unknown tool `{step.get('tool')}`. Use only tools from the catalog")
            elif not tool.runnable:
                fail(f"{where}: tool `{tool.name}` is {tool.status}" + (f" ({tool.note})" if tool.note else ""))
            elif tool.status == "untested":
                warnings.append(f"{where}: `{tool.name}` has never run on a real input")

        args = step.get("args", {})
        if not isinstance(args, dict):
            fail(f"{where}: args must be an object")
            args = {}
        is_map = "map_over" in step
        found_refs = refs_in(args) + refs_in(step.get("map_over", ""))
        step_deps: set[str] = set()
        needs = step.get("needs", [])
        if not isinstance(needs, list) or not all(isinstance(n, str) for n in needs):
            fail(f"{where}: needs must be a list of step ids")
            needs = []
        for need in needs:
            if need not in by_id:
                fail(f"{where}: needs unknown step `{need}`")
            else:
                step_deps.add(need)

        map_refs = refs_in(step.get("map_over", ""))
        for ref in found_refs:
            parts = ref.split(".")
            root = parts[0]
            if len(parts) > MAX_REF_PARTS:
                fail(f"{where}: ${{{ref[:40]}...}} has more than {MAX_REF_PARTS} parts")
                continue
            if root == "inputs":
                if len(parts) < 2 or parts[1] not in spec_inputs:
                    fail(f"{where}: ${{{ref}}} names an input the spec does not declare")
            elif root == "steps":
                if len(parts) < 3 or parts[1] not in by_id:
                    fail(f"{where}: ${{{ref}}} must look like steps.<id>.<field> with an existing step")
                    continue
                if parts[1] == sid:
                    fail(f"{where}: references itself")
                    continue
                step_deps.add(parts[1])
                _check_field(by_id[parts[1]], parts[2:], catalog, fail, where, ref)
            elif root in ("item", "index"):
                if not is_map:
                    fail(f"{where}: ${{{ref}}} is only available in a step with map_over")
                elif ref in map_refs:
                    fail(f"{where}: map_over cannot use ${{{root}}}")
            elif root == "run":
                if parts[1:] != ["id"]:
                    fail(f"{where}: only ${{run.id}} is available from run")
            else:
                fail(f"{where}: ${{{ref}}} must start with inputs, steps, item, index or run")

        if is_map:
            mo = step["map_over"]
            if isinstance(mo, list):
                if not mo or len(mo) > lim.max_map_items:
                    fail(f"{where}: map_over list must have 1 to {lim.max_map_items} items")
            elif not (isinstance(mo, str) and FULL_REF_RE.match(mo.strip())):
                fail(f"{where}: map_over must be one ${{...}} reference or a literal list")

        if tool is not None and tool.runnable:
            known = {p.name for p in tool.params}
            for key in sorted(set(args) - known):
                fail(f"{where}: `{tool.name}` has no argument `{key}`. It takes {sorted(known)}")
            for p in tool.params:
                if p.name not in args:
                    if p.required:
                        fail(f"{where}: missing required argument `{p.name}`")
                    continue
                if not refs_in(args[p.name]):
                    reason = check_param(args[p.name], p)
                    if reason:
                        fail(f"{where}: argument `{p.name}` {reason}")
            n = _item_count(step) if is_map else 1
            if is_map and n is None:
                n = step.get("est_items")
                if not (isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= lim.max_map_items):
                    n = None  # an invalid est_items is reported below
                if n is None:
                    if tool.cost_usd > 0:
                        warnings.append(f"{where}: map_over size unknown; add est_items so the cost estimate is right (assuming 1)")
                    n = 1
            cost += tool.cost_usd * n
            calls += n
            if tool.gate:
                reason = gate_reason(tool.gate)
                if reason:
                    warnings.append(f"{where}: gate `{tool.gate}` is not satisfied now: {reason}")
        if rplan is not None:
            cap = rplan.capability
            args_ok = _check_capability_args(step, cap, args, rplan, catalog, fail, where)
            n = _item_count(step) if is_map else 1
            if is_map and n is None:
                n = step.get("est_items")
                if not (isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= lim.max_map_items):
                    n = None
                if n is None:
                    first_cost = catalog.get(rplan.lanes[0].tool).cost_usd
                    if first_cost > 0:
                        warnings.append(f"{where}: map_over size unknown; add est_items so the cost estimate is right (assuming 1)")
                    n = 1
            first = catalog.get(rplan.lanes[0].tool)
            cost += first.cost_usd * n  # the lane tried first; later lanes are charged only if they are really attempted
            calls += n
            pricey = [ln.tool for ln in rplan.lanes[1:] if (catalog.get(ln.tool).cost_usd or 0) > 0]
            if pricey:
                warnings.append(f"{where}: failover lane(s) {pricey} cost money; they run only if they fit budget.usd_max")
            if args_ok:
                dead = [ln.tool for ln in rplan.lanes if ln.tool in catalog.known_dead]
                if dead and rplan.mode == "pin":
                    warnings.append(f"{where}: pinned lane `{dead[0]}` is on the known-dead list")
        for key, hi in (("concurrency", 4), ("est_items", lim.max_map_items)):
            if key in step and (not isinstance(step[key], int) or isinstance(step[key], bool) or not 1 <= step[key] <= hi):
                fail(f"{where}: {key} must be an integer from 1 to {hi}")
        if "timeout_s" in step:
            t = step["timeout_s"]
            if not isinstance(t, (int, float)) or isinstance(t, bool) or not 0 < t <= lim.max_step_timeout_s:
                fail(f"{where}: timeout_s must be a number from 0 to {lim.max_step_timeout_s:g}")
        if "approval" in step and not isinstance(step["approval"], bool):
            fail(f"{where}: approval must be true or false")
        if step.get("on_error", "fail") not in ("fail", "continue"):
            fail(f"{where}: on_error must be fail or continue")
        if "on_error" in step and step["on_error"] == "continue" and not is_map:
            fail(f"{where}: on_error continue only makes sense with map_over")
        deps[sid] = step_deps

    order = _toposort(ids, deps)
    if order is None:
        fail("steps depend on each other in a cycle")
        order = []
    if cost > usd_max + 1e-9:
        fail(f"estimated cost ${cost:.2f} is over budget.usd_max ${usd_max:g}")
    if calls > lim.max_calls_per_run:
        fail(f"the spec makes about {calls} tool calls, the limit is {lim.max_calls_per_run} per run")

    outputs = spec.get("outputs", {})
    if not isinstance(outputs, dict):
        fail("outputs must be an object")
        outputs = {}
    elif len(outputs) > MAX_OUTPUTS:
        fail(f"at most {MAX_OUTPUTS} outputs")
        outputs = {}
    else:
        for oname, oval in outputs.items():
            for ref in refs_in(oval):
                parts = ref.split(".")
                if len(parts) > MAX_REF_PARTS:
                    fail(f"output `{oname}`: reference has more than {MAX_REF_PARTS} parts")
                elif parts[0] == "steps":
                    if len(parts) < 3 or parts[1] not in by_id:
                        fail(f"output `{oname}`: ${{{ref}}} must name an existing step and field")
                    else:
                        _check_field(by_id[parts[1]], parts[2:], catalog, fail, f"output `{oname}`", ref)
                elif parts[0] == "inputs":
                    if len(parts) < 2 or parts[1] not in spec_inputs:
                        fail(f"output `{oname}`: ${{{ref}}} names an undeclared input")
                else:
                    fail(f"output `{oname}`: only inputs and steps references work here")

    if isinstance(inputs, dict):
        _, input_errors = resolve_inputs({k: v for k, v in spec_inputs.items() if isinstance(v, dict)}, inputs)
        errors.extend(input_errors)

    if not errors:
        from proteinrouter.flow.provenance import preflight_warnings

        warnings.extend(preflight_warnings(spec))
    plan = {
        "order": order,
        "est_cost_usd": round(cost, 4),
        "budget_usd": usd_max,
        "steps": [
            _plan_entry(sid, by_id[sid], catalog, deps)
            for sid in order
        ],
    }
    return {"ok": not errors, "errors": errors, "warnings": warnings, "plan": plan}


def _plan_entry(sid: str, step: dict, catalog: Catalog, deps: dict[str, set[str]]) -> dict[str, Any]:
    entry = {
        "id": sid,
        "tool": step.get("tool"),
        "map": "map_over" in step,
        "approval": bool(step.get("approval")) or bool(getattr(catalog.get(step["tool"]) if isinstance(step.get("tool"), str) else None, "requires_approval", False)),
        "needs": sorted(deps.get(sid, ())),
    }
    if "capability" in step:
        rplan, _ = router.plan_for(step, catalog)
        entry.update(capability=step["capability"], route=step.get("route", "fast"), lanes=[ln.tool for ln in rplan.lanes] if rplan else [])
    return entry


def _check_capability_args(step: dict, cap, args: dict, rplan: "router.RoutePlan", catalog: Catalog, fail, where: str) -> bool:
    """Argument names, types and lane_args of a capability step. True if nothing was reported."""
    bad = False

    def report(msg: str) -> None:
        nonlocal bad
        bad = True
        fail(f"{where}: {msg}")

    known = {p.name for p in cap.params}
    for key in sorted(set(args) - known):
        report(f"capability `{cap.name}` has no argument `{key}`. It takes {sorted(known)}")
    for p in cap.params:
        if p.name not in args:
            if p.required:
                report(f"missing required argument `{p.name}`")
            continue
        if not refs_in(args[p.name]):
            reason = check_param(args[p.name], p)
            if reason:
                report(f"argument `{p.name}` {reason}")
    extras = step.get("lane_args", {})
    if not isinstance(extras, dict):
        report("lane_args must be an object like {\"nvidia.boltz2\": {\"ligands\": [...]}}")
        return False
    for lane_name, lane_extra in extras.items():
        lane = cap.lane(lane_name) if isinstance(lane_name, str) else None
        if lane is None:
            report(f"lane_args names `{str(lane_name)[:60]}`, which is not a lane of `{cap.name}`. Lanes: {[ln.tool for ln in cap.lanes]}")
            continue
        if not isinstance(lane_extra, dict):
            report(f"lane_args.{lane_name} must be an object")
            continue
        tool = catalog.get(lane.tool)
        if tool is None:
            continue
        for key, value in lane_extra.items():
            param = tool.param(key)
            if param is None:
                report(f"lane_args.{lane_name} has no argument `{key}`. `{tool.name}` takes {sorted(p.name for p in tool.params)}")
            elif not refs_in(value):
                reason = check_param(value, param)
                if reason:
                    report(f"lane_args.{lane_name}: argument `{key}` {reason}")
    return not bad


def gate_reason(name: str) -> str | None:
    from proteinrouter.flow.catalog import GATES

    fn = GATES.get(name)
    return fn() if fn else f"unknown gate {name}"


def _item_count(step: dict) -> int | None:
    mo = step.get("map_over")
    return len(mo) if isinstance(mo, list) else None


def _check_field(target: dict, rest: list[str], catalog: Catalog, fail, where: str, ref: str) -> None:
    """Check the first field after steps.<id> against the target tool's declared returns."""
    if "capability" in target:  # a routed step: only the capability's common fields (and its route record) are guaranteed
        cap = catalog.routes.get(target["capability"]) if isinstance(target.get("capability"), str) else None
        if cap is None:
            return
        returns = {**cap.returns, "route": "provenance of the routed step"}
        name = f"capability `{cap.name}`"
    else:
        tool = catalog.get(target["tool"]) if isinstance(target.get("tool"), str) else None
        if tool is None or not tool.returns:
            return
        returns, name = tool.returns, f"`{tool.name}`"
    head = rest[0]
    if "map_over" in target:
        if head == "count":
            return
        if head != "items":
            fail(f"{where}: ${{{ref}}}: `{target['id']}` is a map step; use steps.{target['id']}.items.*.<field> or .count")
            return
        if len(rest) >= 3 and rest[2] not in returns:
            fail(f"{where}: ${{{ref}}}: {name} returns {sorted(returns)}, not `{rest[2]}`")
        return
    if head not in returns:
        fail(f"{where}: ${{{ref}}}: {name} returns {sorted(returns)}, not `{head}`")


def _toposort(ids: list[str], deps: dict[str, set[str]]) -> list[str] | None:
    remaining = {i: set(deps.get(i, ())) for i in ids}
    order: list[str] = []
    while remaining:
        ready = [i for i in ids if i in remaining and not (remaining[i] - set(order))]
        if not ready:
            return None
        order.append(ready[0])
        del remaining[ready[0]]
    return order


def resolve_inputs(declared: dict[str, Any], provided: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Apply defaults, check required and types. Returns (values, errors)."""
    errors: list[str] = []
    values: dict[str, Any] = {}
    for key in provided:
        if key not in declared:
            errors.append(f"input `{key}` is not declared by the spec")
    for iname, idef in declared.items():
        if iname in provided:
            value = provided[iname]
        elif "default" in idef:
            value = idef["default"]
        elif idef.get("required", False):
            errors.append(f"input `{iname}` is required")
            continue
        else:
            continue
        reason = check_type(value, idef.get("type", "string"))
        if reason:
            errors.append(f"input `{iname}` {reason}")
        else:
            values[iname] = value
    return values, errors
