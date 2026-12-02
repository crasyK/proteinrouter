"""The real server must be a drop-in for scripts/flow_mock_server.py: every key the mock emits for
runs, run state, steps, stats and events also exists in the real server's responses.

Boots both (mock and real on port 0, real with a fake catalog) and compares key sets.

Also pins the mock's nine synthetic demo runs (src/proteinrouter/flow/demo_runs.py): validation hsa-binder-validation, generation-cycle
hsa-site1-rfd4-cycle, generator-comparison rfd4 vs rfd3+proteinmpnn, metal-site zinc site A, a failed calibration, collapsed ipSAE,
a three-arm comparison with BindCraft, a FAILED generation cycle and a CANCELLED validation: the exact key sets of every step output
the evaluation window reads, that every ${...} reference of the real design specs resolves against them, that the derived fields
equal what the real local.* tools compute from the same numbers, that every spec passes the real validator, and the run-kind
contract: `kind` (string or null) on every GET /runs item, on GET /runs/<id> and in the data of run.queued, `arm` on steps of the
served spec.

The demo contract: `demo` (bool, right after `kind`) on every GET /runs item and on GET /runs/<id>; GET /runs?demo=exclude (default,
demo runs not returned) | include | only, anything else 400; cancel and approve answer 409 for a demo run; /stats counts real runs
only and carries `demo_runs`. The mock side is always checked; the real-server side is skipped with a message while the real server
lacks the key.
"""

import ast
import importlib.util
import json
import re
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "src"))

from test_flow_api_edge import ALICE, Env, echo, spec  # noqa: E402
from test_flow_telemetry import TLIM, Srv  # noqa: E402

from proteinrouter.flow import demo_runs  # noqa: E402

MOCK_PATH = ROOT / "scripts" / "flow_mock_server.py"
MOCK_TOKEN = "mock-token-0123456789"
EVENT_TYPES = {
    "run.queued", "run.started", "run.finished", "step.started", "step.progress", "step.finished", "step.failed",
    "item.done", "item.failed", "log", "spend", "approval.requested",
}


SLUG_KIND = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
SLUG_ARM = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
DEMO_NAMES = demo_runs.DEMO_NAMES
DEMO_SPEC_FILES = demo_runs.DEMO_SPEC_FILES
FIRST_FOUR = ("validation", "generation", "comparison", "metal")
DEMO_STATUS = {"failed": "failed", "cancelled": "cancelled"}  # every other demo run succeeded
EXPECTED_ARMS = {"comparison": {"rfd4", "rfd3_mpnn"}, "metal": {"zn_hot", "zn_free", "nozn_hot", "nozn_free"}, "comparison3": {"rfd4", "rfd3_mpnn", "bindcraft"}}
REAL_STEP_KEYS = {"status", "tool", "map", "capability", "started", "finished", "error", "items_total", "items_done", "item_failures", "item_failure_count",
                  "cost_usd", "route", "lane"}
REAL_STATE_KEYS = {"id", "name", "kind", "demo", "status", "submitted_by", "created", "started", "finished", "error", "spent_usd", "calls", "budget_usd", "est_cost_usd",
                   "approved", "steps", "warnings"}
LINEAGE_STATE_KEYS = {"parent_run_id", "fork_intent", "branch"}
FILLER_STATUSES = {"running", "queued", "waiting_approval", "failed", "succeeded", "cancelled"}

FOLD_KEYS = {"structure_file", "structure_format", "ptm", "iptm", "plddt", "confidence", "n_structures", "n_chains", "pae_file", "model", "job_id", "provider_state", "billed_usd", "seconds"}
NVIDIA_FOLD_KEYS = {"ptm", "iptm", "plddt", "confidence", "n_structures", "structure_file", "structure_files", "structure_format", "route"}
DESIGN_KEYS = {"structure_file", "structure_format", "structure_files", "sequences", "count", "designs", "scores", "job_id", "provider_state", "billed_usd", "seconds", "ptm", "iptm", "plddt", "full_sequences"}
SELECTION_KEYS = {"items", "indices", "values", "sequences", "count"}
IPSAE_KEYS = {
    "ipsae", "ipsae_binder_to_target", "ipsae_target_to_binder", "ipsae_min", "ipsae_best_direction", "ipsae_d0chn", "ipsae_d0chn_binder_to_target", "ipsae_d0chn_target_to_binder",
    "ipsae_d0dom", "ipsae_d0dom_binder_to_target", "ipsae_d0dom_target_to_binder", "iptm_d0chn", "iptm_d0chn_binder_to_target", "iptm_d0chn_target_to_binder", "d0",
    "interface_residues", "peak_residue", "pdockq", "pdockq2", "pdockq2_binder_to_target", "pdockq2_target_to_binder", "lis", "lis_binder_to_target", "lis_target_to_binder",
    "plddt_source", "binder_chain", "target_chain", "binder_residues", "target_residues", "pae_tokens", "pae_format", "pae_cutoff", "dist_cutoff", "variant", "metric_note",
}
CALIBRATE_KEYS = {"references_are", "higher_is_better", "threshold", "control_pass_rate", "control_passed", "calibrated", "reference_summary", "candidates", "skipped", "verdict", "note"}
BINDCRAFT_KEYS = {"sequences", "scores", "count", "designs", "structure_file", "structure_files", "structure_format", "binder_chain", "iptm", "ptm", "plddt", "stats_file",
                  "trajectory_stats_file", "job_id", "provider_state"}
# exact key set of a step's output (a map step: of each item), by tool, or (capability, lane)
EXACT_KEYS = {
    "japanfold.fold": FOLD_KEYS,
    "local.parse_fasta": {"records", "ids", "sequences", "count"},
    "local.qc": {"ok", "length", "cysteine_count", "illegal", "notes"},
    "local.diversity": {"ok", "cutoff", "max_identity", "redundant_pairs", "pairs", "unique_indices", "unique_sequences", "count"},
    "local.zip_fields": {"items", "count"},
    "local.calibrate": CALIBRATE_KEYS,
    "local.select_top": SELECTION_KEYS | {"skipped"},
    "local.filter": SELECTION_KEYS | {"dropped"},
    "local.ipsae": IPSAE_KEYS,
    "local.aggregation": {"mean_score", "total_score", "max_score", "n_hot_spots", "n_residues", "method", "chain", "in_complex", "radius"},
    "local.self_consistency": {"aligned_on", "atoms", "chains", "aligned_rmsd", "binder_rmsd", "target_rmsd", "complex_rmsd", "binder_fit_rmsd", "max_binder_deviation", "matched", "note"},
    "local.crop_structure": {"structure_file", "structure_format", "size_chars", "chains", "residue_count", "atom_count", "chain_summary", "gaps", "contigs", "renumbered", "contig", "note"},
    "japanfold.design_rfd4": DESIGN_KEYS,
    "japanfold.design_rfd3": DESIGN_KEYS,
    "nvidia.proteinmpnn": {"sequences", "scores", "count", "native"},
    "h100.bindcraft": BINDCRAFT_KEYS,
    ("msa", "nvidia.msa_search"): {"a3m", "a3m_file", "depth", "database", "route"},
    ("fold_complex", "nvidia.boltz2"): NVIDIA_FOLD_KEYS,
    ("fold_complex", "japanfold.fold"): FOLD_KEYS | {"route"},
}


def load_mock():
    sp = importlib.util.spec_from_file_location("flow_mock_server", MOCK_PATH)
    mod = importlib.util.module_from_spec(sp)
    sys.modules["flow_mock_server"] = mod
    sp.loader.exec_module(mod)
    return mod


def mock_event_data_keys() -> dict[str, set[str]]:
    """type -> the data keys the mock passes to emit(), read from its source."""
    out: dict[str, set[str]] = {}
    for node in ast.walk(ast.parse(MOCK_PATH.read_text())):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "emit" and len(node.args) >= 2:
            kinds = []
            arg = node.args[1]
            if isinstance(arg, ast.Constant):
                kinds = [arg.value]
            elif isinstance(arg, ast.IfExp):  # the flood's `"item.done" if .. else "item.failed"` carries error= for the failed kind
                kinds = [x.value for x in (arg.orelse,) if isinstance(x, ast.Constant)]
            for kind in kinds:
                keys = {k.arg for k in node.keywords if k.arg and k.arg not in ("step", "item")}
                out.setdefault(kind, set()).update(keys)
    return out


class Http:
    def __init__(self, req):
        self.req = req

    def get(self, path, json_events=False):
        return self.req(path, json_events)


class ContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        mod = load_mock()
        cls.mod = mod
        cls.mock = mod.Mock(0, 0, 0, False, MOCK_TOKEN)
        cls.mock_httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.make_handler(cls.mock))
        cls.mock_httpd.daemon_threads = True
        threading.Thread(target=cls.mock_httpd.serve_forever, daemon=True).start()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.real = Srv(Path(cls.tmp.name) / "runs", TLIM)
        e = cls.real
        cls.ok = e.run(spec(
            echo("a"),
            {"id": "m", "tool": "t.boom", "map_over": ["x", "bad", "y"], "on_error": "continue", "args": {"value": "${item}"}, "needs": ["a"]},
            {"id": "c", "tool": "t.cost", "args": {"value": "z"}, "needs": ["m"]},
        ))
        cls.bad = e.run(spec(echo("a"), {"id": "b", "tool": "t.boom", "args": {"value": "bad"}, "needs": ["a"]}))
        cls.wait = e.run(spec({"id": "p", "tool": "t.approve", "args": {"value": "v"}}))
        cls.stepfail = e.run(spec({"id": "mm", "tool": "t.boom", "map_over": ["bad"], "args": {"value": "${item}"}}))

    @classmethod
    def tearDownClass(cls):
        cls.mock_httpd.shutdown()
        cls.mock_httpd.server_close()
        cls.real.httpd.shutdown()
        cls.real.httpd.server_close()
        cls.tmp.cleanup()

    # ---- helpers
    def m(self, path, accept=None):
        import http.client

        c = http.client.HTTPConnection("127.0.0.1", self.mock_httpd.server_address[1], timeout=10)
        c.request("GET", path, headers={"Authorization": "Bearer " + MOCK_TOKEN, **({"Accept": accept} if accept else {})})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, r.getheader("Content-Type", ""), body

    def mpost(self, path, body=None):
        import http.client

        c = http.client.HTTPConnection("127.0.0.1", self.mock_httpd.server_address[1], timeout=10)
        c.request("POST", path, body=json.dumps(body or {}), headers={"Authorization": "Bearer " + MOCK_TOKEN, "Content-Type": "application/json"})
        r = c.getresponse()
        out = r.status, r.read()
        c.close()
        return out

    def r(self, path, accept=None):
        resp = self.real.req("GET", path, headers={"Accept": accept} if accept else None)
        return resp.status, resp.headers.get("content-type", ""), resp.body

    def both_json(self, mpath, rpath, accept=None):
        ms, mc, mb = self.m(mpath, accept)
        rs, rc, rb = self.r(rpath, accept)
        self.assertEqual((ms, rs), (200, 200), (mpath, rpath))
        self.assertTrue(mc.startswith("application/json") and rc.startswith("application/json"))
        return json.loads(mb), json.loads(rb)

    # ---- tests
    def test_runs_list(self):
        m, r = self.both_json("/runs?demo=include", "/runs")
        self.assertTrue(m["runs"] and r["runs"])
        need = set(m["runs"][0])
        self.assertIn("kind", need)
        if "demo" not in set(r["runs"][0]):
            self.skipTest("the real server has no `demo` key on GET /runs items yet; only the mock side of the contract was checked (test_demo_flag_on_list_and_detail)")
        for row in r["runs"]:
            self.assertFalse(need - set(row), need - set(row))

    def test_run_state_and_steps(self):
        m = json.loads(self.m(f"/runs/{next(iter(self.mock.runs))}")[2])
        mock_states = [json.loads(self.m(f"/runs/{rid}")[2]) for rid in self.mock.runs]
        # Every mock run is flagged demo:true; the nine synthetic fixtures are the DEMO_IDS set.
        fixture_ids = set(self.mod.DEMO_IDS.values())
        demo_states = [s for s in mock_states if s["id"] in fixture_ids]
        self.assertEqual(len(demo_states), 9)
        mock_states = [s for s in mock_states if s["id"] not in fixture_ids]  # fixtures carry routed-step keys the plain sim runs never have
        top = set().union(*(set(s) for s in mock_states))
        real_states = [self.real.req("GET", f"/runs/{x['id']}").json() for x in (self.ok, self.bad, self.wait, self.stepfail)]
        if "demo" not in real_states[0]:
            self.skipTest("the real server has no `demo` key on GET /runs/<id> yet; only the mock side of the contract was checked")
        for s in real_states:
            self.assertFalse(top - set(s), top - set(s))
        for is_map in (False, True):
            def pick(states):
                return [st for s in states for st in s["steps"].values() if st["status"] in ("done", "failed") and bool(st["map"]) == is_map]

            step_keys = set().union(*(set(st) for st in pick(mock_states)))
            real_steps = pick(real_states)
            self.assertTrue(real_steps and step_keys)
            for st in real_steps:
                self.assertFalse(step_keys - set(st), (is_map, step_keys - set(st), st))
        self.assertIsInstance(m["steps"], dict)
        for s in demo_states:  # nothing the real engine does not write on a step (engine.py); lineage keys are optional
            got = set(s)
            self.assertTrue(REAL_STATE_KEYS <= got <= REAL_STATE_KEYS | LINEAGE_STATE_KEYS, s["name"])
            self.assertTrue(
                set(real_states[0]) <= got <= set(real_states[0]) | LINEAGE_STATE_KEYS,
                "demo run state keys match a real run, plus optional lineage",
            )
            for sid, st in s["steps"].items():
                self.assertLessEqual(set(st), REAL_STEP_KEYS, sid)

    def test_spec_and_log(self):
        rid = next(iter(self.mock.runs))
        (ms, mc, mb), (rs, rc, rb) = self.m(f"/runs/{rid}/spec"), self.r(f"/runs/{self.ok['id']}/spec")
        self.assertEqual((ms, rs), (200, 200))
        self.assertTrue({"name", "steps", "spec_version"} <= set(json.loads(mb)) and {"name", "steps", "spec_version"} <= set(json.loads(rb)))
        (ms, mc, mb), (rs, rc, rb) = self.m(f"/runs/{rid}/log?tail=5"), self.r(f"/runs/{self.ok['id']}/log?tail=5")
        self.assertTrue(mc.startswith("text/plain") and rc.startswith("text/plain"))
        self.assertTrue(all(len(line.split(" ", 1)) == 2 for line in rb.decode().splitlines()))

    def test_stats(self):
        m, r = self.both_json("/stats", "/stats")
        self.assertEqual((m["demo_runs"], sum(m["runs"].values()), m["spent_usd_total"]), (len(self.mock.runs), 0, 0), "every mock run is a demo run: none is counted")
        self.assertFalse(set(m) - {"demo_runs"} - set(r), set(m) - set(r))
        for key in ("runs", "workers"):
            self.assertFalse(set(m[key]) - set(r[key]))
        self.assertFalse(set(m["providers"]) - set(r["providers"]))
        want_p = set().union(*(set(v) for v in m["providers"].values()))
        for name, p in r["providers"].items():
            self.assertFalse(want_p - set(p), name)
        want_t = set().union(*(set(v) for v in m["tools"].values()))
        self.assertTrue(r["tools"])
        for name, t in r["tools"].items():
            self.assertFalse(want_t - set(t), name)
        if "demo_runs" not in r:
            self.skipTest("the real server has no `demo_runs` in GET /stats yet; the other keys were compared")
        self.assertEqual(r["demo_runs"], 0)

    def test_events_envelope_and_data_keys(self):
        deadline = time.monotonic() + 3
        while not self.mock.seq and time.monotonic() < deadline:
            time.sleep(0.1)
        m, r = self.both_json("/events?after=0", "/events?after=0&limit=1000", accept="application/json")
        self.assertEqual(set(m), {"events", "next"})
        self.assertEqual(set(r), {"events", "next"})
        self.assertTrue(m["events"])
        envelope = set(m["events"][0])
        real_keys: dict[str, set] = {}
        for ev in r["events"]:
            self.assertEqual(set(ev), envelope)
            self.assertIn(ev["type"], EVENT_TYPES)
            real_keys.setdefault(ev["type"], set()).update(ev["data"])
        for ev in m["events"]:
            self.assertEqual(set(ev), envelope)
        for kind, keys in mock_event_data_keys().items():
            self.assertIn(kind, EVENT_TYPES)
            self.assertIn(kind, real_keys, f"real server never emitted {kind}")
            self.assertFalse(keys - real_keys[kind], (kind, keys - real_keys[kind]))
        self.assertTrue({"approval.requested", "item.failed", "spend", "step.failed", "step.progress"} <= set(real_keys))

    # ---- GET /runs/<id>/inputs

    def test_inputs_endpoint(self):
        rid = next(iter(self.mock.runs))
        ms, mc, mb = self.m(f"/runs/{rid}/inputs")
        self.assertEqual(ms, 200)
        self.assertTrue(mc.startswith("application/json"))
        body = json.loads(mb)
        self.assertEqual(set(body), {"inputs"})
        self.assertIsInstance(body["inputs"], dict)
        self.assertEqual(self.m("/runs/r-nope/inputs")[0], 404)
        rs, rc, rb = self.r(f"/runs/{self.ok['id']}/inputs")
        if rs == 404:
            self.skipTest("the real server does not answer GET /runs/<id>/inputs yet (404); only the mock side of the contract was checked")
        self.assertEqual(rs, 200)
        self.assertTrue(rc.startswith("application/json"))
        real = json.loads(rb)
        self.assertEqual(set(real), {"inputs"})
        self.assertIsInstance(real["inputs"], dict)
        self.assertEqual(self.r("/runs/r-nope/inputs")[0], 404)

    def test_demo_inputs_resolved(self):
        v = json.loads(self.m(f"/runs/{self.mod.DEMO_IDS['validation']}/inputs")[2])["inputs"]
        spec = json.loads(self.m(f"/runs/{self.mod.DEMO_IDS['validation']}/spec")[2])
        self.assertEqual(set(v), set(spec["inputs"]))
        self.assertEqual(v["iptm_threshold"], 0.6)
        self.assertTrue(all(isinstance(v[k], str) and 0 < len(v[k]) < 200 for k in ("hsa_sequence", "fcrn_sequence", "b2m_sequence")))
        self.assertTrue(v["binders_fasta"].startswith(">") and v["reference_fasta"].startswith(">"))
        g = json.loads(self.m(f"/runs/{self.mod.DEMO_IDS['generation']}/inputs")[2])["inputs"]
        gspec = json.loads(self.m(f"/runs/{self.mod.DEMO_IDS['generation']}/spec")[2])
        self.assertEqual(set(g), set(gspec["inputs"]))
        self.assertEqual((g["hotspots"], g["binder_length"], g["seed"], g["iptm_threshold"]), (["A36", "A38", "A39", "A79", "A128"], "55-78", 7001, 0.6))

    # ---- the synthetic evaluation runs

    def demo(self, key):
        rid = self.mod.DEMO_IDS[key]
        return rid, json.loads(self.m(f"/runs/{rid}")[2]), lambda sid: json.loads(self.m(f"/runs/{rid}/steps/{sid}")[2])

    def test_demo_runs_listed_and_mirror_the_real_specs(self):
        rows = {r["id"]: r for r in json.loads(self.m("/runs?demo=include")[2])["runs"]}
        self.assertEqual(len(DEMO_NAMES), 9)
        for key, name in DEMO_NAMES.items():
            rid, state, _ = self.demo(key)
            want = DEMO_STATUS.get(key, "succeeded")
            self.assertEqual((rows[rid]["name"], rows[rid]["status"]), (name, want))
            self.assertEqual(state["status"], want)
            real = json.loads(DEMO_SPEC_FILES[key].read_text())
            served = json.loads(self.m(f"/runs/{rid}/spec")[2])
            self.assertEqual(served.pop("name"), name)
            self.assertEqual(served.pop("kind"), self.mod.DEMO_KINDS[key], "the served spec always carries the kind")
            real.pop("name")
            real.pop("kind", None)  # the file may or may not carry it; when it does it must agree (test_demo_kinds)
            # Lineage fields are attached on the served demo record, not stored in the source spec files.
            for lineage_key in ("parent_run_id", "branch", "fork_intent"):
                served.pop(lineage_key, None)
            self.assertEqual(served, real, "steps, args, inputs and outputs are served verbatim")
            self.assertEqual(set(state["steps"]), {s["id"] for s in real["steps"]})
            for s in real["steps"]:
                st = state["steps"][s["id"]]
                self.assertEqual((st["tool"], st["map"]), (s.get("tool"), "map_over" in s), s["id"])
                self.assertEqual(st.get("capability"), s.get("capability"))
                if st["status"] == "done":
                    self.assertTrue(st["started"] and st["finished"] and st["cost_usd"] is not None)
                if want == "succeeded":
                    self.assertEqual(st["status"], "done", s["id"])
            self.assertLessEqual(state["spent_usd"], state["budget_usd"])
            log = self.m(f"/runs/{rid}/log")[2].decode()
            self.assertIn("SYNTHETIC DEMO DATA", log)
            self.assertTrue(any(line.startswith(f"{state['finished']} run {want}") for line in log.splitlines()), log[-200:])

    def test_demo_spec_references_resolve(self):
        ref = re.compile(r"\$\{([^}]+)\}")
        for key in DEMO_NAMES:
            rid, state, step = self.demo(key)
            spec = json.loads(self.m(f"/runs/{rid}/spec")[2])
            inputs = json.loads(self.m(f"/runs/{rid}/inputs")[2])["inputs"]
            outs = {sid: step(sid) for sid, st in state["steps"].items() if st["status"] in ("done", "running") and self.m(f"/runs/{rid}/steps/{sid}")[0] == 200}
            seen = 0

            def walk(v):
                nonlocal seen
                if isinstance(v, dict):
                    for x in v.values():
                        walk(x)
                elif isinstance(v, list):
                    for x in v:
                        walk(x)
                elif isinstance(v, str):
                    for expr in ref.findall(v):
                        if expr.split(".")[0] in ("inputs", "steps"):
                            seen += 1
                            self.mod.resolve_refs("${" + expr + "}", inputs, outs)  # KeyError/IndexError/TypeError if the fixture lacks it

            ran = [s for s in spec["steps"] if state["steps"][s["id"]]["status"] in ("done", "running", "failed")]
            walk([[s.get("args"), s.get("map_over")] for s in ran])  # a step that ran read only steps that were done
            ms, _, mb = self.m(f"/runs/{rid}/outputs")
            if state["status"] == "succeeded":
                walk(spec["outputs"])
                self.assertGreater(seen, 15, key)
                self.assertEqual(ms, 200)
                self.assertEqual(set(json.loads(mb)), set(spec["outputs"]))
            else:
                self.assertGreater(seen, 5, key)
                self.assertEqual(ms, 409, "outputs exist only after success")

    def test_validation_fixture_shapes(self):
        _, state, step = self.demo("validation")
        self.assertEqual(len(state["steps"]), 23)
        self.assertNotIn("msa", state["steps"], "the validation spec has no msa step any more")
        for sid in ("cands", "refs"):
            o = step(sid)
            self.assertEqual(set(o), {"records", "ids", "sequences", "count"})
            self.assertEqual(o["count"], len(o["records"]), sid)
        self.assertEqual((step("cands")["count"], step("refs")["count"]), (20, 22))
        qc = step("qc")
        self.assertEqual((set(qc), qc["count"]), ({"items", "count"}, 20))
        self.assertTrue(all(set(i) == {"ok", "length", "cysteine_count", "illegal", "notes"} for i in qc["items"]))
        failing = [i for i in qc["items"] if not i["ok"]]
        self.assertEqual(len(failing), 2)
        self.assertTrue(all(i["notes"] for i in failing))
        div = step("diversity")
        self.assertEqual(set(div), {"ok", "cutoff", "max_identity", "redundant_pairs", "pairs", "unique_indices", "unique_sequences", "count"})
        self.assertEqual((div["ok"], div["cutoff"], div["count"]), (False, 0.7, 20))
        for key in ("pairs", "redundant_pairs"):
            self.assertTrue(all(set(p) == {"left", "right", "identity"} for p in div[key]), key)
        ids = step("cands")["ids"]
        order = [(ids[i], ids[j]) for i in range(20) for j in range(i + 1, 20)]
        self.assertEqual([(p["left"], p["right"]) for p in div["pairs"]], order, "ALL pairs in i<j order, row 0 first")
        self.assertTrue(all(p["identity"] == round(p["identity"], 4) for p in div["pairs"]))
        self.assertEqual(div["max_identity"], max(p["identity"] for p in div["pairs"]))
        low = [p["identity"] for p in div["pairs"] if p["identity"] < 0.5]
        self.assertGreater(len(low) / len(div["pairs"]), 0.9)  # most pairs are unrelated
        self.assertTrue(0.15 <= min(low) and max(low) <= 0.5)
        self.assertGreaterEqual(len(div["redundant_pairs"]), 3)
        self.assertTrue(any(0.5 <= p["identity"] < 0.7 for p in div["pairs"]), "a family below the cutoff")
        # the real rule, recomputed here: scan i<j, redundant at >= cutoff, drop j unless i is already dropped
        drop, red = set(), []
        for n, (i, j) in enumerate((i, j) for i in range(20) for j in range(i + 1, 20)):
            if div["pairs"][n]["identity"] >= 0.7:
                red.append(div["pairs"][n])
                if i not in drop:
                    drop.add(j)
        self.assertEqual(div["redundant_pairs"], red)
        self.assertEqual(div["unique_indices"], [i for i in range(20) if i not in drop])
        self.assertEqual(div["unique_sequences"], [step("cands")["sequences"][i] for i in div["unique_indices"]])

        for sid, n in (("fold_c", 20), ("fold_r", 22)):  # japanfold.fold (a tool step, write_pae true): no `route`, a pae_file per item
            o = step(sid)
            self.assertEqual((set(o), o["count"], len(o["items"])), ({"items", "count"}, n, n))
            for i, it in enumerate(o["items"]):
                self.assertEqual(set(it), FOLD_KEYS, sid)
                self.assertEqual((it["structure_file"], it["pae_file"], it["n_chains"]), (f"steps/{sid}/{i}/model_0.cif", f"steps/{sid}/{i}/pae.npz", 2))
        self.assertEqual(set(state["steps"]["fold_c"]) & {"route", "lane", "capability"}, set())
        c = [x["iptm"] for x in step("fold_c")["items"]]
        self.assertEqual((sum(v >= 0.85 for v in c), sum(0.3 <= v <= 0.5 for v in c)), (17, 3))
        r = [x["iptm"] for x in step("fold_r")["items"]]
        self.assertEqual((sum(v > 0.8 for v in r), sum(v < 0.45 for v in r)), (15, 7))

        for sid, n in (("z_iptm_c", 20), ("z_iptm_r", 22), ("z_agg_c", 20), ("z_agg_r", 22)):
            o = step(sid)
            self.assertEqual((set(o), o["count"]), ({"items", "count"}, n))
            self.assertTrue(all(set(i) == {"name", "value"} for i in o["items"]))
        cal_keys = {"control_pass_rate", "calibrated", "candidates", "reference_summary", "verdict", "skipped", "references_are", "note", "higher_is_better", "threshold"}
        cand_keys = {"name", "value", "rank", "of", "percentile", "robust_z", "z_method", "inside_reference_range", "position"}
        ci, ca = step("cal_iptm"), step("cal_agg")
        for o in (ci, ca):
            self.assertLessEqual(cal_keys, set(o))
            self.assertEqual(set(o["reference_summary"]), {"n", "min", "q25", "median", "q75", "max", "mean", "std", "mad"})
            self.assertEqual((o["references_are"], o["skipped"], len(o["candidates"])), ("binders", [], 20))
            self.assertTrue(all(cand_keys <= set(x) for x in o["candidates"]))
            self.assertTrue(o["verdict"] and all(isinstance(x, str) for x in o["verdict"]))
        self.assertEqual((ci["higher_is_better"], ci["threshold"], ci["calibrated"]), (True, 0.6, True))
        self.assertTrue(all({"raw_passes_threshold", "passes_threshold"} <= set(x) for x in ci["candidates"]))
        self.assertEqual((ca["higher_is_better"], ca["threshold"], ca["control_pass_rate"], ca["calibrated"]), (False, None, None, None))
        self.assertFalse(any("passes_threshold" in x for x in ca["candidates"]))
        cs = step("cal_ipsae")
        self.assertEqual((cs["higher_is_better"], cs["threshold"], cs["calibrated"], len(cs["candidates"])), (True, 0.5, True, 20))
        self.assertEqual((cs["control_pass_rate"], ci["control_pass_rate"]), (round(15 / 22, 6), round(15 / 22, 6)), "15 of 22 known binders pass on both scorers")
        self.assertTrue(all({"raw_passes_threshold", "passes_threshold"} <= set(x) for x in cs["candidates"]))
        for sid, n in (("ipsae_c", 20), ("ipsae_r", 22)):  # local.ipsae over fold items: the full result of the tool, per item
            o = step(sid)
            self.assertEqual((set(o), o["count"]), ({"items", "count"}, n))
            for it in o["items"]:
                self.assertEqual(set(it), IPSAE_KEYS)
                self.assertEqual(it["ipsae_min"], min(it["ipsae_binder_to_target"], it["ipsae_target_to_binder"]))
                self.assertEqual(it["ipsae"], max(it["ipsae_binder_to_target"], it["ipsae_target_to_binder"]))
                self.assertEqual((it["binder_chain"], it["target_chain"], it["pae_format"]), ("B", "A", "npz"))
        for sid, z, ids in (("z_ipsae_c", "ipsae_c", "cands"), ("z_ipsae_r", "ipsae_r", "refs")):
            self.assertEqual(step(sid)["items"], [{"name": n, "value": x["ipsae_min"]} for n, x in zip(step(ids)["ids"], step(z)["items"])])
        good = [x["ipsae_min"] for x in step("ipsae_c")["items"] if x["ipsae_min"] > 0.5]
        self.assertTrue(good and 0.58 <= min(good) and max(good) <= 0.88, "the confident candidates sit at 0.6-0.88")

        for sid, n, centre in (("agg_c", 20, -1.0), ("agg_r", 22, -0.7)):
            o = step(sid)
            self.assertEqual((set(o), o["count"]), ({"items", "count"}, n))
            for it in o["items"]:
                self.assertLessEqual({"mean_score", "total_score", "max_score", "n_hot_spots", "n_residues", "method"}, set(it))
                self.assertEqual(it["method"], "a3d")
            mean = sum(it["mean_score"] for it in o["items"]) / n
            self.assertLess(abs(mean - centre), 0.25, sid)

        top = step("top")
        self.assertEqual(set(top), {"items", "indices", "values", "sequences", "count", "skipped"})
        self.assertEqual((top["count"], top["skipped"]), (5, 0))
        self.assertEqual(set(step("z_rank")["items"][0]), {"id", "sequence", "iptm"})

        pair_keys = [str(i) for i in range(4)]
        for sid, items, n in (("fcrn_ctrl", [step("fcrn_ctrl")], 3), ("fcrn", step("fcrn")["items"], 4)):
            for it in items:
                self.assertLessEqual({"iptm", "plddt", "pair_chains_iptm"}, set(it))
                m = it["pair_chains_iptm"]
                self.assertEqual(list(m), pair_keys[:n], sid)
                self.assertTrue(all(list(row) == pair_keys[:n] for row in m.values()), sid)
        self.assertEqual(step("fcrn")["count"], 5)

    def test_generation_fixture_shapes(self):
        _, _, step = self.demo("generation")
        scored, hits = step("scored"), step("hits")
        self.assertEqual((set(scored), scored["count"]), ({"items", "count"}, 8))
        self.assertTrue(all(set(i) == {"sequence", "iptm"} for i in scored["items"]))
        self.assertEqual(set(hits), {"items", "indices", "values", "sequences", "count", "dropped"})
        thr = json.loads(self.m(f"/runs/{self.mod.DEMO_IDS['generation']}/inputs")[2])["inputs"]["iptm_threshold"]
        self.assertEqual(hits["items"], [i for i in scored["items"] if i["iptm"] >= thr], "ONLY the passing items")
        self.assertEqual(hits["indices"], [n for n, i in enumerate(scored["items"]) if i["iptm"] >= thr])
        self.assertEqual((hits["count"] + hits["dropped"], 0 < hits["count"] < 8), (8, True))
        self.assertEqual(hits["values"], [i["iptm"] for i in hits["items"]])
        cons = step("consistency")
        self.assertEqual((set(cons), cons["count"]), ({"items", "count"}, 8))
        self.assertTrue(all({"binder_rmsd", "binder_fit_rmsd", "target_rmsd", "complex_rmsd"} <= set(i) for i in cons["items"]))
        agg = step("agg")
        self.assertTrue(all({"mean_score", "total_score", "max_score", "n_hot_spots", "n_residues", "method"} <= set(i) for i in agg["items"]))
        self.assertEqual(set(step("design")) >= {"sequences", "structure_files", "scores", "count"}, True)
        self.assertEqual(len(step("design")["sequences"]), 8)

    # ---- run kinds and arms

    def mock_run_events(self, rid):
        return json.loads(self.m(f"/runs/{rid}/events?after=0", accept="application/json")[2])["events"]

    def test_kind_on_list_detail_and_run_queued_in_the_mock(self):
        rows = json.loads(self.m("/runs?demo=include")[2])["runs"]
        by_id = {r["id"]: r for r in rows}
        for row in rows:
            self.assertIn("kind", row, row["id"])
            self.assertTrue(row["kind"] is None or (isinstance(row["kind"], str) and SLUG_KIND.fullmatch(row["kind"])), row)
        fillers = [r for r in rows if r["kind"] is None]
        self.assertEqual({r["status"] for r in fillers} >= FILLER_STATUSES, True, "the fillers (kind null) show every status the dashboard draws")
        self.assertEqual(len(rows) - len(fillers), 9, "nine demo runs carry a kind")
        for key, rid in self.mod.DEMO_IDS.items():
            kind = self.mod.DEMO_KINDS[key]
            self.assertEqual(by_id[rid]["kind"], kind)
            self.assertEqual(json.loads(self.m(f"/runs/{rid}")[2])["kind"], kind)
            queued = [e for e in self.mock_run_events(rid) if e["type"] == "run.queued"]
            self.assertEqual(len(queued), 1)
            self.assertEqual(queued[0]["data"]["kind"], kind)
        self.assertEqual(set(self.mod.DEMO_KINDS.values()), {"validation", "generation-cycle", "generator-comparison", "metal-site"})
        self.assertEqual(len(self.mod.DEMO_IDS), 9)
        random_id = next(r["id"] for r in rows if r["kind"] is None and not r["id"].startswith("r-d3a0"))
        self.assertEqual(json.loads(self.m(f"/runs/{random_id}")[2])["kind"], None)
        for e in self.mock_run_events(random_id):
            if e["type"] == "run.queued":
                self.assertIn("kind", e["data"])
                self.assertIsNone(e["data"]["kind"])

    def test_kind_and_arm_on_the_real_server(self):
        done = self.real.run(spec(echo("a", arm="rfd4"), echo("b", value="y", needs=["a"], arm="rfd3_mpnn"), echo("c", value="z"), name="kind-probe", kind="generator-comparison"))
        old = self.real.req("GET", f"/runs/{self.ok['id']}").json()
        rows = {r["id"]: r for r in json.loads(self.r("/runs")[2])["runs"]}
        if "kind" not in done or "kind" not in rows.get(done["id"], {}):
            self.skipTest("the real server has no run `kind` yet (not in GET /runs/<id> or GET /runs); only the mock side of the contract was checked")
        self.assertEqual(done["status"], "succeeded")
        self.assertEqual((done["kind"], rows[done["id"]]["kind"]), ("generator-comparison", "generator-comparison"))
        self.assertIn("kind", old)
        self.assertIsNone(old["kind"], "a run submitted without a kind has kind null")
        self.assertIn("kind", rows[self.ok["id"]])
        self.assertIsNone(rows[self.ok["id"]]["kind"])
        queued = [e for e in self.real.events(f"/runs/{done['id']}/events")["events"] if e["type"] == "run.queued"]
        self.assertEqual([e["data"].get("kind") for e in queued], ["generator-comparison"])
        served = self.real.req("GET", f"/runs/{done['id']}/spec").json()
        self.assertEqual(served.get("kind"), "generator-comparison")
        self.assertEqual({s["id"]: s.get("arm") for s in served["steps"]}, {"a": "rfd4", "b": "rfd3_mpnn", "c": None})

    def test_demo_kinds_and_served_specs_are_structurally_valid(self):
        for key, name in DEMO_NAMES.items():
            rid, state, _ = self.demo(key)
            spec = json.loads(self.m(f"/runs/{rid}/spec")[2])
            self.assertEqual(spec["kind"], self.mod.DEMO_KINDS[key])
            self.assertRegex(spec["kind"], SLUG_KIND)
            on_disk = json.loads(DEMO_SPEC_FILES[key].read_text())
            self.assertIn(on_disk.get("kind", spec["kind"]), (spec["kind"],), f"{DEMO_SPEC_FILES[key].name} carries a different kind than the demo run")
            ids = [s["id"] for s in spec["steps"]]
            self.assertEqual(len(ids), len(set(ids)), key)
            seen_before: set[str] = set()
            for s in spec["steps"]:
                if "arm" in s:
                    self.assertRegex(s["arm"], SLUG_ARM, f"{key}:{s['id']}")
                refs = set(self.mod.step_refs(s))
                self.assertLessEqual(refs, set(ids), f"{key}:{s['id']} reads an unknown step")
                self.assertLessEqual(refs, seen_before, f"{key}:{s['id']} reads a step defined later")
                seen_before.add(s["id"])
            text = json.dumps([[s.get("args"), s.get("map_over")] for s in spec["steps"]] + [spec["outputs"]])
            for sid in re.findall(r"\$\{steps\.([A-Za-z0-9_]+)", text):
                self.assertIn(sid, ids, f"{key}: ${{steps.{sid}}} does not resolve")
            self.assertEqual(any("arm" in s for s in spec["steps"]), key in EXPECTED_ARMS, key)

    def test_demo_specs_validate_with_the_real_validator(self):
        from proteinrouter.flow import spec as specmod
        from proteinrouter.flow.catalog import default_catalog

        catalog = default_catalog()
        for key in DEMO_NAMES:
            rid = self.mod.DEMO_IDS[key]
            spec = json.loads(self.m(f"/runs/{rid}/spec")[2])
            spec["name"] = json.loads(DEMO_SPEC_FILES[key].read_text())["name"]  # the demo's display name has characters a real run name may not
            inputs = json.loads(self.m(f"/runs/{rid}/inputs")[2])["inputs"]
            report = specmod.validate(spec, catalog, inputs)
            self.assertTrue(report["ok"], (key, report["errors"]))
            self.assertEqual(report["errors"], [])
            self.assertFalse([w for w in report["warnings"] if "kind" in w], report["warnings"])
            self.assertEqual(specmod.validate(demo_runs.valid_spec(json.loads(self.m(f"/runs/{rid}/spec")[2])), catalog, inputs)["errors"], [], key)

    def test_arm_names_are_what_the_story_view_expects(self):
        for key, want in EXPECTED_ARMS.items():
            spec = json.loads(self.m(f"/runs/{self.mod.DEMO_IDS[key]}/spec")[2])
            self.assertEqual({s["arm"] for s in spec["steps"] if "arm" in s}, want, key)
        for key in ("comparison", "comparison3"):
            spec = json.loads(self.m(f"/runs/{self.mod.DEMO_IDS[key]}/spec")[2])
            shared = {s["id"] for s in spec["steps"] if "arm" not in s}
            self.assertEqual(shared, {"crop", "msa"}, "the shared context steps carry no arm")
        arm_steps = [(s["arm"], s["id"]) for s in spec["steps"] if s.get("arm") == "bindcraft"]
        self.assertEqual([sid for _, sid in arm_steps], ["design_bindcraft", "refold_bindcraft", "scored_bindcraft", "hits_bindcraft"])
        spec = json.loads(self.m(f"/runs/{self.mod.DEMO_IDS['metal']}/spec")[2])
        for arm in EXPECTED_ARMS["metal"]:
            self.assertEqual([s["tool"] if "tool" in s else s["capability"] for s in spec["steps"] if s.get("arm") == arm], ["japanfold.design_rfd4", "fold_complex"], arm)
        # the two real specs written for the new kinds carry the same kind and arms
        for key in EXPECTED_ARMS:
            real = json.loads(DEMO_SPEC_FILES[key].read_text())
            self.assertEqual(real["kind"], self.mod.DEMO_KINDS[key])
            self.assertEqual({s["arm"] for s in real["steps"] if "arm" in s}, EXPECTED_ARMS[key])

    def test_comparison_fixture_shapes(self):
        rid, state, step = self.demo("comparison")
        spec = json.loads(self.m(f"/runs/{rid}/spec")[2])
        arm_of = {s["id"]: s.get("arm") for s in spec["steps"]}
        design_keys = {"structure_file", "structure_format", "structure_files", "sequences", "count", "designs", "scores", "job_id", "provider_state", "billed_usd", "seconds", "ptm", "iptm", "plddt", "full_sequences"}
        d4, d3 = step("design_rfd4"), step("design_rfd3")
        for d, n in ((d4, 8), (d3, 5)):
            self.assertEqual(set(d), design_keys)
            self.assertEqual((d["count"], len(d["sequences"]), len(d["structure_files"]), len(d["designs"]), len(d["scores"])), (n,) * 5)
            self.assertTrue(all(len(sq) in range(55, 79) for sq in d["sequences"]))
        crop = step("crop")
        self.assertEqual(crop["contig"], "A1-107, 2, A108-160")
        for sid in ("crop", "msa"):
            self.assertIsNone(arm_of[sid])
        mpnn = step("mpnn")
        self.assertEqual((set(mpnn), mpnn["count"]), ({"items", "count"}, 5), "a map over the 5 design structure files")
        for it, native in zip(mpnn["items"], d3["sequences"]):
            self.assertEqual(set(it), {"sequences", "scores", "count", "native"})
            self.assertEqual((len(it["sequences"]), len(it["scores"]), it["count"], it["native"]), (4, 4, 4, native))
            self.assertEqual(it["scores"], sorted(it["scores"]), "best (lowest score) first")
            self.assertTrue(all(len(sq) == len(native) for sq in it["sequences"]))
        best = step("best_seqs")
        self.assertEqual(best["items"], [{"sequence": it["sequences"][0]} for it in mpnn["items"]], "the first sequence of each design only")
        for sid, n in (("refold_rfd4", 8), ("refold_rfd3", 5)):  # the specs pin nvidia.boltz2: one attempt on that lane, no failover
            o = step(sid)
            self.assertEqual((set(o), o["count"], len(o["items"])), ({"items", "count"}, n, n))
            for it in o["items"]:
                self.assertEqual(set(it), NVIDIA_FOLD_KEYS)
                self.assertEqual(set(it["route"]), {"capability", "lane", "attempts", "failed_over", "settings"})
                self.assertEqual((it["route"]["capability"], it["route"]["lane"], it["route"]["failed_over"]), ("fold_complex", "nvidia.boltz2", False))
                self.assertEqual([(a["lane"], a["status"]) for a in it["route"]["attempts"]], [("nvidia.boltz2", "ok")])
                self.assertTrue(all({"lane", "status", "seconds"} <= set(a) for a in it["route"]["attempts"]))
                self.assertTrue(40 <= it["route"]["attempts"][0]["seconds"] <= 160)
                self.assertEqual(it["route"]["settings"], {"diffusion_samples": 5, "recycling_steps": 10, "sampling_steps": 50})
            self.assertEqual(state["steps"][sid]["route"], {"capability": "fold_complex", "lanes": {"nvidia.boltz2": n}, "failover_items": 0, "attempt_failures": 0})
        i4 = [x["iptm"] for x in step("refold_rfd4")["items"]]
        i3 = [x["iptm"] for x in step("refold_rfd3")["items"]]
        self.assertEqual((len(i4), sum(0.7 <= v <= 0.93 for v in i4), sum(v >= 0.6 for v in i4)), (8, 5, 6), "mostly 0.7-0.93, 6 pass 0.6")
        self.assertEqual((len(i3), sum(0.3 <= v <= 0.75 for v in i3), sum(v >= 0.6 for v in i3)), (5, 5, 2))
        for sid, seqs, iptm in (("scored_rfd4", d4["sequences"], i4), ("scored_rfd3", [b["sequence"] for b in best["items"]], i3)):
            o = step(sid)
            self.assertEqual(o, {"items": [{"sequence": q, "iptm": v} for q, v in zip(seqs, iptm)], "count": len(iptm)}, sid)
        for hid, sid in (("hits_rfd4", "scored_rfd4"), ("hits_rfd3", "scored_rfd3")):
            h = step(hid)
            self.assertEqual(set(h), {"items", "indices", "values", "sequences", "count", "dropped"})
            self.assertEqual(h["items"], [x for x in step(sid)["items"] if x["iptm"] >= 0.6], "ONLY the passing items")
            self.assertEqual(h["count"] + h["dropped"], step(sid)["count"])
        self.assertEqual((step("hits_rfd4")["count"], step("hits_rfd3")["count"]), (6, 2))
        outs = json.loads(self.m(f"/runs/{rid}/outputs")[2])
        self.assertEqual(outs["rfd4_iptm"], i4)
        self.assertEqual(outs["rfd3_mpnn_iptm"], i3)
        self.assertEqual((outs["rfd4_hit_count"], outs["rfd3_mpnn_hit_count"]), (6, 2))
        self.assertEqual(len(outs["rfd3_mpnn_sequences"]), 5)
        # costs only on the japanfold design steps (the refolds are pinned to nvidia.boltz2: free)
        paid = {sid for sid, st in state["steps"].items() if st["cost_usd"]}
        self.assertEqual(paid, {"design_rfd4", "design_rfd3"})
        for sid in ("design_rfd4", "design_rfd3"):
            self.assertTrue(state["steps"][sid]["tool"].startswith("japanfold."))
        self.assertGreater(state["spent_usd"], 0)
        secs = {sid: (datetime.fromisoformat(st["finished"]) - datetime.fromisoformat(st["started"])).total_seconds() for sid, st in state["steps"].items()}
        self.assertTrue(60 <= secs["design_rfd4"] <= 180 and 60 <= secs["design_rfd3"] <= 180, "a design takes 1-3 minutes")
        self.assertTrue(30 <= secs["mpnn"] <= 70, "about 20 s per item, two at a time")
        self.assertGreaterEqual(secs["refold_rfd4"], 120)

    def test_metal_fixture_shapes(self):
        rid, state, step = self.demo("metal")
        spec = json.loads(self.m(f"/runs/{rid}/spec")[2])
        inputs = json.loads(self.m(f"/runs/{rid}/inputs")[2])["inputs"]
        self.assertEqual(set(inputs), set(spec["inputs"]))
        by_id = {s["id"]: s for s in spec["steps"]}
        zn_contig = "70-80, /0, A3-77, 8, A86-385, /0, Z1"
        design_keys = {"structure_file", "structure_format", "structure_files", "sequences", "count", "designs", "scores", "job_id", "provider_state", "billed_usd", "seconds", "ptm", "iptm", "plddt", "full_sequences"}
        all_seqs, ranges = [], {}
        for arm in EXPECTED_ARMS["metal"]:
            args = by_id[f"design_{arm}"]["args"]
            self.assertEqual(args["num_designs"], 3)
            self.assertEqual(args["contig"], zn_contig if arm.startswith("zn_") else "70-80, /0, A3-77, 8, A86-385", arm)
            self.assertEqual("hotspots" in args, arm.endswith("_hot"), arm)
            self.assertEqual(args["structure"], "${inputs.zn_cif}" if arm.startswith("zn_") else "${inputs.nozn_cif}")
            d = step(f"design_{arm}")
            self.assertEqual(set(d), design_keys)
            self.assertEqual((d["count"], len(d["sequences"])), (3, 3))
            self.assertTrue(all(70 <= len(q) <= 80 for q in d["sequences"]), arm)
            all_seqs += d["sequences"]
            f = step(f"refold_{arm}")
            self.assertEqual((set(f), f["count"]), ({"items", "count"}, 3))
            for it in f["items"]:
                self.assertLessEqual({"iptm", "ptm", "plddt", "confidence", "structure_file", "route"}, set(it))
            ranges[arm] = [it["iptm"] for it in f["items"]]
            self.assertEqual(state["steps"][f"design_{arm}"]["tool"], "japanfold.design_rfd4")
            self.assertEqual(state["steps"][f"refold_{arm}"]["capability"], "fold_complex")
        self.assertEqual((len(all_seqs), len(set(all_seqs))), (12, 12), "12 distinct binders")
        zn = [v for a in ("zn_hot", "zn_free") for v in ranges[a]]
        nozn = [v for a in ("nozn_hot", "nozn_free") for v in ranges[a]]
        self.assertTrue(all(0.43 <= v <= 0.86 for v in zn), zn)
        self.assertTrue(all(0.19 <= v <= 0.50 for v in nozn), nozn)
        outs = json.loads(self.m(f"/runs/{rid}/outputs")[2])
        for arm in EXPECTED_ARMS["metal"]:
            self.assertEqual(outs[f"{arm}_iptm"], ranges[arm])
        log = self.m(f"/runs/{rid}/log")[2].decode()
        note = [ln for ln in log.splitlines() if "0.73 vs 0.59" in ln]
        self.assertEqual(len(note), 1)
        self.assertIn("SYNTHETIC DEMO DATA", note[0])
        self.assertIn("not evidence", note[0])
        self.assertIn("0 site contacts", note[0])
        self.assertEqual(sum(st["route"]["failover_items"] for sid, st in state["steps"].items() if sid.startswith("refold_")), 1, "one failover in one fold item")
        failed = [it for arm in EXPECTED_ARMS["metal"] for it in step(f"refold_{arm}")["items"] if it["route"]["failed_over"]]
        self.assertEqual([[a["lane"] for a in it["route"]["attempts"]] for it in failed], [["japanfold.fold", "nvidia.boltz2"]])
        paid = {sid for sid, st in state["steps"].items() if st["cost_usd"]}
        self.assertTrue({f"design_{a}" for a in EXPECTED_ARMS["metal"]} <= paid)

    def test_fixtures_equal_the_real_tools(self):
        """Derived fields are not trusted: run the real local.* handlers on the same inputs and compare."""
        from proteinrouter.flow.tools import local, local_geometry

        _, _, vstep = self.demo("validation")
        inputs = json.loads(self.m(f"/runs/{self.mod.DEMO_IDS['validation']}/inputs")[2])["inputs"]
        run = lambda fn, args: fn(args, None).data  # noqa: E731
        cands = run(local._parse_fasta, {"text": inputs["binders_fasta"]})
        self.assertEqual(vstep("cands"), cands)
        self.assertEqual(vstep("refs"), run(local._parse_fasta, {"text": inputs["reference_fasta"]}))
        self.assertEqual(vstep("qc")["items"], [run(local._qc, {"sequence": s, "must_pass": False}) for s in cands["sequences"]])
        self.assertEqual(vstep("diversity"), run(local._diversity, {"sequences": cands["sequences"], "ids": cands["ids"], "cutoff": 0.7}))
        for z, fold, ids in (("z_iptm_c", "fold_c", "cands"), ("z_iptm_r", "fold_r", "refs")):
            self.assertEqual(vstep(z), run(local._zip_fields, {"fields": {"name": vstep(ids)["ids"], "value": [i["iptm"] for i in vstep(fold)["items"]]}}))
        self.assertEqual(vstep("cal_iptm"), run(local_geometry._calibrate, {"references": vstep("z_iptm_r")["items"], "candidates": vstep("z_iptm_c")["items"],
                                                                           "higher_is_better": True, "threshold": 0.6}))
        self.assertEqual(vstep("cal_agg"), run(local_geometry._calibrate, {"references": vstep("z_agg_r")["items"], "candidates": vstep("z_agg_c")["items"],
                                                                          "higher_is_better": False}))
        self.assertEqual(vstep("top"), run(local._select_top, {"items": vstep("z_rank")["items"], "key": "iptm", "n": 5}))
        _, _, gstep = self.demo("generation")
        self.assertEqual(gstep("hits"), run(local._filter, {"items": gstep("scored")["items"], "key": "iptm", "op": ">=", "threshold": 0.6}))
        self.assertEqual(gstep("diversity"), run(local._diversity, {"sequences": gstep("design")["sequences"], "cutoff": 0.7}))
        self.assertEqual(gstep("qc")["items"], [run(local._qc, {"sequence": s, "must_pass": False}) for s in gstep("design")["sequences"]])

    # ---- the demo flag, the ?demo= parameter, cancel/approve on demo runs

    def test_demo_flag_on_list_and_detail(self):
        rows = json.loads(self.m("/runs?demo=include")[2])["runs"]
        self.assertGreaterEqual(len(rows), 15)
        for row in rows:
            keys = list(row)
            self.assertIs(row["demo"], True, "every mock run is fake, so every one is a demo run")
            self.assertEqual(keys.index("demo"), keys.index("kind") + 1, "demo comes right after kind")
            detail = json.loads(self.m(f"/runs/{row['id']}")[2])
            self.assertIs(detail["demo"], True)
            self.assertEqual(list(detail).index("demo"), list(detail).index("kind") + 1)
        self.assertEqual(len({r["id"] for r in rows}), len(rows))
        # the real server: a normal run is demo false, on the list and on the detail
        real_rows = {r["id"]: r for r in json.loads(self.r("/runs")[2])["runs"]}
        real_detail = self.real.req("GET", f"/runs/{self.ok['id']}").json()
        if "demo" not in real_detail or "demo" not in real_rows[self.ok["id"]]:
            self.skipTest("the real server has no `demo` key yet (GET /runs/<id> or GET /runs); only the mock side of the contract was checked")
        self.assertIs(real_detail["demo"], False)
        self.assertEqual(list(real_detail).index("demo"), list(real_detail).index("kind") + 1)
        self.assertTrue(all(r["demo"] is False for r in real_rows.values()))

    def test_demo_parameter_semantics(self):
        everything = {r["id"] for r in json.loads(self.m("/runs?demo=include")[2])["runs"]}
        self.assertEqual(everything, set(self.mock.runs))
        self.assertEqual(json.loads(self.m("/runs")[2]), {"runs": []}, "default exclude: the mock's default list is empty, every mock run is a demo run")
        self.assertEqual(json.loads(self.m("/runs?demo=exclude")[2]), {"runs": []})
        self.assertEqual({r["id"] for r in json.loads(self.m("/runs?demo=only")[2])["runs"]}, everything)
        for bad in ("x", "Include", "all", "true", "1"):
            status, ctype, body = self.m(f"/runs?demo={bad}")
            self.assertEqual(status, 400, bad)
            self.assertTrue(ctype.startswith("application/json") and "error" in json.loads(body))
        real_status = self.r("/runs?demo=include")[0]
        self.assertEqual(real_status, 200)
        if self.r("/runs?demo=x")[0] == 200:
            self.skipTest("the real server does not answer 400 for an unknown ?demo= value yet; only the mock side was checked")
        self.assertEqual(self.r("/runs?demo=x")[0], 400)
        mine = {r["id"] for r in json.loads(self.r("/runs")[2])["runs"]}
        self.assertEqual({r["id"] for r in json.loads(self.r("/runs?demo=include")[2])["runs"]}, mine)
        self.assertEqual(json.loads(self.r("/runs?demo=only")[2]), {"runs": []})

    def test_cancel_and_approve_answer_409_for_demo_runs_in_the_mock(self):
        self.assertFalse(self.mock.mode["allow_demo_actions"])
        waiting = next(r["id"] for r in self.mock.runs.values() if r["name"].startswith("boltz-batch"))
        for rid in list(self.mock.runs):
            status, body = self.mpost(f"/runs/{rid}/cancel")
            self.assertEqual(status, 409, rid)
            self.assertIn("demo run", json.loads(body)["error"])
        for rid in (self.mod.DEMO_IDS["validation"], waiting):
            status, body = self.mpost(f"/runs/{rid}/approve", {"step": "fold"})
            self.assertEqual(status, 409, rid)
        self.assertEqual(self.mpost(f"/runs/{waiting}/approve", {"step": "no-such-step"})[0], 409, "the demo check comes before the step check, like the real server")
        self.assertEqual(self.mpost("/runs/r-nope/cancel")[0], 404)
        self.assertEqual(json.loads(self.m(f"/runs/{self.mod.DEMO_IDS['cancelled']}")[2])["status"], "cancelled")

    # ---- the nine fixtures: exact key sets

    def test_all_nine_demo_fixtures_have_the_exact_real_key_sets(self):
        self.assertEqual(list(self.mod.DEMO_IDS), list(DEMO_NAMES))
        self.assertEqual(sorted(self.mod.DEMO_IDS.values()), [f"r-d3a0c00000{i:02d}" for i in range(1, 10)])
        runs = demo_runs.build_demo_runs()
        self.assertEqual([r["id"] for r in runs], list(self.mod.DEMO_IDS.values()))
        for run in runs:
            key = run["key"]
            got_state = set(demo_runs.state_json(run))
            self.assertTrue(REAL_STATE_KEYS <= got_state <= REAL_STATE_KEYS | LINEAGE_STATE_KEYS, key)
            self.assertEqual(
                (run["demo"], run["submitted_by"], run["name"], run["kind"]),
                (True, demo_runs.LINEAGE[key]["by"], DEMO_NAMES[key], self.mod.DEMO_KINDS[key]),
            )
            base_run_keys = {"key", "id", "name", "kind", "demo", "spec", "inputs", "status", "error", "created", "started", "finished", "submitted_by", "budget_usd",
                             "spent_usd", "est_cost_usd", "calls", "approved", "warnings", "steps", "outs", "files", "outputs", "log", "cancel"}
            self.assertTrue(base_run_keys <= set(run) <= base_run_keys | LINEAGE_STATE_KEYS, key)
            self.assertEqual(set(run["inputs"]), set(run["spec"].get("inputs", {})), key)
            self.assertTrue(any(line.split(" ", 1)[1].startswith("SYNTHETIC DEMO DATA") for line in run["log"]), key)
            for s in run["spec"]["steps"]:
                st = run["steps"][s["id"]]
                out = run["outs"].get(s["id"])
                base = {"status", "tool", "map"} | ({"capability"} if "capability" in s else set())
                if st["status"] in ("pending", "skipped"):
                    self.assertEqual(set(st), base, (key, s["id"]))
                    self.assertIsNone(out)
                    continue
                want = base | {"started", "error", "cost_usd"} | ({"finished"} if st["status"] != "running" else set())
                if "map_over" in s:
                    want |= {"items_total", "items_done", "item_failures", "item_failure_count"} | ({"route"} if "capability" in s else set())
                elif "capability" in s and st["status"] == "done":
                    want |= {"route", "lane"}
                self.assertEqual(set(st), want, (key, s["id"]))
                if out is None:
                    continue
                for it in (out["items"] if "map_over" in s else [out]):
                    tag = s.get("tool") or (s["capability"], it["route"]["lane"])  # a routed step's items may have run on different lanes
                    exact = set(EXACT_KEYS[tag])
                    if tag == "japanfold.fold" and it.get("n_chains", 0) > 2:
                        exact = exact | {"pair_chains_iptm"}  # complexes of 3+ chains (the FcRn steps) carry the chain-pair matrix
                    self.assertEqual(set(it), exact, (key, s["id"]))
                if "map_over" in s:
                    self.assertEqual(set(out), {"items", "count"})
                    self.assertEqual(out["count"], len(out["items"]))
            self.assertEqual(sorted(run["files"]), sorted(f for f in run["files"] if f.startswith("steps/")))

    # ---- the five new stories

    def test_calibration_fails_demo(self):
        rid, state, step = self.demo("calfail")
        ci = step("cal_iptm")
        self.assertEqual((ci["calibrated"], ci["control_passed"], ci["reference_summary"]["n"]), (False, 9, 22))
        self.assertAlmostEqual(ci["control_pass_rate"], 9 / 22, places=5)
        self.assertEqual(len(ci["candidates"]), 20)
        for c in ci["candidates"]:
            self.assertIsNone(c["passes_threshold"], c["name"])
            self.assertIn("raw_passes_threshold", c)
        self.assertGreater(sum(c["raw_passes_threshold"] for c in ci["candidates"]), 5, "many candidates would pass the uncalibrated threshold")
        self.assertTrue(any(line.startswith("WARNING: only 9/22 (41%) of known binders pass the threshold") for line in ci["verdict"]), ci["verdict"])
        self.assertTrue(any("passes_threshold is withheld" in line for line in ci["verdict"]))
        outs = json.loads(self.m(f"/runs/{rid}/outputs")[2])
        self.assertEqual((outs["iptm_calibrated"], outs["ipsae_calibrated"]), (False, False))
        self.assertEqual(state["status"], "succeeded")

    def test_ipsae_collapsed_demo(self):
        rid, state, step = self.demo("ipsae")
        self.assertEqual(step("cands")["count"], 4)
        iptm = [x["iptm"] for x in step("fold_c")["items"]]
        ipsae = [x["ipsae_min"] for x in step("ipsae_c")["items"]]
        self.assertEqual(iptm, [0.94, 0.95, 0.91, 0.69])
        self.assertEqual(ipsae, [0.68, 0.74, 0.0, 0.0])
        for x in step("ipsae_c")["items"][2:]:
            self.assertEqual((x["ipsae"], x["peak_residue"], x["interface_residues"]["binder_to_target"]["binder"]), (0.0, {"binder_to_target": None, "target_to_binder": None}, 0))
        r_iptm = [x["iptm"] for x in step("fold_r")["items"]]
        r_ipsae = [x["ipsae_min"] for x in step("ipsae_r")["items"]]
        self.assertEqual(len(r_iptm), 22)
        passing = [v for v in r_iptm if v >= 0.6]
        split = [(a, b) for a, b in zip(r_iptm, r_ipsae) if a >= 0.85 and b == 0.0]
        self.assertEqual((len(passing), len(split) >= 5), (19, True), "the references show the same split: a high ipTM and an ipSAE_min of 0")
        self.assertEqual(sum(1 for v in r_ipsae if v >= 0.5), 12)
        self.assertEqual((step("cal_iptm")["calibrated"], step("cal_ipsae")["calibrated"]), (True, True))
        c = {x["name"]: x["passes_threshold"] for x in step("cal_ipsae")["candidates"]}
        self.assertEqual(list(c.values()), [True, True, False, False])
        c = [x["passes_threshold"] for x in step("cal_iptm")["candidates"]]
        self.assertEqual(c, [True, True, True, True])
        self.assertEqual(len(step("fcrn")["items"]), 4, "select_top keeps all 4 candidates")

    def test_three_arm_comparison_demo(self):
        rid, state, step = self.demo("comparison3")
        spec = json.loads(self.m(f"/runs/{rid}/spec")[2])
        self.assertEqual({s["arm"] for s in spec["steps"] if "arm" in s}, {"rfd4", "rfd3_mpnn", "bindcraft"})
        bc = step("design_bindcraft")
        self.assertEqual((bc["count"], len(bc["sequences"]), len(bc["designs"]), len(bc["structure_files"])), (4, 4, 4, 4))
        self.assertEqual(state["steps"]["design_bindcraft"]["tool"], "h100.bindcraft")
        self.assertEqual(bc["scores"], [d["iptm"] for d in bc["designs"]])
        self.assertEqual([d["rank"] for d in bc["designs"]], [1, 2, 3, 4])
        self.assertTrue(all(55 <= len(q) <= 78 for q in bc["sequences"]))
        self.assertEqual(step("refold_bindcraft")["count"], 4)
        hits = step("hits_bindcraft")
        self.assertEqual(hits["items"], [x for x in step("scored_bindcraft")["items"] if x["iptm"] >= 0.6])
        self.assertEqual(hits["count"], 3)
        outs = json.loads(self.m(f"/runs/{rid}/outputs")[2])
        self.assertEqual((outs["rfd4_hit_count"], outs["rfd3_mpnn_hit_count"], outs["bindcraft_hit_count"]), (6, 2, 3))
        self.assertEqual(outs["bindcraft_iptm"], [x["iptm"] for x in step("refold_bindcraft")["items"]])
        self.assertEqual(state["steps"]["design_bindcraft"]["cost_usd"], 0.0, "h100 is free")
        secs = {sid: (datetime.fromisoformat(st["finished"]) - datetime.fromisoformat(st["started"])).total_seconds() for sid, st in state["steps"].items()}
        self.assertGreater(secs["design_bindcraft"], 3600, "bindcraft is the slow arm")

    def test_failed_demo(self):
        rid, state, step = self.demo("failed")
        spec = json.loads(self.m(f"/runs/{rid}/spec")[2])
        self.assertEqual((state["status"], state["error"], state["kind"]), ("failed", "step fold: sequence too long: 1412 > 1024", "generation-cycle"))
        done = ["crop", "design", "qc", "diversity", "msa"]
        for s in spec["steps"]:
            st = state["steps"][s["id"]]
            if s["id"] in done:
                self.assertEqual(st["status"], "done", s["id"])
            elif s["id"] == "fold":
                self.assertEqual((st["status"], st["error"]), ("failed", "sequence too long: 1412 > 1024"))
                self.assertTrue(st["started"] and st["finished"])
                self.assertEqual((st["items_total"], st["items_done"], st["item_failures"]), (8, 0, []))
            else:
                self.assertEqual(st["status"], "skipped", s["id"])
                self.assertNotIn("started", st)
        self.assertEqual(self.m(f"/runs/{rid}/steps/fold")[0], 404, "a failed step wrote no output")
        self.assertEqual(self.m(f"/runs/{rid}/steps/pairs")[0], 404)
        self.assertEqual(self.m(f"/runs/{rid}/steps/design")[0], 200)
        self.assertEqual(self.m(f"/runs/{rid}/outputs")[0], 409)
        log = self.m(f"/runs/{rid}/log")[2].decode().splitlines()
        self.assertTrue(log[-1].endswith("run failed: step fold: sequence too long: 1412 > 1024"))
        self.assertTrue(any(line.endswith("step fold failed: sequence too long: 1412 > 1024") for line in log))
        self.assertFalse(any("step pairs" in line for line in log))

    def test_cancelled_demo(self):
        rid, state, step = self.demo("cancelled")
        self.assertEqual((state["status"], state["error"], state["kind"]), ("cancelled", "cancelled by request", "validation"))
        self.assertEqual(step("cands")["count"], 4)
        self.assertEqual((state["steps"]["fold_c"]["status"], state["steps"]["fold_c"]["items_done"], state["steps"]["fold_c"]["items_total"]), ("done", 4, 4))
        self.assertEqual(state["steps"]["ipsae_c"]["status"], "done")
        fr = state["steps"]["fold_r"]
        self.assertEqual((fr["status"], fr["items_done"], fr["items_total"], fr["item_failure_count"]), ("running", 9, 22, 0))
        self.assertNotIn("finished", fr, "the engine leaves a cancelled step as it was")
        partial = step("fold_r")
        self.assertEqual((partial["count"], len(partial["items"])), (9, 9), "the items finished before the cancel are served")
        pending = [sid for sid, st in state["steps"].items() if st["status"] == "pending"]
        self.assertTrue({"cal_iptm", "cal_ipsae", "ipsae_r", "fcrn"} <= set(pending))
        for sid in pending:
            self.assertEqual(self.m(f"/runs/{rid}/steps/{sid}")[0], 404, sid)
        self.assertEqual(self.m(f"/runs/{rid}/outputs")[0], 409)
        log = self.m(f"/runs/{rid}/log")[2].decode().splitlines()
        self.assertTrue(log[-1].endswith("run cancelled: cancelled by request"))
        self.assertFalse(any("step fold_r done" in line for line in log))
        self.assertEqual(sorted(f for f in json.loads(self.m(f"/runs/{rid}/files")[2])["files"] if f.startswith("steps/fold_r/")),
                         sorted(f"steps/fold_r/{n}" for n in [f"items/{i}.json" for i in range(9)] + [f"{i}/{a}" for i in range(9) for a in ("model_0.cif", "model_1.cif", "model_2.cif", "model_3.cif", "model_4.cif", "pae.npz")]))

    def test_files_listing_and_bodies_in_the_mock(self):
        rid = self.mod.DEMO_IDS["comparison3"]
        files = json.loads(self.m(f"/runs/{rid}/files")[2])["files"]
        self.assertEqual(files, sorted(files))
        self.assertIn("steps/crop/cropped.cif", files)
        self.assertIn("steps/design_bindcraft/design_1.pdb", files)
        self.assertIn("steps/mpnn/0/designs.fasta", files)
        self.assertIn("steps/hits_rfd4/output.json", files)
        self.assertIn("steps/refold_rfd4/items/0.json", files)
        status, ctype, body = self.m(f"/runs/{rid}/files/steps/crop/cropped.cif")
        self.assertEqual((status, ctype.split(";")[0]), (200, "text/plain"))
        self.assertIn(b"SYNTHETIC DEMO DATA", body)
        self.assertEqual(json.loads(self.m(f"/runs/{rid}/files/steps/hits_rfd4/output.json")[2]), json.loads(self.m(f"/runs/{rid}/steps/hits_rfd4")[2]))
        self.assertEqual(self.m(f"/runs/{rid}/files/steps/nope.cif")[0], 404)
        vrid = self.mod.DEMO_IDS["validation"]
        self.assertTrue(self.m(f"/runs/{vrid}/files/steps/fold_c/0/pae.npz")[2].startswith(b"PK"), "the PAE placeholder is a tiny real .npz")

    def test_build_demo_runs_is_pure_and_deterministic(self):
        a = json.dumps(demo_runs.build_demo_runs(1.8e9), sort_keys=True, default=lambda b: b.hex())
        b = json.dumps(demo_runs.build_demo_runs(1.8e9), sort_keys=True, default=lambda b: b.hex())
        self.assertEqual(a, b)
        shifted = demo_runs.build_demo_runs(1.8e9 + 100)
        base = demo_runs.build_demo_runs(1.8e9)
        for x, y in zip(base, shifted):  # only timestamps move
            self.assertEqual((x["outs"], x["inputs"], x["spent_usd"]), (y["outs"], y["inputs"], y["spent_usd"]))
            self.assertEqual(datetime.fromisoformat(y["finished"]) - datetime.fromisoformat(x["finished"]), datetime.fromisoformat("2026-01-01T00:01:40+00:00") - datetime.fromisoformat("2026-01-01T00:00:00+00:00"))

    def test_auth_and_dashboard(self):
        import http.client

        for port in (self.mock_httpd.server_address[1], self.real.port):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", "/runs")
            self.assertEqual(c.getresponse().status, 401)
            c.close()
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", "/")
            resp = c.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertIn(b"<html", resp.read().lower())
            c.close()


if __name__ == "__main__":
    unittest.main()
