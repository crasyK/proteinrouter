"""Invalidating a run marks every other run that shares its artifact bytes stale."""

import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Catalog, Param, Result, Tool
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.server import FlowService, make_handler


def _note(args, ctx):
    return Result({"value": args["value"]}, {"note.txt": args["value"]})


class BlastTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        value = (Param("value", "string", "a value", required=True),)
        self.store = RunStore(
            self.tmp.name,
            Catalog([Tool("t.note", "note", "ok", value, {"value": "v"}, handler=_note)], version="0.1.0"),
            5.0,
        )
        self.ex = Executor(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *values):
        steps = [{"id": chr(ord("a") + i), "tool": "t.note", "args": {"value": value}} for i, value in enumerate(values)]
        run_id, _ = self.store.create({"spec_version": "0.1", "name": "blast", "steps": steps}, {})
        state = self.ex.execute(run_id)
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        return run_id

    def _decide(self, run_id):
        return self.store.publish_decision(
            {
                "phase": "choice",
                "choice": "keep the note",
                "reason": "it is the recorded result",
                "citations": [{"ref": f"run:{run_id}", "contribution": "the recorded note"}],
            },
            "ada",
        )

    def test_shared_artifact_bytes_mark_the_other_run_stale_once(self):
        run_id = self._run("same", "same")
        other = self._run("same", "same")
        independent = self._run("other")
        shared = self._decide(other)
        kept = self._decide(independent)
        report = self.store.invalidate(run_id, {"reason": "the sample was paired wrong"}, "ada")

        self.assertEqual(report["stale_runs"], [other])
        self.assertGreater(len(report["shares"]), 1)
        self.assertEqual({row["run_id"] for row in report["shares"]}, {other})
        self.assertEqual([row["id"] for row in report["decisions"]], [shared["id"]])
        self.assertEqual((self.store.path(run_id) / "steps" / "a" / "note.txt").read_text(), "same")
        self.assertEqual((self.store.path(other) / "steps" / "b" / "note.txt").read_text(), "same")
        self.assertTrue((self.store.path(independent) / "steps" / "a" / "note.txt").is_file())

        primary = json.loads((self.store.path(run_id) / "STALE").read_text())
        self.assertNotIn("stale_because", primary)
        marker = json.loads((self.store.path(other) / "STALE").read_text())
        self.assertEqual(marker["reason"], "the sample was paired wrong")
        self.assertEqual(marker["by"], "ada")
        self.assertEqual(marker["stale_because"], run_id)
        state = self.store.state(other)
        self.assertTrue(state["stale"])
        self.assertEqual(state["stale_reason"], "the sample was paired wrong")
        self.assertEqual(state["stale_by"], "ada")
        self.assertEqual(state["stale_because"], run_id)
        self.assertEqual(state["status"], "succeeded")
        indexed = self.store.index.run(other)
        self.assertTrue(indexed["stale"])
        self.assertEqual(indexed["stale_because"], run_id)
        self.assertEqual(indexed["stale_by"], "ada")
        self.assertIsNone(self.store.index.run(run_id)["stale_because"])
        self.assertFalse(self.store.state(independent).get("stale"))
        self.assertFalse(self.store.index.run(independent)["stale"])
        self.assertTrue(self.store.decision(shared["id"])["stale"])
        self.assertEqual(self.store.decision(shared["id"])["stale_because"], other)
        self.assertFalse(self.store.decision(kept["id"])["stale"])

    def test_invalidate_response_lists_newly_stale_run_ids(self):
        run_id = self._run("same")
        other = self._run("same")
        service = FlowService(self.store, workers=1)
        token = "t" * 32
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, {token: "ada"}, "http://127.0.0.1"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        req = urllib.request.Request(
            f"http://127.0.0.1:{httpd.server_address[1]}/runs/{run_id}/invalidate",
            data=json.dumps({"reason": "wrong sample"}).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            body = json.loads(resp.read().decode())
            self.assertEqual(resp.status, 200)
        self.assertEqual(body["stale_runs"], [other])
        self.assertEqual((self.store.path(other) / "steps" / "a" / "note.txt").read_text(), "same")
        self.assertTrue(self.store.state(other)["stale"])

    def test_campaign_panel_citing_the_other_run_becomes_stale(self):
        run_id = self._run("same")
        other = self._run("same")
        panels = self.store.root / "campaigns" / "albumin" / "panels"
        panels.mkdir(parents=True)
        cited = panels / "v2.json"
        quiet = panels / "v1.json"
        primary = self.store.root / "campaigns" / "zeta" / "panels" / "v1.json"
        cited.write_text(json.dumps({"version": 2, "source_run": other}), encoding="utf-8")
        quiet.write_text(json.dumps({"version": 1, "candidates": ["seq_abcd"]}), encoding="utf-8")
        primary.parent.mkdir(parents=True)
        primary.write_text(json.dumps({"version": 1, "source_run": run_id, "also": other}), encoding="utf-8")
        outside = self.store.root / "campaigns" / "albumin" / "loose.json"
        outside.write_text(json.dumps({"source_run": other}), encoding="utf-8")
        linked = panels / "v9.json"
        linked.symlink_to(outside)

        report = self.store.invalidate(run_id, {"reason": "the sample was paired wrong"}, "ada")

        self.assertEqual(
            report["panels"],
            ["campaigns/albumin/panels/v2.json", "campaigns/zeta/panels/v1.json"],
        )
        saved = json.loads(cited.read_text(encoding="utf-8"))
        self.assertTrue(saved["stale"])
        self.assertEqual(saved["stale_reason"], "the sample was paired wrong")
        self.assertEqual(saved["stale_because"], other)
        self.assertEqual(saved["stale_by"], "ada")
        stamped = json.loads((self.store.path(run_id) / "STALE").read_text())
        self.assertEqual(saved["stale_at"], stamped["at"])
        named = json.loads(primary.read_text(encoding="utf-8"))
        self.assertTrue(named["stale"])
        self.assertEqual(named["stale_because"], run_id)
        self.assertEqual(named["stale_at"], stamped["at"])
        self.assertEqual(json.loads(quiet.read_text(encoding="utf-8")), {"version": 1, "candidates": ["seq_abcd"]})
        self.assertNotIn("stale", json.loads(outside.read_text(encoding="utf-8")))
        self.assertTrue(cited.is_file())
        self.assertTrue(quiet.is_file())
        self.assertTrue(primary.is_file())
        self.assertTrue(linked.is_symlink())
        self.assertEqual((self.store.path(run_id) / "steps" / "a" / "note.txt").read_text(), "same")
        self.assertEqual((self.store.path(other) / "steps" / "a" / "note.txt").read_text(), "same")


if __name__ == "__main__":
    unittest.main()
