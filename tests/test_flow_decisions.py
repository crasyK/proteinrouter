"""Citation-checked decisions, and marking a run stale without deleting it."""

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Catalog, Param, Result, Tool
from proteinrouter.flow.decisions import DecisionRejected
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.index import SubstrateIndex, reindex
from proteinrouter.flow.server import FlowService, make_handler


def _note(args, ctx):
    return Result({"value": args["value"]}, {"note.txt": args["value"]})


def _spec(*steps):
    return {"spec_version": "0.1", "name": "decisions", "steps": list(steps)}


class DecisionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        v = (Param("value", "string", "a value", required=True),)
        self.catalog = Catalog([Tool("t.note", "note", "ok", v, {"value": "v"}, handler=_note)], version="0.1.0")
        self.store = RunStore(self.tmp.name, self.catalog, 5.0)
        self.ex = Executor(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, value="kept"):
        run_id, _ = self.store.create(_spec({"id": "a", "tool": "t.note", "args": {"value": value}}), {})
        state = self.ex.execute(run_id)
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        return run_id

    def _body(self, run_id, **extra):
        body = {
            "phase": "choice",
            "choice": "keep the first result",
            "reason": "it is the one the run recorded",
            "citations": [{"ref": f"run:{run_id}", "contribution": "the recorded result"}],
        }
        body.update(extra)
        return body

    def test_a_decision_with_no_citation_is_refused(self):
        run_id = self._run()
        with self.assertRaises(DecisionRejected) as caught:
            self.store.publish_decision(self._body(run_id, citations=[]), "ada")
        self.assertIn("citations must name at least one record", caught.exception.errors)
        self.assertEqual(list(Path(self.tmp.name).glob("_decisions/*.json")), [])

    def test_a_citation_of_an_unknown_run_is_refused(self):
        with self.assertRaises(DecisionRejected) as caught:
            self.store.publish_decision(self._body("r-000000000000"), "ada")
        self.assertTrue(any("not in the index" in error for error in caught.exception.errors))

    def test_a_citation_without_a_contribution_is_refused(self):
        run_id = self._run()
        body = self._body(run_id)
        body["citations"] = [{"ref": f"run:{run_id}"}]
        with self.assertRaises(DecisionRejected) as caught:
            self.store.publish_decision(body, "ada")
        self.assertTrue(any("contribution" in error for error in caught.exception.errors))

    def test_a_provider_quirk_needs_a_ttl(self):
        run_id = self._run()
        with self.assertRaises(DecisionRejected) as caught:
            self.store.publish_decision(self._body(run_id, rule_kind="provider_quirk"), "ada")
        self.assertTrue(any("ttl_days" in error for error in caught.exception.errors))
        record = self.store.publish_decision(self._body(run_id, rule_kind="provider_quirk", ttl_days=14), "ada")
        self.assertEqual(record["ttl_days"], 14)
        self.assertEqual(record["rule_kind"], "provider_quirk")

    def test_a_decision_is_stored_and_a_stale_run_cannot_be_cited(self):
        run_id = self._run("same")
        other = self._run("same")
        independent = self._run("different")
        record = self.store.publish_decision(
            self._body(run_id, citations=[{"ref": f"step:{run_id}/a", "contribution": "the note this step wrote"}]),
            "ada",
        )
        shared = self.store.publish_decision(self._body(other), "ada")
        kept = self.store.publish_decision(self._body(independent), "ada")
        self.assertEqual(record["author"], "ada")
        self.assertFalse(record["stale"])
        saved = json.loads((Path(self.tmp.name) / "_decisions" / f"{record['id']}.json").read_text())
        self.assertEqual(saved["choice"], "keep the first result")

        note = self.store.path(run_id) / "steps" / "a" / "note.txt"
        report = self.store.invalidate(run_id, {"reason": "the sample was paired wrong"}, "ada")
        self.assertEqual(note.read_text(), "same")
        self.assertEqual((self.store.path(other) / "steps" / "a" / "note.txt").read_text(), "same")
        self.assertEqual(report["actor"], "ada")
        self.assertEqual(report["status"], "succeeded")
        self.assertEqual(self.store.state(run_id)["status"], "succeeded")
        self.assertTrue(self.store.state(run_id)["stale"])
        self.assertEqual(self.store.state(run_id)["stale_by"], "ada")
        self.assertEqual([row["run_id"] for row in report["shares"]], [other])
        self.assertEqual(report["stale_runs"], [other])
        self.assertEqual(report["decisions"], [{"id": record["id"], "stale": True}, {"id": shared["id"], "stale": True}])
        self.assertTrue(self.store.decision(record["id"])["stale"])
        self.assertTrue(self.store.decision(shared["id"])["stale"])
        self.assertEqual(self.store.decision(shared["id"])["stale_because"], other)
        self.assertFalse(self.store.decision(kept["id"])["stale"])
        self.assertFalse(self.store.state(independent).get("stale"))
        self.assertEqual(self.store.state(other)["stale_because"], run_id)
        self.assertEqual(self.store.state(other)["stale_by"], "ada")
        self.assertEqual(self.store.index.run(run_id)["stale_by"], "ada")

        with self.assertRaises(DecisionRejected) as caught:
            self.store.publish_decision(self._body(run_id), "ada")
        self.assertTrue(any("marked stale" in error for error in caught.exception.errors))

        db = Path(self.tmp.name) / "_index" / "substrate.db"
        self.store.index.clear()
        self.assertEqual(reindex(Path(self.tmp.name)), 3)
        rebuilt = SubstrateIndex(db)
        self.assertEqual(rebuilt.citing(run_id), [record["id"]])
        self.assertTrue(rebuilt.run(run_id)["stale"])
        self.assertTrue(rebuilt.run(other)["stale"])
        self.assertEqual(rebuilt.run(other)["stale_because"], run_id)
        self.assertFalse(rebuilt.run(independent)["stale"])


