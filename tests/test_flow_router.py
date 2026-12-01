"""ProteinRouter v1: capability steps, lane failover, lane health, provenance, events. Offline: fake lanes only.

Nothing here calls a provider. The fake lanes raise 429 / 5xx text, hang past a deadline, succeed on lane 2,
fail everywhere, or reject the request, and the tests check what the router does about each.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "src"))

from proteinrouter.flow import catalog as cat
from proteinrouter.flow import router
from proteinrouter.flow import skillgen
from proteinrouter.flow import spec as specmod
from proteinrouter.flow.catalog import Capability, Catalog, Lane, P, Result, StepError, Tool, default_catalog
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.router import LaneHealth

DASH = HERE.parent / "src" / "proteinrouter" / "flow" / "static" / "dashboard.html"


# ------------------------------------------------------------------ fake world


class Fake:
    """Scripted lanes. script[tool] = fn(args, ctx, n) -> Result | raises; n counts that tool's calls from 1."""

    def __init__(self):
        self.lock = threading.Lock()
        self.calls: list[tuple[str, dict, str]] = []
        self.counts: dict[str, int] = {}
        self.script: dict = {}
        self.release = threading.Event()
        self.saw_cancel: dict[str, bool] = {}

    def handler(self, name: str):
        def run(args, ctx):
            with self.lock:
                self.counts[name] = n = self.counts.get(name, 0) + 1
                self.calls.append((name, dict(args), ctx.idempotency_key))
            return self.script.get(name, ok)(args, ctx, n)

        return run

    def called(self, name: str) -> int:
        return self.counts.get(name, 0)


def ok(args, ctx, n):
    return Result({"value": f"{args['x']}", "n": args.get("n")})


def http429(args, ctx, n):
    raise StepError("POST health/boltz2 -> HTTP 429: Too Many Requests")


def http503(args, ctx, n):
    raise StepError("POST health/boltz2 -> HTTP 503: upstream unavailable")


def bad_request(args, ctx, n):
    raise StepError("sequence has characters that are not amino acids: Z")


def fake_catalog(fake: Fake, cost_b=0.0, cost_c=0.0, deadlines=(60, 60, 60), cancel=(True, True, True), known_dead=(), first_inflight=0) -> Catalog:
    params = (P("x", "string", "input", required=True), P("n", "integer", "samples", default=3, maximum=9))
    tools = [
        Tool("a.one", "lane one", "ok", params, {"value": "v", "n": "n"}, 0.0, fake.handler("a.one")),
        Tool("b.two", "lane two", "ok", params + (P("extra", "string", "lane-specific extra"),), {"value": "v", "n": "n"}, cost_b, fake.handler("b.two")),
        Tool("c.three", "lane three", "ok", params, {"value": "v", "n": "n"}, cost_c, fake.handler("c.three")),
        Tool("d.bad", "untested lane", "untested", params, {"value": "v"}, 0.0, fake.handler("d.bad")),
    ]
    cap = Capability(
        "demo",
        "demo capability",
        (P("x", "string", "input", required=True), P("n", "integer", "samples", default=2, maximum=5)),
        {"value": "the value"},
        (
            Lane("a.one", lambda a: {"x": a["x"], "n": a["n"]}, deadlines[0], cancel[0], first_inflight),
            Lane("b.two", lambda a: {"x": a["x"], "n": a["n"]}, deadlines[1], cancel[1]),
            Lane("c.three", lambda a: {"x": a["x"], "n": a["n"]}, deadlines[2], cancel[2]),
            Lane("d.bad", lambda a: {"x": a["x"]}, 60, True),  # untested: never a candidate
        ),
        settings=("n",),
    )
    return Catalog(tools, routes={"demo": cap}, known_dead=known_dead)


def spec(*steps, **extra):
    return {"spec_version": "0.1", "name": "router-test", "steps": list(steps), **extra}


def routed(sid="r", x="abc", route=None, **extra):
    step = {"id": sid, "capability": "demo", "args": {"x": x}, **extra}
    if route is not None:
        step["route"] = route
    return step


class Harness:
    def __init__(self, tc: unittest.TestCase, fake: Fake, limits=None, health=None, **kw):
        self.tmp = tempfile.mkdtemp()
        tc.addCleanup(shutil.rmtree, self.tmp, True)
        tc.addCleanup(fake.release.set)
        self.fake = fake
        self.catalog = fake_catalog(fake, **kw)
        self.store = RunStore(self.tmp, self.catalog, 5.0, limits)
        self.ex = Executor(self.store, health=health)

    def run(self, s, inputs=None):
        run_id, _ = self.store.create(s, inputs or {})
        return run_id, self.ex.execute(run_id)

    def out(self, run_id, sid):
        return self.store.step_output(run_id, sid)

    def events(self, run_id, *types):
        evs, _ = self.store.bus.read(0, run_id, 5000)
        return [e for e in evs if not types or e["type"] in types]


# -------------------------------------------------------------------- the spec


class SpecTest(unittest.TestCase):
    def setUp(self):
        self.c = fake_catalog(Fake())

    def validate(self, *steps, **extra):
        return specmod.validate(spec(*steps, **extra), self.c)

    def test_capability_step_validates_and_plans(self):
        r = self.validate(routed())
        self.assertTrue(r["ok"], r["errors"])
        entry = r["plan"]["steps"][0]
        self.assertEqual((entry["capability"], entry["route"], entry["lanes"]), ("demo", "fast", ["a.one", "b.two", "c.three"]))  # untested lane left out

    def test_exactly_one_of_tool_and_capability(self):
        both = self.validate({"id": "r", "tool": "a.one", "capability": "demo", "args": {"x": "q"}})
        self.assertFalse(both["ok"])
        self.assertTrue(any("exactly one of `tool` and `capability`" in e for e in both["errors"]), both["errors"])
        neither = self.validate({"id": "r", "args": {"x": "q"}})
        self.assertTrue(any("give `tool`" in e for e in neither["errors"]), neither["errors"])

    def test_every_problem_is_reported_at_once(self):
        r = self.validate(
            {"id": "r", "capability": "demo", "route": "pin:zzz", "args": {"bogus": 1, "n": 99}, "lane_args": {"nope": {}, "b.two": {"zz": 1}}},
            {"id": "s", "capability": "nothing", "args": {}},
            {"id": "t", "tool": "a.one", "route": "fast", "args": {"x": "q"}},
        )
        text = " | ".join(r["errors"])
        for needle in ("`zzz` is not a lane", "no argument `bogus`", "missing required argument `x`", "at most 5", "not a lane of `demo`", "no argument `zz`", "unknown capability `nothing`", "only go with `capability`"):
            self.assertIn(needle, text)

    def test_route_values(self):
        for good in ("fast", "pin:b.two"):
            self.assertTrue(self.validate(routed(route=good))["ok"], good)
        for bad in ("slow", "pin:", "pin:d.bad", "pin:a.one extra", "", 5):
            self.assertFalse(self.validate(routed(route=bad))["ok"], bad)

    def test_references_are_checked_against_the_common_returns(self):
        good = self.validate(routed(), {"id": "u", "capability": "demo", "args": {"x": "${steps.r.value}"}}, outputs={"route": "${steps.r.route}", "lane": "${steps.r.route.lane}"})
        self.assertTrue(good["ok"], good["errors"])
        bad = self.validate(routed(), {"id": "u", "capability": "demo", "args": {"x": "${steps.r.n}"}})  # `n` is a lane field, not common
        self.assertFalse(bad["ok"])
        self.assertTrue(any("capability `demo` returns" in e and "not `n`" in e for e in bad["errors"]), bad["errors"])
        mapped = self.validate(routed("m", map_over=["a", "b"]), {"id": "u", "tool": "a.one", "args": {"x": "${steps.m.items.*.value}"}})
        self.assertTrue(mapped["ok"], mapped["errors"])

    def test_lane_args_are_typed_and_cannot_hold_references(self):
        self.assertTrue(self.validate(routed(lane_args={"b.two": {"extra": "hi"}}))["ok"])
        self.assertFalse(self.validate(routed(lane_args={"b.two": {"n": "three"}}))["ok"])
        self.assertFalse(self.validate(routed(lane_args={"b.two": "x"}))["ok"])

    def test_estimate_uses_the_first_lane_and_warns_about_paid_failover(self):
        c = fake_catalog(Fake(), cost_b=0.05)
        r = specmod.validate(spec(routed()), c)
        self.assertTrue(r["ok"], r["errors"])
        self.assertEqual(r["plan"]["est_cost_usd"], 0.0)
        self.assertTrue(any("b.two" in w and "cost money" in w for w in r["warnings"]), r["warnings"])

    def test_schema_describes_the_new_keys(self):
        item = specmod.SPEC_SCHEMA["properties"]["steps"]["items"]
        self.assertEqual(item["required"], ["id"])
        self.assertEqual(item["oneOf"], [{"required": ["tool"]}, {"required": ["capability"]}])
        for key in ("capability", "route", "lane_args"):
            self.assertIn(key, item["properties"])
        self.assertTrue({"capability", "route", "lane_args"} <= specmod.STEP_KEYS)
        json.dumps(specmod.SPEC_SCHEMA)

    def test_existing_tool_specs_are_unchanged(self):
        r = self.validate({"id": "r", "tool": "a.one", "args": {"x": "q"}})
        self.assertTrue(r["ok"], r["errors"])
        self.assertNotIn("capability", r["plan"]["steps"][0])
        for ex in skillgen.EXAMPLES:
            if not any("capability" in s for s in ex["spec"]["steps"]):
                self.assertTrue(specmod.validate(ex["spec"], default_catalog(), ex["inputs"])["ok"], ex["title"])


