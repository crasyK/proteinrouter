"""Demo runs: the state.json `demo` flag, /runs?demo=, /stats exclusion, guards, retention, and the demo-seed CLI.

Real server on port 0 with a fake catalog and a temp runs directory; demo runs are written by hand into it.
"""

import dataclasses
import json
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "src"))

from test_flow_api_edge import ALICE, LIM, Env, echo, spec  # noqa: E402

from proteinrouter.flow import __main__ as cli  # noqa: E402
from proteinrouter.flow.engine import RunStore, clear_demo_runs  # noqa: E402

DEMO_ID = "r-d00000000001"
DEMO_ID2 = "r-d00000000002"


def write_demo(root, run_id=DEMO_ID, status="succeeded", demo=True, created="2026-01-01T00:00:00Z", spent=1.25, **extra):
    """A demo run directory shaped like a finished real run, written straight to disk (no events.jsonl)."""
    d = Path(root) / run_id
    (d / "steps" / "a").mkdir(parents=True, exist_ok=True)
    (d / "spec.json").write_text(json.dumps(spec(echo("a", "demo"))))
    (d / "inputs.json").write_text("{}")
    (d / "outputs.json").write_text('{"v": "demo"}')
    (d / "run.log").write_text("2026-01-01T00:00:00Z demo log line\n")
    (d / "steps" / "a" / "output.json").write_text('{"value": "demo"}')
    (d / "steps" / "a" / "note.txt").write_text("hi")
    state = {
        "id": run_id, "name": "demo", "kind": None, "status": status, "submitted_by": "demo", "created": created,
        "started": created, "finished": created if status in ("succeeded", "failed", "cancelled") else None, "error": None,
        "spent_usd": spent, "calls": 1, "budget_usd": 5.0, "est_cost_usd": 1.0, "approved": [],
        "steps": {"a": {"status": "done", "tool": "t.echo", "map": False}}, "warnings": [], **extra,
    }
    if demo is not None:
        state["demo"] = demo
    (d / "state.json").write_text(json.dumps(state))
    return d


class DemoFlagBase(unittest.TestCase):
    env_kwargs: dict = {}

    def setUp(self):
        self.env = Env(**self.env_kwargs)
        self.root = self.env.tmp.name

    def tearDown(self):
        self.env.close()

    def get(self, path):
        r = self.env.req("GET", path)
        return r

    def ids(self, query=""):
        r = self.get("/runs" + query)
        self.assertEqual(r.status, 200, r.text)
        return [x["id"] for x in r.json()["runs"]]


class FlagTest(DemoFlagBase):
    def test_real_run_has_demo_false_right_after_kind(self):
        state = self.env.run(spec(echo()))
        self.assertIs(state["demo"], False)
        keys = list(state)
        self.assertEqual(keys[keys.index("kind") + 1], "demo")
        on_disk = json.loads((Path(self.root) / state["id"] / "state.json").read_text())
        self.assertIs(on_disk["demo"], False)

    def test_old_state_json_without_the_key_reads_false(self):
        write_demo(self.root, "r-aaaaaaaaaaaa", demo=None)
        state = self.get("/runs/r-aaaaaaaaaaaa").json()
        self.assertIs(state["demo"], False)
        keys = list(state)
        self.assertEqual(keys[keys.index("kind") + 1], "demo")
        item = next(x for x in self.get("/runs").json()["runs"] if x["id"] == "r-aaaaaaaaaaaa")
        self.assertIs(item["demo"], False)

    def test_demo_state_reads_true(self):
        write_demo(self.root)
        state = self.get(f"/runs/{DEMO_ID}").json()
        self.assertIs(state["demo"], True)
        keys = list(state)
        self.assertEqual(keys[keys.index("kind") + 1], "demo")

    def test_demo_key_cannot_be_set_through_the_api(self):
        for body in (spec(echo(), demo=True), {"spec": spec(echo()), "inputs": {}, "demo": True}):
            for path in ("/runs", "/validate"):
                r = self.env.req("POST", path, body)
                if path == "/validate" and r.status == 200:
                    self.assertFalse(r.json()["ok"], body)
                    self.assertIn("demo", r.text)
                else:
                    self.assertIn(r.status, (400, 422), (path, r.text))
                    self.assertIn("demo", r.text)
        self.assertEqual(self.ids("?demo=include"), [])
        s = spec(echo(), demo=True)
        r = self.env.req("POST", "/runs", {"spec": s, "inputs": {}})
        self.assertEqual(r.status, 422)
        r = self.env.req("POST", "/runs", {"spec": spec(echo()), "demo": False})
        self.assertEqual(r.status, 400)
        # a step or input named demo is a different thing, and a spec cannot flip the flag either
        state = self.env.run(spec(echo()))
        self.assertIs(state["demo"], False)


