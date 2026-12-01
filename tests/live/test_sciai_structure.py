"""Live runs of the Nebius Scientific AI structure and scoring tools through the engine.

Cost: the workspace reports no per-job price (get_account_budget shows an unlimited budget);
every job here is a few seconds of GPU on ubiquitin or one VHH. Wall time: about 2 minutes
when the models are warm, 10 to 25 minutes after a cold start (Chai-1, Protenix and
NanoBodyBuilder2 are the slow starters). Needs SCIAI_MCP_URL and SCIAI_API_KEY in .env.
Generic inputs only (ubiquitin and a VHH), never albumin.

    PYTHONPATH=src python3 -m unittest discover -s tests/live -p 'test_sciai_structure.py' -v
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
VHH = (
    "QVQLVESGGGLVQAGGSLRLSCAASGRTFSSYAMGWFRQAPGKEREFVAAISWSGGSTYYADSVKGRFTISRDNAKNTVYLQ"
    "MNSLKPEDTAVYYCAADLRGGYSGSYYYTDYDYWGQGTQVTVSS"
)
BASE = {"spec_version": "0.1", "budget": {"usd_max": 0}}


def run(spec: dict, inputs: dict | None = None):
    catalog = default_catalog()
    report = specmod.validate(spec, catalog, inputs or {})
    assert report["ok"], report["errors"]
    with tempfile.TemporaryDirectory() as tmp:
        store = RunStore(tmp, catalog, 5.0)
        run_id, _ = store.create(spec, inputs or {})
        t0 = time.time()
        state = Executor(store).execute(run_id)
        took = time.time() - t0
        steps = {}
        for sid in state["steps"]:
            try:
                steps[sid] = store.step_output(run_id, sid)
            except KeyError:
                steps[sid] = None
        files = {f: (store.path(run_id) / f).stat().st_size for f in store.files(run_id)}
        brief = {sid: {k: v for k, v in (out or {}).items() if not isinstance(v, str) or len(v) < 120} for sid, out in steps.items()}
        print(f"\n[{spec['name']}] {state['status']} in {took:.0f}s: {json.dumps(brief)[:900]}")
        return state, steps, files


def check_structure(test: unittest.TestCase, out: dict, fmt: str):
    test.assertEqual(out["structure_format"], fmt)
    test.assertRegex(out["structure_file"], r"^steps/[^/]+/model_0\.(cif|pdb)$")
    test.assertTrue(out["job_id"].startswith("op-"))
    for key in ("ptm", "iptm", "plddt"):
        test.assertTrue(out[key] is None or 0.0 <= out[key] <= 1.0, f"{key}={out[key]}")


class SciaiLive(unittest.TestCase):
    def setUp(self):
        if not (os.environ.get("SCIAI_MCP_URL") and os.environ.get("SCIAI_API_KEY")):
            self.skipTest("SCIAI_MCP_URL / SCIAI_API_KEY not set")

    def test_a_msa_then_boltz2_then_esm2(self):
        spec = {**BASE, "name": "live-sciai-a", "steps": [
            {"id": "msa", "tool": "sciai.msa_search", "args": {"sequence": UBQ, "max_sequences": 50}},
            {"id": "fold", "tool": "sciai.boltz2", "args": {"chains": {"A": UBQ}, "msas": {"A": "${steps.msa.a3m}"}, "sampling_steps": 20}},
            {"id": "plm", "tool": "sciai.esm2", "args": {"sequences": [UBQ, VHH]}},
        ], "outputs": {"depth": "${steps.msa.depth}", "ptm": "${steps.fold.ptm}", "scores": "${steps.plm.scores}"}}
        state, steps, files = run(spec)
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertGreater(steps["msa"]["depth"], 1)
        check_structure(self, steps["fold"], "mmcif")
        self.assertGreater(steps["fold"]["ptm"], 0.5)
        self.assertEqual(len(steps["plm"]["scores"]), 2)
        self.assertEqual(len(steps["plm"]["sequences"]), len(steps["plm"]["scores"]))
        self.assertTrue(all(s < 0 for s in steps["plm"]["scores"]))

    def test_b_vhh_structure_and_openfold3(self):
        spec = {**BASE, "name": "live-sciai-b", "steps": [
            {"id": "vhh", "tool": "sciai.nanobodybuilder2", "args": {"sequence": VHH}},
            {"id": "of3", "tool": "sciai.openfold3", "args": {"chains": {"A": UBQ}}},
        ]}
        state, steps, files = run(spec)
        self.assertEqual(state["status"], "succeeded", state["error"])
        check_structure(self, steps["vhh"], "pdb")
        self.assertEqual(steps["vhh"]["modelled_sequence"], VHH)
        check_structure(self, steps["of3"], "mmcif")
        self.assertGreater(steps["of3"]["plddt"], 0.5)

    def test_c_chai1_and_protenix(self):
        spec = {**BASE, "name": "live-sciai-c", "steps": [
            {"id": "chai", "tool": "sciai.chai1", "args": {"chains": {"A": UBQ}}},
            {"id": "px", "tool": "sciai.protenix", "args": {"chains": {"A": UBQ}}},
        ]}
        state, steps, files = run(spec)
        self.assertEqual(state["status"], "succeeded", state["error"])
        check_structure(self, steps["chai"], "mmcif")
        self.assertGreater(steps["chai"]["ptm"], 0.5)
        check_structure(self, steps["px"], "mmcif")


if __name__ == "__main__":
    unittest.main()
