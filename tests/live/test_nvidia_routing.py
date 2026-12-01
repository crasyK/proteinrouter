"""Live end-to-end chains through the engine on the NVIDIA hosted free tier.

Cost: US$0 (free tier, rate limited; a full pass takes about a minute).
Needs NVIDIA_CLOUD_API_KEY in .env. Generic inputs only: residues 4-60 of 7DJN chain A
(a slice, not an albumin design) and ubiquitin.

    PYTHONPATH=src python3 -m unittest discover -s tests/live -v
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
        print(f"\n[{spec['name']}] {state['status']} in {took:.0f}s, outputs: {json.dumps(outputs)[:600]}")
        return state, steps, outputs, files


class NvidiaRoutingLive(unittest.TestCase):
    def setUp(self):
        if not os.environ.get("NVIDIA_CLOUD_API_KEY"):
            self.skipTest("NVIDIA_CLOUD_API_KEY not set")

    def test_a_mpnn_zip_select_fold_filter(self):
        spec = {**BASE, "name": "live-a-mpnn-rank-fold", "steps": [
            {"id": "design", "tool": "nvidia.proteinmpnn", "args": {"structure": "pdb:7DJN", "chain": "A", "residues": "4-60", "num_sequences": 6}},
            {"id": "pair", "tool": "local.zip_fields", "args": {"fields": {"sequence": "${steps.design.sequences}", "score": "${steps.design.scores}"}}},
            {"id": "top", "tool": "local.select_top", "args": {"items": "${steps.pair.items}", "key": "score", "n": 2, "order": "asc"}},
            {"id": "fold", "tool": "nvidia.boltz2", "map_over": "${steps.top.sequences}", "est_items": 2, "concurrency": 2,
             "args": {"chains": {"A": "${item}"}, "sampling_steps": 20}},
            {"id": "keep", "tool": "local.filter", "args": {"items": "${steps.fold.items}", "key": "ptm", "op": ">=", "threshold": 0.3}},
        ], "outputs": {"scores": "${steps.top.values}", "ptm": "${steps.fold.items.*.ptm}", "kept": "${steps.keep.count}"}}
        state, steps, outputs, files = run(spec)
        self.assertEqual(state["status"], "succeeded", state["error"])
        scores = steps["design"]["scores"]
        self.assertEqual(len(scores), len(steps["design"]["sequences"]))
        self.assertEqual(outputs["scores"], sorted(scores)[:2])  # ascending: the two lowest
        self.assertEqual(steps["fold"]["count"], 2)
        self.assertEqual([i["structure_format"] for i in steps["fold"]["items"]], ["mmcif", "mmcif"])
        self.assertEqual(steps["keep"]["count"], sum(p >= 0.3 for p in outputs["ptm"]))

    def test_b_fold_then_mpnn_via_structure_file_then_refold(self):
        spec = {**BASE, "name": "live-b-fold-redesign-refold", "steps": [
            {"id": "fold", "tool": "nvidia.boltz2", "args": {"chains": {"A": UBQ}, "sampling_steps": 20}},
            {"id": "redesign", "tool": "nvidia.proteinmpnn", "args": {"structure": "${steps.fold.structure_file}", "num_sequences": 3}},
            {"id": "refold", "tool": "nvidia.boltz2", "map_over": "${steps.redesign.sequences}", "est_items": 3, "concurrency": 2,
             "args": {"chains": {"A": "${item}"}, "sampling_steps": 20}},
            {"id": "diverse", "tool": "local.diversity", "args": {"sequences": "${steps.redesign.sequences}"}},
        ], "outputs": {"fold_ptm": "${steps.fold.ptm}", "ptm": "${steps.refold.items.*.ptm}", "max_identity": "${steps.diverse.max_identity}"}}
        state, steps, outputs, files = run(spec)
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertEqual(steps["fold"]["structure_file"], "steps/fold/model_0.cif")
        self.assertTrue(all(len(s) == len(UBQ) for s in steps["redesign"]["sequences"]))
        self.assertEqual(steps["refold"]["count"], 3)

    def test_c_parse_qc_msa_fold_with_msas(self):
        spec = {**BASE, "name": "live-c-msa-fold", "inputs": {"fasta": {"type": "fasta", "required": True}}, "steps": [
            {"id": "parse", "tool": "local.parse_fasta", "args": {"text": "${inputs.fasta}"}},
            {"id": "qc", "tool": "local.qc", "map_over": "${steps.parse.sequences}", "args": {"sequence": "${item}"}},
            {"id": "msa", "tool": "nvidia.msa_search", "needs": ["qc"], "args": {"sequence": "${steps.parse.sequences.0}"}},
            {"id": "fold", "tool": "nvidia.boltz2", "args": {"chains": {"A": "${steps.parse.sequences.0}"}, "msas": {"A": "${steps.msa.a3m}"}, "sampling_steps": 20}},
        ], "outputs": {"depth": "${steps.msa.depth}", "ptm": "${steps.fold.ptm}", "structure": "${steps.fold.structure_file}"}}
        state, steps, outputs, files = run(spec, {"fasta": f">ubq\n{UBQ}\n"})
        self.assertEqual(state["status"], "succeeded", state["error"])
        self.assertGreater(steps["msa"]["depth"], 1)
        self.assertTrue(steps["msa"]["a3m_file"].endswith("msa.a3m"))
        self.assertGreater(steps["fold"]["ptm"], 0.5)

    def test_d_rfdiffusion_binder_on_generic_target(self):
        """Backbone design against ubiquitin (not albumin)."""
        spec = {**BASE, "name": "live-d-rfdiffusion", "steps": [
            {"id": "target", "tool": "nvidia.boltz2", "args": {"chains": {"A": UBQ}, "sampling_steps": 20}},
            {"id": "rfd", "tool": "nvidia.rfdiffusion_binder", "args": {
                "target": "${steps.target.structure_file}", "chain": "A", "contigs": "A1-76/0 40-60",
                "hotspots": ["A8", "A44", "A70"], "diffusion_steps": 15}},
            {"id": "seq", "tool": "nvidia.proteinmpnn", "args": {
                "structure": "${steps.rfd.structure_file}", "chain": "${steps.rfd.binder_chain}", "num_sequences": 2}},
        ], "outputs": {"binder_chain": "${steps.rfd.binder_chain}", "binder_length": "${steps.rfd.binder_length}", "sequences": "${steps.seq.sequences}"}}
        state, steps, outputs, files = run(spec)
        self.assertEqual(state["status"], "succeeded", state["error"])
        rfd = steps["rfd"]
        self.assertEqual(rfd["structure_format"], "pdb")
        self.assertIsNotNone(rfd["binder_chain"])
        self.assertTrue(40 <= rfd["binder_length"] <= 60)
        self.assertEqual(len(steps["seq"]["sequences"]), 2)
        self.assertEqual(len(steps["seq"]["sequences"][0]), rfd["binder_length"])


if __name__ == "__main__":
    unittest.main()
