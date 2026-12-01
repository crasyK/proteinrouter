"""One MCP session over McpApp.handle: search, validate, submit, visit, fork, decide, register, then refuse a stale citation."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Catalog, Param, Result, Tool
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.mcp import McpApp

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
        "name": "session-note",
        "steps": [{"id": "a", "tool": "t.note", "args": {"value": value}}],
    }


class McpSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        params = (Param("value", "string", "a value", required=True),)
        tool = Tool("t.note", "write a short note", "ok", params, {"value": "the note"}, handler=_note)
        self.catalog = Catalog([tool], version="0.1.0")
        self.store = RunStore(self.tmp.name, self.catalog, 5.0)
        self.ex = Executor(self.store)
        self.enqueued = []
        self.app = McpApp(self.store, enqueue=self.enqueued.append, author="ada")
        self._msg_id = 0

    def tearDown(self):
        self.tmp.cleanup()

    def _call(self, name, arguments):
        self._msg_id += 1
        response = self.app.handle(
            {
                "jsonrpc": "2.0",
                "id": self._msg_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        self.assertIsInstance(response, dict)
        self.assertEqual(response["id"], self._msg_id)
        self.assertNotIn("error", response)
        result = response["result"]
        text = result["content"][0]["text"]
        self.assertEqual(result["content"][0]["type"], "text")
        return result["isError"], text, json.loads(text)

    def test_one_session_covers_search_submit_fork_decision_and_stale(self):
        init = self.app.handle({"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["protocolVersion"], "2024-11-05")
        listed = self.app.handle({"jsonrpc": "2.0", "id": "list", "method": "tools/list"})
        names = [tool["name"] for tool in listed["result"]["tools"]]
        self.assertEqual(sorted(names), sorted(TOOL_NAMES))
        self.assertEqual(len(names), 11)

        search_error, _, hits = self._call("substrate_search", {"query": "session-note"})
        self.assertFalse(search_error)
        self.assertEqual(hits, [])

        missing = {"spec_version": "0.1", "name": "session-note"}
        invalid_error, _, report = self._call("validate_spec", {"spec": missing})
        self.assertTrue(invalid_error)
        self.assertFalse(report["ok"])
        self.assertTrue(any("steps" in error for error in report["errors"]))
        self.assertEqual(self.enqueued, [])

        created_error, _, created = self._call("submit_run", {"spec": _spec("kept")})
        self.assertFalse(created_error, created)
        self.assertTrue(created["id"].startswith("r-"))
        self.assertTrue(created["created"])
        self.assertEqual(self.enqueued, [created["id"]])

        visit_error, _, rows = self._call("substrate_visit", {"refs": [f"run:{created['id']}"]})
        self.assertFalse(visit_error, rows)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ref"], f"run:{created['id']}")
        self.assertEqual(rows[0]["state"]["id"], created["id"])

        finished = self.ex.execute(created["id"])
        self.assertEqual(finished["status"], "succeeded", finished.get("error"))

        changed_error, _, changed = self._call(
            "fork_run",
            {
                "parent_run_id": created["id"],
                "fork_intent": "swap_note",
                "args": {"a": {"value": "other"}},
            },
        )
        self.assertFalse(changed_error, changed)
        self.assertEqual(changed["reused"], [])
        self.assertTrue(changed["id"].startswith("r-"))
        self.assertNotEqual(changed["id"], created["id"])

        same_error, _, same = self._call(
            "fork_run",
            {"parent_run_id": created["id"], "fork_intent": "same_note"},
        )
        self.assertFalse(same_error, same)
        self.assertEqual(same["reused"], ["a"])
        self.assertNotEqual(same["id"], created["id"])

        decision = {
            "phase": "choice",
            "choice": "keep the note",
            "reason": "the finished step recorded the value",
        }
        published_error, _, published = self._call(
            "publish_decision",
            {**decision, "citations": [{"ref": f"run:{created['id']}", "contribution": "the note step finished"}]},
        )
        self.assertFalse(published_error, published)
        self.assertTrue(published["id"].startswith("d-"))

        empty_error, empty_text, empty = self._call("publish_decision", {**decision, "citations": []})
        self.assertTrue(empty_error)
        self.assertIn("errors", empty_text)
        self.assertIn("errors", empty)
        self.assertTrue(empty["errors"])

        external_error, _, external = self._call(
            "register_external_run",
            {
                "name": "local-score",
                "command": "python score.py",
                "exit_code": 0,
                "stdout": "ok\n",
                "script_text": "print('ok')\n",
            },
        )
        self.assertFalse(external_error, external)
        self.assertTrue(external["id"].startswith("r-"))
        found_error, _, found = self._call("substrate_visit", {"refs": [f"run:{external['id']}"]})
        self.assertFalse(found_error, found)
        self.assertEqual(found[0]["state"]["id"], external["id"])
        self.assertNotIn("error", found[0])

        self.store.invalidate(created["id"], {"reason": "the note no longer applies"}, "ada")
        stale_error, stale_text, stale = self._call(
            "publish_decision",
            {
                **decision,
                "choice": "cite the note again",
                "citations": [{"ref": f"run:{created['id']}", "contribution": "the same finished note"}],
            },
        )
        self.assertTrue(stale_error)
        self.assertIn("stale", stale_text)
        self.assertTrue(stale.get("errors"))


if __name__ == "__main__":
    unittest.main()