class DecisionHttpTest(unittest.TestCase):
    def test_post_decision_and_invalidate(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        v = (Param("value", "string", "a value", required=True),)
        store = RunStore(tmp.name, Catalog([Tool("t.note", "note", "ok", v, {"value": "v"}, handler=_note)]), 5.0)
        service = FlowService(store, workers=1)
        service.start()
        token = "t" * 32
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, {token: "ada"}, "http://127.0.0.1"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def call(method, path, body=None):
            data = None if body is None else json.dumps(body).encode()
            req = urllib.request.Request(
                base + path, data=data, headers={"Authorization": f"Bearer {token}"}, method=method
            )
            try:
                with urllib.request.urlopen(req) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode())

        run_id, _ = store.create(_spec({"id": "a", "tool": "t.note", "args": {"value": "kept"}}), {})
        Executor(store).execute(run_id)
        refused, errors = call(
            "POST",
            "/decisions",
            {"phase": "choice", "choice": "keep it", "reason": "because", "citations": []},
        )
        self.assertEqual(refused, 422)
        self.assertIn("citations must name at least one record", errors["errors"])
        status, created = call(
            "POST",
            "/decisions",
            {
                "phase": "choice",
                "choice": "keep it",
                "reason": "because the run recorded it",
                "citations": [{"ref": f"run:{run_id}", "contribution": "the recorded note"}],
            },
        )
        self.assertEqual(status, 201)
        self.assertEqual(call("GET", created["url"])[1]["author"], "ada")
        code, report = call("POST", f"/runs/{run_id}/invalidate", {"reason": "wrong sample"})
        self.assertEqual(code, 200)
        self.assertEqual(report["actor"], "ada")
        self.assertEqual(report["stale_runs"], [])
        self.assertTrue(report["decisions"][0]["stale"])
        self.assertEqual((store.path(run_id) / "steps" / "a" / "note.txt").read_text(), "kept")