# ------------------------------------------------------------ the real table


SAMPLES = {"string": "MKTAYIAKQR", "structure": "pdb:7DJN", "json": {"A": "MKTAYIAKQR", "B": "MQIFVKTLTG"}, "integer": 1, "number": 0.5, "list": ["A56"], "boolean": False}

# Credential variables the router reads. Values here are placeholders, never real secrets.
_LANE_ENV = ("JAPANFOLD_API_KEY", "NVIDIA_CLOUD_API_KEY", "SCIAI_API_KEY", "H100_SSH_HOST", "FLOW_LANE_ORDER")


def push_lane_env(test: unittest.TestCase, **values) -> None:
    """Set lane-routing env for one test and put the process back afterwards."""
    saved = {name: os.environ.get(name) for name in _LANE_ENV}

    def restore() -> None:
        for name, old in saved.items():
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old

    test.addCleanup(restore)
    for name, value in values.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def all_lanes_configured(test: unittest.TestCase) -> None:
    """A machine on which every catalog lane's credential is set, in catalog order."""
    push_lane_env(
        test,
        JAPANFOLD_API_KEY="configured",
        NVIDIA_CLOUD_API_KEY="configured",
        SCIAI_API_KEY="configured",
        H100_SSH_HOST="configured",
        FLOW_LANE_ORDER=None,
    )


def machine_catalog(statuses: dict | None = None, calls: list | None = None) -> Catalog:
    """Real routes, stub tools. Planning never calls the handlers; `calls` records it if something does."""
    statuses = statuses or {}
    names = sorted({ln.tool for cap in cat.ROUTES.values() for ln in cap.lanes})
    tools = []
    for name in names:
        status = statuses.get(name, "ok")

        def handler(args, ctx, name=name):
            if calls is not None:
                calls.append(name)
            return Result({})

        tools.append(Tool(name, name, status, handler=handler if status in ("ok", "untested") else None))
    return Catalog(tools, routes=cat.ROUTES)


def sample_args(capability: Capability, with_optional: bool = False) -> dict:
    out = {}
    for p in capability.params:
        if p.required or (with_optional and p.default is None):
            out[p.name] = SAMPLES[p.type]
        elif p.default is not None:
            out[p.name] = p.default
    return out


class RoutesTableTest(unittest.TestCase):
    def setUp(self):
        all_lanes_configured(self)  # these checks assume every catalog lane is on this machine
        self.c = default_catalog()

    def test_the_table_is_the_agreed_start(self):
        self.assertEqual(set(cat.ROUTES), {"msa", "fold_monomer", "fold_complex", "inverse_fold", "binder_design"})
        self.assertEqual([ln.tool for ln in cat.ROUTES["msa"].lanes], ["nvidia.msa_search", "sciai.msa_search"])
        self.assertEqual([ln.tool for ln in cat.ROUTES["inverse_fold"].lanes], ["nvidia.proteinmpnn", "sciai.proteinmpnn"])
        self.assertEqual([ln.tool for ln in cat.ROUTES["fold_monomer"].lanes], ["japanfold.fold", "nvidia.boltz2", "sciai.boltz2"])
        self.assertEqual([ln.tool for ln in cat.ROUTES["binder_design"].lanes], ["h100.bindcraft"])
        for name in ("fold_monomer", "fold_complex"):  # reliability first: the paid, account-capped lane leads, free lanes take the overflow
            first = cat.ROUTES[name].lanes[0]
            self.assertEqual((first.tool, first.max_inflight), ("japanfold.fold", 2), name)
            self.assertNotIn("h100.bindcraft", [ln.tool for ln in cat.ROUTES[name].lanes])
        self.assertEqual(self.c.routes, cat.ROUTES)

    def test_every_lane_is_a_real_ok_catalog_tool(self):
        for cap in cat.ROUTES.values():
            if cap.name == "binder_design":
                self.assertEqual([ln.tool for ln in cap.lanes], ["h100.bindcraft"])
            else:
                self.assertGreaterEqual(len(cap.lanes), 2, cap.name)
            for ln in cap.lanes:
                tool = self.c.get(ln.tool)
                self.assertIsNotNone(tool, f"{cap.name}: {ln.tool} is not a catalog tool")
                self.assertEqual(tool.status, "ok", f"{cap.name}: {ln.tool} is {tool.status}; only ok lanes may be routed")
                self.assertTrue(tool.runnable, ln.tool)
                self.assertFalse(tool.requires_approval, f"{ln.tool} needs approval, a routed step cannot ask")
                self.assertIsNone(tool.gate, ln.tool)
                self.assertNotIn(ln.tool, cat.KNOWN_DEAD, ln.tool)
                self.assertGreater(ln.deadline_s, 0)
                self.assertIsInstance(ln.can_cancel, bool)

    def test_all_lanes_return_the_common_fields(self):
        for cap in cat.ROUTES.values():
            self.assertTrue(cap.returns, cap.name)
            for ln in cap.lanes:
                missing = set(cap.returns) - set(self.c.get(ln.tool).returns)
                self.assertFalse(missing, f"{cap.name}: lane {ln.tool} does not return {sorted(missing)}")

    def test_adapters_produce_arguments_every_lane_accepts(self):
        for cap in cat.ROUTES.values():
            for with_optional in (False, True):
                args = sample_args(cap, with_optional)
                for p in cap.params:  # the capability's own checks, as the engine applies them
                    if p.name in args:
                        self.assertIsNone(specmod.check_param(args[p.name], p), (cap.name, p.name))
                for ln in cap.lanes:
                    tool = self.c.get(ln.tool)
                    got = ln.adapt(dict(args))
                    known = {p.name for p in tool.params}
                    self.assertFalse(set(got) - known, f"{ln.tool} gets arguments it does not take: {sorted(set(got) - known)}")
                    for p in tool.params:
                        if p.required:
                            self.assertIn(p.name, got, f"{ln.tool} requires {p.name}")
                        if p.name in got:
                            self.assertIsNone(specmod.check_param(got[p.name], p), (ln.tool, p.name))

    def test_capability_parameters_never_exceed_what_a_lane_allows(self):
        for cap in cat.ROUTES.values():
            for p in cap.params:
                if p.maximum is None:
                    continue
                for ln in cap.lanes:
                    lane_param = self.c.get(ln.tool).param(p.name)
                    if lane_param is not None and lane_param.maximum is not None:
                        self.assertLessEqual(p.maximum, lane_param.maximum, (cap.name, ln.tool, p.name))

    def test_settings_are_explicit_and_identical_on_every_boltz_lane(self):
        """The router sends the effective settings itself, so they match whatever each tool's default is."""
        for name, args in (("fold_monomer", {"sequence": "MKTAYIAKQR"}), ("fold_complex", {"chains": {"A": "MKTAYIAKQR"}})):
            cap = cat.ROUTES[name]
            full = {**args, **{p.name: p.default for p in cap.params if p.default is not None}}
            seen = []
            for ln in cap.lanes:
                got = ln.adapt(dict(full))
                self.assertEqual(got["diffusion_samples"], 5, ln.tool)
                self.assertEqual(got["recycling_steps"], 10, ln.tool)
                seen.append(got)
            by = dict(zip([ln.tool for ln in cap.lanes], seen))
            self.assertEqual(by["nvidia.boltz2"]["sampling_steps"], by["sciai.boltz2"]["sampling_steps"])
            self.assertNotIn("sampling_steps", by["japanfold.fold"])  # JapanFold has no such control

    def test_fold_adapters_translate_names_and_msas(self):
        cap = cat.ROUTES["fold_monomer"]
        base = {"sequence": "MKTAYIAKQR", "diffusion_samples": 5, "recycling_steps": 10, "sampling_steps": 50}
        jf, nv, sc = (ln.adapt({**base, "msa": ">q\nMKT\n"}) for ln in cap.lanes)  # lane order: japanfold, nvidia, sciai
        self.assertEqual(nv["chains"], {"A": "MKTAYIAKQR"})
        self.assertEqual(nv["msas"], {"A": ">q\nMKT\n"})
        self.assertEqual(nv, sc)
        self.assertEqual((jf["model"], jf["sequence"], jf["use_msa"]), ("boltz2", "MKTAYIAKQR", True))
        no_msa = [ln.adapt(dict(base)) for ln in cap.lanes]
        self.assertNotIn("msas", no_msa[1])
        self.assertIs(no_msa[0]["use_msa"], False)  # no alignment asked for, none built
        cx = cat.ROUTES["fold_complex"]
        got = [ln.adapt({"chains": {"A": "MKT", "B": "MQI"}, "msas": {"A": ">q\nMKT\n"}, "recycling_steps": 10}) for ln in cx.lanes]
        self.assertEqual(got[1]["chains"], {"A": "MKT", "B": "MQI"})  # nvidia
        self.assertEqual(got[0]["chains"], {"A": "MKT", "B": "MQI"})  # japanfold
        self.assertTrue(got[0]["use_msa"])
        self.assertNotIn("sequence", got[0])

    def test_skill_examples_with_capabilities_validate(self):
        names = [ex["spec"]["name"] for ex in skillgen.EXAMPLES]
        self.assertIn("routed-fold", names)
        self.assertIn("alb8-redesign-hsa-refold", names)
        for ex in skillgen.EXAMPLES:
            r = specmod.validate(ex["spec"], self.c, ex["inputs"])
            self.assertTrue(r["ok"], (ex["title"], r["errors"]))

    def test_every_capability_has_a_valid_pin_for_each_lane(self):
        for cap in cat.ROUTES.values():
            for ln in cap.lanes:
                step = {"id": "p", "capability": cap.name, "route": f"pin:{ln.tool}", "args": sample_args(cap)}
                r = specmod.validate(spec(step), self.c)
                self.assertTrue(r["ok"], (cap.name, ln.tool, r["errors"]))


