"""Support for the dashboard evaluation window: local.diversity `pairs` and GET /runs/<id>/inputs."""

import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))

from proteinrouter import panel
from proteinrouter import flow  # noqa: F401
from proteinrouter.flow import spec as specmod
from proteinrouter.flow.catalog import Catalog, Param, Result, Tool, default_catalog
from proteinrouter.flow.engine import RunStore
from proteinrouter.flow.server import FlowService, make_server
from proteinrouter.flow.tools import local

TOKEN = "eval-token-0123456789abcdef"


class Ctx:
    def rel(self, name):
        return f"steps/x/{name}"


def run_diversity(**args):
    return local._diversity(args, Ctx()).data


class DiversityPairsTest(unittest.TestCase):
    SEQS = ["ACDEFGHIKL", "ACDEFGHIKM", "WWWWWWWWWW", "ACDEFGHIKL"]
    IDS = ["a", "b", "c", "d"]

    def test_pairs_cover_every_pair_in_row_order(self):
        out = run_diversity(sequences=self.SEQS, ids=self.IDS)
        n = len(self.SEQS)
        self.assertEqual(len(out["pairs"]), n * (n - 1) // 2)
        expected = [
            {"left": self.IDS[i], "right": self.IDS[j], "identity": round(panel.global_identity(self.SEQS[i], self.SEQS[j]), 4)}
            for i in range(n)
            for j in range(i + 1, n)
        ]
        self.assertEqual(out["pairs"], expected)
        # the dashboard rebuilds id order from pairs[0].left then the rights of that row
        first = out["pairs"][0]["left"]
        order = [first] + [p["right"] for p in out["pairs"] if p["left"] == first]
        self.assertEqual(order, self.IDS)

    def test_existing_fields_unchanged(self):
        out = run_diversity(sequences=self.SEQS, ids=self.IDS)
        self.assertEqual(out["redundant_pairs"], [p for p in out["pairs"] if p["identity"] >= out["cutoff"]])
        self.assertEqual(out["unique_indices"], [0, 2])
        self.assertEqual(out["unique_sequences"], [self.SEQS[0], self.SEQS[2]])
        self.assertEqual(out["count"], 4)
        self.assertEqual(out["max_identity"], max(p["identity"] for p in out["pairs"]))
        self.assertFalse(out["ok"])

    def test_single_sequence_has_no_pairs(self):
        out = run_diversity(sequences=["ACDEFG"])
        self.assertEqual(out["pairs"], [])
        self.assertTrue(out["ok"])

    def test_declared_in_returns(self):
        self.assertIn("pairs", default_catalog().tools["local.diversity"].returns)

    def test_sixty_sequences_stay_under_data_cap(self):
        seqs = ["".join("ACDEFGHIKLMNPQRSTVWY"[(i * 7 + k * 3 + (k * i) % 5) % 20] for k in range(60)) for i in range(60)]
        out = run_diversity(sequences=seqs)
        self.assertEqual(len(out["pairs"]), 60 * 59 // 2)
        size = len(json.dumps(out))
        self.assertLess(size, specmod.Limits().max_step_data_bytes // 10, size)

    def test_reference_validates(self):
        spec = {
            "spec_version": "0.1",
            "name": "div",
            "steps": [
                {"id": "d", "tool": "local.diversity", "args": {"sequences": ["ACDEFG", "ACDEFH"]}},
                {"id": "f", "tool": "local.filter", "args": {"items": "${steps.d.pairs}", "field": "identity", "min": 0.5}},
            ],
        }
        report = specmod.validate(spec, default_catalog(), {})
        self.assertFalse([e for e in report["errors"] if "pairs" in e], report["errors"])


def h_echo(args, ctx):
    return Result({"value": args["value"]})


class InputsEndpointTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cat = Catalog([Tool("t.echo", "echo", "ok", (Param("value", "string", "v", required=True),), {"value": "v"}, handler=h_echo)])
        cls.store = RunStore(cls.tmp.name, cat, 5.0, specmod.Limits())
        cls.service = FlowService(cls.store, workers=1)
        cls.service.start()
        cls.httpd = make_server(cls.service, {TOKEN: "alice"}, "https://example.test", "127.0.0.1", 0)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.port = cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def req(self, method, path, body=None, token=TOKEN):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            conn.request(method, path, body=None if body is None else json.dumps(body).encode(), headers=headers)
            r = conn.getresponse()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
        finally:
            conn.close()

    def submit(self, inputs, declared):
        spec = {
            "spec_version": "0.1",
            "name": "inp",
            "inputs": declared,
            "steps": [{"id": "a", "tool": "t.echo", "args": {"value": "x"}}],
        }
        status, _, raw = self.req("POST", "/runs", {"spec": spec, "inputs": inputs})
        self.assertEqual(status, 202, raw)
        return json.loads(raw)["id"]

    def test_resolved_inputs_with_defaults(self):
        long_seq = "ACDEFGHIKLMNPQRSTVWY" * 500
        rid = self.submit(
            {"sequence": long_seq},
            {"sequence": {"type": "string"}, "cutoff": {"type": "number", "default": 0.7}, "tag": {"type": "string", "default": "d"}},
        )
        status, headers, raw = self.req("GET", f"/runs/{rid}/inputs")
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("application/json"))
        self.assertEqual(headers["content-length"], str(len(raw)))
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(json.loads(raw), {"inputs": {"sequence": long_seq, "cutoff": 0.7, "tag": "d"}})

    def test_no_inputs_declared(self):
        rid = self.submit({}, {})
        status, _, raw = self.req("GET", f"/runs/{rid}/inputs")
        self.assertEqual((status, json.loads(raw)), (200, {"inputs": {}}))

    def test_requires_token(self):
        rid = self.submit({}, {})
        self.assertEqual(self.req("GET", f"/runs/{rid}/inputs", token=None)[0], 401)
        self.assertEqual(self.req("GET", f"/runs/{rid}/inputs", token="wrong-token-0123456789abc")[0], 401)
        self.assertEqual(self.req("GET", "/runs/r-000000000000/inputs", token=None)[0], 401)

    def test_unknown_and_malformed_ids_are_404(self):
        for rid in ("r-000000000000", "nope", "..", "r-zzzz", "%2e%2e"):
            status, _, raw = self.req("GET", f"/runs/{rid}/inputs")
            self.assertEqual(status, 404, rid)
            self.assertEqual(json.loads(raw), {"error": "not found"})

    def test_head_options_and_wrong_methods(self):
        rid = self.submit({}, {})
        path = f"/runs/{rid}/inputs"
        g = self.req("GET", path)
        h = self.req("HEAD", path)
        self.assertEqual((h[0], h[2]), (200, b""))
        self.assertEqual(h[1]["content-length"], str(len(g[2])))
        self.assertEqual(h[1]["content-type"], g[1]["content-type"])
        o = self.req("OPTIONS", path, token=None)
        self.assertEqual((o[0], o[2]), (204, b""))
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            status, headers, raw = self.req(method, path, {} if method != "DELETE" else None)
            self.assertEqual(status, 405, method)
            self.assertIn("GET", headers["allow"])
            self.assertIn("error", json.loads(raw))
        self.assertEqual(self.req("HEAD", "/runs/r-000000000000/inputs")[0], 404)

    def test_corrupt_inputs_file_is_500(self):
        rid = self.submit({}, {})
        for _ in range(500):  # let the worker finish before the file is damaged
            if json.loads(self.req("GET", f"/runs/{rid}")[2])["status"] == "succeeded":
                break
            time.sleep(0.02)
        path = Path(self.tmp.name) / rid / "inputs.json"
        path.write_text("[1, 2")
        status, _, raw = self.req("GET", f"/runs/{rid}/inputs")
        self.assertEqual(status, 500)
        self.assertIn("unreadable", json.loads(raw)["error"])
        path.write_text("[1]")
        self.assertEqual(self.req("GET", f"/runs/{rid}/inputs")[0], 500)


if __name__ == "__main__":
    unittest.main()
