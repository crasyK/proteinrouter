"""Records for a script that already ran, and for a script this process runs once."""

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Catalog
from proteinrouter.flow.engine import RunStore
from proteinrouter.flow.external import exec_local, register_external


class ExternalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = RunStore(self.tmp.name, Catalog([]), 5.0)

    def tearDown(self):
        self.tmp.cleanup()

    def _body(self, **extra):
        body = {
            "name": "score",
            "command": [sys.executable, "-c", "print('not run')"],
            "exit_code": 0,
            "stdout": "ok\n",
        }
        body.update(extra)
        return body

    def _state(self, run_id):
        return json.loads((Path(self.tmp.name) / run_id / "state.json").read_text())

    def test_register_does_not_execute(self):
        marker = Path(self.tmp.name) / "marker.txt"
        code = "from pathlib import Path; Path(%r).write_text('ran')" % str(marker)
        result = register_external(
            self.store,
            self._body(command=[sys.executable, "-c", code], script_text="print('x')\n"),
            "ada",
        )
        self.assertFalse(marker.exists())
        self.assertEqual(result["status"], "succeeded")
        self.assertRegex(result["id"], r"^r-[0-9a-f]{12}$")
        self.assertEqual(result["url"], f"/runs/{result['id']}")
        run = Path(self.tmp.name) / result["id"]
        self.assertEqual((run / "steps" / "script" / "stdout.txt").read_text(), "ok\n")
        self.assertEqual((run / "steps" / "script" / "stderr.txt").read_text(), "")
        state = self._state(result["id"])
        self.assertEqual(state["kind"], "external-local")
        self.assertEqual(state["status"], "succeeded")
        self.assertEqual(state["submitted_by"], "ada")
        self.assertEqual(state["id"], result["id"])
        self.assertEqual(state["command"], [sys.executable, "-c", code])
        spec = json.loads((run / "spec.json").read_text())
        self.assertEqual(spec["kind"], "external-local")
        self.assertEqual(spec["name"], "score")
        self.assertTrue((run / "inputs.json").is_file())
        self.assertTrue((run / "run.log").is_file())
        self.assertEqual(self.store.index.run(result["id"])["status"], "succeeded")

    def test_same_script_bytes_are_stored_once(self):
        script = "print('same')\n"
        body = self._body(script_text=script, outputs=[{"name": "note.txt", "text": script}])
        first = register_external(self.store, body, "ada")
        second = register_external(self.store, dict(body), "ada")
        digest = hashlib.sha256(script.encode()).hexdigest()
        self.assertEqual(first["script_sha256"], digest)
        self.assertEqual(second["script_sha256"], digest)
        hits = list((Path(self.tmp.name) / "_cas").rglob(digest))
        self.assertEqual(hits, [Path(self.tmp.name) / "_cas" / "sha256" / digest[:2] / digest])
        self.assertEqual(hits[0].read_bytes(), script.encode())
        recorded = {row["run_id"] for row in self.store.index.runs_for_sha(digest)}
        self.assertEqual(recorded, {first["id"], second["id"]})

    def test_nonzero_exit_is_failed(self):
        result = register_external(self.store, self._body(exit_code=2, stderr="nope\n"), None)
        self.assertEqual(result["status"], "failed")
        state = self._state(result["id"])
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["submitted_by"], "anonymous")
        self.assertEqual(state["exit_code"], 2)
        self.assertEqual(state["error"], "exit code 2")
        self.assertEqual(state["steps"]["script"]["status"], "failed")
        self.assertEqual(state["steps"]["script"]["exit_code"], 2)
        stderr = Path(self.tmp.name) / result["id"] / "steps" / "script" / "stderr.txt"
        self.assertEqual(stderr.read_text(), "nope\n")

    def test_bad_body_raises(self):
        outside = Path(self.tmp.name) / "outside.txt"
        cases = [
            {key: value for key, value in self._body().items() if key != "command"},
            self._body(command=None),
            self._body(command="python3"),
            self._body(command=[]),
            self._body(command=[sys.executable, 1]),
            self._body(exit_code="0"),
            self._body(exit_code=True),
            self._body(exit_code=1.5),
            self._body(name=""),
            self._body(name="   "),
            {key: value for key, value in self._body().items() if key != "name"},
            self._body(outputs=[{"name": "a/b.txt", "text": "x"}]),
            self._body(outputs=[{"name": "../outside.txt", "text": "x"}]),
            self._body(outputs=[{"name": "a\0b.txt", "text": "x"}]),
        ]
        for body in cases:
            with self.assertRaises(ValueError):
                register_external(self.store, body, "ada")
        self.assertFalse(outside.exists())
        self.assertEqual(list(Path(self.tmp.name).glob("r-*")), [])

    def test_secrets_are_scrubbed(self):
        name = "UNIT_TEST_TOKEN"
        secret = "supersecretvalue"
        previous = os.environ.get(name)
        os.environ[name] = secret
        try:
            result = register_external(
                self.store,
                self._body(stdout=f"saw {secret}\n", stderr=secret, gap_note=f"because {secret}"),
                "ada",
            )
        finally:
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous
        run = Path(self.tmp.name) / result["id"]
        self.assertNotIn(secret, (run / "steps" / "script" / "stdout.txt").read_text())
        self.assertNotIn(secret, (run / "steps" / "script" / "stderr.txt").read_text())
        self.assertNotIn(secret, (run / "state.json").read_text())
        self.assertIn("[redacted]", (run / "state.json").read_text())

    def test_exec_local_runs_a_script_once(self):
        work = Path(self.tmp.name) / "work"
        work.mkdir()
        script = work / "score.py"
        script.write_text(
            "from pathlib import Path\n"
            "path = Path('result.txt')\n"
            "path.write_text((path.read_text() if path.exists() else '') + 'hello')\n"
            "print('done')\n"
        )
        result = exec_local(self.store, [sys.executable, "score.py"], "ada", cwd=str(work))
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["script_sha256"], hashlib.sha256(script.read_bytes()).hexdigest())
        self.assertEqual((work / "result.txt").read_text(), "hello")
        run = Path(self.tmp.name) / result["id"] / "steps" / "script"
        self.assertEqual((run / "result.txt").read_text(), "hello")
        self.assertEqual((run / "stdout.txt").read_text(), "done\n")
        state = self._state(result["id"])
        self.assertEqual(state["kind"], "external-local")
        self.assertEqual(state["name"], "score.py")
        artifacts = {item["name"]: item["sha256"] for item in state["steps"]["script"]["provenance"]["calls"][0]["artifacts"]}
        self.assertEqual(artifacts["result.txt"], hashlib.sha256(b"hello").hexdigest())
        self.assertEqual(artifacts["script.py"], result["script_sha256"])
        self.assertEqual(self.store.index.run(result["id"])["name"], "score.py")

    def test_exec_local_python_c_keeps_the_file_it_writes(self):
        work = Path(self.tmp.name) / "pyc"
        work.mkdir()
        result = exec_local(
            self.store,
            [sys.executable, "-c", "open('note.txt','w').write('ping')"],
            "ada",
            cwd=str(work),
        )
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual((work / "note.txt").read_text(), "ping")
        saved = Path(self.tmp.name) / result["id"] / "steps" / "script" / "note.txt"
        self.assertEqual(saved.read_text(), "ping")

    def test_exec_local_timeout_is_failed(self):
        result = exec_local(
            self.store,
            [sys.executable, "-c", "import time; time.sleep(30)"],
            "ada",
            timeout_s=0.4,
        )
        self.assertEqual(result["status"], "failed")
        state = self._state(result["id"])
        self.assertEqual(state["exit_code"], 124)
        self.assertEqual(state["steps"]["script"]["exit_code"], 124)
        stderr = (Path(self.tmp.name) / result["id"] / "steps" / "script" / "stderr.txt").read_text()
        self.assertIn("timed out", stderr)


class ExternalHttpTest(unittest.TestCase):
    def test_post_and_the_hook_register_a_finished_command(self):
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer

        from proteinrouter.flow.hook import consider
        from proteinrouter.flow.server import FlowService, make_handler
        from proteinrouter.flow.__main__ import main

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

        body = {"name": "score", "command": ["python3", "score.py"], "exit_code": 0, "stdout": "kept\n"}
        req = urllib.request.Request(
            base + "/runs/external",
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            posted = json.loads(resp.read().decode())
            self.assertEqual(resp.status, 201)
        self.assertEqual(posted["status"], "succeeded")
        self.assertEqual((Path(tmp.name) / posted["id"] / "steps" / "script" / "stdout.txt").read_text(), "kept\n")

        outcome = consider("python3 -c 'print(1)'", "from the hook\n", 0, server=base, token=token)
        self.assertTrue(outcome.startswith("registered r-"), outcome)
        run_id = outcome.split()[-1]
        self.assertEqual((Path(tmp.name) / run_id / "steps" / "script" / "stdout.txt").read_text(), "from the hook\n")

        code = main(["exec", "--runs-dir", tmp.name, "--", sys.executable, "-c", "print('from exec')"])
        self.assertEqual(code, 0)
