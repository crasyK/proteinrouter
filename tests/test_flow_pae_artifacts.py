"""Engine: a tool may return a binary artifact (bytes), e.g. a PAE .npz; it is stored intact and served as is."""

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow import spec as specmod
from proteinrouter.flow.catalog import Catalog, Param, Result, Tool
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.server import FlowService, make_handler

BLOB = b"PK\x03\x04" + bytes(range(256)) + b"\xff\xfe\x00\x80 not utf-8"


def _make(args, ctx):
    kind = args["value"]
    if kind == "bytes":
        return Result({"ok": True}, {"x.npz": BLOB, "note.txt": "hi"})
    if kind == "int":
        return Result({"ok": True}, {"x.npz": 12345})
    if kind == "big":
        return Result({"ok": True}, {"x.npz": b"\0" * 2048})
    return Result({"ok": True}, {"x.txt": "\0" * 2048})


def catalog() -> Catalog:
    return Catalog([Tool("t.make", "make", "ok", (Param("value", "string", "what to return", required=True),), {"ok": "ok"}, handler=_make)])


def spec(value):
    return {"spec_version": "0.1", "name": "t", "steps": [{"id": "a", "tool": "t.make", "args": {"value": value}}]}


class PaeArtifactTest(unittest.TestCase):
    TOKEN = "t" * 32

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.limits = specmod.Limits(max_artifact_bytes=1024)
        store = RunStore(cls.tmp.name, catalog(), 5.0, cls.limits)
        cls.store = store
        cls.service = FlowService(store, workers=1)
        cls.service.start()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cls.service, [cls.TOKEN], "https://example.test"))
        cls.httpd.daemon_threads = True
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.tmp.cleanup()

    def get(self, path):
        req = urllib.request.Request(self.base + path, headers={"Authorization": f"Bearer {self.TOKEN}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()

    def run_spec(self, value):
        run_id, _ = self.store.create(spec(value), {})
        return run_id, Executor(self.store).execute(run_id)

    def test_bytes_artifact_is_written_intact_and_served(self):
        run_id, final = self.run_spec("bytes")
        self.assertEqual(final["status"], "succeeded", final)
        self.assertEqual((self.store.path(run_id) / "steps" / "a" / "x.npz").read_bytes(), BLOB)
        listing = json.loads(self.get(f"/runs/{run_id}/files")[1])["files"]
        self.assertIn("steps/a/x.npz", listing)
        code, body = self.get(f"/runs/{run_id}/files/steps/a/x.npz")
        self.assertEqual((code, body), (200, BLOB))
        self.assertEqual(self.get(f"/runs/{run_id}/files/steps/a/note.txt")[1], b"hi")  # text artifacts unchanged

    def test_other_body_types_fail_the_step(self):
        run_id, final = self.run_spec("int")
        self.assertEqual(final["status"], "failed")
        self.assertIn("must be text or bytes", final["error"])
        self.assertFalse((self.store.path(run_id) / "steps" / "a" / "x.npz").exists())

    def test_oversize_bytes_fail_like_oversize_text(self):
        _, big = self.run_spec("big")
        _, text = self.run_spec("text")
        for final in (big, text):
            self.assertEqual(final["status"], "failed", final)
            self.assertIn("2048 bytes, the limit is 1024", final["error"])


if __name__ == "__main__":
    unittest.main()
