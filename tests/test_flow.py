import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow import catalog as cat
from proteinrouter.flow import skillgen
from proteinrouter.flow import spec as specmod
from proteinrouter.flow.catalog import Catalog, Param, Result, StepError, Tool, default_catalog
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.server import FlowService, make_handler
from http.server import ThreadingHTTPServer

CALLS: list[str] = []


def _echo(args, ctx):
    CALLS.append(f"echo:{args['value']}")
    return Result({"value": args["value"], "double": str(args["value"]) * 2}, {"note.txt": "hi"})


def _boom(args, ctx):
    CALLS.append(f"boom:{args['value']}")
    if args["value"] == "bad":
        raise StepError("this one is bad")
    return Result({"value": args["value"]})


def _gated(args, ctx):
    return Result({"value": 1})


def fake_catalog(cost: float = 0.0) -> Catalog:
    v = (Param("value", "string", "a value", required=True),)
    return Catalog(
        [
            Tool("t.echo", "echo", "ok", v, {"value": "v", "double": "d"}, cost_usd=cost, handler=_echo),
            Tool("t.boom", "boom", "ok", v, {"value": "v"}, handler=_boom),
            Tool("t.approve", "needs approval", "ok", v, {"value": "v"}, handler=_echo, requires_approval=True),
            Tool("t.gated", "gated", "ok", (), {"value": "v"}, handler=_gated, gate="never"),
            Tool("t.blocked", "blocked", "blocked", note="no good"),
        ]
    )


def spec(*steps, **extra):
    return {"spec_version": "0.1", "name": "t", "steps": list(steps), **extra}


class ValidateTest(unittest.TestCase):
    def setUp(self):
        self.c = fake_catalog()

    def errs(self, s, inputs=None):
        return specmod.validate(s, self.c, inputs)["errors"]

    def test_good_spec(self):
        r = specmod.validate(spec({"id": "a", "tool": "t.echo", "args": {"value": "x"}}), self.c)
        self.assertTrue(r["ok"], r["errors"])
        self.assertEqual(r["plan"]["order"], ["a"])

    def test_collects_all_errors_at_once(self):
        errs = self.errs(spec({"id": "A", "tool": "nope"}, {"id": "b", "tool": "t.echo", "args": {"typo": 1}}))
        self.assertGreaterEqual(len(errs), 3)

    def test_unknown_blocked_and_missing_arg(self):
        e = self.errs(spec({"id": "a", "tool": "nope"}))
        self.assertTrue(any("unknown tool" in m for m in e))
        e = self.errs(spec({"id": "a", "tool": "t.blocked"}))
        self.assertTrue(any("blocked" in m and "no good" in m for m in e))
        e = self.errs(spec({"id": "a", "tool": "t.echo"}))
        self.assertTrue(any("missing required argument `value`" in m for m in e))

    def test_references(self):
        s = spec({"id": "a", "tool": "t.echo", "args": {"value": "${steps.ghost.value}"}})
        self.assertTrue(any("existing step" in m for m in self.errs(s)))
        s = spec({"id": "a", "tool": "t.echo", "args": {"value": "${steps.b.nope}"}}, {"id": "b", "tool": "t.echo", "args": {"value": "x"}})
        self.assertTrue(any("returns" in m for m in self.errs(s)))
        s = spec({"id": "a", "tool": "t.echo", "args": {"value": "${item}"}})
        self.assertTrue(any("only available in a step with map_over" in m for m in self.errs(s)))
        s = spec({"id": "a", "tool": "t.echo", "args": {"value": "${inputs.nope}"}})
        self.assertTrue(any("does not declare" in m for m in self.errs(s)))

    def test_cycle_and_self_reference(self):
        s = spec(
            {"id": "a", "tool": "t.echo", "args": {"value": "${steps.b.value}"}},
            {"id": "b", "tool": "t.echo", "args": {"value": "${steps.a.value}"}},
        )
        self.assertTrue(any("cycle" in m for m in self.errs(s)))

    def test_map_step_must_be_read_through_items(self):
        s = spec(
            {"id": "m", "tool": "t.echo", "map_over": ["a", "b"], "args": {"value": "${item}"}},
            {"id": "u", "tool": "t.echo", "args": {"value": "${steps.m.value}"}},
        )
        self.assertTrue(any("map step" in m for m in self.errs(s)))
        s["steps"][1]["args"]["value"] = "${steps.m.items.0.value}"
        self.assertEqual(self.errs(s), [])

    def test_budget(self):
        c = fake_catalog(cost=0.5)
        s = spec({"id": "m", "tool": "t.echo", "map_over": ["a", "b", "c"], "args": {"value": "${item}"}}, budget={"usd_max": 1})
        r = specmod.validate(s, c)
        self.assertTrue(any("over budget" in m for m in r["errors"]))
        s["budget"]["usd_max"] = 2
        self.assertTrue(specmod.validate(s, c)["ok"])
        s["budget"]["usd_max"] = 99
        self.assertTrue(any("per-run cap" in m for m in specmod.validate(s, c)["errors"]))

    def test_inputs(self):
        s = spec({"id": "a", "tool": "t.echo", "args": {"value": "${inputs.x}"}}, inputs={"x": {"type": "string", "required": True}})
        self.assertTrue(any("required" in m for m in self.errs(s, {})))
        self.assertTrue(any("not declared" in m for m in self.errs(s, {"x": "ok", "y": 1})))
        self.assertEqual(self.errs(s, {"x": "ok"}), [])

    def test_unknown_keys_rejected(self):
        self.assertTrue(any("unknown top-level key" in m for m in self.errs(dict(spec({"id": "a", "tool": "t.echo", "args": {"value": "x"}}), shell="rm -rf /"))))
        self.assertTrue(any("unknown key" in m for m in self.errs(spec({"id": "a", "tool": "t.echo", "args": {"value": "x"}, "cmd": "ls"}))))


