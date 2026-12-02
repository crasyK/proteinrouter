"""A recorded script stays proposed until a different person accepts it."""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Catalog
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.external import register_external
from proteinrouter.flow.proposals import accept, list_proposals, propose
from proteinrouter.flow.server import FlowService, make_handler
from proteinrouter.flow.spec import validate

LENGTH = "import json, sys\ndata = json.load(sys.stdin)\nprint(json.dumps({'n': len(data['sequence'])}))\n"
QUIET = "import json, os, sys\njson.load(sys.stdin)\nprint(json.dumps({'seen': os.environ.get('FLOW_API_TOKEN', 'none')}))\n"
BROKEN = "import json, sys\njson.load(sys.stdin)\nsys.exit(2)\n"


def _body(name, script, *, reads=None, returns=None, fixture=None, proved_by="r-000000000000"):
    return {
        "name": name,
        "summary": "count residues",
        "reads": reads if reads is not None else [{"name": "sequence", "type": "string", "description": "one sequence", "required": True}],
        "returns": returns if returns is not None else {"n": "how many residues"},
        "fixture": {"sequence": "ACDE"} if fixture is None else fixture,
        "proved_by": proved_by,
        "script": script,
    }


class ProposalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.catalog = Catalog([])
        self.store = RunStore(self.tmp.name, self.catalog, 5.0)
        self.ex = Executor(self.store)
        self._token = os.environ.get("FLOW_API_TOKEN")
        os.environ["FLOW_API_TOKEN"] = "z" * 24

    def tearDown(self):
        if self._token is None:
            os.environ.pop("FLOW_API_TOKEN", None)
        else:
            os.environ["FLOW_API_TOKEN"] = self._token
        self.tmp.cleanup()

    def _record(self, script, exit_code=0, author="ada"):
        body = {
            "name": "length.py",
            "command": ["python3", "length.py"],
            "exit_code": exit_code,
            "stdout": "ok\n",
            "script_text": script,
        }
        return register_external(self.store, body, author)["id"]

    def _propose(self, script=LENGTH, **kw):
        run_id = kw.pop("run_id", None) or self._record(script)
        body = _body("script.length", script, proved_by=run_id, **kw)
        body.pop("script")
        return propose(self.store, body, "ada")

    def _accept(self):
        self._propose(
            reads=[
                {"name": "sequence", "type": "string", "description": "one sequence", "required": True},
                {"name": "pad", "type": "integer", "description": "unused pad", "required": False, "default": 1},
            ]
        )
        return accept(self.store, "script.length", "bene")

    def _run(self, sequence):
        spec = {
            "spec_version": "0.1",
            "name": "length",
            "steps": [{"id": "a", "tool": "script.length", "args": {"sequence": sequence}}],
        }
        run_id, _ = self.store.create(spec, {})
        return run_id, self.ex.execute(run_id)

    def test_a_proposal_is_not_callable_until_someone_else_accepts_it(self):
        record = self._propose()
        self.assertEqual(record["status"], "proposed")
        self.assertIsNone(self.catalog.get("script.length"))
        report = validate(
            {"spec_version": "0.1", "name": "length", "steps": [{"id": "a", "tool": "script.length", "args": {"sequence": "ACDE"}}]},
            self.catalog,
            {},
            5.0,
        )
        self.assertFalse(report["ok"])
        self.assertIn("unknown tool", report["errors"][0])
        with self.assertRaises(ValueError):
            accept(self.store, "script.length", "ada")
        with self.assertRaises(ValueError):
            accept(self.store, "script.length", "anonymous")
        accepted = accept(self.store, "script.length", "bene")
        self.assertEqual(accepted["accepted_by"], "bene")
        tool = self.catalog.get("script.length")
        self.assertEqual(tool.status, "untested")
        self.assertEqual(tool.cost_usd, 0.0)
        self.assertFalse(tool.requires_approval)
        self.assertIsNone(tool.gate)
        self.assertEqual(tool.effective_risk, "medium")
        fresh = RunStore(self.tmp.name, Catalog([]), 5.0)
        self.assertEqual(fresh.catalog.get("script.length").status, "untested")

    def test_fixture_run_marks_the_tool_ok_and_hides_server_secrets(self):
        self._accept()
        other, other_state = self._run("AA")
        self.assertEqual(other_state["status"], "succeeded", other_state.get("error"))
        self.assertEqual(self.store.step_output(other, "a"), {"n": 2})
        self.assertEqual(self.catalog.get("script.length").status, "untested")
        run_id, state = self._run("ACDE")
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        self.assertEqual(self.store.step_output(run_id, "a"), {"n": 4})
        tool = self.catalog.get("script.length")
        self.assertEqual(tool.status, "ok")
        self.assertEqual(tool.risk, "")
        self.assertEqual(tool.effective_risk, "")
        report = validate(
            {"spec_version": "0.1", "name": "length", "steps": [{"id": "a", "tool": "script.length", "args": {"sequence": "ACDE"}}]},
            self.catalog,
            {},
            5.0,
        )
        self.assertTrue(report["ok"])
        self.assertFalse(any("never run" in warning for warning in report["warnings"]))
        again = RunStore(self.tmp.name, Catalog([]), 5.0)
        self.assertEqual(again.catalog.get("script.length").status, "ok")

    def test_the_child_does_not_see_api_tokens(self):
        run_id = self._record(QUIET)
        propose(
            self.store,
            {
                "name": "script.quiet",
                "summary": "show whether a token was visible",
                "reads": [],
                "returns": {"seen": "token value, or none"},
                "fixture": {},
                "proved_by": run_id,
            },
            "ada",
        )
        accept(self.store, "script.quiet", "bene")
        spec = {"spec_version": "0.1", "name": "quiet", "steps": [{"id": "a", "tool": "script.quiet", "args": {}}]}
        rid, state = self.store.create(spec, {})
        state = self.ex.execute(rid)
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        self.assertEqual(self.store.step_output(rid, "a"), {"seen": "none"})

    def test_a_script_cannot_name_a_gate_or_skip_the_proving_run(self):
        run_id = self._record(LENGTH)
        body = _body("script.length", LENGTH, proved_by=run_id)
        body.pop("script")
        body["gate"] = "biosecurity_screen_configured"
        with self.assertRaises(ValueError) as caught:
            propose(self.store, body, "ada")
        self.assertIn("gate", str(caught.exception))
        body.pop("gate")
        body["name"] = "local.qc"
        with self.assertRaises(ValueError):
            propose(self.store, body, "ada")
        body["name"] = "script.length"
        with self.assertRaises(ValueError):
            propose(self.store, body, "anonymous")
        failed = self._record(LENGTH, exit_code=1)
        body["proved_by"] = failed
        with self.assertRaises(ValueError):
            propose(self.store, body, "ada")
        bare = register_external(
            self.store,
            {"name": "bare", "command": ["python3", "bare.py"], "exit_code": 0, "stdout": ""},
            "ada",
        )["id"]
        body["proved_by"] = bare
        with self.assertRaises(ValueError):
            propose(self.store, body, "ada")
        body["proved_by"] = run_id
        propose(self.store, body, "ada")
        state_path = Path(self.tmp.name) / run_id / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["stale"] = True
        state_path.write_text(json.dumps(state), encoding="utf-8")
        body["name"] = "script.other"
        with self.assertRaises(ValueError):
            propose(self.store, body, "ada")

    def test_accept_is_an_http_route_and_the_public_catalog_hides_a_proposal(self):
        run_id = self._record(LENGTH)
        service = FlowService(self.store, workers=1)
        ada, bene = "a" * 32, "b" * 32
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, {ada: "ada", bene: "bene"}, "http://127.0.0.1"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        def stop():
            httpd.shutdown()
            httpd.server_close()

        self.addCleanup(stop)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def call(method, path, token, body=None):
            data = None if body is None else json.dumps(body).encode()
            req = urllib.request.Request(base + path, data=data, method=method)
            if token:
                req.add_header("Authorization", "Bearer " + token)
            if data is not None:
                req.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(req) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode())

        proposal = _body("script.length", LENGTH, proved_by=run_id)
        proposal.pop("script")
        status, payload = call("POST", "/catalog/proposals", ada, proposal)
        self.assertEqual(status, 201, payload)
        status, catalog = call("GET", "/catalog", None)
        self.assertEqual(status, 200)
        self.assertNotIn("script.length", {row["name"] for row in catalog["tools"]})
        status, denied = call("POST", "/catalog/proposals/script.length/accept", ada, {})
        self.assertEqual(status, 400, denied)
        self.assertIn("cannot accept", denied["error"])
        status, missing = call("POST", "/catalog/proposals/script.missing/accept", bene, {})
        self.assertEqual(status, 404, missing)
        status, accepted = call("POST", "/catalog/proposals/script.length/accept", bene, {})
        self.assertEqual(status, 200, accepted)
        self.assertEqual(accepted["status"], "untested")
        status, catalog = call("GET", "/catalog", None)
        row = next(item for item in catalog["tools"] if item["name"] == "script.length")
        self.assertEqual(row["status"], "untested")
        self.assertEqual(row["cost_usd"], 0.0)
        self.assertFalse(row["requires_approval"])
        self.assertIsNone(row["gate"])
        status, listed = call("GET", "/catalog/proposals", ada)
        self.assertEqual([item["name"] for item in listed["proposals"]], ["script.length"])
        self.assertEqual(list_proposals(self.store.root)[0]["status"], "untested")


class BrokenScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = RunStore(self.tmp.name, Catalog([]), 5.0)
        self.ex = Executor(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_failing_script_stays_untested(self):
        run_id = register_external(
            self.store,
            {"name": "broken.py", "command": ["python3", "broken.py"], "exit_code": 0, "stdout": "", "script_text": BROKEN},
            "ada",
        )["id"]
        body = _body("script.broken", BROKEN, proved_by=run_id)
        body.pop("script")
        body["summary"] = "exit on purpose"
        propose(self.store, body, "ada")
        accept(self.store, "script.broken", "bene")
        spec = {
            "spec_version": "0.1",
            "name": "broken",
            "steps": [{"id": "a", "tool": "script.broken", "args": {"sequence": "ACDE"}}],
        }
        rid, _ = self.store.create(spec, {})
        state = self.ex.execute(rid)
        self.assertEqual(state["status"], "failed", state.get("error"))
        self.assertIn("script exited 2", state["error"])
        self.assertEqual(self.store.catalog.get("script.broken").status, "untested")


if __name__ == "__main__":
    unittest.main()