# ---------------------------------------------------- per-machine lanes


def _fold(route=None):
    step = {"id": "f", "capability": "fold_monomer", "args": {"sequence": "MKTAYIAKQR"}}
    if route is not None:
        step["route"] = route
    return spec(step)


class MachineLanesTest(unittest.TestCase):
    def test_japanfold_is_skipped_when_its_key_is_empty_and_nvidia_remains(self):
        push_lane_env(self, JAPANFOLD_API_KEY="", NVIDIA_CLOUD_API_KEY="configured", SCIAI_API_KEY=None, H100_SSH_HOST=None, FLOW_LANE_ORDER=None)
        calls: list[str] = []
        r = specmod.validate(_fold(), machine_catalog(calls=calls))
        self.assertTrue(r["ok"], r["errors"])
        self.assertEqual(r["plan"]["steps"][0]["lanes"], ["nvidia.boltz2"])
        self.assertEqual(calls, [])

    def test_flow_lane_order_puts_sciai_ahead_of_japanfold_when_both_keys_are_set(self):
        push_lane_env(
            self,
            JAPANFOLD_API_KEY="configured",
            NVIDIA_CLOUD_API_KEY="configured",
            SCIAI_API_KEY="configured",
            H100_SSH_HOST=None,
            FLOW_LANE_ORDER="sciai.boltz2,japanfold.fold",
        )
        r = specmod.validate(_fold(), machine_catalog())
        self.assertTrue(r["ok"], r["errors"])
        self.assertEqual(r["plan"]["steps"][0]["lanes"], ["sciai.boltz2", "japanfold.fold"])

    def test_h100_only_machine_has_no_fold_monomer_and_has_binder_design(self):
        push_lane_env(self, JAPANFOLD_API_KEY=None, NVIDIA_CLOUD_API_KEY=None, SCIAI_API_KEY=None, H100_SSH_HOST="configured", FLOW_LANE_ORDER=None)
        calls: list[str] = []
        catalog = machine_catalog(calls=calls)
        fold = specmod.validate(_fold(), catalog)
        self.assertFalse(fold["ok"])
        self.assertTrue(any("this machine has no lane for capability `fold_monomer`" in e for e in fold["errors"]), fold["errors"])
        binder = specmod.validate(spec({"id": "b", "capability": "binder_design", "args": {"target": "pdb:7DJN"}}), catalog)
        self.assertTrue(binder["ok"], binder["errors"])
        self.assertEqual(binder["plan"]["steps"][0]["lanes"], ["h100.bindcraft"])
        self.assertEqual(calls, [])

    def test_a_machine_with_no_keys_has_no_fold_lane(self):
        push_lane_env(self, JAPANFOLD_API_KEY=None, NVIDIA_CLOUD_API_KEY=None, SCIAI_API_KEY=None, H100_SSH_HOST=None, FLOW_LANE_ORDER=None)
        for name in ("fold_monomer", "fold_complex"):
            step = {"id": "f", "capability": name, "args": {"sequence": "MKTAYIAKQR"} if name == "fold_monomer" else {"chains": {"A": "MKTAYIAKQR"}}}
            r = specmod.validate(spec(step), machine_catalog())
            self.assertFalse(r["ok"], name)
            self.assertTrue(any(f"this machine has no lane for capability `{name}`" in e for e in r["errors"]), r["errors"])

    def test_a_pinned_lane_that_is_not_configured_fails_the_same_way(self):
        push_lane_env(self, JAPANFOLD_API_KEY="", NVIDIA_CLOUD_API_KEY="configured", SCIAI_API_KEY=None, H100_SSH_HOST=None, FLOW_LANE_ORDER=None)
        calls: list[str] = []
        r = specmod.validate(_fold("pin:japanfold.fold"), machine_catalog(calls=calls))
        self.assertFalse(r["ok"])
        self.assertTrue(any("this machine has no lane for capability `fold_monomer`" in e for e in r["errors"]), r["errors"])
        self.assertEqual(calls, [])

    def test_a_configured_lane_that_is_not_ok_stays_unroutable(self):
        push_lane_env(self, JAPANFOLD_API_KEY=None, NVIDIA_CLOUD_API_KEY=None, SCIAI_API_KEY=None, H100_SSH_HOST="configured", FLOW_LANE_ORDER=None)
        catalog = machine_catalog({"h100.bindcraft": "untested"})
        plan, errors = router.plan_for({"capability": "binder_design", "args": {"target": "pdb:7DJN"}}, catalog)
        self.assertIsNone(plan)
        self.assertTrue(any("no runnable lane" in e for e in errors), errors)
        self.assertFalse(any("this machine has no lane" in e for e in errors), errors)
        pinned, pin_errors = router.plan_for({"capability": "binder_design", "route": "pin:h100.bindcraft", "args": {"target": "pdb:7DJN"}}, catalog)
        self.assertIsNone(pinned)
        self.assertTrue(any("is not `ok`" in e for e in pin_errors), pin_errors)


# ------------------------------------------------------------- classification


class ClassifyTest(unittest.TestCase):
    def test_lane_problems_are_retryable(self):
        for msg in (
            "POST health/x -> HTTP 429: Too Many Requests",
            "POST health/x -> HTTP 503: unavailable",
            "HTTP 502 SERVERLESS_REQUEST_FAILED",
            "timed out after 300s",
            "lane deadline exceeded after 60s (the handler did not stop and was abandoned)",
            "POST x failed: [Errno 111] Connection refused",
            "op-1 still QUEUED after 600s; cancel requested",
            "POST x: retries exhausted",
            "Boltz-2 returned no structure",
            "NVIDIA_CLOUD_API_KEY is not set. Add it to .env",
            "POST x -> HTTP 403: forbidden",
            "rate limit reached, try again later",
            "NvidiaError: <urlopen error timed out>",
        ):
            self.assertTrue(router.classify_error(msg), msg)

    def test_callers_mistakes_and_unknowns_are_not(self):
        for msg in (
            "sequence has characters that are not amino acids: Z",
            "POST x -> HTTP 400: bad request",
            "POST x -> HTTP 404: no such model",
            "POST x -> HTTP 422: schema",
            "POST x -> HTTP 413: too large",
            "chains must be an object like {\"A\": \"SEQUENCE\"}",
            "argument `diffusion_samples` must be at most 5",
            "KeyError: 'x'",
            "something odd happened",
            "",
        ):
            self.assertFalse(router.classify_error(msg), msg)

    def test_status_code_decides_before_words(self):
        self.assertFalse(router.classify_error("HTTP 400: request timed out in the validator"))
        self.assertTrue(router.classify_error("HTTP 429 sequence has characters"))


