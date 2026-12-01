"""Live checks for the Rowan and InXBio flow tools. Spends real credits, so it is opt-in.

    PYTHONPATH=src python3 -m unittest discover -s tests/live -p 'test_rowan_inxbio.py' -v

Cost: rowan.balance is free. rowan.cofold runs one ubiquitin co-fold, about 3.3 Rowan credits
(65 s); it is skipped when the live balance is under 10 credits. The InXBio test is skipped
unless INXBIO_LIVE=1, because the US$50 InXBio budget is shared by the team and one job there
was already spent on 27 Nov (ESMFold2, ubiquitin, 90 s). With INXBIO_LIVE=1 it runs one more
ESMFold2 ubiquitin job through inxbio.esmfold2; its dollar cost is not shown by the MCP.
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from proteinrouter.envfile import load_env
from proteinrouter.flow import catalog as cat
from proteinrouter.flow import spec as specmod
from proteinrouter.flow.catalog import default_catalog
from proteinrouter.flow.engine import Executor, RunStore

load_env(cat.REPO / ".env")

UBQ = "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
BASE = {"spec_version": "0.1", "budget": {"usd_max": 0}}


def run(spec, inputs=None):
    catalog = default_catalog()
    report = specmod.validate(spec, catalog, inputs or {})
    assert report["ok"], report["errors"]
    with tempfile.TemporaryDirectory() as tmp:
        store = RunStore(tmp, catalog, 5.0)
        run_id, _ = store.create(spec, inputs or {})
        t0 = time.time()
        state = Executor(store).execute(run_id)
        steps = {}
        for sid in state["steps"]:
            try:
                steps[sid] = store.step_output(run_id, sid)
            except KeyError:
                steps[sid] = None
        files = {f: (store.path(run_id) / f).read_text() for f in store.files(run_id) if f.endswith((".pdb", ".cif"))}
        print(f"\n[{spec['name']}] {state['status']} in {time.time() - t0:.1f}s")
        log = (store.path(run_id) / "run.log").read_text()
        return state, steps, files, log


@unittest.skipUnless(os.environ.get("ROWAN_API_KEY"), "ROWAN_API_KEY not set")
class Rowan(unittest.TestCase):
    balance = None

    def test_a_balance(self):
        spec = {**BASE, "name": "live-rowan-balance", "steps": [{"id": "b", "tool": "rowan.balance", "args": {}}]}
        state, steps, _, _ = run(spec)
        self.assertEqual(state["status"], "succeeded", state["error"])
        b = steps["b"]
        print({k: v for k, v in b.items() if k != "enabled_workflows"}, "protein_cofolding" in b["enabled_workflows"])
        self.assertIsInstance(b["credits_available"], float)
        Rowan.balance = b["credits_available"]

    def test_b_cofold_ubiquitin(self):
        if Rowan.balance is None or Rowan.balance < 10:
            self.skipTest(f"balance {Rowan.balance} credits is too low to run a co-fold")
        spec = {**BASE, "name": "live-rowan-cofold", "steps": [
            {"id": "fold", "tool": "rowan.cofold", "args": {"chains": {"A": UBQ}, "max_credits": 20}},
        ], "outputs": {"plddt": "${steps.fold.plddt}", "file": "${steps.fold.structure_file}"}}
        state, steps, files, log = run(spec)
        print(log[-600:])
        self.assertEqual(state["status"], "succeeded", state["error"])
        f = steps["fold"]
        print({k: v for k, v in f.items() if k != "structure_files"})
        self.assertEqual(f["structure_format"], "pdb")
        self.assertTrue(0 < f["plddt"] <= 1)
        self.assertTrue(0 < f["ptm"] <= 1)
        self.assertIsNone(f["iptm"])  # a single chain has no interface
        self.assertEqual(f["provider_state"], "completed")
        pdb = next(iter(files.values()))
        self.assertGreater(pdb.count("\nATOM") + 1, 400)  # 76 residues, heavy atoms


@unittest.skipUnless(os.environ.get("INXBIO_LIVE") == "1" and os.environ.get("INXBIO_API_KEY"), "set INXBIO_LIVE=1 to spend one InXBio job")
class InXBio(unittest.TestCase):
    def test_esmfold2_ubiquitin(self):
        spec = {"spec_version": "0.1", "budget": {"usd_max": 1}, "name": "live-inxbio-esmfold2", "steps": [
            {"id": "fold", "tool": "inxbio.esmfold2", "args": {"chains": {"A": UBQ}}},
        ]}
        state, steps, files, log = run(spec)
        print(log[-600:])
        self.assertEqual(state["status"], "succeeded", state["error"])
        f = steps["fold"]
        print({k: v for k, v in f.items() if k != "structure_files"})
        self.assertEqual(f["structure_format"], "mmcif")
        self.assertTrue(0 < f["plddt"] <= 1)
        self.assertTrue(0 < f["ptm"] <= 1)
        self.assertIsNone(f["iptm"])


if __name__ == "__main__":
    unittest.main()