class ListTest(DemoFlagBase):
    def test_demo_param_values(self):
        real = self.env.run(spec(echo()))["id"]
        write_demo(self.root)
        write_demo(self.root, DEMO_ID2, created="2026-01-02T00:00:00Z")
        self.assertEqual(self.ids(), [real])  # default: exclude
        self.assertEqual(self.ids("?demo=exclude"), [real])
        self.assertEqual(sorted(self.ids("?demo=include")), sorted([real, DEMO_ID, DEMO_ID2]))
        self.assertEqual(sorted(self.ids("?demo=only")), [DEMO_ID, DEMO_ID2])
        for x in self.get("/runs?demo=include").json()["runs"]:
            self.assertIs(x["demo"], x["id"] != real)
        self.assertEqual(self.ids("?demo=only&limit=1"), [DEMO_ID2])  # limit applies after the filter

    def test_bad_demo_value_is_400(self):
        for v in ("", "yes", "ONLY", "true", "1", "all", "exclude,include"):
            r = self.get(f"/runs?demo={v}")
            self.assertEqual(r.status, 400, v)
            self.assertIn("error", r.json())

    def test_summary_cache_follows_state_json_changes(self):
        d = write_demo(self.root)
        self.assertEqual(self.ids("?demo=only"), [DEMO_ID])
        self.assertEqual(self.ids(), [])
        state = json.loads((d / "state.json").read_text())
        state["demo"] = False
        state["name"] = "now a real looking run, longer name"  # size changes too
        (d / "state.json").write_text(json.dumps(state))
        self.assertEqual(self.ids("?demo=only"), [])
        self.assertEqual(self.ids(), [DEMO_ID])
        state["demo"] = True
        (d / "state.json").write_text(json.dumps(state))
        self.assertEqual(self.ids("?demo=only"), [DEMO_ID])


class StatsTest(DemoFlagBase):
    def test_stats_exclude_demo_runs(self):
        self.env.run(spec(echo()))
        before = self.get("/stats").json()
        self.assertEqual(before["demo_runs"], 0)
        today = time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime())
        write_demo(self.root, status="succeeded", created=today, spent=3.0)
        write_demo(self.root, DEMO_ID2, status="failed", created=today, spent=2.0)
        write_demo(self.root, "r-d00000000003", status="running", created=today, spent=1.0)
        write_demo(self.root, "r-d00000000004", status="queued", created=today, spent=0.5)
        after = self.get("/stats").json()
        self.assertEqual(after["demo_runs"], 4)
        self.assertIsInstance(after["demo_runs"], int)
        for k in ("runs", "queue_depth", "spent_usd_total", "spent_usd_today", "tools", "providers"):
            self.assertEqual(after[k], before[k], k)
        self.assertEqual(after["runs"], {"queued": 0, "running": 0, "waiting_approval": 0, "succeeded": 1, "failed": 0, "cancelled": 0})

    def test_seeded_demos_write_no_global_events(self):
        top = self.env.store.bus.last_seq
        write_demo(self.root)
        self.get("/runs?demo=include")
        self.get("/stats")
        self.assertEqual(self.env.store.bus.last_seq, top)
        r = self.env.req("GET", "/events", headers={"Accept": "application/json"})
        self.assertEqual(r.json()["events"], [])
        stats = self.get("/stats").json()
        self.assertEqual(stats["tools"], {})
        self.assertTrue(all(p["calls"] == 0 for p in stats["providers"].values()))


