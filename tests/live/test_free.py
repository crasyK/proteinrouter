"""Live end-to-end chains for the keyless free tools (ESM Atlas, ColabFold MSA server).

Cost: US$0. The free.* steps need no key and take 1 to 30 s. The two routing chains
also call the NVIDIA free tier (nvidia.boltz2, nvidia.proteinmpnn) and are skipped
without NVIDIA_CLOUD_API_KEY in .env. Generic inputs only: ubiquitin, the VHH from
scripts/sciai_smoke.py, residues 4-60 of 7DJN chain A. Public services: they can
throttle or be down; a failure here with HTTP 429/5xx in the message is not a bug.

    PYTHONPATH=src python3 -m unittest discover -s tests/live -p 'test_free.py' -v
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


def slice_7djn() -> str:
    from proteinrouter.flow.catalog import slice_pdb

    pdb = (cat.REPO / "data/structures/7DJN.pdb").read_text()
    kept = [l for l in slice_pdb(pdb, "A", "4-60").splitlines() if l.startswith("ATOM")]
    seq = []
    seen = set()
    three = {"ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C", "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
             "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P", "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V"}
    for l in kept:
        key = l[22:27]
        if key not in seen:
            seen.add(key)
            seq.append(three.get(l[17:20], "X"))
    return "".join(seq)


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
        outputs = json.loads((store.path(run_id) / "outputs.json").read_text()) if state["status"] == "succeeded" else None
        files = {f: (store.path(run_id) / f).stat().st_size for f in store.files(run_id)}
        print(f"\n[{spec['name']}] {state['status']} in {took:.1f}s outputs: {json.dumps(outputs)[:400]}")
        return state, steps, outputs, files


class FreeFastLane(unittest.TestCase):
    def test_a_fold_three_generic_sequences(self):
        slice_seq = slice_7djn()
        self.assertGreater(len(slice_seq), 40)
        spec = {**BASE, "name": "live-free-fold", "steps": [
            {"id": "fold", "tool": "free.esmatlas_fold", "map_over": [UBQ, VHH, slice_seq], "concurrency": 2, "args": {"sequence": "${item}"}},
        ], "outputs": {"plddt": "${steps.fold.items.*.plddt}", "files": "${steps.fold.items.*.structure_file}"}}
        state, steps, outputs, files = run(spec)
        self.assertEqual(state["status"], "succeeded", state["error"])
        items = steps["fold"]["items"]
        self.assertEqual([i["length"] for i in items], [len(UBQ), len(VHH), len(slice_seq)])
        for i in items:
            self.assertEqual(i["structure_format"], "pdb")
            self.assertTrue(0 < i["plddt"] <= 1)
            self.assertIsNone(i["ptm"])
        self.assertGreater(items[0]["plddt"], 0.7)  # ubiquitin folds well single-sequence

    def test_b_msa_ubiquitin(self):
        spec = {**BASE, "name": "live-free-msa", "steps": [
            {"id": "msa", "tool": "free.colabfold_msa", "args": {"sequence": UBQ, "max_depth": 256}},
        ], "outputs": {"depth": "${steps.msa.depth}", "full": "${steps.msa.full_depth}"}}
        state, steps, outputs, files = run(spec)
        self.assertEqual(state["status"], "succeeded", state["error"])
        msa = steps["msa"]
        self.assertGreater(msa["depth"], 50)
        self.assertTrue(msa["a3m"].startswith(">query\n" + UBQ))
        self.assertTrue(msa["a3m_file"].endswith("msa.a3m"))

    def test_c_free_fast_lane_msa_fold_qc(self):
        spec = {**BASE, "name": "live-free-fast-lane", "inputs": {"sequence": {"type": "string", "required": True}}, "steps": [
            {"id": "qc", "tool": "local.qc", "args": {"sequence": "${inputs.sequence}"}},
            {"id": "msa", "tool": "free.colabfold_msa", "needs": ["qc"], "args": {"sequence": "${inputs.sequence}", "max_depth": 256}},
            {"id": "fold", "tool": "free.esmatlas_fold", "needs": ["qc"], "args": {"sequence": "${inputs.sequence}"}},
        ], "outputs": {"depth": "${steps.msa.depth}", "plddt": "${steps.fold.plddt}", "structure": "${steps.fold.structure_file}"}}
        state, steps, outputs, files = run(spec, {"sequence": VHH})
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertGreater(outputs["plddt"], 0.5)


@unittest.skipUnless(os.environ.get("NVIDIA_CLOUD_API_KEY"), "NVIDIA_CLOUD_API_KEY not set")
class FreeRouting(unittest.TestCase):
    def test_msa_into_boltz2(self):
        spec = {**BASE, "name": "live-free-msa-boltz2", "steps": [
            {"id": "msa", "tool": "free.colabfold_msa", "args": {"sequence": UBQ, "max_depth": 256}},
            {"id": "fold", "tool": "nvidia.boltz2", "args": {"chains": {"A": UBQ}, "msas": {"A": "${steps.msa.a3m}"}, "sampling_steps": 20}},
        ], "outputs": {"depth": "${steps.msa.depth}", "ptm": "${steps.fold.ptm}", "structure": "${steps.fold.structure_file}"}}
        state, steps, outputs, files = run(spec)
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertGreater(steps["fold"]["ptm"], 0.5)
        self.assertEqual(steps["fold"]["structure_format"], "mmcif")

    def test_esmfold_structure_into_proteinmpnn(self):
        spec = {**BASE, "name": "live-free-fold-mpnn", "steps": [
            {"id": "fold", "tool": "free.esmatlas_fold", "args": {"sequence": UBQ}},
            {"id": "design", "tool": "nvidia.proteinmpnn", "args": {"structure": "${steps.fold.structure_file}", "num_sequences": 3}},
        ], "outputs": {"sequences": "${steps.design.sequences}", "plddt": "${steps.fold.plddt}"}}
        state, steps, outputs, files = run(spec)
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertEqual(steps["fold"]["structure_file"], "steps/fold/model_0.pdb")
        self.assertEqual(len(steps["design"]["sequences"]), 3)
        self.assertTrue(all(len(s) == len(UBQ) for s in steps["design"]["sequences"]))


if __name__ == "__main__":
    unittest.main()
