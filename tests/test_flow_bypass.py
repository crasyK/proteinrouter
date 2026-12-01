"""A finished Python command is registered once, without running the script."""

import hashlib
import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Catalog
from proteinrouter.flow.decisions import DecisionRejected
from proteinrouter.flow.engine import RunStore
from proteinrouter.flow.external import exec_local, register_external
from proteinrouter.flow.hook import consider, offline_line
from proteinrouter.flow.server import FlowService, make_handler

_OFFLINE = "proteinrouter: the run was not registered; POST /runs/external when the server is up"
_SCRIPT = b"raise SystemExit('executed')"


def _decision(run_id: str) -> dict:
    return {
        "phase": "choice",
        "choice": "cite the recorded command",
        "reason": "the run ledger has this command",
        "citations": [{"ref": f"run:{run_id}", "contribution": "the recorded command"}],
    }


class BypassHookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = RunStore(self.tmp.name, Catalog([]), 5.0)
        self.service = FlowService(self.store, workers=1)
        self.service.start()
        self.token = "t" * 32
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.service, {self.token: "ada"}, "http://127.0.0.1"),
        )
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.tmp.cleanup)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def _run_ids(self):
        return sorted(path.name for path in Path(self.tmp.name).glob("r-*") if path.is_dir())

    def _score(self) -> Path:
        script = Path(self.tmp.name) / "score.py"
        script.write_bytes(_SCRIPT)
        return script

    def test_consider_registers_captured_stdout_without_running_the_script(self):
        script = self._score()
        try:
            result = consider(
                f"python3 {script}",
                "already captured\n",
                0,
                server=self.base,
                token=self.token,
            )
        except SystemExit as exc:
            self.fail(f"score.py was executed: {exc}")
        self.assertTrue(result.startswith("registered r-"), result)
        run_id = result.split()[-1]
        self.assertEqual(self._run_ids(), [run_id])
        stdout = Path(self.tmp.name) / run_id / "steps" / "script" / "stdout.txt"
        self.assertEqual(stdout.read_bytes(), b"already captured\n")
        state = json.loads((Path(self.tmp.name) / run_id / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["script_sha256"], hashlib.sha256(script.read_bytes()).hexdigest())
        record = self.store.publish_decision(_decision(run_id), "ada")
        self.assertEqual(record["author"], "ada")

    def test_proteinrouter_exec_is_skipped_and_adds_no_run(self):
        self._score()
        before = self._run_ids()
        try:
            result = consider(
                "proteinrouter exec -- python score.py",
                "already captured\n",
                0,
                server=self.base,
                token=self.token,
            )
        except SystemExit as exc:
            self.fail(f"score.py was executed: {exc}")
        self.assertEqual(result, "skipped")
        self.assertEqual(self._run_ids(), before)

    def test_closed_port_is_offline(self):
        result = consider(
            "python3 score.py",
            "already captured\n",
            0,
            server="http://127.0.0.1:9",
            token=self.token,
        )
        self.assertEqual(result, "offline")
        self.assertEqual(offline_line(), _OFFLINE)


class BypassLedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = RunStore(self.tmp.name, Catalog([]), 5.0)
        self.addCleanup(self.tmp.cleanup)

    def test_exec_local_copies_the_file_and_a_decision_can_cite_it(self):
        work = Path(self.tmp.name) / "work"
        work.mkdir()
        result = exec_local(
            self.store,
            [sys.executable, "-c", "open('note.txt','w').write('ping')"],
            "ada",
            cwd=str(work),
        )
        self.assertEqual(result["status"], "succeeded")
        saved = Path(self.tmp.name) / result["id"] / "steps" / "script" / "note.txt"
        self.assertEqual(saved.read_text(encoding="utf-8"), "ping")
        record = self.store.publish_decision(_decision(result["id"]), "ada")
        self.assertEqual(record["author"], "ada")
        self.assertEqual(record["citations"][0]["ref"], f"run:{result['id']}")
        with self.assertRaises(DecisionRejected):
            self.store.publish_decision(_decision("r-000000000000"), "ada")

    def test_same_script_text_is_stored_once(self):
        script = "print('same')\n"
        body = {
            "name": "score",
            "command": [sys.executable, "-c", "print('not run')"],
            "exit_code": 0,
            "stdout": "ok\n",
            "script_text": script,
        }
        register_external(self.store, body, "ada")
        register_external(self.store, dict(body), "ada")
        files = [path for path in (Path(self.tmp.name) / "_cas").rglob("*") if path.is_file()]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes(), script.encode())


if __name__ == "__main__":
    unittest.main()