class ResolveTest(unittest.TestCase):
    def test_types_and_wildcards(self):
        scope = {"inputs": {"n": 3}, "steps": {"m": {"items": [{"ptm": 1}, {"_error": "x"}, {"ptm": 3}], "count": 3}}, "item": "s", "index": 2}
        self.assertEqual(specmod.resolve("${inputs.n}", scope), 3)
        self.assertEqual(specmod.resolve("${steps.m.items.*.ptm}", scope), [1, 3])
        self.assertEqual(specmod.resolve("n=${inputs.n}/${index}", scope), "n=3/2")
        self.assertEqual(specmod.resolve({"A": "${item}"}, scope), {"A": "s"})
        with self.assertRaises(KeyError):
            specmod.resolve("${steps.m.items.7.ptm}", scope)


class EngineTest(unittest.TestCase):
    def setUp(self):
        CALLS.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.store = RunStore(self.tmp.name, fake_catalog(), 5.0)
        self.ex = Executor(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def run_spec(self, s, inputs=None, key=None):
        run_id, _ = self.store.create(s, inputs or {}, key)
        return run_id, self.ex.execute(run_id)

    def test_chain_outputs_and_artifacts(self):
        s = spec(
            {"id": "a", "tool": "t.echo", "args": {"value": "${inputs.x}"}},
            {"id": "b", "tool": "t.echo", "args": {"value": "${steps.a.double}"}},
            inputs={"x": {"type": "string", "required": True}},
            outputs={"final": "${steps.b.double}"},
        )
        run_id, state = self.run_spec(s, {"x": "ab"})
        self.assertEqual(state["status"], "succeeded", state)
        out = json.loads((self.store.path(run_id) / "outputs.json").read_text())
        self.assertEqual(out["final"], "abababab")
        self.assertIn("steps/a/note.txt", self.store.files(run_id))

    def test_map_continue_and_fail(self):
        items = ["ok1", "bad", "ok2"]
        s = spec({"id": "m", "tool": "t.boom", "map_over": items, "on_error": "continue", "args": {"value": "${item}"}},
                 outputs={"v": "${steps.m.items.*.value}"})
        run_id, state = self.run_spec(s)
        self.assertEqual(state["status"], "succeeded")
        self.assertEqual(state["steps"]["m"]["item_failures"], ["item 1: this one is bad"])
        out = json.loads((self.store.path(run_id) / "outputs.json").read_text())
        self.assertEqual(out["v"], ["ok1", "ok2"])
        s["steps"][0]["on_error"] = "fail"
        _, state = self.run_spec(s)
        self.assertEqual(state["status"], "failed")
        self.assertIn("item 1: this one is bad", state["error"])

    def test_failure_skips_the_rest(self):
        s = spec(
            {"id": "a", "tool": "t.boom", "args": {"value": "bad"}},
            {"id": "b", "tool": "t.echo", "args": {"value": "${steps.a.value}"}},
        )
        _, state = self.run_spec(s)
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["steps"]["b"]["status"], "skipped")
        self.assertNotIn("echo:x", CALLS)

    def test_resume_does_not_repeat_finished_work(self):
        s = spec({"id": "a", "tool": "t.echo", "args": {"value": "x"}}, {"id": "m", "tool": "t.echo", "needs": ["a"], "map_over": ["1", "2"], "args": {"value": "${item}"}})
        run_id, _ = self.store.create(s, {})
        # simulate a crash after step a and map item 0
        run_dir = self.store.path(run_id)
        state = json.loads((run_dir / "state.json").read_text())
        state["status"] = "running"
        state["steps"]["a"]["status"] = "done"
        (run_dir / "steps" / "a").mkdir(parents=True)
        (run_dir / "steps" / "a" / "output.json").write_text(json.dumps({"value": "x"}))
        (run_dir / "steps" / "m" / "items").mkdir(parents=True)
        (run_dir / "steps" / "m" / "items" / "0.json").write_text(json.dumps({"value": "1"}))
        (run_dir / "state.json").write_text(json.dumps(state))
        final = self.ex.execute(run_id)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(CALLS, ["echo:2"])

    def test_approval_pauses_and_resumes(self):
        s = spec({"id": "a", "tool": "t.approve", "args": {"value": "x"}})
        run_id, state = self.run_spec(s)
        self.assertEqual(state["status"], "waiting_approval")
        self.assertEqual(CALLS, [])
        self.assertTrue(self.store.approve(run_id, "a"))
        self.assertEqual(self.ex.execute(run_id)["status"], "succeeded")
        self.assertEqual(CALLS, ["echo:x"])

    def test_gate_blocks(self):
        s = spec({"id": "a", "tool": "t.gated"})
        _, state = self.run_spec(s)
        self.assertEqual(state["status"], "failed")
        self.assertIn("gate never", state["error"])

    def test_biosecurity_screening_gate(self):
        import os

        old = os.environ.pop("FLOW_SCREENING_URL", None)
        try:
            self.assertIn("FLOW_SCREENING_URL", specmod.gate_reason("biosecurity_screen_configured") or "")
            os.environ["FLOW_SCREENING_URL"] = "https://screen.example.org/v1/check"
            self.assertIsNone(specmod.gate_reason("biosecurity_screen_configured"))
        finally:
            if old is None:
                os.environ.pop("FLOW_SCREENING_URL", None)
            else:
                os.environ["FLOW_SCREENING_URL"] = old

    def test_cancel(self):
        s = spec({"id": "a", "tool": "t.echo", "args": {"value": "x"}})
        run_id, _ = self.store.create(s, {})
        self.store.cancel(run_id)
        self.assertEqual(self.ex.execute(run_id)["status"], "cancelled")
        self.assertEqual(CALLS, [])

    def test_budget_stops_run(self):
        store = RunStore(self.tmp.name + "/b", fake_catalog(cost=1.0), 5.0)
        s = spec({"id": "m", "tool": "t.echo", "map_over": ["a", "b", "c"], "args": {"value": "${item}"}}, budget={"usd_max": 3})
        run_id, _ = store.create(s, {})
        # shrink the budget after validation to prove the runtime check
        run_dir = store.path(run_id)
        state = json.loads((run_dir / "state.json").read_text())
        state["budget_usd"] = 2
        (run_dir / "state.json").write_text(json.dumps(state))
        final = Executor(store).execute(run_id)
        self.assertEqual(final["status"], "failed")
        self.assertIn("budget exhausted", final["error"])
        self.assertLessEqual(final["spent_usd"], 2)

    def test_idempotency_key_returns_same_run(self):
        s = spec({"id": "a", "tool": "t.echo", "args": {"value": "x"}})
        a, created_a = self.store.create(s, {}, "k1")
        b, created_b = self.store.create(s, {}, "k1")
        self.assertEqual(a, b)
        self.assertTrue(created_a)
        self.assertFalse(created_b)

    def test_secrets_are_scrubbed_from_errors(self):
        import os

        os.environ["FLOW_TEST_SECRET_KEY"] = "supersecretvalue123"
        try:
            def leak(args, ctx):
                raise StepError("remote said: bad key supersecretvalue123")

            c = Catalog([Tool("t.leak", "leak", "ok", (), {}, handler=leak)])
            store = RunStore(self.tmp.name + "/s", c, 5.0)
            run_id, _ = store.create(spec({"id": "a", "tool": "t.leak"}), {})
            final = Executor(store).execute(run_id)
            self.assertNotIn("supersecretvalue123", json.dumps(final))
            self.assertNotIn("supersecretvalue123", (store.path(run_id) / "run.log").read_text())
        finally:
            del os.environ["FLOW_TEST_SECRET_KEY"]

    def test_file_access_is_confined(self):
        ctx = cat.Ctx(run_dir=Path(self.tmp.name), step_dir=Path(self.tmp.name), repo=cat.REPO, idempotency_key="k")
        for bad in ("file:../../etc/passwd", "file:/etc/passwd", "pdb:../../x", "whatever"):
            with self.assertRaises(StepError, msg=bad):
                cat.load_structure(bad, ctx)
        self.assertIn("\nATOM", cat.load_structure("pdb:7DJN", ctx))


