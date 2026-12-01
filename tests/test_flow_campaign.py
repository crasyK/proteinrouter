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


def _candidate(sequence, iptm, **metrics):
    return {"sequence": sequence, "metrics": {"iptm": iptm, **metrics}}


def _alias_rows(*rows):
    grouped: dict[str, list[dict[str, str]]] = {}
    for cid, namespace, label in rows:
        grouped.setdefault(cid, []).append({"candidate_id": cid, "namespace": namespace, "label": label})
    out = []
    for cid in sorted(grouped):
        out.extend(grouped[cid])
    return out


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

    def _calibration(self, slug="demo"):
        status, created = self.request("POST", f"/campaigns/{slug}/calibration-sets", {
            "id": "controls",
            "positives": [{"sequence": "ACDE", "expected": "pass"}],
            "negatives": [{"sequence": "AAAA", "expected": "fail"}],
            "settings": _settings(),
        })
        self.assertEqual(status, 201, created)
        return created

    def _select(self, candidates, rule_version=1, slug="demo"):
        status, made = self.request("POST", f"/campaigns/{slug}/select", {
            "calibration_set_id": "controls",
            "rule_version": rule_version,
            "candidate_settings": _settings(),
            "candidates": candidates,
        })
        self.assertEqual(status, 201, made)
        status, panel = self.request("GET", made["url"])
        self.assertEqual(status, 200, panel)
        return panel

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

    def test_list_routes_include_an_empty_campaign_and_reject_an_unknown_slug(self):
        status, campaigns = self.request("GET", "/campaigns")
        self.assertEqual(status, 200, campaigns)
        self.assertEqual(campaigns, {"campaigns": []})
        status, aliases = self.request("GET", "/aliases")
        self.assertEqual(status, 200, aliases)
        self.assertEqual(aliases, {"aliases": []})

        root = Path(self.tmp.name)
        campaigns_dir = root / "campaigns"
        (campaigns_dir / "empty").mkdir(parents=True)
        (campaigns_dir / ".hidden").mkdir()
        (campaigns_dir / "linked").symlink_to(campaigns_dir / "empty", target_is_directory=True)
        status, campaigns = self.request("GET", "/campaigns")
        self.assertEqual(status, 200, campaigns)
        self.assertEqual(campaigns, {"campaigns": ["empty"]})
        empty_keys = {"calibration-sets": "calibration_sets", "rules": "rules", "panels": "panels"}
        for suffix, key in empty_keys.items():
            status, body = self.request("GET", f"/campaigns/empty/{suffix}")
            self.assertEqual(status, 200, body)
            self.assertEqual(body, {key: []})
            status, missing = self.request("GET", f"/campaigns/missing/{suffix}")
            self.assertEqual(status, 404, missing)

        self._calibration()
        status, spare = self.request("POST", "/campaigns/demo/calibration-sets", {
            "id": "spare",
            "positives": [{"sequence": "CCCC", "expected": "pass"}],
            "negatives": [{"sequence": "DDDD", "expected": "fail"}],
            "settings": _settings(),
        })
        self.assertEqual(status, 201, spare)
        sets = root / "campaigns" / "demo" / "calibration_sets"
        (sets / "readme.txt").write_text("no")
        (sets / ".secret.json").write_text("{}")
        (sets / "linked.json").symlink_to(sets / "controls.json")
        status, listed = self.request("GET", "/campaigns/demo/calibration-sets")
        self.assertEqual(status, 200, listed)
        self.assertEqual(listed, {"calibration_sets": ["controls", "spare"]})

        for version in (1, 2):
            status, rule = self.request("POST", "/campaigns/demo/rules", {
                "gates": [{"name": "iptm_floor", "metric": "iptm", "op": ">=", "threshold": 0.5}],
            })
            self.assertEqual(status, 201, rule)
            self.assertEqual(rule["version"], version)
        rules_dir = root / "campaigns" / "demo" / "rules"
        (rules_dir / "v10.json").write_text("{}")
        (rules_dir / "notes.json").write_text("{}")
        status, rules = self.request("GET", "/campaigns/demo/rules")
        self.assertEqual(status, 200, rules)
        self.assertEqual(rules, {"rules": [1, 2, 10]})

        for _ in range(2):
            self._select([_candidate("ACDE", 0.8)])
        panels_dir = root / "campaigns" / "demo" / "panels"
        (panels_dir / "v10.json").write_text("{}")
        status, panels = self.request("GET", "/campaigns/demo/panels")
        self.assertEqual(status, 200, panels)
        self.assertEqual(panels, {"panels": ["v1", "v2", "v10"]})
        status, one = self.request("GET", "/campaigns/demo/panels/v1")
        self.assertEqual(status, 200, one)
        status, campaigns = self.request("GET", "/campaigns")
        self.assertEqual(campaigns["campaigns"], ["demo", "empty"])

        acde = candidate_id("ACDE")
        aaaa = candidate_id("AAAA")
        status, created = self.request("POST", "/aliases", {"sequence": "ACDE", "namespace": "screen", "label": "cand_1"})
        self.assertEqual(status, 201, created)
        status, other = self.request("POST", "/aliases", {"sequence": "AAAA", "namespace": "screen", "label": "cand_2"})
        self.assertEqual(status, 201, other)
        status, second = self.request("POST", "/aliases", {"sequence": "ACDE", "namespace": "notes", "label": "hit"})
        self.assertEqual(status, 201, second)
        status, aliases = self.request("GET", "/aliases")
        self.assertEqual(status, 200, aliases)
        self.assertEqual(
            aliases["aliases"],
            _alias_rows((acde, "screen", "cand_1"), (acde, "notes", "hit"), (aaaa, "screen", "cand_2")),
        )
        status, filtered = self.request("GET", "/aliases?" + urlencode({"candidate_id": acde}))
        self.assertEqual(status, 200, filtered)
        self.assertEqual(filtered["aliases"], _alias_rows((acde, "screen", "cand_1"), (acde, "notes", "hit")))
        status, none = self.request("GET", "/aliases?" + urlencode({"candidate_id": candidate_id("CCCC")}))
        self.assertEqual(status, 200, none)
        self.assertEqual(none, {"aliases": []})

        for path in (
            "/campaigns",
            "/campaigns/demo/calibration-sets",
            "/campaigns/demo/rules",
            "/campaigns/demo/panels",
            "/aliases",
        ):
            req = urllib.request.Request(self.base + path, method="GET")
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(req)
            self.assertEqual(caught.exception.code, 401, path)

    def test_blank_iptm_on_missing_hold_stays_and_fail_exits(self):
        self._calibration()
        fail = {"name": "iptm_floor", "metric": "iptm", "op": ">=", "threshold": 0.5, "on_missing": "fail"}
        hold = {"name": "iptm_floor", "metric": "iptm", "op": ">=", "threshold": 0.5, "on_missing": "hold"}
        status, rule = self.request("POST", "/campaigns/demo/rules", {"gates": [fail]})
        self.assertEqual(status, 201, rule)
        status, held = self.request("POST", "/campaigns/demo/rules", {"gates": [hold]})
        self.assertEqual(status, 201, held)
        self.assertEqual(held["version"], 2)
        acde = candidate_id("ACDE")
        first = self._select([_candidate("ACDE", 0.8)], rule_version=1)
        self.assertEqual(first["candidate_ids"], [acde])
        blank_fail = self._select([_candidate("ACDE", "")], rule_version=1)
        self.assertEqual(blank_fail["candidate_ids"], [])
        self.assertEqual(blank_fail["diff"]["exited"], [{"candidate_id": acde, "gate": "iptm_floor"}])
        restored = self._select([_candidate("ACDE", 0.8)], rule_version=2)
        self.assertEqual(restored["candidate_ids"], [acde])
        blank_hold = self._select([_candidate("ACDE", "")], rule_version=2)
        self.assertEqual(blank_hold["candidate_ids"], [acde])
        self.assertEqual(blank_hold["diff"]["exited"], [])
        self.assertEqual(blank_hold["diff"]["entered"], [])
        missed = self._select([_candidate("ACDE", 0.1)], rule_version=2)
        self.assertEqual(missed["candidate_ids"], [])
        self.assertEqual(missed["diff"]["exited"], [{"candidate_id": acde, "gate": "iptm_floor"}])

    def test_two_gate_rule_attributes_entry_to_the_later_gate_passed(self):
        self._calibration()
        gates = [
            {"name": "iptm_floor", "metric": "iptm", "op": ">=", "threshold": 0.5},
            {"name": "ptm_floor", "metric": "ptm", "op": ">=", "threshold": 0.4},
        ]
        status, rule = self.request("POST", "/campaigns/demo/rules", {"gates": gates})
        self.assertEqual(status, 201, rule)
        acde, aaaa, dddd, gggg = (candidate_id(seq) for seq in ("ACDE", "AAAA", "DDDD", "GGGG"))
        opening = self._select([
            _candidate("ACDE", 0.8, ptm=0.8),
            _candidate("AAAA", 0.8, ptm=0.8),
            _candidate("DDDD", 0.8, ptm=0.8),
        ])
        self.assertEqual(opening["candidate_ids"], [acde, aaaa, dddd])
        self.assertEqual(opening["diff"], {"entered": [], "exited": []})
        later = self._select([
            _candidate("GGGG", 0.9, ptm=0.9),
            _candidate("ACDE", 0.9, ptm=0.1),
            _candidate("DDDD", 0.1, ptm=0.9),
        ])
        self.assertEqual(later["candidate_ids"], [gggg])
        self.assertEqual(later["diff"]["entered"], [{"candidate_id": gggg, "gate": "ptm_floor"}])
        self.assertEqual(later["diff"]["exited"], [
            {"candidate_id": acde, "gate": "ptm_floor"},
            {"candidate_id": aaaa, "gate": "not_in_pool"},
            {"candidate_id": dddd, "gate": "iptm_floor"},
        ])
        held = [
            {"name": "iptm_floor", "metric": "iptm", "op": ">=", "threshold": 0.5, "on_missing": "hold"},
            {"name": "ptm_floor", "metric": "ptm", "op": ">=", "threshold": 0.4, "on_missing": "fail"},
        ]
        status, rule = self.request("POST", "/campaigns/demo/rules", {"gates": held})
        self.assertEqual(status, 201, rule)
        self.assertEqual(rule["version"], 2)
        still_gated = self._select([_candidate("GGGG", "", ptm=0.1)], rule_version=2)
        self.assertEqual(still_gated["candidate_ids"], [])
        self.assertEqual(still_gated["diff"]["exited"], [{"candidate_id": gggg, "gate": "ptm_floor"}])
