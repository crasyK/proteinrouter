"""nvidia.boltz2 `ligands` argument. Offline: nvidia_nim.post is faked, nothing is sent."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from proteinrouter import nvidia_nim
from proteinrouter.flow import catalog as cat
from proteinrouter.flow.catalog import Ctx, StepError
from proteinrouter.flow.tools import nvidia

RESPONSE = {"structures": [{"structure": "data_x\n"}], "ptm_scores": [0.8], "iptm_scores": [0.7],
            "complex_plddt_scores": [0.9], "confidence_scores": [0.75]}


class Boltz2Ligands(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.ctx = Ctx(root, root / "steps" / "a", cat.REPO, "k")
        self.sent: list[tuple[str, dict]] = []

        def fake_post(path, body, **kw):
            self.sent.append((path, body))
            return RESPONSE

        patch = mock.patch.object(nvidia_nim, "post", fake_post)
        patch.start()
        self.addCleanup(patch.stop)

    def run_tool(self, **extra):
        return nvidia._boltz2({"chains": {"A": "MKT", "B": "GGS"}, **extra}, self.ctx)

    def test_param_declared(self):
        tool = next(t for t in nvidia.TOOLS if t.name == "nvidia.boltz2")
        param = next(p for p in tool.params if p.name == "ligands")
        self.assertFalse(param.required)
        self.assertIn("ZN", param.description)

    def test_without_ligands_body_has_no_ligands_key(self):
        self.run_tool()
        path, body = self.sent[0]
        self.assertEqual(path, nvidia_nim.ENDPOINTS["boltz2"][0])
        self.assertNotIn("ligands", body)
        self.assertEqual([p["id"] for p in body["polymers"]], ["A", "B"])
        self.run_tool(ligands=[])  # empty list behaves like leaving it out
        self.assertNotIn("ligands", self.sent[1][1])

    def test_zn_ccd_ligand_sent_in_nim_shape(self):
        res = self.run_tool(ligands=[{"ccd": "ZN"}])
        body = self.sent[0][1]
        self.assertEqual(body["ligands"], [{"id": "L1", "ccd": "ZN"}])
        self.assertEqual([p["id"] for p in body["polymers"]], ["A", "B"])
        self.assertEqual(body["sampling_steps"], 50)
        self.assertEqual(res.data["ptm"], 0.8)
        self.assertEqual(sorted(res.data), sorted(self.run_tool().data))  # same result shape as without ligands

    def test_smiles_ligand_and_explicit_id(self):
        self.run_tool(ligands=[{"smiles": "CC(=O)O", "id": "ACE"}, {"ccd": "zn "}])
        self.assertEqual(self.sent[0][1]["ligands"], [{"id": "ACE", "smiles": "CC(=O)O"}, {"id": "L2", "ccd": "ZN"}])

    def test_bad_input_raises_steperror_and_sends_nothing(self):
        bad = [
            ("ligands must be", "ZN"),
            ("ligands must be", {"ccd": "ZN"}),
            ("at most 20", [{"ccd": "ZN"}] * 21),
            ("ligand 1 must be an object", ["ZN"]),
            ("unknown key", [{"ccd": "ZN", "predict_affinity": True}]),
            ("exactly one of", [{}]),
            ("exactly one of", [{"ccd": "ZN", "smiles": "C"}]),
            ("1 to 5", [{"ccd": "ZNZNZN"}]),
            ("1 to 5", [{"ccd": "Z-"}]),
            ("1 to 5", [{"ccd": ""}]),
            ("SMILES", [{"smiles": "C C"}]),
            ("SMILES", [{"smiles": "C" * 401}]),
            ("id", [{"ccd": "ZN", "id": "A"}]),  # collides with a chain id
            ("id", [{"ccd": "ZN", "id": "X"}, {"ccd": "ZN", "id": "X"}]),
            ("id", [{"ccd": "ZN", "id": ""}]),
        ]
        for fragment, value in bad:
            with self.subTest(value=value):
                with self.assertRaises(StepError) as cm:
                    self.run_tool(ligands=value)
                self.assertIn(fragment, str(cm.exception))
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
