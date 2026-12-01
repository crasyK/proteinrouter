"""Live JapanFold tool tests through the flow engine (real jobs, real billing).

Cost: about US$0.02 in total (cents per job at US$0.26 per processor hour), roughly
5 minutes wall time (BoltzGen alone is about 2 minutes). Needs JAPANFOLD_API_KEY in .env.
Generic targets only: ubiquitin and PD-L1 (PDB 5O45).

    PYTHONPATH=src python3 -m unittest discover -s tests/live -p 'test_japanfold.py' -v
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from proteinrouter import japanfold
from proteinrouter.envfile import load_env
from proteinrouter.flow import catalog as cat
from proteinrouter.flow.catalog import Ctx, StepError, default_catalog
from proteinrouter.flow.engine import Executor, RunStore

load_env(Path(__file__).resolve().parents[2] / ".env")
UBQ = "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"


@unittest.skipUnless(os.environ.get("JAPANFOLD_API_KEY"), "JAPANFOLD_API_KEY not set")
class LiveJapanFold(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = RunStore(self.tmp.name, default_catalog(), 1.0)

    def run_step(self, tool, args, timeout=600):
        spec = {"spec_version": "0.1", "name": "live", "steps": [{"id": "a", "tool": tool, "args": args}]}
        run_id, _ = self.store.create(spec, {}, None)
        state = Executor(self.store).execute(run_id)
        self.assertEqual(state["status"], "succeeded", state)
        out = json.loads((self.store.path(run_id) / "steps" / "a" / "output.json").read_text())
        return run_id, out

    def assertFile(self, run_id, rel):
        self.assertTrue((self.store.path(run_id) / rel).is_file(), rel)

    def test_fold_esmfold2_and_boltz2_complex(self):
        run_id, out = self.run_step("japanfold.fold", {"model": "esmfold2", "sequence": UBQ})
        self.assertFile(run_id, out["structure_file"])
        self.assertTrue(0 < out["plddt"] <= 1 and 0 < out["ptm"] <= 1)
        self.assertIsNone(out["iptm"])
        run_id, out = self.run_step("japanfold.fold", {"model": "boltz2", "chains": {"A": UBQ, "B": UBQ[:40]}})
        self.assertTrue(0 <= out["iptm"] <= 1)
        self.assertEqual(out["provider_state"], "succeeded")

    def test_embed(self):
        run_id, out = self.run_step("japanfold.embed", {"model": "esmc-600m", "sequences": [UBQ, UBQ[:40]]})
        data = json.loads((self.store.path(run_id) / out["embeddings_file"]).read_text())
        self.assertEqual((out["count"], out["dim"]), (2, 1152))
        self.assertEqual(len(data["vectors"][1]), 1152)

    def test_rfd4_rfd3_pxdesign_on_pdl1(self):
        run_id, out = self.run_step("japanfold.design_rfd4", {"structure": "pdb:5O45", "contig": "60-60, /0, A1-129", "hotspots": ["A56", "A115", "A123"], "num_designs": 2})
        self.assertEqual([len(s) for s in out["sequences"]], [60, 60])
        self.assertFile(run_id, out["structure_file"])
        run_id, out = self.run_step("japanfold.design_rfd3", {"structure": "pdb:5O45", "contig": "A17-131,/0,60-80", "num_designs": 2})
        self.assertEqual(len(out["sequences"]), 2)
        run_id, out = self.run_step("japanfold.design_pxdesign", {"structure": "pdb:5O45", "chains": "A", "hotspots": ["A56", "A115", "A123"], "binder_length": 60, "num_designs": 2})
        self.assertEqual(out["sequences"], [])
        self.assertEqual(out["count"], 2)

    def test_boltzgen_then_refold(self):
        spec = {
            "spec_version": "0.1",
            "name": "live",
            "steps": [
                {"id": "bg", "tool": "japanfold.design_boltzgen", "args": {"target_sequence": UBQ, "binding_residues": "45..52", "num_designs": 2, "budget": 2}},
                {"id": "refold", "tool": "japanfold.fold", "args": {"model": "boltz2", "chains": {"A": UBQ, "B": "${steps.bg.sequences.0}"}}},
            ],
        }
        run_id, _ = self.store.create(spec, {}, None)
        state = Executor(self.store).execute(run_id)
        self.assertEqual(state["status"], "succeeded", state)
        out = json.loads((self.store.path(run_id) / "steps" / "refold" / "output.json").read_text())
        self.assertTrue(0 <= out["iptm"] <= 1)

    def test_cancel_cancels_the_remote_job(self):
        from proteinrouter.flow.tools import japanfold as jf

        started = time.monotonic()
        step_dir = Path(self.tmp.name) / "steps" / "a"
        step_dir.mkdir(parents=True)
        logs: list[str] = []
        ctx = Ctx(Path(self.tmp.name), step_dir, cat.REPO, f"live:cancel:{time.time()}", log=logs.append, cancelled=lambda: time.monotonic() - started > 3)
        with mock.patch.object(jf, "POLL_S", 1), self.assertRaises(StepError) as cm:  # poll fast so the cancel lands mid-job
            default_catalog().get("japanfold.fold").handler({"model": "boltz2", "chains": {"A": UBQ, "B": UBQ}}, ctx)
        self.assertEqual(str(cm.exception), "cancelled")
        job_id = next(m.split()[3] for m in logs if m.startswith("submitted JapanFold job"))
        for _ in range(10):
            status = japanfold.request("GET", f"/v1/jobs/{job_id}")["status"]
            if status != "running":
                break
            time.sleep(2)
        self.assertIn(status, ("canceled", "succeeded"))  # succeeded only if it finished in the 3 s


if __name__ == "__main__":
    unittest.main()
