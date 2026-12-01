"""Two named tokens share one ledger: a fork, a citation, and a stale mark."""

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Catalog, Param, Result, Tool
from proteinrouter.flow.engine import RunStore
from proteinrouter.flow.server import FlowService, make_handler

ADA = "a" * 32
BEN = "b" * 32
STEP = "note"


def _value(args, ctx):
    return Result({"value": args["value"]})


def _spec():
    return {
        "spec_version": "0.1",
        "name": "team",
        "steps": [{"id": STEP, "tool": "t.value", "args": {"value": "kept"}}],
    }


class TeamLedgerTest(unittest.TestCase):
    def test_two_teammates_share_one_ledger(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        params = (Param("value", "string", "a value", required=True),)
        catalog = Catalog([Tool("t.value", "value", "ok", params, {"value": "v"}, handler=_value)], version="0.1.0")
        store = RunStore(tmp.name, catalog, 5.0)
        service = FlowService(store, workers=1)
        service.start()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, {ADA: "ada", BEN: "ben"}, "http://127.0.0.1"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def call(token, method, path, body=None):
            data = None if body is None else json.dumps(body).encode()
            headers = {}
            if token is not None:
                headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    raw = resp.read().decode()
                    return resp.status, json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode()
                return exc.code, json.loads(raw) if raw else {}

        refused, _ = call(None, "POST", "/runs", {"spec": _spec(), "inputs": {}})
        self.assertEqual(refused, 401)

        created_code, created = call(ADA, "POST", "/runs", {"spec": _spec(), "inputs": {}})
        self.assertEqual(created_code, 202, created)
        run_id = created["id"]
        deadline = time.monotonic() + 10
        state = {}
        while time.monotonic() < deadline:
            code, state = call(BEN, "GET", f"/runs/{run_id}")
            if code == 200 and state.get("status") in ("succeeded", "failed", "cancelled") and store.index.run(run_id) is not None:
                break
            time.sleep(0.02)
        self.assertEqual(state.get("status"), "succeeded", state.get("error"))
        self.assertEqual(state.get("submitted_by"), "ada")

        fork_code, forked = call(
            BEN,
            "POST",
            f"/runs/{run_id}/fork",
            {"fork_intent": "same_question_swap_model", "args": {STEP: {"value": "other"}}},
        )
        self.assertEqual(fork_code, 202, forked)
        self.assertEqual(forked["parent_run_id"], run_id)
        self.assertEqual(forked["reused"], [])
        child_code, child = call(BEN, "GET", f"/runs/{forked['id']}")
        self.assertEqual(child_code, 200, child)
        self.assertEqual(child["submitted_by"], "ben")

        decision_body = {
            "phase": "choice",
            "choice": "keep the recorded value",
            "reason": "the run finished with the value Ada submitted",
            "citations": [{"ref": f"run:{run_id}", "contribution": "the recorded value"}],
        }
        decision_code, decision = call(BEN, "POST", "/decisions", decision_body)
        self.assertEqual(decision_code, 201, decision)
        shown_code, shown = call(BEN, "GET", decision["url"])
        self.assertEqual(shown_code, 200, shown)
        self.assertEqual(shown["author"], "ben")

        stale_code, report = call(ADA, "POST", f"/runs/{run_id}/invalidate", {"reason": "sample was paired wrong"})
        self.assertEqual(stale_code, 200, report)
        self.assertEqual(report["actor"], "ada")
        self.assertIn({"id": decision["id"], "stale": True}, report["decisions"])
        after_code, after = call(BEN, "GET", decision["url"])
        self.assertEqual(after_code, 200, after)
        self.assertTrue(after["stale"])
        run_dir = store.path(run_id)
        self.assertTrue(run_dir.is_dir())
        self.assertTrue((run_dir / "steps" / STEP / "output.json").is_file())
        still_code, still = call(ADA, "GET", f"/runs/{run_id}")
        self.assertEqual(still_code, 200, still)
        self.assertEqual(still["status"], "succeeded")

        again_code, again = call(BEN, "POST", "/decisions", decision_body)
        self.assertEqual(again_code, 422, again)
        self.assertTrue(any("stale" in error for error in again["errors"]))

        bad_code, bad = call(BEN, "POST", f"/runs/{run_id}/fork", {"fork_intent": "bad intent"})
        self.assertEqual(bad_code, 422, bad)

    def test_cancel_and_approve_record_the_actor(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        params = (Param("value", "string", "a value", required=True),)

        def _hold(args, ctx):
            return Result({"value": args["value"]})

        catalog = Catalog(
            [Tool("t.hold", "hold", "ok", params, {"value": "v"}, handler=_hold, requires_approval=True)],
            version="0.1.0",
        )
        store = RunStore(tmp.name, catalog, 5.0)
        service = FlowService(store, workers=1)
        service.start()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, {ADA: "ada", BEN: "ben"}, "http://127.0.0.1"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def call(token, method, path, body=None):
            data = None if body is None else json.dumps(body).encode()
            req = urllib.request.Request(
                base + path,
                data=data,
                headers={"Authorization": f"Bearer {token}"},
                method=method,
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    raw = resp.read().decode()
                    return resp.status, json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode()
                return exc.code, json.loads(raw) if raw else {}

        spec = {
            "spec_version": "0.1",
            "name": "held",
            "steps": [{"id": "hold", "tool": "t.hold", "args": {"value": "kept"}}],
        }
        code, created = call(ADA, "POST", "/runs", {"spec": spec, "inputs": {}})
        self.assertEqual(code, 202, created)
        run_id = created["id"]
        deadline = time.monotonic() + 10
        state = {}
        while time.monotonic() < deadline:
            code, state = call(BEN, "GET", f"/runs/{run_id}")
            if state.get("status") == "waiting_approval":
                break
            time.sleep(0.02)
        self.assertEqual(state.get("status"), "waiting_approval", state)
        approved, body = call(BEN, "POST", f"/runs/{run_id}/approve", {"step": "hold"})
        self.assertEqual(approved, 200, body)
        self.assertEqual(body["actor"], "ben")
        code, state = call(ADA, "GET", f"/runs/{run_id}")
        self.assertEqual(state["approved_by"]["hold"], "ben")

        queued, _ = store.create(
            {"spec_version": "0.1", "name": "stop", "steps": [{"id": "hold", "tool": "t.hold", "args": {"value": "x"}}]},
            {},
            submitted_by="ada",
        )
        cancelled, body = call(ADA, "POST", f"/runs/{queued}/cancel")
        self.assertEqual(cancelled, 202, body)
        self.assertEqual(body["actor"], "ada")
        self.assertEqual(store.state(queued)["status"], "cancelled")
        self.assertEqual(store.state(queued)["cancelled_by"], "ada")
        self.assertEqual(store.state(queued)["error"], "cancelled by request")
