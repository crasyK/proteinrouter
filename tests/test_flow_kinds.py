"""Run kinds and arms: validation, state, /runs, run.queued, /schema.json. Display-only: no effect on execution."""

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "src"))

from test_flow_api_edge import Env, echo, fake_catalog, spec  # noqa: E402

from proteinrouter.flow import spec as specmod  # noqa: E402
from proteinrouter.flow.skillgen import render  # noqa: E402

CAT = fake_catalog()


def check(s):
    return specmod.validate(s, CAT)


class ValidateKinds(unittest.TestCase):
    def test_known_kinds_ok(self):
        for k in specmod.KNOWN_KINDS:
            r = check(spec(echo(), kind=k))
            self.assertTrue(r["ok"], r)
            self.assertFalse([w for w in r["warnings"] if "kind" in w])

    def test_no_kind_ok(self):
        self.assertTrue(check(spec(echo()))["ok"])

    def test_unknown_wellformed_kind_warns(self):
        r = check(spec(echo(), kind="my-new-kind"))
        self.assertTrue(r["ok"], r)
        self.assertTrue(any("kind 'my-new-kind' is not one of the known kinds" in w and "generic view" in w for w in r["warnings"]), r["warnings"])

    def test_bad_kind_errors(self):
        for bad in (5, None, ["validation"], {}, True, "", "a", "Validation", "has space", "under_score", "1abc", "-abc", "x" * 41, "café"):
            r = check(spec(echo(), kind=bad))
            self.assertFalse(r["ok"], bad)
            self.assertTrue(any(e.startswith("kind must be a slug") for e in r["errors"]), (bad, r["errors"]))

    def test_kind_length_edges(self):
        self.assertTrue(check(spec(echo(), kind="ab"))["ok"])
        self.assertTrue(check(spec(echo(), kind="a" + "b" * 39))["ok"])

    def test_bad_arm_errors(self):
        for bad in (5, None, ["a"], "", "Rfd4", "1x", "has space", "x" * 33, "_x"):
            r = check(spec(echo(arm=bad)))
            self.assertFalse(r["ok"], bad)
            self.assertTrue(any("step `a`: arm must be a slug" in e for e in r["errors"]), (bad, r["errors"]))

    def test_good_arms(self):
        for good in ("rfd4", "rfd3_mpnn", "zn-hot", "a", "a" * 32):
            self.assertTrue(check(spec(echo(arm=good)))["ok"], good)

    def test_arm_does_not_change_plan(self):
        steps = lambda **kw: [echo("a"), echo("b", "${steps.a.value}", **kw), echo("c", "${steps.a.value}", **kw)]  # noqa: E731
        plain = check(spec(*steps()))
        armed = check(spec(*steps(arm="rfd4")))
        self.assertTrue(plain["ok"] and armed["ok"])
        self.assertEqual(plain["plan"], armed["plan"])

    def test_skill_lists_kinds(self):
        text = render(CAT)
        self.assertIn("### Run kinds and arms", text)
        for k in specmod.KNOWN_KINDS:
            self.assertIn(f"`{k}`", text)


class KindsHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = Env()

    @classmethod
    def tearDownClass(cls):
        cls.env.close()

    def test_kind_in_state_list_detail_and_event(self):
        r = self.env.submit(spec(echo(arm="rfd4"), kind="generator-comparison"))
        self.assertEqual(r.status, 202, r.text)
        rid = r.json()["id"]
        state = self.env.wait(rid)
        self.assertEqual(state["status"], "succeeded")
        self.assertEqual(state["kind"], "generator-comparison")
        on_disk = json.loads((Path(self.env.tmp.name) / rid / "state.json").read_text())
        self.assertEqual(on_disk["kind"], "generator-comparison")
        item = next(x for x in self.env.req("GET", "/runs").json()["runs"] if x["id"] == rid)
        self.assertEqual(item["kind"], "generator-comparison")
        evs = self.env.req("GET", f"/runs/{rid}/events", headers={"Accept": "application/json"}).json()["events"]
        queued = next(e for e in evs if e["type"] == "run.queued")
        self.assertEqual(queued["data"]["kind"], "generator-comparison")
        self.assertEqual(sorted(queued["data"]), ["kind", "name", "submitted_by"])
        self.assertEqual(self.env.req("GET", f"/runs/{rid}/spec").json()["steps"][0]["arm"], "rfd4")

    def test_null_without_kind(self):
        rid = self.env.submit(spec(echo())).json()["id"]
        self.assertIsNone(self.env.wait(rid)["kind"])
        item = next(x for x in self.env.req("GET", "/runs").json()["runs"] if x["id"] == rid)
        self.assertIn("kind", item)
        self.assertIsNone(item["kind"])
        evs = self.env.req("GET", f"/runs/{rid}/events", headers={"Accept": "application/json"}).json()["events"]
        queued = next(e for e in evs if e["type"] == "run.queued")
        self.assertIn("kind", queued["data"])
        self.assertIsNone(queued["data"]["kind"])

    def test_malformed_rejected_with_422(self):
        for s in (spec(echo(), kind="Bad Kind"), spec(echo(), kind=3), spec(echo(arm="Up"))):
            r = self.env.submit(s)
            self.assertEqual(r.status, 422, r.text)
            self.assertFalse(r.json()["ok"])

    def test_unknown_kind_accepted_with_warning(self):
        r = self.env.submit(spec(echo(), kind="brand-new"))
        self.assertEqual(r.status, 202, r.text)
        state = self.env.wait(r.json()["id"])
        self.assertEqual(state["kind"], "brand-new")
        self.assertTrue(any("brand-new" in w for w in state["warnings"]))
        v = self.env.req("POST", "/validate", {"spec": spec(echo(), kind="brand-new")}).json()
        self.assertTrue(v["ok"])
        self.assertTrue(any("not one of the known kinds" in w for w in v["warnings"]))

    def test_old_state_without_kind_listed(self):
        rid = self.env.submit(spec(echo())).json()["id"]
        self.env.wait(rid)
        path = Path(self.env.tmp.name) / rid / "state.json"
        state = json.loads(path.read_text())
        del state["kind"]
        path.write_text(json.dumps(state, indent=1) + " ")  # new size and mtime: the cached summary must refresh
        item = next(x for x in self.env.req("GET", "/runs").json()["runs"] if x["id"] == rid)
        self.assertIsNone(item["kind"])
        self.assertIsNone(self.env.req("GET", f"/runs/{rid}").json()["kind"])
        state["kind"] = "validation"
        path.write_text(json.dumps(state, indent=1) + "  ")
        item = next(x for x in self.env.req("GET", "/runs").json()["runs"] if x["id"] == rid)
        self.assertEqual(item["kind"], "validation")

    def test_arm_no_effect_on_execution(self):
        def build(arm):
            kw = {"arm": arm} if arm else {}
            return spec(echo("a"), echo("b", "${steps.a.value}", **kw), echo("c", "${steps.b.value}", **kw), echo("d", "${steps.a.value}"))

        out = []
        for arm in (None, "rfd4"):
            rid = self.env.submit(build(arm)).json()["id"]
            state = self.env.wait(rid)
            self.assertEqual(state["status"], "succeeded")
            evs = self.env.req("GET", f"/runs/{rid}/events", headers={"Accept": "application/json"}).json()["events"]
            order = [e["step"] for e in evs if e["type"] == "step.finished"]
            self.assertLess(order.index("a"), order.index("b"))
            self.assertLess(order.index("b"), order.index("c"))
            out.append({sid: (s["status"], s.get("tool")) for sid, s in state["steps"].items()})
        self.assertEqual(out[0], out[1])

    def test_arm_ignored_by_idempotency(self):
        s1 = spec(echo(), kind="validation")
        r1 = self.env.submit(s1, key="k-kind-1")
        self.assertEqual(r1.status, 202)
        r2 = self.env.submit(s1, key="k-kind-1")
        self.assertEqual(r2.status, 200)
        self.assertEqual(r2.json()["id"], r1.json()["id"])
        r3 = self.env.submit(spec(echo(), kind="metal-site"), key="k-kind-1")  # a different body is still a conflict
        self.assertEqual(r3.status, 409)

    def test_schema_describes_kind_and_arm(self):
        r = self.env.req("GET", "/schema.json", token=None)
        self.assertEqual(r.status, 200)
        sch = r.json()
        kind = sch["properties"]["kind"]
        self.assertEqual(kind["type"], "string")
        self.assertEqual(kind["pattern"], specmod.KIND_RE.pattern)
        for k in specmod.KNOWN_KINDS:
            self.assertIn(k, kind["description"])
        arm = sch["properties"]["steps"]["items"]["properties"]["arm"]
        self.assertEqual(arm["type"], "string")
        self.assertEqual(arm["pattern"], specmod.ARM_RE.pattern)


if __name__ == "__main__":
    unittest.main()
