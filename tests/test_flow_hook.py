"""The shell hook posts a finished Python command and does not run it."""

import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.hook import consider, main, offline_line

_REMINDER = "proteinrouter: the run was not registered; POST /runs/external when the server is up"


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length)
        self.server.posts.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "content_type": self.headers.get("Content-Type"),
                "body": json.loads(raw.decode()),
            }
        )
        data = json.dumps(self.server.reply).encode()
        self.send_response(self.server.reply_status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        return


class HookTest(unittest.TestCase):
    def _server(self, status=201):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        httpd.posts = []
        httpd.reply = {"id": "r-posted"}
        httpd.reply_status = status
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)
        deadline = time.time() + 2
        while time.time() < deadline:
            try:
                with socket.create_connection(httpd.server_address, timeout=0.2):
                    break
            except OSError:
                time.sleep(0.01)
        else:
            self.fail("hook test server did not listen")
        return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"

    def _score(self, tmp: Path) -> Path:
        marker = tmp / "score_was_run"
        script = tmp / "score.py"
        script.write_text(
            f"open({str(marker)!r}, 'w').write('ran')\n"
            "raise RuntimeError('score.py must not be executed')\n",
            encoding="utf-8",
        )
        return marker

    def test_a_finished_python_command_posts_once_and_does_not_run(self):
        httpd, base = self._server()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        marker = self._score(root)
        previous = os.getcwd()
        os.chdir(root)
        self.addCleanup(os.chdir, previous)
        captured = "already captured from the finished run"
        result = consider(
            "python score.py",
            captured,
            0,
            stderr="no errors",
            server=base,
            token="hook-token",
        )
        self.assertEqual(result, "registered r-posted")
        self.assertEqual(len(httpd.posts), 1)
        posted = httpd.posts[0]
        self.assertEqual(posted["path"], "/runs/external")
        self.assertEqual(posted["authorization"], "Bearer hook-token")
        self.assertEqual(posted["content_type"], "application/json")
        self.assertEqual(posted["body"]["name"], "external")
        self.assertEqual(posted["body"]["command"], ["python", "score.py"])
        self.assertEqual(posted["body"]["exit_code"], 0)
        self.assertEqual(posted["body"]["stdout"], captured)
        self.assertEqual(posted["body"]["stderr"], "no errors")
        self.assertEqual(posted["body"]["script_text"], (root / "score.py").read_text(encoding="utf-8"))
        self.assertFalse(marker.exists())
        self.assertNotIn("score", sys.modules)

    def test_proteinrouter_exec_is_skipped_and_does_not_post(self):
        httpd, base = self._server()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        marker = self._score(root)
        previous = os.getcwd()
        os.chdir(root)
        self.addCleanup(os.chdir, previous)
        result = consider(
            "proteinrouter exec -- python score.py",
            "captured by exec",
            0,
            server=base,
            token="hook-token",
        )
        self.assertEqual(result, "skipped")
        self.assertEqual(httpd.posts, [])
        self.assertFalse(marker.exists())

    def test_connection_refused_is_offline(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        result = consider(
            "python score.py",
            "captured while the server was down",
            1,
            server=f"http://127.0.0.1:{port}",
            token="hook-token",
        )
        self.assertEqual(result, "offline")
        self.assertEqual(offline_line(), _REMINDER)

    def test_main_offline_prints_only_the_reminder_on_stderr(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        incoming = json.dumps(
            {
                "command": "python score.py",
                "stdout": "captured while the server was down",
                "exit_code": 1,
                "stderr": "",
            }
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        previous_stdin = sys.stdin
        sys.stdin = io.StringIO(incoming)
        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = main(["--server", f"http://127.0.0.1:{port}", "--token", "hook-token"])
        finally:
            sys.stdin = previous_stdin
        self.assertEqual(code, 0)
        self.assertEqual(stdout.getvalue(), "offline\n")
        self.assertEqual(stderr.getvalue(), _REMINDER + "\n")


if __name__ == "__main__":
    unittest.main()