# ----------------------------------------------------------------- the breaker


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class HealthTest(unittest.TestCase):
    def health(self, path=None, **kw):
        self.clock = Clock()
        return LaneHealth(path, clock=self.clock, **kw)

    def test_three_failures_in_ten_minutes_open_it_for_ten_minutes(self):
        h = self.health()
        for i in range(2):
            h.record_failure("a.one", "HTTP 429")
            self.clock.t += 60
            self.assertEqual(h.status("a.one")[0], "closed")
        h.record_failure("a.one", "HTTP 429")
        state, left = h.status("a.one")
        self.assertEqual(state, "open")
        self.assertAlmostEqual(left, 600, delta=1)
        self.clock.t += 599
        self.assertEqual(h.status("a.one")[0], "open")
        self.clock.t += 2
        self.assertEqual(h.status("a.one")[0], "half_open")

    def test_old_failures_do_not_count(self):
        h = self.health()
        for _ in range(2):
            h.record_failure("a.one")
        self.clock.t += 601
        h.record_failure("a.one")
        self.assertEqual(h.status("a.one")[0], "closed")
        self.assertEqual(h.snapshot()["a.one"]["recent_failures"], 1)

    def test_half_open_allows_one_probe_then_closes_or_reopens(self):
        h = self.health()
        for _ in range(3):
            h.record_failure("a.one")
        self.clock.t += 601
        self.assertEqual(h.status("a.one")[0], "half_open")
        h.begin("a.one")  # the probe goes out
        self.assertEqual(h.status("a.one")[0], "open")  # a second request would not be a probe
        h.record_failure("a.one", "probe failed")
        state, left = h.status("a.one")
        self.assertEqual(state, "open")
        self.assertAlmostEqual(left, 600, delta=1)
        self.clock.t += 601
        h.begin("a.one")
        h.record_success("a.one")
        self.assertEqual(h.status("a.one")[0], "closed")
        self.assertEqual(h.snapshot()["a.one"]["recent_failures"], 0)

    def test_a_probe_that_never_reports_is_retried_after_a_period(self):
        h = self.health()
        for _ in range(3):
            h.record_failure("a.one")
        self.clock.t += 601
        h.begin("a.one")
        self.clock.t += 601
        self.assertEqual(h.status("a.one")[0], "half_open")

    def test_order_keeps_static_order_skips_open_and_known_dead(self):
        lanes = list(cat.ROUTES["fold_monomer"].lanes)
        h = self.health(known_dead={"sciai.boltz2"})
        ordered, skipped, why = h.order(lanes)
        self.assertEqual([ln.tool for ln in ordered], ["japanfold.fold", "nvidia.boltz2"])
        self.assertEqual(skipped, [{"lane": "sciai.boltz2", "reason": "known dead"}])
        for _ in range(3):
            h.record_failure("nvidia.boltz2")
        ordered, skipped, why = h.order(lanes)
        self.assertEqual([ln.tool for ln in ordered], ["japanfold.fold"])
        self.assertEqual({s["lane"] for s in skipped}, {"nvidia.boltz2", "sciai.boltz2"})
        self.assertIn("circuit open", [s["reason"] for s in skipped if s["lane"] == "nvidia.boltz2"][0])

    def test_a_half_open_lane_is_eligible_in_its_normal_place(self):
        lanes = list(cat.ROUTES["msa"].lanes)
        h = self.health()
        for _ in range(3):
            h.record_failure("nvidia.msa_search")
        self.clock.t += 601
        self.assertEqual([ln.tool for ln in h.order(lanes)[0]], ["nvidia.msa_search", "sciai.msa_search"])

    def test_when_every_lane_is_open_all_are_tried_shortest_open_first(self):
        lanes = list(cat.ROUTES["fold_monomer"].lanes)
        h = self.health(known_dead={"japanfold.fold"})
        for lane, delay in (("nvidia.boltz2", 0), ("sciai.boltz2", 120)):
            self.clock.t += delay
            for _ in range(3):
                h.record_failure(lane)
        for _ in range(3):
            h.record_failure("japanfold.fold")
        ordered, skipped, why = h.order(lanes)
        self.assertEqual(skipped, [])
        self.assertIn("anyway", why)
        # nvidia opened first (least time left), sciai later; known-dead lanes come last whatever their breaker says
        self.assertEqual([ln.tool for ln in ordered], ["nvidia.boltz2", "sciai.boltz2", "japanfold.fold"])

    def test_state_persists_between_instances_and_files_are_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "_health" / "lanes.json"
            a = self.health(path)
            for _ in range(3):
                a.record_failure("a.one", "HTTP 503")
            b = LaneHealth(path, clock=self.clock)
            self.assertEqual(b.status("a.one")[0], "open")
            data = json.loads(path.read_text())
            self.assertEqual(data["lanes"]["a.one"]["last_error"], "HTTP 503")
            self.assertEqual([p.name for p in path.parent.iterdir()], ["lanes.json"])  # no temp files left

    def test_a_corrupt_file_is_ignored_not_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lanes.json"
            path.write_text("{not json")
            h = self.health(path)
            self.assertEqual(h.status("a.one")[0], "closed")
            h.record_failure("a.one")
            self.assertEqual(json.loads(path.read_text())["lanes"]["a.one"]["failures"], [self.clock.t])

    def test_concurrent_writers_never_corrupt_or_lose_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "_health" / "lanes.json"
            errors = []

            def work(i):
                try:
                    h = LaneHealth(path, threshold=10**6)  # separate instances, same file
                    for _ in range(30):
                        h.record_failure("shared", "boom")
                        h.record_failure(f"own{i}", "boom")
                        h.snapshot()
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            self.assertEqual(errors, [])
            lanes = json.loads(path.read_text())["lanes"]
            self.assertEqual(len(lanes["shared"]["failures"]), 240)
            for i in range(8):
                self.assertEqual(len(lanes[f"own{i}"]["failures"]), 30)
            self.assertEqual([p.name for p in path.parent.iterdir()], ["lanes.json"])

    def test_known_dead_is_a_static_catalog_set(self):
        self.assertIsInstance(cat.KNOWN_DEAD, frozenset)
        self.assertTrue({"sciai.rfd4", "sciai.mosaic"} <= cat.KNOWN_DEAD)
        self.assertEqual(default_catalog().known_dead, cat.KNOWN_DEAD)


# ----------------------------------------------------------------- the engine