class DefaultCatalogTest(unittest.TestCase):
    def test_examples_validate_and_skill_lists_every_runnable_tool(self):
        from test_flow_router import push_lane_env

        # Capability examples need at least one configured lane on this machine.
        push_lane_env(
            self,
            JAPANFOLD_API_KEY="configured",
            NVIDIA_CLOUD_API_KEY="configured",
            SCIAI_API_KEY="configured",
            H100_SSH_HOST="configured",
            FLOW_LANE_ORDER=None,
        )
        c = default_catalog()
        for ex in skillgen.EXAMPLES:
            r = specmod.validate(ex["spec"], c, ex["inputs"])
            self.assertTrue(r["ok"], (ex["title"], r["errors"]))
        text = skillgen.render(c)
        for t in c.tools.values():
            self.assertIn(f"`{t.name}`", text)
        self.assertNotIn("JAPANFOLD_API_KEY", text)

    def test_slice_pdb(self):
        text = (cat.REPO / "data/structures/7DJN.pdb").read_text()
        out = cat.slice_pdb(text, "A", "4-60")
        self.assertTrue(all(l[21] == "A" and 4 <= int(l[22:26]) <= 60 for l in out.splitlines() if l.startswith("ATOM")))
        with self.assertRaises(StepError):
            cat.slice_pdb(text, "Z", None)

    def test_parse_fasta_and_qc_handlers(self):
        ctx = cat.Ctx(Path("."), Path("."), cat.REPO, "k")
        from proteinrouter.flow.tools import local as local_tools
        res = local_tools._parse_fasta({"text": ">a one\nMKV\nLL\n>b\nCCC\n"}, ctx)
        self.assertEqual(res.data["sequences"], ["MKVLL", "CCC"])
        self.assertEqual(res.data["ids"], ["a", "b"])
        with self.assertRaises(StepError):
            local_tools._qc({"sequence": "CCC"}, ctx)
        self.assertFalse(local_tools._qc({"sequence": "CCC", "must_pass": False}, ctx).data["ok"])


