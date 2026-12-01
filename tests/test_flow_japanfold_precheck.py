"""japanfold.design_rfd4: refuse an oversized target locally (JapanFold bills the rejected job), poll pacing, documented facts.

JapanFold rejects an mmCIF above 1,100,000 characters only after it accepted and billed the job (about $0.05).
"""

import copy
import json
import sys
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from proteinrouter.flow.catalog import StepError, default_catalog  # noqa: E402
from proteinrouter.flow.tools import japanfold as jf  # noqa: E402
from test_flow_japanfold import TINY_CIF, UBQ, Base, FakeApi  # noqa: E402
from test_flow_japanfold_binder import BINDER, TARGET, cif  # noqa: E402

LIMIT = 1_100_000


def padded(n: int) -> str:
    """A valid-looking mmCIF of exactly n characters."""
    return TINY_CIF + "#" * (n - len(TINY_CIF))


class OversizeTargetTest(Base):
    def put(self, name: str, text: str) -> str:
        path = self.run_dir / "steps" / "x" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return f"file:steps/x/{name}"

    def assert_refused_free(self, structure: str, api: FakeApi):
        with self.assertRaises(StepError) as cm:
            self.call("japanfold.design_rfd4", {"structure": structure, "contig": "60-60, /0, A1-129"}, api)
        msg = str(cm.exception)
        self.assertIn("1,100,000", msg)
        self.assertIn("local.crop_structure", msg)
        self.assertIn("file:", msg)
        self.assertEqual(api.calls, [])  # nothing was sent, nothing was billed
        self.assertEqual(api.bodies, [])

    def test_oversized_file_target_is_refused_before_any_request(self):
        api = FakeApi("rfd4")
        self.assert_refused_free(self.put("big.cif", padded(LIMIT + 1)), api)

    def test_oversized_inline_text_is_refused_before_any_request(self):
        api = FakeApi("rfd4")
        self.assert_refused_free(padded(LIMIT + 1), api)

    def test_target_at_the_limit_is_still_sent(self):
        api = FakeApi("rfd4")
        self.call("japanfold.design_rfd4", {"structure": self.put("ok.cif", padded(LIMIT)), "contig": "60-60, /0, A1-129"}, api)
        self.assertEqual(len(api.bodies[0]["input"]), LIMIT)

    def test_inline_mmcif_text_still_works(self):
        api = FakeApi("rfd4")
        self.call("japanfold.design_rfd4", {"structure": TINY_CIF, "contig": "60-60, /0, A1-129"}, api)
        self.assertEqual(api.bodies[0]["input"], TINY_CIF.strip())

    def test_pdb_id_makes_no_local_download(self):
        api = FakeApi("rfd4")
        with mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("no download expected")):
            self.call("japanfold.design_rfd4", {"structure": "pdb:7DJN", "contig": "A1-107, 2, A108-160, /0, 60-60"}, api)
        self.assertEqual(api.bodies[0]["input"], "pdb:7DJN")


class PollPacingTest(Base):
    """`?wait=60` returns at once for a job that is still waiting; the loop must pause itself."""

    def test_instant_poll_answers_do_not_spin(self):
        clock = {"t": 1000.0}

        class FakeTime:
            @staticmethod
            def monotonic():
                return clock["t"]

            @staticmethod
            def sleep(seconds):
                clock["t"] += seconds

        api = FakeApi("esmfold2", states=["queued"] * 5 + ["running"] * 2)
        polls = []

        def timed(method, path, body=None, headers=None):
            if path.startswith("/v1/jobs/job1?wait="):
                polls.append(clock["t"])  # the fake server answers immediately, advancing no time
            return api(method, path, body, headers)

        with mock.patch.object(jf, "time", FakeTime), mock.patch.object(jf, "_http", timed):
            res = default_catalog().get("japanfold.fold").handler({"sequence": UBQ}, self.ctx())
        self.assertEqual(res.data["provider_state"], "succeeded")
        self.assertEqual(len(polls), 8)
        gaps = [b - a for a, b in zip(polls, polls[1:])]
        self.assertTrue(all(g >= jf.POLL_S - 0.01 for g in gaps), gaps)


class RfdFourOutputTest(Base):
    def test_rows_null_and_binder_is_chain_b(self):
        class Api(FakeApi):
            def __init__(self):
                super().__init__("rfd4")
                self.fix = copy.deepcopy(self.fix)
                results = self.fix["results"]
                results["rows"] = None  # RFD4 returns no rows; sequences exist only in the structures
                results["designs"] = [dict(results["designs"][0], designed_sequence=TARGET + BINDER, designed_length=len(TARGET + BINDER))]

            def __call__(self, method, path, body=None, headers=None):
                if path.startswith("/v1/jobs/job1/artifacts/"):
                    return 200, {}, cif([("A", TARGET), ("B", BINDER)]).encode()
                return super().__call__(method, path, body, headers)

        res = self.call("japanfold.design_rfd4", {"structure": "pdb:5o45", "contig": "5-7, /0, A3-7, 4, A12-14"}, Api())
        self.assertEqual(res.data["sequences"], [BINDER])
        self.assertTrue(res.data["designs"][0]["binder_split"])


class DocumentationTest(unittest.TestCase):
    def tool(self, name):
        return default_catalog().get(name)

    def text(self, name):
        t = self.tool(name)
        return " ".join([t.summary, t.note or ""] + [p.description for p in t.params]).replace("\n", " ")

    def test_rfd4_documents_provider_facts(self):
        text = self.text("japanfold.design_rfd4")
        for needle in ("mmCIF only", "1,100,000", "local.crop_structure", "A1-107, 2, A108-160", "renumber", "rows", "chain B", "30 days"):
            self.assertIn(needle, text)

    def test_polling_and_retention_are_documented(self):
        for name in ("japanfold.design_rfd4", "japanfold.fold"):
            self.assertIn("30 days", self.text(name))

    def test_fold_documents_strong_boltz2_settings_as_defaults(self):
        t = self.tool("japanfold.fold")
        text = self.text("japanfold.fold")
        self.assertIn("diffusion_samples: 5", text)
        self.assertIn("recycling_steps: 10", text)
        self.assertIn("cropped target", text)
        # boltz2 now defaults to 5 and 10 (see test_flow_boltz2_aligned_defaults); the params stay unset so esmfold2 is not bumped
        defaults = {p.name: p.default for p in t.params}
        self.assertIsNone(defaults["diffusion_samples"])
        self.assertIsNone(defaults["recycling_steps"])


if __name__ == "__main__":
    unittest.main()