class EngineRoutingTest(unittest.TestCase):
    def test_first_lane_success_records_provenance_everywhere(self):
        fake = Fake()
        h = Harness(self, fake)
        run_id, state = h.run(spec(routed(), outputs={"lane": "${steps.r.route.lane}", "value": "${steps.r.value}"}))
        self.assertEqual(state["status"], "succeeded", state["error"])
        out = h.out(run_id, "r")
        self.assertEqual(out["value"], "abc")
        route = out["route"]
        self.assertEqual(set(route), {"capability", "lane", "attempts", "failed_over", "settings"})
        self.assertEqual((route["capability"], route["lane"], route["failed_over"]), ("demo", "a.one", False))
        self.assertEqual(route["settings"], {"n": 2})  # the capability default, sent explicitly
        self.assertEqual([(a["lane"], a["status"]) for a in route["attempts"]], [("a.one", "ok")])
        self.assertIsInstance(route["attempts"][0]["seconds"], float)
        self.assertNotIn("error", route["attempts"][0])
        self.assertEqual(fake.called("b.two"), 0)
        # in run state, in outputs.json, on disk
        self.assertEqual(state["steps"]["r"]["route"], route)
        self.assertEqual(state["steps"]["r"]["lane"], "a.one")
        self.assertEqual(state["steps"]["r"]["capability"], "demo")
        self.assertIsNone(state["steps"]["r"]["tool"])
        self.assertEqual(json.loads((h.store.path(run_id) / "outputs.json").read_text())["lane"], "a.one")
        self.assertEqual(json.loads((h.store.path(run_id) / "state.json").read_text())["steps"]["r"]["route"]["lane"], "a.one")
        decided = h.events(run_id, "route.decided")
        self.assertEqual(len(decided), 1)
        self.assertEqual(decided[0]["step"], "r")
        self.assertEqual(decided[0]["data"]["capability"], "demo")
        self.assertEqual(decided[0]["data"]["lanes_ordered"], ["a.one", "b.two", "c.three"])
        self.assertEqual(decided[0]["data"]["skipped"], [])
        self.assertTrue(decided[0]["data"]["reason"])
        self.assertEqual(h.events(run_id, "route.failover"), [])
        fin = h.events(run_id, "step.finished")[0]["data"]
        self.assertEqual((fin["tool"], fin["capability"]), ("a.one", "demo"))

    def test_http_429_fails_over_to_lane_two(self):
        fake = Fake()
        fake.script["a.one"] = http429
        h = Harness(self, fake)
        run_id, state = h.run(spec(routed()))
        self.assertEqual(state["status"], "succeeded", state["error"])
        route = h.out(run_id, "r")["route"]
        self.assertEqual((route["lane"], route["failed_over"]), ("b.two", True))
        self.assertEqual([(a["lane"], a["status"]) for a in route["attempts"]], [("a.one", "failed"), ("b.two", "ok")])
        self.assertIn("HTTP 429", route["attempts"][0]["error"])
        self.assertEqual(fake.called("c.three"), 0)
        fo = h.events(run_id, "route.failover")
        self.assertEqual(len(fo), 1)
        self.assertEqual((fo[0]["data"]["from"], fo[0]["data"]["to"]), ("a.one", "b.two"))
        self.assertIn("429", fo[0]["data"]["error"])
        self.assertIsInstance(fo[0]["data"]["seconds"], float)
        # per-lane stats: the lane that failed counts one failed call, the lane that answered one good call
        tools, _ = h.store.bus.snapshot()
        self.assertEqual((tools["a.one"]["calls"], tools["a.one"]["failures"]), (1, 1))
        self.assertEqual((tools["b.two"]["calls"], tools["b.two"]["failures"]), (1, 0))

    def test_5xx_then_429_then_success_on_the_third_lane(self):
        fake = Fake()
        fake.script.update({"a.one": http503, "b.two": http429})
        h = Harness(self, fake)
        run_id, state = h.run(spec(routed()))
        self.assertEqual(state["status"], "succeeded", state["error"])
        route = h.out(run_id, "r")["route"]
        self.assertEqual(route["lane"], "c.three")
        self.assertEqual(len(route["attempts"]), 3)
        self.assertEqual(len(h.events(run_id, "route.failover")), 2)

    def test_connection_error_is_retryable(self):
        fake = Fake()

        def refused(args, ctx, n):
            raise OSError("[Errno 111] Connection refused")

        fake.script["a.one"] = refused  # not a StepError: the engine reports it as `OSError: ...`
        h = Harness(self, fake)
        run_id, state = h.run(spec(routed()))
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertEqual(h.out(run_id, "r")["route"]["lane"], "b.two")

    def test_deadline_exceeded_cancels_the_attempt_and_fails_over(self):
        fake = Fake()

        def cooperative_hang(args, ctx, n):
            while not ctx.cancelled():
                time.sleep(0.02)
            fake.saw_cancel["a.one"] = True
            raise StepError("cancelled")

        fake.script["a.one"] = cooperative_hang
        h = Harness(self, fake, deadlines=(0.4, 60, 60))
        t0 = time.monotonic()
        run_id, state = h.run(spec(routed()))
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertLess(time.monotonic() - t0, 10)
        self.assertTrue(fake.saw_cancel.get("a.one"), "the lane's handler was never told to cancel")
        route = h.out(run_id, "r")["route"]
        self.assertEqual((route["lane"], route["failed_over"]), ("b.two", True))
        self.assertIn("lane deadline exceeded after 0.4s", route["attempts"][0]["error"])

    def test_a_handler_that_ignores_cancel_is_abandoned_and_the_next_lane_runs(self):
        fake = Fake()
        fake.script["a.one"] = lambda a, c, n: (fake.release.wait(8), Result({"value": "late"}))[1]
        h = Harness(self, fake, limits=specmod.Limits(cancel_grace_s=0.3), deadlines=(0.3, 60, 60), cancel=(True, True, True))
        run_id, state = h.run(spec(routed()))
        self.assertEqual(state["status"], "succeeded", state["error"])
        route = h.out(run_id, "r")["route"]
        self.assertEqual(route["lane"], "b.two")
        self.assertIn("abandoned", route["attempts"][0]["error"])
        self.assertEqual(h.out(run_id, "r")["value"], "abc")  # the late result of the abandoned lane is discarded

    def test_a_lane_that_cannot_cancel_gets_no_long_grace(self):
        fake = Fake()
        fake.script["a.one"] = lambda a, c, n: (fake.release.wait(8), Result({"value": "late"}))[1]
        h = Harness(self, fake, limits=specmod.Limits(cancel_grace_s=30), deadlines=(0.3, 60, 60), cancel=(False, True, True))
        t0 = time.monotonic()
        run_id, state = h.run(spec(routed()))
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertLess(time.monotonic() - t0, 6)  # not 30 s of waiting for a handler that cannot hear cancel

    def test_the_last_lane_may_use_the_whole_step_timeout(self):
        """A deadline only matters while another lane can still take over."""
        fake = Fake()
        fake.script["a.one"] = http429
        fake.script["b.two"] = http429

        def slow_but_fine(args, ctx, n):
            time.sleep(0.8)
            return Result({"value": "slow"})

        fake.script["c.three"] = slow_but_fine
        h = Harness(self, fake, deadlines=(60, 60, 0.3))
        run_id, state = h.run(spec(routed()))
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertEqual(h.out(run_id, "r")["route"]["lane"], "c.three")

    def test_a_callers_mistake_does_not_fail_over(self):
        for script in (bad_request, lambda a, c, n: (_ for _ in ()).throw(StepError("POST x -> HTTP 422: schema"))):
            fake = Fake()
            fake.script["a.one"] = script
            h = Harness(self, fake)
            run_id, state = h.run(spec(routed()))
            self.assertEqual(state["status"], "failed")
            self.assertIn("a.one:", state["error"])
            self.assertEqual((fake.called("b.two"), fake.called("c.three")), (0, 0))
            self.assertEqual(h.events(run_id, "route.failover"), [])
            self.assertEqual(state["steps"]["r"]["route"]["attempts"][0]["lane"], "a.one")
            self.assertEqual(state["steps"]["r"]["route"]["lane"], None)
            health = h.ex.health.snapshot()
            self.assertEqual(health.get("a.one", {}).get("recent_failures", 0), 0, "a caller's mistake must not count against the lane")

    def test_bad_capability_arguments_fail_before_any_lane_starts(self):
        fake = Fake()
        h = Harness(self, fake)
        run_id, state = h.run(spec(routed("r", x="${inputs.n}"), inputs={"n": {"type": "string", "default": "q"}}))
        self.assertEqual(state["status"], "succeeded")
        run_id, _ = h.store.create(spec(routed("r2", x="${inputs.m}"), inputs={"m": {"type": "integer", "default": 4}}), {})
        state = h.ex.execute(run_id)
        self.assertEqual(state["status"], "failed")
        self.assertIn("must be a non-empty string", state["error"])
        self.assertEqual(fake.called("a.one"), 1)  # only the first run's call

    def test_all_lanes_failing_lists_every_lanes_error(self):
        fake = Fake()
        fake.script.update({"a.one": http429, "b.two": http503, "c.three": lambda a, c, n: (_ for _ in ()).throw(StepError("POST x failed: [Errno 111] Connection refused"))})
        h = Harness(self, fake)
        run_id, state = h.run(spec(routed()))
        self.assertEqual(state["status"], "failed")
        for needle in ("no lane of `demo` succeeded", "a.one: ", "HTTP 429", "b.two: ", "HTTP 503", "c.three: ", "Connection refused"):
            self.assertIn(needle, state["error"])
        step = state["steps"]["r"]
        self.assertEqual(step["status"], "failed")
        self.assertEqual([a["status"] for a in step["route"]["attempts"]], ["failed"] * 3)
        self.assertEqual(step["lane"], "c.three")
        self.assertEqual(len(h.events(run_id, "route.failover")), 2)  # nothing to fail over to after the last lane
        failed = h.events(run_id, "step.failed")[0]["data"]
        self.assertEqual((failed["tool"], failed["capability"]), ("c.three", "demo"))

    def test_the_failure_message_also_names_lanes_that_were_skipped_as_open(self):
        fake = Fake()
        fake.script.update({"b.two": http503, "c.three": http503})
        h = Harness(self, fake)
        for _ in range(3):
            h.ex.health.record_failure("a.one", "HTTP 429")
        run_id, state = h.run(spec(routed()))
        self.assertEqual(state["status"], "failed")
        self.assertIn("a.one: not tried (circuit open", state["error"])
        self.assertEqual(fake.called("a.one"), 0)

    def test_pin_means_exactly_that_lane(self):
        fake = Fake()
        h = Harness(self, fake)
        run_id, state = h.run(spec(routed(route="pin:c.three")))
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertEqual(h.out(run_id, "r")["route"]["lane"], "c.three")
        self.assertEqual((fake.called("a.one"), fake.called("b.two")), (0, 0))
        self.assertIn("pinned", h.events(run_id, "route.decided")[0]["data"]["reason"])
        fake2 = Fake()
        fake2.script["c.three"] = http429
        h2 = Harness(self, fake2)
        run_id, state = h2.run(spec(routed(route="pin:c.three")))
        self.assertEqual(state["status"], "failed")
        self.assertEqual((fake2.called("a.one"), fake2.called("b.two")), (0, 0))  # no failover when pinned
        self.assertEqual(h2.events(run_id, "route.failover"), [])

    def test_lane_args_reach_only_their_lane(self):
        fake = Fake()
        fake.script["a.one"] = http429
        h = Harness(self, fake)
        run_id, state = h.run(spec(routed(lane_args={"b.two": {"extra": "hello", "n": 7}})))
        self.assertEqual(state["status"], "succeeded", state["error"])
        args = {name: a for name, a, _ in fake.calls}
        self.assertNotIn("extra", args["a.one"])
        self.assertEqual((args["b.two"]["extra"], args["b.two"]["n"]), ("hello", 7))
        self.assertEqual(h.out(run_id, "r")["route"]["settings"], {"n": 7})  # provenance shows what the lane really got

    def test_known_dead_lane_is_skipped_and_reported(self):
        fake = Fake()
        h = Harness(self, fake, known_dead={"a.one"})
        run_id, state = h.run(spec(routed()))
        self.assertEqual(state["status"], "succeeded")
        self.assertEqual(h.out(run_id, "r")["route"]["lane"], "b.two")
        d = h.events(run_id, "route.decided")[0]["data"]
        self.assertEqual(d["lanes_ordered"], ["b.two", "c.three"])
        self.assertEqual(d["skipped"], [{"lane": "a.one", "reason": "known dead"}])
        self.assertFalse(h.out(run_id, "r")["route"]["failed_over"])  # a lane that was never tried did not fail

    def test_every_lane_open_still_runs_shortest_open_first(self):
        fake = Fake()
        fake.script["a.one"] = http429
        h = Harness(self, fake)
        clock = Clock()
        health = LaneHealth(None, clock=clock)
        h.ex.health = health
        for lane, delay in (("c.three", 0), ("b.two", 100), ("a.one", 100)):
            clock.t += delay
            for _ in range(3):
                health.record_failure(lane)
        run_id, state = h.run(spec(routed()))
        self.assertEqual(state["status"], "succeeded", state["error"])
        d = h.events(run_id, "route.decided")[0]["data"]
        self.assertEqual(d["lanes_ordered"], ["c.three", "b.two", "a.one"])  # the one that opened longest ago comes back soonest
        self.assertEqual(d["skipped"], [])
        self.assertEqual(h.out(run_id, "r")["route"]["lane"], "c.three")

    def test_breaker_opens_through_the_engine_and_the_next_run_skips_the_lane(self):
        fake = Fake()
        fake.script["a.one"] = http429
        h = Harness(self, fake)
        for _ in range(3):
            run_id, state = h.run(spec(routed()))
            self.assertEqual(state["status"], "succeeded")
        self.assertEqual(fake.called("a.one"), 3)
        self.assertEqual(h.ex.health.status("a.one")[0], "open")
        run_id, state = h.run(spec(routed()))
        self.assertEqual(state["status"], "succeeded")
        self.assertEqual(fake.called("a.one"), 3)  # skipped, not tried a fourth time
        d = h.events(run_id, "route.decided")[0]["data"]
        self.assertEqual(d["lanes_ordered"], ["b.two", "c.three"])
        self.assertEqual(d["skipped"][0]["lane"], "a.one")
        self.assertFalse(h.out(run_id, "r")["route"]["failed_over"])
        health_file = json.loads((Path(h.tmp) / "_health" / "lanes.json").read_text())
        self.assertIsNotNone(health_file["lanes"]["a.one"]["opened_at"])
        self.assertNotIn("_health", [r["id"] for r in h.store.list()])

    def test_a_good_probe_closes_a_lane_through_the_engine(self):
        fake = Fake()
        h = Harness(self, fake)
        clock = Clock()
        h.ex.health = health = LaneHealth(None, clock=clock)
        for _ in range(3):
            health.record_failure("a.one")
        clock.t += 601
        run_id, state = h.run(spec(routed()))
        self.assertEqual(h.out(run_id, "r")["route"]["lane"], "a.one")  # the probe went to the half-open lane
        self.assertEqual(health.status("a.one")[0], "closed")

    def test_cancel_stops_without_failing_over(self):
        fake = Fake()
        h = Harness(self, fake)

        def cancel_then_fail(args, ctx, n):
            (ctx.run_dir / "CANCEL").write_text("x")
            raise StepError("HTTP 429: too many requests")

        fake.script["a.one"] = cancel_then_fail
        run_id, state = h.run(spec(routed()))
        self.assertEqual(state["status"], "cancelled")
        self.assertEqual(fake.called("b.two"), 0)

    def test_idempotency_key_includes_the_lane_and_is_stable(self):
        fake = Fake()
        fake.script["a.one"] = http429
        h = Harness(self, fake)
        run_id, state = h.run(spec(routed(), routed("s", map_over=["p", "q"], args={"x": "${item}"})))
        keys = {name: key for name, _, key in fake.calls if key.split(":")[1] == "r"}
        self.assertEqual(keys, {"a.one": f"{run_id}:r:0:a.one"} | {"b.two": f"{run_id}:r:0:b.two"})
        item_keys = sorted(key for _, _, key in fake.calls if key.split(":")[1] == "s")
        self.assertEqual(item_keys, sorted([f"{run_id}:s:{i}:{lane}" for i in (0, 1) for lane in ("a.one", "b.two")]))
        self.assertEqual(len(set(k for _, _, k in fake.calls)), len(fake.calls))

    def test_secrets_never_reach_state_events_or_route(self):
        os.environ["FLOW_TEST_SECRET_KEY"] = "supersecretvalue123"
        self.addCleanup(os.environ.pop, "FLOW_TEST_SECRET_KEY", None)
        fake = Fake()

        def leak(args, ctx, n):
            raise StepError("HTTP 503: upstream said key supersecretvalue123 is overloaded")

        fake.script["a.one"] = leak
        fake.script["b.two"] = leak
        fake.script["c.three"] = leak
        h = Harness(self, fake)
        run_id, state = h.run(spec(routed()))
        blob = json.dumps(state) + json.dumps(h.events(run_id)) + (h.store.path(run_id) / "run.log").read_text()
        blob += (Path(h.tmp) / "_health" / "lanes.json").read_text()
        for f in h.store.path(run_id).rglob("events.jsonl"):
            blob += f.read_text()
        self.assertNotIn("supersecretvalue123", blob)
        self.assertIn("redacted", blob)

    def test_events_are_persisted_as_jsonl(self):
        fake = Fake()
        fake.script["a.one"] = http429
        h = Harness(self, fake)
        run_id, _ = h.run(spec(routed()))
        for path in (h.store.path(run_id) / "events.jsonl", Path(h.tmp) / "_events" / "events.jsonl"):
            types = [json.loads(line)["type"] for line in path.read_text().splitlines() if line.strip()]
            self.assertIn("route.decided", types, path)
            self.assertIn("route.failover", types, path)
        self.assertIn("route.decided", __import__("proteinrouter.flow.events", fromlist=["TYPES"]).TYPES)


