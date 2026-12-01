"""japanfold.score_af2ig: AF2 initial-guess scoring of a binder you already have, with a nested YAML input.

The request shape is the one documented at https://japanfold.aiand.com/skill.md ("af2ig takes a different input from all
of the above"): `input` is YAML with `target:` (`structure: |` plus `chain:`) and `binder:` (`sequence:` plus `chain:`).
The result row is documented to carry plddt, ptm, iptm, pae, ipae and interface_pae (Angstrom). There is no recorded real
job for af2ig, so the response below is SYNTHETIC, built only from those documented field names; the tool stays untested.
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from proteinrouter.flow.catalog import StepError, default_catalog  # noqa: E402
from proteinrouter.flow.tools import japanfold as jf  # noqa: E402
from test_flow_japanfold import Base, FakeApi  # noqa: E402
from test_flow_japanfold_binder import cif  # noqa: E402

TARGET = "HKSEVLLLLDDD"
BINDER = "MWWYYK"
COMPLEX = cif([("A", TARGET), ("B", BINDER)])
ROW = {"id": "flow-af2ig", "status": "ok", "plddt": 83.2, "ptm": 0.71, "iptm": 0.64, "pae": 9.5, "ipae": 12.25, "interface_pae": 12.25}


class Af2igApi(FakeApi):
    def __init__(self, row=None, artifacts=()):
        super().__init__("rfd4")
        self.fix = {
            "job": {"status": "succeeded"},
            "results": {"rows": [dict(ROW if row is None else row)], "artifacts": list(artifacts)},
            "usage": {"amount": 0.004, "billable_s": 55},
        }
        self.final = self.fix["job"]


def args(**kw):
    base = {"structure": COMPLEX, "binder_sequence": BINDER}
    base.update(kw)
    return base


class ScoreAf2igTest(Base):
    def test_registered_untested_with_a_cost(self):
        tool = default_catalog().get("japanfold.score_af2ig")
        self.assertEqual(tool.status, "untested")
        self.assertGreater(tool.cost_usd, 0)
        self.assertEqual(tool.risk, "medium")
        self.assertTrue(tool.risk_reason and "\n" not in tool.risk_reason and len(tool.risk_reason) <= 260)
        self.assertTrue(tool.runnable)

    def test_request_is_the_documented_nested_yaml_with_default_chains(self):
        api = Af2igApi()
        self.call("japanfold.score_af2ig", args(), api)
        body = api.bodies[0]
        self.assertEqual(body["model"], "af2ig")
        self.assertNotIn("params", body)  # af2ig refuses use_msa_server, sampling_steps and diffusion_samples
        text = body["input"]
        self.assertTrue(text.startswith("target:\n  structure: |\n"))
        for line in COMPLEX.strip().splitlines():
            self.assertIn("    " + line + "\n", text)
        self.assertTrue(text.endswith(f"  chain: A\nbinder:\n  sequence: {BINDER}\n  chain: B\n"), text[-120:])

    def test_yaml_parses_back_when_pyyaml_is_available(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed")
        api = Af2igApi()
        self.call("japanfold.score_af2ig", args(), api)
        doc = yaml.safe_load(api.bodies[0]["input"])
        self.assertEqual(doc["target"]["chain"], "A")
        self.assertEqual(doc["binder"], {"sequence": BINDER, "chain": "B"})
        self.assertEqual(doc["target"]["structure"].strip(), COMPLEX.strip())

    def test_custom_chains(self):
        api = Af2igApi()
        text = cif([("H", TARGET), ("L", BINDER)])
        self.call("japanfold.score_af2ig", args(structure=text, target_chain="H", binder_chain="L"), api)
        self.assertIn("  chain: H\nbinder:\n  sequence: " + BINDER + "\n  chain: L\n", api.bodies[0]["input"])

    def test_pdb_id_is_sent_as_an_id_without_a_local_size_check(self):
        api = Af2igApi()
        self.call("japanfold.score_af2ig", args(structure="pdb:1abc"), api)
        self.assertIn("target:\n  structure: pdb:1ABC\n  chain: A\n", api.bodies[0]["input"])

    def test_result_metrics_and_raw_dict(self):
        res = self.call("japanfold.score_af2ig", args(), Af2igApi())
        d = res.data
        self.assertEqual((d["iptm"], d["ptm"], d["plddt"]), (0.64, 0.71, 0.832))
        self.assertEqual((d["ipae"], d["interface_pae"], d["pae"]), (12.25, 12.25, 9.5))  # Angstrom, never rescaled
        self.assertEqual(d["metrics"], ROW)
        self.assertEqual((d["job_id"], d["provider_state"], d["billed_usd"]), ("job1", "succeeded", 0.004))
        self.assertEqual((d["target_chain"], d["binder_chain"], d["binder_length"]), ("A", "B", len(BINDER)))
        self.assertNotIn("passes", d)  # no verdict: thresholds need calibration against known binders

    def test_returns_the_repredicted_structure_when_the_job_lists_one(self):
        art = [{"type": "structure", "path": "d1.cif"}]
        res = self.call("japanfold.score_af2ig", args(), Af2igApi(artifacts=art))
        self.assertEqual(res.data["structure_file"], "steps/a/scored.cif")
        self.assertEqual(res.data["structure_format"], "mmcif")
        self.assertIn("scored.cif", res.files)

    def test_no_structure_artifact_is_not_an_error(self):
        res = self.call("japanfold.score_af2ig", args(), Af2igApi())
        self.assertIsNone(res.data["structure_file"])
        self.assertIsNone(res.data["structure_format"])

    def test_row_without_scores_is_an_error(self):
        with self.assertRaises(StepError):
            self.call("japanfold.score_af2ig", args(), Af2igApi(row={"id": "x", "status": "failed", "error": "bad"}))

    def test_validation_is_free(self):
        api = Af2igApi()
        cases = [
            ({"binder_sequence": BINDER}, "structure"),
            ({"structure": COMPLEX}, "binder_sequence"),
            (args(binder_sequence="MWW1"), "protein sequence"),
            (args(binder_chain="A"), "different"),
            (args(binder_chain="Z"), "chain Z"),
            (args(target_chain="Q"), "chain Q"),
            (args(binder_sequence=BINDER + "K"), "same length"),
            (args(target_chain="toolongid"), "1 to 5"),
        ]
        for a, needle in cases:
            with self.assertRaises(StepError) as cm:
                self.call("japanfold.score_af2ig", a, api)
            self.assertIn(needle, str(cm.exception))
        self.assertEqual(api.calls, [])

    def test_over_1024_residues_is_refused_before_any_request(self):
        api = Af2igApi()
        big = cif([("A", "A" * 1000), ("B", "L" * 30)])
        with self.assertRaises(StepError) as cm:
            self.call("japanfold.score_af2ig", args(structure=big, binder_sequence="L" * 30), api)
        msg = str(cm.exception)
        self.assertIn("1024", msg)
        self.assertIn("local.crop_structure", msg)
        self.assertEqual(api.calls, [])

    def test_exactly_1024_residues_is_sent(self):
        api = Af2igApi()
        ok = cif([("A", "A" * 994), ("B", "L" * 30)])
        self.call("japanfold.score_af2ig", args(structure=ok, binder_sequence="L" * 30), api)
        self.assertEqual(len(api.bodies), 1)

    def test_oversized_text_is_refused_locally(self):
        api = Af2igApi()
        with self.assertRaises(StepError) as cm:
            self.call("japanfold.score_af2ig", args(structure=COMPLEX + "#" * 1_000_001), api)
        self.assertIn("local.crop_structure", str(cm.exception))
        self.assertEqual(api.calls, [])

    def test_note_carries_the_worked_example_and_the_calibration_caution(self):
        note = default_catalog().get("japanfold.score_af2ig").note
        for needle in ("target:", "structure: |", "binder:", "sequence:", "chain: A", "chain: B", "ALB8", "27", "25 crystal", "local.calibrate", "known-binder", "not measured binding"):
            self.assertIn(needle, note)


if __name__ == "__main__":
    unittest.main()