class ServerTest(unittest.TestCase):
    TOKEN = "t" * 32

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        store = RunStore(cls.tmp.name, fake_catalog(), 5.0)
        cls.service = FlowService(store, workers=1)
        cls.service.start()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cls.service, [cls.TOKEN], "https://example.test"))
        cls.httpd.daemon_threads = True
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.tmp.cleanup()

    def call(self, method, path, body=None, token=TOKEN, headers=None):
        h = dict(headers or {})
        if token:
            h["Authorization"] = f"Bearer {token}"
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        req = urllib.request.Request(self.base + path, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if r.headers["Content-Type"].startswith("application/json") else raw.decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def wait(self, run_id, until=("succeeded", "failed", "cancelled", "waiting_approval")):
        for _ in range(100):
            code, state = self.call("GET", f"/runs/{run_id}")
            if state["status"] in until:
                return state
            time.sleep(0.05)
        self.fail("run did not finish")

    def test_public_and_auth(self):
        self.assertEqual(self.call("GET", "/healthz", token=None)[0], 200)
        code, about = self.call("GET", "/about", token=None)
        self.assertEqual(code, 200)
        self.assertIn("ProteinRouter", about)
        code, text = self.call("GET", "/skill.md", token=None)
        self.assertEqual(code, 200)
        self.assertIn("https://example.test", text)
        self.assertEqual(self.call("GET", "/schema.json", token=None)[0], 200)
        self.assertEqual(self.call("GET", "/catalog", token=None)[0], 200)
        self.assertEqual(self.call("GET", "/runs", token=None)[0], 401)
        self.assertEqual(self.call("GET", "/runs", token="wrong" * 8)[0], 401)
        self.assertEqual(self.call("POST", "/runs", {}, token=None)[0], 401)

    def test_validate_then_run_then_read(self):
        s = spec({"id": "a", "tool": "t.echo", "args": {"value": "${inputs.x}"}}, inputs={"x": {"type": "string", "required": True}},
                 outputs={"d": "${steps.a.double}"})
        code, report = self.call("POST", "/validate", {"spec": s, "inputs": {"x": "ab"}})
        self.assertEqual((code, report["ok"]), (200, True))
        code, made = self.call("POST", "/runs", {"spec": s, "inputs": {"x": "ab"}}, headers={"Idempotency-Key": "srv-1"})
        self.assertEqual(code, 202)
        state = self.wait(made["id"])
        self.assertEqual(state["status"], "succeeded", state)
        self.assertEqual(self.call("GET", f"/runs/{made['id']}/outputs")[1], {"d": "abab"})
        self.assertEqual(self.call("GET", f"/runs/{made['id']}/steps/a")[1]["double"], "abab")
        self.assertIn("steps/a/note.txt", self.call("GET", f"/runs/{made['id']}/files")[1]["files"])
        self.assertEqual(self.call("GET", f"/runs/{made['id']}/files/steps/a/note.txt")[1], "hi")
        code, again = self.call("POST", "/runs", {"spec": s, "inputs": {"x": "ab"}}, headers={"Idempotency-Key": "srv-1"})
        self.assertEqual((code, again["id"], again["created"]), (200, made["id"], False))
        # a bare spec body works too (what you would paste into curl)
        self.assertEqual(self.call("POST", "/runs", dict(s, inputs={"x": {"type": "string", "default": "z"}}))[0], 202)

    def test_bad_spec_is_422_with_every_error(self):
        code, body = self.call("POST", "/runs", spec({"id": "a", "tool": "nope"}, {"id": "b", "tool": "t.blocked"}))
        self.assertEqual(code, 422)
        self.assertGreaterEqual(len(body["errors"]), 2)

    def test_not_found_and_traversal(self):
        self.assertEqual(self.call("GET", "/runs/r-000000000000")[0], 404)
        self.assertEqual(self.call("GET", "/runs/..%2f..%2fetc")[0], 404)
        s = spec({"id": "a", "tool": "t.echo", "args": {"value": "x"}})
        _, made = self.call("POST", "/runs", s)
        self.wait(made["id"])
        self.assertEqual(self.call("GET", f"/runs/{made['id']}/files/state.json")[0], 404)
        self.assertEqual(self.call("GET", f"/runs/{made['id']}/files/..%2f..%2fx")[0], 404)
        self.assertEqual(self.call("POST", "/runs", b"{not json")[0], 400)

    def test_approval_flow_over_http(self):
        s = spec({"id": "a", "tool": "t.approve", "args": {"value": "x"}})
        _, made = self.call("POST", "/runs", s)
        self.assertEqual(self.wait(made["id"])["status"], "waiting_approval")
        self.assertEqual(self.call("POST", f"/runs/{made['id']}/approve", {"step": "a"})[0], 200)
        self.assertEqual(self.wait(made["id"], ("succeeded", "failed"))["status"], "succeeded")


if __name__ == "__main__":
    unittest.main()