class GuardTest(DemoFlagBase):
    def test_cancel_and_approve_are_409(self):
        write_demo(self.root)
        for status in ("succeeded", "running", "waiting_approval", "queued"):
            write_demo(self.root, DEMO_ID2, status=status)
            r = self.env.req("POST", f"/runs/{DEMO_ID2}/cancel", {})
            self.assertEqual(r.status, 409, (status, r.text))
            self.assertTrue(r.json()["error"].startswith("demo run: "), r.text)
            r = self.env.req("POST", f"/runs/{DEMO_ID2}/approve", {"step": "a"})
            self.assertEqual(r.status, 409, (status, r.text))
            self.assertTrue(r.json()["error"].startswith("demo run: "), r.text)
            r = self.env.req("POST", f"/runs/{DEMO_ID2}/approve", {"step": "ghost"})
            self.assertEqual(r.status, 409)
            state = self.get(f"/runs/{DEMO_ID2}").json()
            self.assertEqual(state["status"], status)  # untouched
            self.assertFalse((Path(self.root) / DEMO_ID2 / "CANCEL").exists())
            self.assertFalse((Path(self.root) / DEMO_ID2 / "approvals").exists())

    def test_real_run_guards_still_work(self):
        done = self.env.run(spec(echo()))["id"]
        r = self.env.req("POST", f"/runs/{done}/cancel", {})
        self.assertEqual(r.status, 409)
        self.assertNotIn("demo run", r.json()["error"])

    def test_demo_run_is_never_requeued_on_startup(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            for i, status in enumerate(("running", "queued")):
                write_demo(tmp.name, f"r-d0000000010{i}", status=status, finished=None)
            real = write_demo(tmp.name, "r-bbbbbbbbbbbb", status="queued", demo=False, finished=None)
            from test_flow_api_edge import fake_catalog
            from proteinrouter.flow.server import FlowService

            store = RunStore(tmp.name, fake_catalog(), 5.0, LIM)
            self.assertEqual(store.unfinished(), ["r-bbbbbbbbbbbb"])  # the real queued run is picked up, the demos are not
            self.assertEqual(store._open, {"r-bbbbbbbbbbbb": "demo"})  # nor do demos count as open runs
            service = FlowService(store, workers=1)
            self.assertEqual(service.load()["queue_depth"], 0)
            for i in range(2):
                state = json.loads((Path(tmp.name) / f"r-d0000000010{i}" / "state.json").read_text())
                self.assertIs(state["demo"], True)
            self.assertTrue(real.is_dir())
        finally:
            tmp.cleanup()

    def test_demo_run_with_status_running_is_listed_as_stored(self):
        write_demo(self.root, status="running", finished=None)
        item = next(x for x in self.get("/runs?demo=only").json()["runs"] if x["id"] == DEMO_ID)
        self.assertEqual(item["status"], "running")
        self.assertEqual(self.get(f"/runs/{DEMO_ID}").json()["status"], "running")


class RetentionTest(unittest.TestCase):
    def test_demo_runs_are_not_counted_and_never_pruned(self):
        env = Env(limits=dataclasses.replace(LIM, max_kept_runs=10, max_open_runs_per_token=100), workers=2)
        try:
            demos = []
            for i in range(30):
                rid = f"r-d{i:011x}"
                write_demo(env.tmp.name, rid, created=f"2020-01-01T00:00:{i:02d}Z")  # older than every real run
                demos.append(rid)
            first_real = env.run(spec(echo("a", "r0")))["id"]
            for i in range(25):
                env.run(spec(echo("a", f"s{i}")))
            kept = {p.name for p in Path(env.tmp.name).iterdir() if p.name.startswith("r-")}
            self.assertTrue(set(demos) <= kept)
            self.assertLessEqual(len(kept - set(demos)), 12)
            self.assertNotIn(first_real, kept)  # real runs are still pruned past the limit
        finally:
            env.close()

    def test_demos_alone_never_trigger_pruning(self):
        env = Env(limits=dataclasses.replace(LIM, max_kept_runs=5), workers=1)
        try:
            for i in range(20):
                write_demo(env.tmp.name, f"r-d{i:011x}")
            real = env.run(spec(echo()))["id"]
            kept = {p.name for p in Path(env.tmp.name).iterdir() if p.name.startswith("r-")}
            self.assertEqual(len(kept), 21)
            self.assertIn(real, kept)
        finally:
            env.close()


class EventsAndFilesTest(DemoFlagBase):
    def test_events_of_a_run_without_events_jsonl(self):
        write_demo(self.root)
        r = self.env.req("GET", f"/runs/{DEMO_ID}/events", headers={"Accept": "application/json"})
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(r.json()["events"], [])
        r = self.env.req("GET", f"/runs/{DEMO_ID}/events?after=5", headers={"Accept": "application/json"})
        self.assertEqual(r.status, 200)
        self.assertEqual(r.json()["events"], [])

    def test_sse_of_a_run_without_events_jsonl_is_an_empty_stream(self):
        from test_flow_telemetry import SSE

        write_demo(self.root)
        sse = SSE(self.env.port, f"/runs/{DEMO_ID}/events", timeout=4)
        try:
            self.assertEqual(sse.status, 200)
            sse._until(b": connected")
            self.assertNotIn("data:", sse.text)
        finally:
            sse.sock.close()

    def test_plain_files_endpoints_work(self):
        write_demo(self.root)
        g = self.get
        self.assertEqual(g(f"/runs/{DEMO_ID}/log").status, 200)
        self.assertIn("demo log line", g(f"/runs/{DEMO_ID}/log").text)
        self.assertEqual(g(f"/runs/{DEMO_ID}/spec").json()["name"], "edge")
        self.assertEqual(g(f"/runs/{DEMO_ID}/inputs").json(), {"inputs": {}})
        self.assertEqual(g(f"/runs/{DEMO_ID}/outputs").json(), {"v": "demo"})
        self.assertEqual(g(f"/runs/{DEMO_ID}/steps/a").json()["value"], "demo")
        files = g(f"/runs/{DEMO_ID}/files").json()["files"]
        self.assertIn("steps/a/note.txt", files)
        self.assertEqual(g(f"/runs/{DEMO_ID}/files/steps/a/note.txt").text, "hi")


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.calls = []

        def write_demo_runs(runs_dir, clear=False):
            self.calls.append((Path(runs_dir), clear))
            ids = ["r-d00000000a01", "r-d00000000a02"]
            for rid in ids:
                write_demo(runs_dir, rid)
            return ids

        stub = types.ModuleType("proteinrouter.flow.demo_runs")
        stub.write_demo_runs = write_demo_runs
        self.patch = mock.patch.dict(sys.modules, {"proteinrouter.flow.demo_runs": stub})
        self.patch.start()
        self.addCleanup(self.patch.stop)
        # `from proteinrouter.flow import demo_runs` prefers the package attribute over sys.modules, and another test may
        # already have imported the real module, so patch the attribute too (otherwise the result depends on test order)
        import proteinrouter.flow as flow_pkg

        self.attr_patch = mock.patch.object(flow_pkg, "demo_runs", stub, create=True)
        self.attr_patch.start()
        self.addCleanup(self.attr_patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_cli(self, *args):
        out = StringIO()
        with redirect_stdout(out):
            code = cli.main(["demo-seed", "--runs-dir", str(self.root), *args])
        return code, out.getvalue().splitlines()

    def test_seed_prints_ids_and_count(self):
        code, lines = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(lines[:2], ["r-d00000000a01", "r-d00000000a02"])
        self.assertIn("2", lines[-1])
        self.assertEqual(self.calls, [(self.root, False)])
        self.assertTrue((self.root / "r-d00000000a01" / "state.json").is_file())

    def test_clear_removes_only_demo_runs(self):
        write_demo(self.root, "r-d00000000b01")  # old demo: goes
        real = write_demo(self.root, "r-cccccccccccc", demo=False)  # explicit false: stays
        old = write_demo(self.root, "r-dddddddddddd", demo=None)  # no flag at all: stays
        broken = self.root / "r-eeeeeeeeeeee"
        broken.mkdir()
        (broken / "state.json").write_text("{not json")  # unreadable: stays
        nostate = self.root / "r-ffffffffffff"
        nostate.mkdir()  # no state.json: stays
        wrongid = write_demo(self.root, "r-111111111111")
        state = json.loads((wrongid / "state.json").read_text())
        state["id"] = "r-222222222222"  # state.json that is not this run's own: stays
        (wrongid / "state.json").write_text(json.dumps(state))
        stringy = write_demo(self.root, "r-333333333333", demo="true")  # only a real boolean true counts
        other = self.root / "not-a-run"
        other.mkdir()
        (other / "state.json").write_text(json.dumps({"id": "not-a-run", "demo": True}))
        code, lines = self.run_cli("--clear")
        self.assertEqual(code, 0)
        self.assertFalse((self.root / "r-d00000000b01").exists())
        for kept in (real, old, broken, nostate, wrongid, stringy, other):
            self.assertTrue(kept.is_dir(), kept)
        self.assertTrue((self.root / "r-d00000000a01").is_dir())  # seeded after the clear
        self.assertIn("1", lines[0])
        self.assertEqual(self.calls, [(self.root, False)])  # the CLI does the clearing itself

    def test_clear_demo_runs_helper(self):
        write_demo(self.root, "r-d00000000c01")
        write_demo(self.root, "r-aaaaaaaaaaaa", demo=False)
        self.assertEqual(clear_demo_runs(self.root), ["r-d00000000c01"])
        self.assertEqual(clear_demo_runs(self.root / "missing"), [])

    def test_importing_the_cli_seeds_nothing(self):
        self.assertEqual(self.calls, [])
        self.assertEqual(list(self.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