class MapRoutingTest(unittest.TestCase):
    def map_step(self, items=("a", "b", "c", "d"), **extra):
        return {"id": "m", "capability": "demo", "map_over": list(items), "concurrency": 2, "args": {"x": "${item}"}, **extra}

    def test_each_item_fails_over_on_its_own(self):
        fake = Fake()
        fake.script["a.one"] = lambda a, c, n: http429(a, c, n) if a["x"] in ("b", "d") else ok(a, c, n)
        h = Harness(self, fake)
        run_id, state = h.run(spec(self.map_step()))
        self.assertEqual(state["status"], "succeeded", state["error"])
        items = h.out(run_id, "m")["items"]
        self.assertEqual([i["route"]["lane"] for i in items], ["a.one", "b.two", "a.one", "b.two"])
        self.assertEqual([i["route"]["failed_over"] for i in items], [False, True, False, True])
        self.assertEqual(len(h.events(run_id, "route.decided")), 4)  # one decision per item
        self.assertEqual({e["item"] for e in h.events(run_id, "route.decided")}, {0, 1, 2, 3})
        self.assertEqual({e["item"] for e in h.events(run_id, "route.failover")}, {1, 3})
        summary = state["steps"]["m"]["route"]
        self.assertEqual(summary, {"capability": "demo", "lanes": {"a.one": 2, "b.two": 2}, "failover_items": 2, "attempt_failures": 2})
        done = h.events(run_id, "item.done")
        self.assertEqual(sorted((e["item"], e["data"]["tool"]) for e in done), [(0, "a.one"), (1, "b.two"), (2, "a.one"), (3, "b.two")])

    def test_items_where_every_lane_fails_follow_on_error(self):
        fake = Fake()
        everywhere = lambda a, c, n: http503(a, c, n) if a["x"] == "b" else ok(a, c, n)
        fake.script.update({"a.one": everywhere, "b.two": everywhere, "c.three": everywhere})
        h = Harness(self, fake)
        run_id, state = h.run(spec(self.map_step(on_error="continue")))
        self.assertEqual(state["status"], "succeeded", state["error"])
        items = h.out(run_id, "m")["items"]
        self.assertIn("no lane of `demo` succeeded", items[1]["_error"])
        self.assertEqual(len(items[1]["route"]["attempts"]), 3)
        self.assertEqual(state["steps"]["m"]["item_failure_count"], 1)
        self.assertEqual(state["steps"]["m"]["route"]["attempt_failures"], 3)
        failed = h.events(run_id, "item.failed")
        self.assertEqual((failed[0]["item"], failed[0]["data"]["tool"]), (1, "c.three"))
        r2 = h.store.create(spec(self.map_step()), {})[0]  # default on_error: fail
        self.assertEqual(h.ex.execute(r2)["status"], "failed")

    def test_a_callers_mistake_in_one_item_does_not_fail_over(self):
        fake = Fake()
        fake.script["a.one"] = lambda a, c, n: bad_request(a, c, n) if a["x"] == "c" else ok(a, c, n)
        h = Harness(self, fake)
        run_id, state = h.run(spec(self.map_step(on_error="continue")))
        items = h.out(run_id, "m")["items"]
        self.assertIn("not amino acids", items[2]["_error"])
        self.assertEqual(fake.called("b.two"), 0)

    def test_resume_does_not_redo_finished_items_and_keeps_the_summary(self):
        fake = Fake()
        h = Harness(self, fake)
        run_id, _ = h.store.create(spec({"id": "a", "tool": "a.one", "args": {"x": "first"}}, self.map_step(("1", "2", "3"), needs=["a"])), {})
        d = h.store.path(run_id)
        state = json.loads((d / "state.json").read_text())
        state["status"] = "running"
        state["steps"]["a"]["status"] = "done"
        (d / "steps" / "a").mkdir(parents=True)
        (d / "steps" / "a" / "output.json").write_text(json.dumps({"value": "first"}))
        (d / "steps" / "m" / "items").mkdir(parents=True)
        done_route = {"capability": "demo", "lane": "b.two", "attempts": [{"lane": "a.one", "status": "failed", "seconds": 1.0, "error": "HTTP 429"}, {"lane": "b.two", "status": "ok", "seconds": 1.0}], "failed_over": True, "settings": {"n": 2}}
        (d / "steps" / "m" / "items" / "0.json").write_text(json.dumps({"value": "1", "route": done_route}))
        (d / "steps" / "m" / "items" / "1.json").write_text(json.dumps({"_error": "failed earlier"}))
        (d / "state.json").write_text(json.dumps(state))
        final = h.ex.execute(run_id)
        self.assertEqual(final["status"], "succeeded", final["error"])
        self.assertEqual(sum(h.fake.called(n) for n in ("a.one", "b.two", "c.three")), 1)  # only item 2 ran; step a and the two finished items were not repeated
        self.assertEqual(final["steps"]["m"]["route"], {"capability": "demo", "lanes": {"b.two": 1, "a.one": 1}, "failover_items": 1, "attempt_failures": 1})

    def test_resume_of_a_finished_routed_step_calls_nothing(self):
        fake = Fake()
        h = Harness(self, fake)
        run_id, state = h.run(spec(routed()))
        self.assertEqual(fake.called("a.one"), 1)
        again = h.ex.execute(run_id)  # terminal runs are returned as they are
        self.assertEqual(again["status"], "succeeded")
        self.assertEqual(fake.called("a.one"), 1)
        # and a step that was finished before a crash is not run again either
        run2, _ = h.store.create(spec(routed("r"), routed("s", x="${steps.r.value}")), {})
        d = h.store.path(run2)
        st = json.loads((d / "state.json").read_text())
        st["status"] = "running"
        st["steps"]["r"]["status"] = "done"
        (d / "steps" / "r").mkdir(parents=True)
        (d / "steps" / "r" / "output.json").write_text(json.dumps({"value": "kept", "route": {}}))
        (d / "state.json").write_text(json.dumps(st))
        self.assertEqual(h.ex.execute(run2)["status"], "succeeded")
        self.assertEqual(fake.called("a.one"), 2)  # only step s
        self.assertEqual(h.out(run2, "s")["value"], "kept")


