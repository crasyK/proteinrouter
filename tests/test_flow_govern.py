"""Admin delete stays off, search ranks a cited run higher, and a catalog gap names the fallback run."""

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

from proteinrouter.flow.catalog import Catalog, Param, Result, Tool
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.server import FlowService, make_handler


def _note(args, ctx):
    return Result({"value": args["value"]}, {"note.txt": args["value"]})


def _spec(name):
    return {"spec_version": "0.1", "name": name, "steps": [{"id": "a", "tool": "t.note", "args": {"value": name}}]}


class GovernTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        params = (Param("value", "string", "a value", required=True),)
        self.catalog = Catalog([Tool("t.note", "note", "ok", params, {"value": "v"}, handler=_note)])
        self.store = RunStore(self.tmp.name, self.catalog, 5.0)
        self.ex = Executor(self.store)
        self._env = {key: os.environ.get(key) for key in ("FLOW_ALLOW_DELETE", "FLOW_ADMINS")}

    def tearDown(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _run(self, name):
        run_id, _ = self.store.create(_spec(name), {})
        state = self.ex.execute(run_id)
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        return run_id

    def test_a_cited_run_ranks_above_an_uncited_one(self):
        cited = self._run("albumin pilot")
        other = self._run("albumin other")
        self.store.publish_decision(
            {
                "phase": "choice",
                "choice": "keep the pilot",
                "reason": "the pilot run is the one to cite",
                "citations": [{"ref": f"run:{cited}", "contribution": "the pilot measurement"}],
            },
            "ada",
        )
        hits = self.store.index.search("albumin", "run", 8)
        self.assertEqual([hit["ref"] for hit in hits], [f"run:{cited}", f"run:{other}"])

    def test_delete_is_off_until_an_admin_repeats_the_run_id(self):
        run_id = self._run("keep")
        os.environ["FLOW_ALLOW_DELETE"] = ""
        os.environ["FLOW_ADMINS"] = "ada"
        service = FlowService(self.store, workers=1)
        token = "t" * 32
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, {token: "ada"}, "http://127.0.0.1"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def post(path, body):
            req = urllib.request.Request(
                base + path,
                data=json.dumps(body).encode(),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode())

        off, _ = post(f"/runs/{run_id}/delete", {"confirm": run_id})
        self.assertEqual(off, 403)
        self.assertTrue((Path(self.tmp.name) / run_id).is_dir())

        os.environ["FLOW_ALLOW_DELETE"] = "1"
        os.environ["FLOW_ADMINS"] = "ben"
        forbidden, _ = post(f"/runs/{run_id}/delete", {"confirm": run_id})
        self.assertEqual(forbidden, 403)

        os.environ["FLOW_ADMINS"] = "ada"
        mismatch, _ = post(f"/runs/{run_id}/delete", {"confirm": "r-000000000000"})
        self.assertEqual(mismatch, 400)
        self.assertTrue((Path(self.tmp.name) / run_id).is_dir())

        deleted, body = post(f"/runs/{run_id}/delete", {"confirm": run_id})
        self.assertEqual(deleted, 200, body)
        self.assertEqual(body["actor"], "ada")
        self.assertFalse((Path(self.tmp.name) / run_id).is_dir())
        self.assertIsNone(self.store.index.run(run_id))

    def test_a_cancelled_run_stays(self):
        run_id, _ = self.store.create(_spec("stop"), {})
        self.store.cancel(run_id, "ada")
        self.assertTrue(self.store.cancel_idle(run_id))
        with self.assertRaises(Exception) as caught:
            self.store.delete_run(run_id, run_id, "ada")
        self.assertIn("stay", str(caught.exception))
        self.assertTrue((Path(self.tmp.name) / run_id).is_dir())

    def test_a_gap_names_the_fallback_run(self):
        run_id = self._run("script")
        service = FlowService(self.store, workers=1)
        token = "t" * 32
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, {token: "ada"}, "http://127.0.0.1"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        req = urllib.request.Request(
            base + "/catalog/gaps",
            data=json.dumps(
                {
                    "wanted_capability": "charge_curve",
                    "why_existing_tools_failed": "no catalog tool scores a curve",
                    "fallback_used_run_id": run_id,
                }
            ).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            body = json.loads(resp.read().decode())
            self.assertEqual(resp.status, 201)
        saved = json.loads((Path(self.tmp.name) / "_gaps" / f"{body['id']}.json").read_text())
        self.assertEqual(saved["fallback_used_run_id"], run_id)
        self.assertEqual(saved["author"], "ada")
