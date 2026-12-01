"""MCP JSON-RPC tools. Drives McpApp.handle; no network and no stdio server."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.campaign import add_alias
from proteinrouter.flow.catalog import Catalog, Param, Result, Tool
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.mcp import McpApp
from proteinrouter.flow.provenance import candidate_id

TOOL_NAMES = [
    "substrate_search",
    "substrate_visit",
    "find_capability",
    "validate_spec",
    "submit_run",
    "fork_run",
    "publish_decision",
    "register_external_run",
    "run_history",
    "list_campaign",
    "resolve_alias",
]


def _note(args, ctx):
    return Result({"value": args["value"]})


def _spec(value="kept"):
    return {
        "spec_version": "0.1",
        "name": "mcp-note",
        "steps": [{"id": "a", "tool": "t.note", "args": {"value": value}}],
    }


class McpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        params = (Param("value", "string", "a value", required=True),)
        tool = Tool("t.note", "write a short note", "ok", params, {"value": "the note"}, handler=_note)
        self.catalog = Catalog([tool], version="0.1.0")
        self.store = RunStore(self.tmp.name, self.catalog, 5.0)
        self.ex = Executor(self.store)
        self.enqueued = []
        self.app = McpApp(self.store, enqueue=self.enqueued.append, author="ada")

    def tearDown(self):
        self.tmp.cleanup()

    def _call(self, name, arguments, msg_id=1):
        response = self.app.handle(
            {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        )
        self.assertIsInstance(response, dict)
        self.assertEqual(response["id"], msg_id)
        self.assertNotIn("error", response)
        result = response["result"]
        self.assertEqual(result["content"][0]["type"], "text")
        return result["isError"], json.loads(result["content"][0]["text"])

    def _finished(self, value="kept"):
        is_error, created = self._call("submit_run", {"spec": _spec(value)})
        self.assertFalse(is_error, created)
        self.assertTrue(created["created"])
        state = self.ex.execute(created["id"])
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        return created["id"]

    def test_initialize_ping_and_unknown_method(self):
        response = self.app.handle({"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": {}})
        self.assertEqual(
            response["result"],
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "proteinrouter", "version": "0.1.0"},
            },
        )
        ping = self.app.handle({"jsonrpc": "2.0", "id": "p", "method": "ping"})
        self.assertEqual(ping["result"], {})
        unknown = self.app.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/nope"})
        self.assertEqual(unknown["error"]["code"], -32601)
        self.assertIsNone(self.app.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_tools_list_names_and_intent_lines(self):
        response = self.app.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = response["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], TOOL_NAMES)
        for tool in tools:
            self.assertIn("Use when", tool["description"])
            self.assertIn("Do not use when", tool["description"])
            self.assertEqual(tool["inputSchema"]["type"], "object")

    def test_validate_spec_does_not_start_a_run(self):
        is_error, report = self._call("validate_spec", {"spec": {"spec_version": "0.1"}})
        self.assertTrue(is_error)
        self.assertFalse(report["ok"])
        self.assertTrue(report["errors"])
        self.assertEqual(list(Path(self.tmp.name).glob("r-*")), [])
        self.assertEqual(self.enqueued, [])

    def test_submit_run_spec_invalid_is_a_tool_error(self):
        is_error, report = self._call("submit_run", {"spec": {"spec_version": "0.1"}})
        self.assertTrue(is_error)
        self.assertTrue(report["errors"])
        self.assertEqual(self.enqueued, [])

    def test_submit_run_search_and_visit_a_finished_run(self):
        spec = _spec("kept")
        is_error, created = self._call("submit_run", {"spec": spec, "idempotency_key": "note-1"})
        self.assertFalse(is_error, created)
        self.assertTrue(created["created"])
        self.assertEqual(created["status"], "queued")
        self.assertEqual(created["url"], f"/runs/{created['id']}")
        self.assertEqual(self.enqueued, [created["id"]])
        self.assertEqual(self.store.state(created["id"])["submitted_by"], "ada")

        again_error, again = self._call("submit_run", {"spec": spec, "idempotency_key": "note-1"})
        self.assertFalse(again_error, again)
        self.assertFalse(again["created"])
        self.assertEqual(again["id"], created["id"])
        self.assertEqual(self.enqueued, [created["id"]])

        found_error, found = self._call("substrate_search", {"query": "MCP-NOTE", "kind": "run", "limit": 0})
        self.assertFalse(found_error, found)
        self.assertEqual(found, [{"ref": f"run:{created['id']}", "title": "mcp-note", "kind": "run"}])
        none_error, none = self._call("substrate_search", {"query": "MCP-NOTE", "kind": "decision"})
        self.assertFalse(none_error, none)
        self.assertEqual(none, [])

        state = self.ex.execute(created["id"])
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        is_error, rows = self._call(
            "substrate_visit",
            {
                "refs": [
                    f"run:{created['id']}",
                    f"step:{created['id']}/a",
                    "cand:seq_0123456789abcdef",
                    "cal:c-0123456789ab",
                ]
            },
        )
        self.assertFalse(is_error, rows)
        self.assertEqual(rows[0]["ref"], f"run:{created['id']}")
        self.assertEqual(rows[0]["state"]["status"], "succeeded")
        self.assertEqual(rows[1]["state"]["status"], "done")
        self.assertEqual(rows[2], {"ref": "cand:seq_0123456789abcdef", "error": "not in the ledger"})
        self.assertEqual(rows[3], {"ref": "cal:c-0123456789ab", "error": "not in the ledger"})

    def test_find_capability_hits_the_registered_tool(self):
        is_error, found = self._call("find_capability", {"goal": "short note"})
        self.assertFalse(is_error, found)
        self.assertEqual(found, [{"name": "t.note", "status": "ok", "cost_usd": 0.0, "summary": "write a short note"}])

    def test_publish_decision_refuses_empty_citations_and_an_author(self):
        is_error, body = self._call(
            "publish_decision",
            {"phase": "choice", "choice": "keep it", "reason": "because the note was recorded", "citations": []},
        )
        self.assertTrue(is_error)
        self.assertTrue(any("citations" in error for error in body["errors"]))
        self.assertEqual(list(Path(self.tmp.name).glob("_decisions/*.json")), [])

        is_error, body = self._call(
            "publish_decision",
            {
                "phase": "choice",
                "choice": "keep it",
                "reason": "because the note was recorded",
                "citations": [],
                "author": "mallory",
            },
        )
        self.assertTrue(is_error)
        self.assertIn("author", body["errors"][0])

    def test_fork_run_reuses_nothing_when_an_arg_changes(self):
        run_id = self._finished("kept")
        same_error, same = self._call("fork_run", {"parent_run_id": run_id, "fork_intent": "same_note"})
        self.assertFalse(same_error, same)
        self.assertEqual(same["reused"], ["a"])
        self.assertEqual(same["parent_run_id"], run_id)
        self.assertIn(same["id"], self.enqueued)

        changed_error, changed = self._call(
            "fork_run",
            {"parent_run_id": run_id, "fork_intent": "swap_note", "args": {"a": {"value": "other"}}},
        )
        self.assertFalse(changed_error, changed)
        self.assertEqual(changed["reused"], [])
        self.assertEqual(changed["parent_run_id"], run_id)
        self.assertNotEqual(changed["id"], run_id)
        self.assertEqual(changed["url"], f"/runs/{changed['id']}")
        self.assertIn(changed["id"], self.enqueued)
        self.assertEqual(self.store.state(changed["id"])["submitted_by"], "ada")

    def test_register_external_run_records_a_finished_command(self):
        is_error, body = self._call(
            "register_external_run",
            {
                "name": "local-score",
                "command": "python score.py",
                "exit_code": 0,
                "stdout": "ok\n",
                "script_text": "print('ok')\n",
            },
        )
        self.assertFalse(is_error, body)
        self.assertTrue(body["id"].startswith("r-"))
        self.assertEqual(body["status"], "succeeded")
        self.assertEqual(body["url"], f"/runs/{body['id']}")
        self.assertEqual(self.store.state(body["id"])["submitted_by"], "ada")

    def test_run_history_returns_the_parent_and_the_child(self):
        parent = self._finished("kept")
        child_error, child = self._call("fork_run", {"parent_run_id": parent, "fork_intent": "same_note"})
        self.assertFalse(child_error, child)
        queued = list(self.enqueued)
        is_error, body = self._call("run_history", {"run_id": child["id"]})
        self.assertFalse(is_error, body)
        self.assertEqual([row["id"] for row in body["history"]], [child["id"], parent])
        self.assertEqual(body["history"][0]["parent_run_id"], parent)
        self.assertNotIn("parent_run_id", body["history"][1])
        parent_error, parent_body = self._call("run_history", {"run_id": parent})
        self.assertFalse(parent_error, parent_body)
        self.assertEqual([row["id"] for row in parent_body["history"]], [parent])
        self.assertEqual(self.enqueued, queued)

        missing_error, missing = self._call("run_history", {"run_id": "r-0123456789ab"})
        self.assertTrue(missing_error)
        self.assertIn("unknown run", missing["errors"])
        self.assertEqual(self.enqueued, queued)

    def test_list_campaign_reads_one_calibration_and_one_panel(self):
        root = Path(self.tmp.name)
        campaign = root / "campaigns" / "pilot"
        (campaign / "calibration_sets").mkdir(parents=True)
        (campaign / "panels").mkdir()
        (campaign / "calibration_sets" / "controls.json").write_text("{}\n", encoding="utf-8")
        (campaign / "panels" / "v1.json").write_text("{}\n", encoding="utf-8")
        is_error, body = self._call("list_campaign", {"slug": "pilot"})
        self.assertFalse(is_error, body)
        self.assertEqual(
            body,
            {"campaign": "pilot", "calibration_sets": ["controls"], "rules": [], "panels": ["v1"]},
        )
        self.assertEqual(self.enqueued, [])

        missing_error, missing = self._call("list_campaign", {"slug": "absent"})
        self.assertTrue(missing_error)
        self.assertIn("unknown campaign", missing["errors"])
        self.assertEqual(self.enqueued, [])

    def test_resolve_alias_returns_the_candidate_id(self):
        cid = candidate_id("ACDE")
        add_alias(
            Path(self.tmp.name),
            self.store.index,
            {"sequence": "ACDE", "namespace": "screen", "label": "cand_1"},
            "ada",
        )
        is_error, body = self._call("resolve_alias", {"namespace": "screen", "label": "cand_1"})
        self.assertFalse(is_error, body)
        self.assertEqual(body["candidate_id"], cid)
        self.assertIn(("screen", "cand_1"), {(item["namespace"], item["label"]) for item in body["aliases"]})
        self.assertEqual(self.enqueued, [])

        missing_error, missing = self._call("resolve_alias", {"namespace": "screen", "label": "other"})
        self.assertTrue(missing_error)
        self.assertIn("unknown alias", missing["errors"])
        self.assertEqual(self.enqueued, [])


class McpHttpTest(unittest.TestCase):
    def test_post_mcp_lists_the_tools_and_accepts_a_notification(self):
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer

        from proteinrouter.flow.server import FlowService, make_handler

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RunStore(tmp.name, Catalog([]), 5.0)
        service = FlowService(store, workers=1)
        service.start()
        token = "t" * 32
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, {token: "ada"}, "http://127.0.0.1"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def post(payload):
            req = urllib.request.Request(
                base + "/mcp",
                data=json.dumps(payload).encode(),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw.decode()) if raw else None

        status, listed = post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(status, 200)
        names = [tool["name"] for tool in listed["result"]["tools"]]
        self.assertEqual(names, TOOL_NAMES)
        note = urllib.request.Request(
            base + "/mcp",
            data=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(note) as resp:
            self.assertEqual(resp.status, 202)
            self.assertEqual(resp.read(), b"")


if __name__ == "__main__":
    unittest.main()