class BudgetRoutingTest(unittest.TestCase):
    def test_each_lane_actually_started_is_charged(self):
        fake = Fake()
        fake.script["a.one"] = http429
        fake.script["b.two"] = http429
        h = Harness(self, fake, cost_b=0.02, cost_c=0.03)
        run_id, state = h.run(spec(routed(), budget={"usd_max": 0.05}))
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertAlmostEqual(state["spent_usd"], 0.05)  # a.one is free and was tried; b.two and c.three were both charged
        self.assertAlmostEqual(state["steps"]["r"]["cost_usd"], 0.05)
        self.assertEqual(state["calls"], 3)
        spend = h.events(run_id, "spend")
        self.assertEqual([round(e["data"]["delta"], 4) for e in spend], [0.02, 0.03])

    def test_a_lane_that_does_not_fit_is_skipped_and_the_cap_holds(self):
        fake = Fake()
        fake.script["a.one"] = http429
        h = Harness(self, fake, cost_b=0.05, cost_c=0.01)
        run_id, state = h.run(spec(routed(), budget={"usd_max": 0.02}))
        self.assertEqual(state["status"], "succeeded", state["error"])
        route = h.out(run_id, "r")["route"]
        self.assertEqual(route["lane"], "c.three")
        self.assertEqual([(a["lane"], a["status"]) for a in route["attempts"]], [("a.one", "failed"), ("b.two", "skipped"), ("c.three", "ok")])
        self.assertEqual(fake.called("b.two"), 0)
        self.assertLessEqual(state["spent_usd"], 0.02)
        self.assertAlmostEqual(state["spent_usd"], 0.01)

    def test_when_no_lane_fits_the_run_stops_even_under_on_error_continue(self):
        fake = Fake()
        h = Harness(self, fake, cost_b=0.0, cost_c=0.0)
        h.catalog.tools["a.one"] = Tool("a.one", "paid", "ok", h.catalog.tools["a.one"].params, {"value": "v", "n": "n"}, 0.5, fake.handler("a.one"))
        h.catalog.tools["b.two"] = Tool("b.two", "paid", "ok", h.catalog.tools["b.two"].params, {"value": "v", "n": "n"}, 0.5, fake.handler("b.two"))
        h.catalog.tools["c.three"] = Tool("c.three", "paid", "ok", h.catalog.tools["c.three"].params, {"value": "v", "n": "n"}, 0.5, fake.handler("c.three"))
        s = spec({"id": "m", "capability": "demo", "map_over": ["a", "b"], "on_error": "continue", "args": {"x": "${item}"}}, budget={"usd_max": 1.0})
        run_id, _ = h.store.create(s, {})
        state = json.loads((h.store.path(run_id) / "state.json").read_text())
        state["budget_usd"] = 0.1  # shrink after validation, as the budget test in test_flow.py does
        (h.store.path(run_id) / "state.json").write_text(json.dumps(state))
        final = h.ex.execute(run_id)
        self.assertEqual(final["status"], "failed")
        self.assertIn("budget exhausted", final["error"])
        self.assertEqual(sum(fake.called(n) for n in ("a.one", "b.two", "c.three")), 0)
        self.assertLessEqual(final["spent_usd"], 0.1)

    def test_concurrent_items_cannot_overspend_across_lanes(self):
        fake = Fake()
        fake.script["a.one"] = http429
        h = Harness(self, fake, cost_b=0.04)
        s = spec({"id": "m", "capability": "demo", "map_over": list("abcdefgh"), "concurrency": 4, "on_error": "continue", "args": {"x": "${item}"}}, budget={"usd_max": 0.4})
        run_id, state = h.run(s)
        self.assertLessEqual(state["spent_usd"], 0.4 + 1e-9)
        self.assertEqual(state["status"], "succeeded", state["error"])


# ------------------------------------------------ account job limit on a lane


class LaneSlotsTest(unittest.TestCase):
    def test_items_beyond_the_job_limit_go_to_the_next_lane_at_once(self):
        fake = Fake()
        started = threading.Semaphore(0)

        def slow(args, ctx, n):
            started.release()
            fake.release.wait(8)
            return Result({"value": args["x"]})

        fake.script["a.one"] = slow
        h = Harness(self, fake, first_inflight=2)
        s = spec({"id": "m", "capability": "demo", "map_over": list("abcd"), "concurrency": 4, "args": {"x": "${item}"}})
        run_id, _ = h.store.create(s, {})
        out = {}
        t = threading.Thread(target=lambda: out.update(state=h.ex.execute(run_id)))
        t.start()
        self.assertTrue(started.acquire(timeout=5) and started.acquire(timeout=5))
        for _ in range(100):  # the two overflow items finish on b.two while a.one still holds both slots
            if fake.called("b.two") >= 2:
                break
            time.sleep(0.05)
        self.assertEqual(fake.called("a.one"), 2)
        self.assertEqual(fake.called("b.two"), 2)
        fake.release.set()
        t.join(10)
        self.assertEqual(out["state"]["status"], "succeeded", out["state"].get("error"))
        evs = h.events(run_id, "route.failover")
        self.assertEqual(len(evs), 2)
        self.assertTrue(all("busy" in e["data"].get("error", e.get("error", "")) for e in evs), evs)
        lanes = sorted(i["route"]["lane"] for i in h.out(run_id, "m")["items"])
        self.assertEqual(lanes, ["a.one", "a.one", "b.two", "b.two"])
        busy = [a for i in h.out(run_id, "m")["items"] for a in i["route"]["attempts"] if a["status"] == "busy"]
        self.assertEqual(len(busy), 2)
        self.assertEqual(h.ex.health.status("a.one")[0], "closed")  # busy is not a failure

    def test_busy_items_are_counted_in_the_step_summary_but_not_as_failures(self):
        fake = Fake()
        started = threading.Semaphore(0)

        def slow(args, ctx, n):
            started.release()
            fake.release.wait(8)
            return Result({"value": args["x"]})

        fake.script["a.one"] = slow
        h = Harness(self, fake, first_inflight=1)
        s = spec({"id": "m", "capability": "demo", "map_over": list("abc"), "concurrency": 3, "args": {"x": "${item}"}})
        run_id, _ = h.store.create(s, {})
        out = {}
        t = threading.Thread(target=lambda: out.update(state=h.ex.execute(run_id)))
        t.start()
        self.assertTrue(started.acquire(timeout=5))
        for _ in range(100):
            if fake.called("b.two") >= 2:
                break
            time.sleep(0.05)
        fake.release.set()
        t.join(10)
        route = out["state"]["steps"]["m"]["route"]
        self.assertEqual(route["busy_items"], 2)
        self.assertEqual(route["attempt_failures"], 0)
        self.assertEqual(route["lanes"], {"a.one": 1, "b.two": 2})

    def test_slot_is_released_after_a_failure(self):
        fake = Fake()
        fake.script["a.one"] = http429
        h = Harness(self, fake, first_inflight=1)
        s = spec({"id": "m", "capability": "demo", "map_over": list("abcdef"), "args": {"x": "${item}"}})
        run_id, state = h.run(s)
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        self.assertEqual(h.ex._lane_slot(h.catalog.routes["demo"].lanes[0])._value, 1)

    def test_the_last_usable_lane_waits_for_a_slot_instead_of_failing(self):
        fake = Fake()
        h = Harness(self, fake, first_inflight=1, known_dead=("b.two", "c.three"))
        lane = h.catalog.routes["demo"].lanes[0]
        slot = h.ex._lane_slot(lane)
        slot.acquire()
        threading.Timer(0.5, slot.release).start()
        run_id, state = h.run(spec(routed()))
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        self.assertEqual(h.out(run_id, "r")["route"]["lane"], "a.one")


