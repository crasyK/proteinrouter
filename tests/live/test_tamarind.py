"""Live Tamarind tool tests through the flow engine (real jobs on the shared free plan).

Cost: no money, but each test class that submits uses ONE of the roughly 10 monthly free-plan
jobs shared by the whole team (the local guard in runs/_quota/tamarind.json also counts it).
Queue wait is typically 1 to 10 minutes. The tests that submit are skipped unless
TAMARIND_LIVE_SPEND=1 is set. The quota test is free. Needs TAMARIND_API_KEY in .env.

    PYTHONPATH=src python3 -m unittest discover -s tests/live -p 'test_tamarind.py' -v
    TAMARIND_LIVE_SPEND=1 PYTHONPATH=src python3 -m unittest discover -s tests/live -p 'test_tamarind.py' -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from proteinrouter.envfile import load_env
from proteinrouter.flow.catalog import default_catalog
from proteinrouter.flow.engine import Executor, RunStore

load_env(Path(__file__).resolve().parents[2] / ".env")
UBQ = "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
SPEND = os.environ.get("TAMARIND_LIVE_SPEND") == "1"


@unittest.skipUnless(os.environ.get("TAMARIND_API_KEY"), "TAMARIND_API_KEY not set")
class LiveTamarind(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = RunStore(self.tmp.name, default_catalog(), 1.0)

    def run_step(self, tool, args, timeout=1500):
        spec = {"spec_version": "0.1", "name": "live", "steps": [{"id": "a", "tool": tool, "args": args, "timeout_s": timeout}]}
        run_id, _ = self.store.create(spec, {}, None)
        state = Executor(self.store).execute(run_id)
        self.assertEqual(state["status"], "succeeded", state)
        out = json.loads((self.store.path(run_id) / "steps" / "a" / "output.json").read_text())
        return run_id, out

    def test_quota_is_free_and_readable(self):
        _, out = self.run_step("tamarind.quota", {}, 120)
        self.assertLessEqual(out["used"], out["cap"] + 10)
        self.assertIn("resets_on", out)

    @unittest.skipUnless(SPEND, "set TAMARIND_LIVE_SPEND=1 to use one monthly job")
    def test_esmfold2_ubiquitin(self):
        run_id, out = self.run_step("tamarind.esmfold2", {"sequence": UBQ})
        self.assertTrue((self.store.path(run_id) / out["structure_file"]).is_file())
        self.assertTrue(0 < out["plddt"] <= 1)
        self.assertEqual(out["provider_state"], "Complete")

    @unittest.skipUnless(SPEND, "set TAMARIND_LIVE_SPEND=1 to use one monthly job")
    def test_complexa_binder_against_vhh_chain(self):
        run_id, out = self.run_step(
            "tamarind.complexa",
            {"structure": "pdb:8Z8V", "chains": "B", "num_designs": 1, "binder_length": "60,80",
             "settings": {"samplesPerJob": 1, "bestOfNReplicas": 1, "samplingSteps": 200}},
        )
        self.assertTrue(out["sequences"] or out["structure_files"])
        self.assertEqual(len(out["scores"]), len(out["sequences"]))


if __name__ == "__main__":
    unittest.main()
