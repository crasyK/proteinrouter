"""Calibration sets, versioned panel diffs, and display-name aliases."""

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Catalog
from proteinrouter.flow.engine import RunStore
from proteinrouter.flow.index import SubstrateIndex, reindex
from proteinrouter.flow.provenance import candidate_id
from proteinrouter.flow.server import FlowService, make_handler


def _settings(**overrides):
    settings = {"model": "boltz2", "diffusion_samples": 5, "recycling_steps": 10, "sampling_steps": 50, "use_msa": True}
    settings.update(overrides)
    return settings


def _candidate(sequence, iptm):
    return {"sequence": sequence, "metrics": {"iptm": iptm}}


class CampaignApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = RunStore(self.tmp.name, Catalog([]), 5.0)
        self.service = FlowService(self.store, workers=1)
        self.service.start()
        token = "t" * 32
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.service, {token: "ada"}, "http://127.0.0.1"))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.token = token

    def request(self, method, path, body=None):
        req = urllib.request.Request(
            self.base + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            method=method,
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_calibration_set_round_trip(self):
        omitted = {
            "id": "controls",
            "positives": [{"sequence": "ACDE", "expected": "pass"}],
        }
        status, refused = self.request("POST", "/campaigns/demo/calibration-sets", omitted)
        self.assertEqual(status, 422)
        self.assertTrue(any("negatives" in item for item in refused["errors"]))
        self.assertTrue(any("settings" in item for item in refused["errors"]))
        status, empty = self.request("POST", "/campaigns/demo/calibration-sets", {
            "id": "controls",
            "positives": [],
            "negatives": [],
            "settings": _settings(),
        })
        self.assertEqual(status, 422)
        self.assertTrue(any("control" in item for item in empty["errors"]))
        self.assertEqual(list(Path(self.tmp.name).glob("campaigns/demo/calibration_sets/*.json")), [])

        body = {
            "id": "controls",
            "positives": [{"sequence": "ACDE", "expected": "pass"}],
            "negatives": [{"sequence": "AAAA", "expected": "fail"}],
            "settings": _settings(),
        }
        status, created = self.request("POST", "/campaigns/demo/calibration-sets", body)
        self.assertEqual(status, 201, created)
        status, got = self.request("GET", created["url"])
        self.assertEqual(status, 200, got)
        self.assertEqual(got["id"], "controls")
        self.assertEqual(got["campaign"], "demo")
        self.assertEqual(got["settings"], _settings())
        self.assertEqual(got["positives"], [{
            "candidate_id": candidate_id("ACDE"),
            "sequence": "ACDE",
            "expected": "pass",
        }])
        self.assertEqual(got["negatives"], [{
            "candidate_id": candidate_id("AAAA"),
            "sequence": "AAAA",
            "expected": "fail",
        }])
        stored = Path(self.tmp.name) / "campaigns" / "demo" / "calibration_sets" / "controls.json"
        self.assertEqual(json.loads(stored.read_text()), got)

    def test_select_refuses_missing_or_mismatched_controls(self):
        status, rule = self.request("POST", "/campaigns/demo/rules", {
            "gates": [{"name": "iptm_floor", "metric": "iptm", "op": ">=", "threshold": 0.5}],
        })
        self.assertEqual(status, 201, rule)
        select = {
            "calibration_set_id": "absent",
            "rule_version": 1,
            "candidate_settings": _settings(),
            "candidates": [_candidate("ACDE", 0.8)],
        }
        status, missing = self.request("POST", "/campaigns/demo/select", select)
        self.assertEqual(status, 422, missing)
        self.assertTrue(any("cited controls are missing" in item for item in missing["errors"]))

        status, created = self.request("POST", "/campaigns/demo/calibration-sets", {
            "id": "controls",
            "positives": [{"sequence": "ACDE", "expected": "pass"}],
            "negatives": [{"sequence": "AAAA", "expected": "fail"}],
            "settings": _settings(),
        })
        self.assertEqual(status, 201, created)
        select["calibration_set_id"] = "controls"
        select["candidate_settings"] = _settings(diffusion_samples=1)
        status, mismatched = self.request("POST", "/campaigns/demo/select", select)
        self.assertEqual(status, 422, mismatched)
        self.assertTrue(any("diffusion_samples" in item for item in mismatched["errors"]))
        self.assertEqual(list(Path(self.tmp.name).glob("campaigns/demo/panels/*.json")), [])

    def test_panel_v2_diff_names_the_gate_for_one_entry_and_one_exit(self):
        status, _created = self.request("POST", "/campaigns/demo/calibration-sets", {
            "id": "controls",
            "positives": [{"sequence": "ACDE", "expected": "pass"}],
            "negatives": [{"sequence": "AAAA", "expected": "fail"}],
            "settings": _settings(),
        })
        self.assertEqual(status, 201)
        status, rule = self.request("POST", "/campaigns/demo/rules", {
            "gates": [{"name": "iptm_floor", "metric": "iptm", "op": ">=", "threshold": 0.5}],
        })
        self.assertEqual(status, 201, rule)
        self.assertEqual(rule["version"], 1)
        first = {
            "calibration_set_id": "controls",
            "rule_version": 1,
            "candidate_settings": _settings(),
            "candidates": [_candidate("ACDE", 0.8), _candidate("AAAA", 0.1)],
        }
        status, made = self.request("POST", "/campaigns/demo/select", first)
        self.assertEqual(status, 201, made)
        status, v1 = self.request("GET", made["url"])
        self.assertEqual(status, 200, v1)
        acde, aaaa = candidate_id("ACDE"), candidate_id("AAAA")
        self.assertEqual(v1["candidate_ids"], [acde])
        self.assertEqual(v1["calibration_set_id"], "controls")
        self.assertEqual(v1["rule_version"], 1)
        self.assertEqual(v1["diff"], {"entered": [], "exited": []})

        second = dict(first)
        second["candidates"] = [_candidate("ACDE", 0.1), _candidate("AAAA", 0.8)]
        status, again = self.request("POST", "/campaigns/demo/select", second)
        self.assertEqual(status, 201, again)
        status, v2 = self.request("GET", again["url"])
        self.assertEqual(status, 200, v2)
        self.assertEqual(v2["version"], 2)
        self.assertEqual(v2["candidate_ids"], [aaaa])
        self.assertEqual(v2["diff"]["entered"], [{"candidate_id": aaaa, "gate": "iptm_floor"}])
        self.assertEqual(v2["diff"]["exited"], [{"candidate_id": acde, "gate": "iptm_floor"}])
        status, still = self.request("GET", "/campaigns/demo/panels/v1")
        self.assertEqual(still["candidate_ids"], [acde])
        self.assertEqual(still["diff"], {"entered": [], "exited": []})
        self.assertTrue((Path(self.tmp.name) / "campaigns" / "demo" / "panels" / "v2.json").is_file())
        self.assertTrue((Path(self.tmp.name) / "campaigns" / "demo" / "rules" / "v1.json").is_file())

    def test_alias_resolve_returns_the_canonical_candidate_id(self):
        status, created = self.request("POST", "/aliases", {"sequence": "ac de", "namespace": "screen", "label": "cand_1"})
        self.assertEqual(status, 201, created)
        canonical = candidate_id("ACDE")
        self.assertEqual(created["candidate_id"], canonical)
        status, other = self.request("POST", "/aliases", {"sequence": "ACDE", "namespace": "notes", "label": "hit"})
        self.assertEqual(status, 201, other)
        status, resolved = self.request("GET", "/aliases/resolve?" + urlencode({"namespace": "screen", "label": "cand_1"}))
        self.assertEqual(status, 200, resolved)
        self.assertEqual(resolved["candidate_id"], canonical)
        self.assertEqual(
            {(item["namespace"], item["label"]) for item in resolved["aliases"]},
            {("screen", "cand_1"), ("notes", "hit")},
        )
        self.assertEqual(self.store.index.alias_candidate("screen", "cand_1"), canonical)
        self.assertTrue(all(item["candidate_id"] == canonical for item in self.store.index.aliases_for(canonical)))
        reindex(Path(self.tmp.name))
        rebuilt = SubstrateIndex(Path(self.tmp.name) / "_index" / "substrate.db")
        self.assertEqual(rebuilt.alias_candidate("screen", "cand_1"), canonical)
        self.assertEqual(rebuilt.alias_candidate("notes", "hit"), canonical)

    def test_a_second_sequence_cannot_reuse_a_namespace_label(self):
        status, created = self.request("POST", "/aliases", {"sequence": "ACDE", "namespace": "screen", "label": "cand_1"})
        self.assertEqual(status, 201, created)
        status, refused = self.request("POST", "/aliases", {"sequence": "AAAA", "namespace": "screen", "label": "cand_1"})
        self.assertEqual(status, 422, refused)
        self.assertTrue(any("cand_1" in item and "screen" in item for item in refused["errors"]))
        status, resolved = self.request("GET", "/aliases/resolve?" + urlencode({"namespace": "screen", "label": "cand_1"}))
        self.assertEqual(status, 200, resolved)
        self.assertEqual(resolved["candidate_id"], candidate_id("ACDE"))
        self.assertNotEqual(resolved["candidate_id"], candidate_id("AAAA"))