# ---------------------------------------------------- real routes, fake handlers


class RealRoutesOfflineTest(unittest.TestCase):
    def setUp(self):
        all_lanes_configured(self)

    def test_skill_examples_run_through_the_router_with_aligned_settings(self):
        from test_flow_routing import fake_catalog as routing_fake_catalog
        from test_flow_routing import run_spec

        catalog, rec = routing_fake_catalog()
        ex = next(e for e in skillgen.EXAMPLES if e["spec"]["name"] == "alb8-redesign-hsa-refold")
        state, steps, outputs = run_spec(catalog, ex["spec"], ex["inputs"])
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertEqual(rec.args["nvidia.proteinmpnn"]["chain"], "B")
        sent = rec.args["japanfold.fold"]  # first lane: reliability before cost
        self.assertEqual((sent["diffusion_samples"], sent["recycling_steps"]), (5, 10))
        self.assertEqual(sent["chains"]["A"], ex["inputs"]["hsa_sequence"])
        self.assertEqual(len(ex["inputs"]["hsa_sequence"]), 585)
        item = steps["fold"]["items"][0]
        self.assertEqual(item["route"]["lane"], "japanfold.fold")
        self.assertEqual(item["route"]["settings"]["diffusion_samples"], 5)
        self.assertEqual(item["route"]["settings"]["recycling_steps"], 10)
        self.assertEqual(outputs["lane"], ["japanfold.fold"] * len(outputs["lane"]))
        ex = next(e for e in skillgen.EXAMPLES if e["spec"]["name"] == "routed-fold")
        state, steps, outputs = run_spec(catalog, ex["spec"], ex["inputs"])
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertEqual(outputs["route"]["lane"], "japanfold.fold")
        self.assertTrue(rec.args["japanfold.fold"]["use_msa"])
        self.assertEqual(steps["msa"]["route"]["lane"], "nvidia.msa_search")


# ------------------------------------------------------------ skill and docs


class SkillAndDocsTest(unittest.TestCase):
    def test_skill_has_a_short_generated_capabilities_section(self):
        c = default_catalog()
        text = skillgen.render(c)
        start = text.index("## Capabilities and routes")
        section = text[start:text.index("## Tools you can use")]
        self.assertLess(len(section), 6000)
        for cap in cat.ROUTES.values():
            self.assertIn(f"`{cap.name}`", section)
            for ln in cap.lanes:
                self.assertIn(f"`{ln.tool}`", section)
        for needle in ("pin:<tool name>", "lane_args", "Failover", "does not fit", "`route`:"):
            self.assertIn(needle, section)
        self.assertNotIn("## Capabilities and routes", skillgen.render(Catalog([])))  # no table, no section

    def test_catalog_json_lists_capabilities(self):
        j = skillgen.catalog_json(default_catalog())
        names = {c["name"]: c for c in j["capabilities"]}
        self.assertEqual(set(names), set(cat.ROUTES))
        self.assertEqual([ln["tool"] for ln in names["msa"]["lanes"]], ["nvidia.msa_search", "sciai.msa_search"])
        json.dumps(j)

    def test_router_doc_and_telemetry_doc_name_the_events(self):
        root = HERE.parent / "docs"
        router_doc = (root / "router.md").read_text()
        runner_doc = (root / "workflow-runner.md").read_text()
        for name in ("route.decided", "route.failover"):
            self.assertIn(name, router_doc)
            self.assertIn(name, runner_doc)
        for lane in {ln.tool for cap in cat.ROUTES.values() for ln in cap.lanes}:
            self.assertIn(lane, router_doc)


NODE_TEST = r"""
const fs = require('fs'), assert = require('assert');
const html = fs.readFileSync(process.argv[2], 'utf8');
const m = /\/\* ==== PURE:BEGIN[^*]*\*\/([\s\S]*?)\/\* ==== PURE:END ==== \*\//.exec(html);
const L = new Function(m[1] + `; return {eventSummary, eventTone, layoutDag, EV_GROUPS, laneBadge, laneCounts, applyStepEvent, routeLine, isBusySpill};`)();
const ev = (type, step, data, item) => ({seq: 1, ts: 'x', run_id: 'r', type, step, item, data});
let t = L.eventSummary(ev('route.decided', 'fold', {capability: 'fold_monomer', lanes_ordered: ['nvidia.boltz2', 'sciai.boltz2'], skipped: [{lane: 'japanfold.fold', reason: 'circuit open, 300s left'}], reason: 'x'}));
assert(/fold route fold_monomer: nvidia\.boltz2 > sciai\.boltz2/.test(t), t);
assert(/skipped japanfold\.fold: circuit open/.test(t), t);
t = L.eventSummary(ev('route.decided', 'm', {capability: 'x', lanes_ordered: ['a'], skipped: []}, 3));
assert(/item #3/.test(t) && !/skipped/.test(t), t);
t = L.eventSummary(ev('route.failover', 'fold', {from: 'nvidia.boltz2', to: 'sciai.boltz2', error: 'HTTP 429', seconds: 12.5}));
assert(/failover nvidia\.boltz2 → sciai\.boltz2 after .*: HTTP 429/.test(t), t);
t = L.eventSummary(ev('route.decided', 's', {}));  // junk data must not throw
assert(typeof t === 'string');
t = L.eventSummary(ev('route.failover', 's', null));
assert(typeof t === 'string');
assert.strictEqual(L.eventTone(ev('route.failover', 's', {})), 'warn');
// a full lane is normal overflow: neutral colour and its own wording
const busy = ev('route.failover', 'm', {from: 'japanfold.fold', to: 'nvidia.boltz2', error: 'lane busy: 2 jobs in flight', seconds: 0}, 3);
assert.strictEqual(L.eventTone(busy), '');
t = L.eventSummary(busy);
assert(/item #3 spilled over japanfold\.fold → nvidia\.boltz2 \(lane busy: 2 jobs in flight\)/.test(t), t);
assert(!/failover/.test(t), t);
assert.strictEqual(L.eventTone(ev('route.failover', 'm', {from: 'a', to: 'b', error: 'HTTP 429: busy'})), 'warn');  // a real failure still warns
// lane badge on the graph node
assert.strictEqual(L.laneBadge({capability: 'fold_monomer', map: true, items_total: 8, route: {lanes: {'nvidia.boltz2': 6, 'japanfold.fold': 2}}}), 'NV 6 · JF 2');
assert.strictEqual(L.laneBadge({capability: 'fold_monomer', lane: 'japanfold.fold'}), 'JF');
assert.strictEqual(L.laneBadge({tool: 'local.qc', lane: 'x.y'}), '');  // not a routed step
assert.strictEqual(L.laneBadge({capability: 'x', map: true, items_total: 4}), '');  // nothing known yet
// live: counted from item.done events while the step is still running
const st = {steps: {m: {status: 'running', capability: 'fold_monomer', map: true, items_total: 3}}}, items = {};
for (const [i, lane] of [[0, 'japanfold.fold'], [1, 'japanfold.fold'], [2, 'nvidia.boltz2']]) L.applyStepEvent(st, ev('item.done', 'm', {tool: lane, capability: 'fold_monomer'}, i), items);
assert.strictEqual(L.laneBadge(st.steps.m), 'JF 2 · NV 1');
L.applyStepEvent(st, ev('item.done', 'm', {tool: 'nvidia.boltz2'}, 2), items);  // the same item twice must not double count
assert.strictEqual(L.laneBadge(st.steps.m), 'JF 2 · NV 1');
// step card summary
let rl = L.routeLine({lanes: {'japanfold.fold': 2, 'nvidia.boltz2': 6}, failover_items: 6, busy_items: 6, attempt_failures: 0});
assert(/spilled over because a lane was full/.test(rl) && !/failed over/.test(rl) && /^japanfold\.fold x2, nvidia\.boltz2 x6; 6 item/.test(rl), rl);
rl = L.routeLine({lanes: {'nvidia.boltz2': 3}, failover_items: 3, attempt_failures: 3});
assert(/3 item\(s\) failed over/.test(rl) && /3 failed attempt/.test(rl) && !/spilled/.test(rl), rl);
assert.strictEqual(L.eventTone(ev('route.decided', 's', {})), '');
assert.strictEqual(L.EV_GROUPS['route.failover'], 'life');
const g = L.layoutDag({steps: [{id: 'a', capability: 'msa', args: {}}, {id: 'b', tool: 'local.qc', args: {x: '${steps.a.a3m}'}}]}, {});
assert.deepStrictEqual(g.nodes.map(n => n.tool), ['msa', 'local.qc']);
const g2 = L.layoutDag(null, {a: {capability: 'fold_monomer', tool: null}});
assert.strictEqual(g2.nodes[0].tool, 'fold_monomer');
"""


class DashboardRouteTest(unittest.TestCase):
    def test_the_ledger_page_has_one_script_and_no_html_sinks(self):
        html = DASH.read_text()
        self.assertEqual(html.count("<script"), 1)
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
            self.assertNotIn(sink, html)
        self.assertNotRegex(html, r"""<[a-z]+[^>]*\son[a-z]+\s*=""")
        self.assertIn("Workflow", html)
        self.assertIn("/runs/", html)


if __name__ == "__main__":
    unittest.main()
