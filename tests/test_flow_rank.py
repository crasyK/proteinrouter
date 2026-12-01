"""Citation rank walks live decisions, candidates, and calibration sets."""

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Catalog
from proteinrouter.flow.engine import RunStore
from proteinrouter.flow.index import SubstrateIndex, reindex
from proteinrouter.flow.mcp import McpApp
from proteinrouter.flow.server import FlowService, make_handler

FRESH = "2026-06-01T00:00:00+00:00"


def _run(index, run_id, created=FRESH):
    index.upsert({"id": run_id, "name": "albumin panel", "status": "succeeded", "created": created, "steps": {}})


def _decision(decision_id, ref, stale=False):
    return {
        "id": decision_id,
        "author": "ada",
        "phase": "choice",
        "rule_kind": "campaign_decision",
        "created_at": FRESH,
        "stale": stale,
        "choice": "keep albumin",
        "reason": "the measurement",
        "citations": [{"ref": ref, "contribution": "the cited record"}],
    }


def _chain(index, run_id, depth, start):
    previous = None
    for offset in range(depth):
        decision_id = f"d-{start + offset:012x}"
        ref = f"run:{run_id}" if previous is None else f"dec:{previous}"
        index.upsert_decision(_decision(decision_id, ref))
        previous = decision_id


class RankTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.index = SubstrateIndex(Path(self.tmp.name) / "substrate.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_step_citation_ranks_that_run_above_an_uncited_one(self):
        _run(self.index, "r-000000000001")
        _run(self.index, "r-000000000002")
        self.index.upsert_decision(_decision("d-000000000001", "step:r-000000000002/fold"))
        hits = self.index.search("albumin", "run", 8)
        self.assertEqual([hit["ref"] for hit in hits], ["run:r-000000000002", "run:r-000000000001"])

    def test_a_cited_candidate_ranks_above_an_uncited_one(self):
        self.index.upsert_candidate(
            {"candidate_id": "seq_0000000000000001", "title": "albumin binder", "sequence": "ACDE", "created": FRESH}
        )
        self.index.upsert_candidate(
            {"candidate_id": "seq_ffffffffffffffff", "title": "albumin binder", "sequence": "AAAA", "created": FRESH}
        )
        self.index.upsert_decision(_decision("d-000000000001", "cand:seq_ffffffffffffffff"))
        hits = self.index.search("albumin", "candidate", 8)
        self.assertEqual(
            [hit["ref"] for hit in hits],
            ["cand:seq_ffffffffffffffff", "cand:seq_0000000000000001"],
        )
        self.assertEqual({hit["kind"] for hit in hits}, {"candidate"})

    def test_a_cited_calibration_ranks_above_an_uncited_one(self):
        self.index.upsert_calibration(
            {"id": "c-000000000001", "name": "albumin controls", "description": "known binders", "created": FRESH}
        )
        self.index.upsert_calibration(
            {"id": "c-ffffffffffff", "name": "albumin controls", "description": "known binders", "created": FRESH}
        )
        self.index.upsert_decision(_decision("d-000000000001", "cal:c-ffffffffffff"))
        hits = self.index.search("albumin", "calibration", 8)
        self.assertEqual([hit["ref"] for hit in hits], ["cal:c-ffffffffffff", "cal:c-000000000001"])
        self.assertEqual(hits[0]["kind"], "calibration")

    def test_citation_rank_fades_with_age(self):
        _run(self.index, "r-000000000001", created="2020-01-01T00:00:00+00:00")
        _run(self.index, "r-000000000002", created=datetime.now(timezone.utc).isoformat())
        self.index.upsert_decision(_decision("d-000000000001", "run:r-000000000001"))
        self.index.upsert_decision(_decision("d-000000000002", "run:r-000000000002"))
        hits = self.index.search("albumin", "run", 8)
        self.assertEqual([hit["ref"] for hit in hits], ["run:r-000000000002", "run:r-000000000001"])

    def test_a_second_hop_adds_rank(self):
        _run(self.index, "r-000000000001")
        _run(self.index, "r-000000000002")
        _chain(self.index, "r-000000000001", 1, 1)
        _chain(self.index, "r-000000000002", 2, 16)
        # The two decisions cite each other. The walk still finishes, and both still count once.
        cycled = _decision("d-000000000010", "run:r-000000000002")
        cycled["citations"] = [
            {"ref": "run:r-000000000002", "contribution": "the run"},
            {"ref": "dec:d-000000000011", "contribution": "the later decision"},
        ]
        self.index.upsert_decision(cycled)
        hits = self.index.search("albumin", "run", 8)
        self.assertEqual([hit["ref"] for hit in hits], ["run:r-000000000002", "run:r-000000000001"])

    def test_the_walk_stops_at_three_hops(self):
        _run(self.index, "r-000000000001")
        _run(self.index, "r-000000000002")
        _chain(self.index, "r-000000000001", 3, 1)
        _chain(self.index, "r-000000000002", 4, 16)
        hits = self.index.search("albumin", "run", 8)
        self.assertEqual([hit["ref"] for hit in hits], ["run:r-000000000001", "run:r-000000000002"])

    def test_a_third_hop_still_adds_rank(self):
        _run(self.index, "r-000000000001")
        _run(self.index, "r-000000000002")
        _chain(self.index, "r-000000000001", 2, 1)
        _chain(self.index, "r-000000000002", 3, 16)
        hits = self.index.search("albumin", "run", 8)
        self.assertEqual([hit["ref"] for hit in hits], ["run:r-000000000002", "run:r-000000000001"])

    def test_a_stale_decision_does_not_pass_rank(self):
        _run(self.index, "r-000000000001")
        _run(self.index, "r-000000000002")
        self.index.upsert_decision(_decision("d-000000000001", "run:r-000000000001", stale=True))
        self.index.upsert_decision(_decision("d-000000000002", "dec:d-000000000001"))
        self.index.upsert_decision(_decision("d-000000000003", "run:r-000000000002"))
        hits = self.index.search("albumin", "run", 8)
        self.assertEqual([hit["ref"] for hit in hits], ["run:r-000000000002", "run:r-000000000001"])


class ReindexRankTest(unittest.TestCase):
    def test_reindex_loads_candidates_and_calibration_sets(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        run_id = "r-aaaaaaaaaaaa"
        run_dir = root / run_id
        run_dir.mkdir()
        state = {
            "id": run_id,
            "name": "albumin pilot",
            "status": "succeeded",
            "created": FRESH,
            "steps": {
                "fold": {
                    "status": "done",
                    "provenance": {
                        "candidate_id": "seq_ffffffffffffffff",
                        "label": "albumin binder",
                        "sequence": "ACDE",
                        "calls": [
                            {
                                "candidate_id": "seq_0000000000000001",
                                "label": "albumin control",
                                "sequence": "AAAA",
                            }
                        ],
                    },
                }
            },
        }
        (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
        cal_dir = root / "campaigns" / "pilot" / "calibration_sets"
        cal_dir.mkdir(parents=True)
        (cal_dir / "notes.json").write_text("{}", encoding="utf-8")
        (cal_dir / "c-000000000001.json").write_text(
            json.dumps({"name": "albumin blanks", "description": "empty controls", "created_at": FRESH}),
            encoding="utf-8",
        )
        (cal_dir / "c-ffffffffffff.json").write_text(
            json.dumps(
                {
                    "id": "c-ffffffffffff",
                    "name": "albumin controls",
                    "description": "known binders ACDE",
                    "created_at": FRESH,
                }
            ),
            encoding="utf-8",
        )
        decisions = root / "_decisions"
        decisions.mkdir()
        (decisions / "d-aaaaaaaaaaaa.json").write_text(
            json.dumps(
                {
                    "id": "d-aaaaaaaaaaaa",
                    "author": "ada",
                    "phase": "choice",
                    "rule_kind": "campaign_decision",
                    "created_at": FRESH,
                    "stale": False,
                    "choice": "keep the binder",
                    "reason": "it matched the controls",
                    "citations": [
                        {"ref": "cand:seq_ffffffffffffffff", "contribution": "the binder"},
                        {"ref": "cal:c-ffffffffffff", "contribution": "the controls"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(reindex(root), 1)
        index = SubstrateIndex(root / "_index" / "substrate.db")
        candidates = index.search("albumin", "candidate", 8)
        self.assertEqual(
            [hit["ref"] for hit in candidates],
            ["cand:seq_ffffffffffffffff", "cand:seq_0000000000000001"],
        )
        calibrations = index.search("albumin", "calibration", 8)
        self.assertEqual([hit["ref"] for hit in calibrations], ["cal:c-ffffffffffff", "cal:c-000000000001"])
        self.assertEqual(index.search("notes", "calibration", 8), [])

    def test_reindex_returns_a_campaign_decision_with_no_copy_under_decisions(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        decision_id = "d-a1b2c3d4"
        choice = "keep the pilot binder"
        decisions = root / "campaigns" / "pilot" / "decisions"
        decisions.mkdir(parents=True)
        (decisions / f"{decision_id}.json").write_text(
            json.dumps(
                {
                    "id": decision_id,
                    "choice": choice,
                    "reason": "the pilot measurement held",
                    "citations": [{"ref": "cand:seq_0123456789abcdef", "contribution": "the binder"}],
                }
            ),
            encoding="utf-8",
        )
        (decisions / "d-abc.json").write_text(
            json.dumps(
                {
                    "id": "d-abc",
                    "choice": "short id orphan",
                    "reason": "too few digits",
                    "citations": [{"ref": "run:r-000000000001", "contribution": "nope"}],
                }
            ),
            encoding="utf-8",
        )
        (decisions / "notes.json").write_text(
            json.dumps(
                {
                    "id": "d-bbbbbbbb",
                    "choice": "missing citations orphan",
                    "reason": "citations were left out",
                }
            ),
            encoding="utf-8",
        )
        for folder, name, text in (
            ("rules", "d-cccccccc", "rule file decoy"),
            ("panels", "d-dddddddd", "panel file decoy"),
            ("calibration_sets", "d-eeeeeeee", "calibration set decoy"),
        ):
            (root / "campaigns" / "pilot" / folder).mkdir(parents=True)
            (root / "campaigns" / "pilot" / folder / f"{name}.json").write_text(
                json.dumps(
                    {
                        "id": name,
                        "choice": text,
                        "reason": "this file is not a decision",
                        "citations": [{"ref": "run:r-000000000001", "contribution": "nope"}],
                    }
                ),
                encoding="utf-8",
            )
        ledger_id = "d-0123456789ab"
        ledger = root / "_decisions"
        ledger.mkdir()
        (ledger / f"{ledger_id}.json").write_text(
            json.dumps(
                {
                    "id": ledger_id,
                    "choice": "ledger copy stays",
                    "reason": "it was already loaded",
                    "citations": [{"ref": "run:r-000000000001", "contribution": "the run"}],
                }
            ),
            encoding="utf-8",
        )
        (decisions / f"{ledger_id}.json").write_text(
            json.dumps(
                {
                    "id": ledger_id,
                    "choice": "campaign copy should not replace it",
                    "reason": "a second write",
                    "citations": [{"ref": "run:r-000000000002", "contribution": "the other run"}],
                }
            ),
            encoding="utf-8",
        )
        self.assertFalse((ledger / f"{decision_id}.json").exists())
        self.assertEqual(reindex(root), 0)
        self.assertFalse((ledger / f"{decision_id}.json").exists())
        index = SubstrateIndex(root / "_index" / "substrate.db")
        self.assertEqual(
            index.search("pilot binder", "decision"),
            [{"ref": f"dec:{decision_id}", "title": choice, "kind": "decision"}],
        )
        self.assertEqual(index.search("orphan", "decision"), [])
        self.assertEqual(index.search("decoy", "decision"), [])
        self.assertEqual(
            index.search("ledger copy", "decision"),
            [{"ref": f"dec:{ledger_id}", "title": "ledger copy stays", "kind": "decision"}],
        )
        self.assertEqual(index.search("should not replace", "decision"), [])


class SearchKindTest(unittest.TestCase):
    def test_search_accepts_candidate_and_calibration(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RunStore(tmp.name, Catalog([]), 5.0)
        store.index.upsert_candidate(
            {"candidate_id": "seq_0123456789abcdef", "title": "albumin binder", "sequence": "ACDE", "created": FRESH}
        )
        store.index.upsert_calibration(
            {"id": "c-0123456789ab", "name": "albumin controls", "description": "known binders", "created": FRESH}
        )
        app = McpApp(store, author="ada")
        response = app.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "substrate_search", "arguments": {"query": "albumin", "kind": "calibration"}},
            }
        )
        hits = json.loads(response["result"]["content"][0]["text"])
        self.assertFalse(response["result"]["isError"])
        self.assertEqual(hits, [{"ref": "cal:c-0123456789ab", "title": "albumin controls", "kind": "calibration"}])
        refused = app.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "substrate_search", "arguments": {"query": "albumin", "kind": "panel"}},
            }
        )
        self.assertTrue(refused["result"]["isError"])
        self.assertIn("calibration", json.loads(refused["result"]["content"][0]["text"])["errors"][0])

        service = FlowService(store, workers=1)
        token = "t" * 32
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, {token: "ada"}, "http://127.0.0.1"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def get(path):
            req = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {token}"})
            try:
                with urllib.request.urlopen(req) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode())

        status, body = get("/search?q=albumin&kind=candidate")
        self.assertEqual(status, 200)
        self.assertEqual(body["hits"][0]["ref"], "cand:seq_0123456789abcdef")
        self.assertEqual(body["hits"][0]["kind"], "candidate")
        bad, error = get("/search?q=albumin&kind=panel")
        self.assertEqual(bad, 400)
        self.assertIn("candidate", error["error"])


if __name__ == "__main__":
    unittest.main()
