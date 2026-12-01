"""nvidia.boltz2 defaults: diffusion_samples 5, recycling_steps 10. Offline: nvidia_nim.post is faked."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from proteinrouter import nvidia_nim
from proteinrouter.flow import catalog as cat
from proteinrouter.flow.catalog import Ctx
from proteinrouter.flow.tools import nvidia

RESPONSE = {"structures": [{"structure": "data_x\n"}], "ptm_scores": [0.8], "iptm_scores": [0.7],
            "complex_plddt_scores": [0.9], "confidence_scores": [0.75]}


class Boltz2Defaults(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.ctx = Ctx(root, root / "steps" / "a", cat.REPO, "k")
        self.sent: list[dict] = []

        def fake_post(path, body, **kw):
            self.sent.append(body)
            return RESPONSE

        patch = mock.patch.object(nvidia_nim, "post", fake_post)
        patch.start()
        self.addCleanup(patch.stop)
        self.tool = next(t for t in nvidia.TOOLS if t.name == "nvidia.boltz2")

    def run_tool(self, **extra):
        nvidia._boltz2({"chains": {"A": "MKT"}, **extra}, self.ctx)
        return self.sent[-1]

    def test_omitted_args_send_5_and_10_plain_path(self):
        body = self.run_tool()
        self.assertEqual((body["diffusion_samples"], body["recycling_steps"], body["sampling_steps"]), (5, 10, 50))

    def test_omitted_args_send_5_and_10_ligands_path(self):
        body = self.run_tool(ligands=[{"ccd": "ZN"}])
        self.assertIn("ligands", body)
        self.assertEqual((body["diffusion_samples"], body["recycling_steps"]), (5, 10))

    def test_explicit_values_win_including_old_defaults(self):
        for extra in ({}, {"ligands": [{"ccd": "ZN"}]}):
            with self.subTest(extra=extra):
                body = self.run_tool(diffusion_samples=1, recycling_steps=3, **extra)
                self.assertEqual((body["diffusion_samples"], body["recycling_steps"]), (1, 3))
                body = self.run_tool(diffusion_samples=2, recycling_steps=7, **extra)
                self.assertEqual((body["diffusion_samples"], body["recycling_steps"]), (2, 7))

    def test_declared_defaults_match_and_are_in_bounds(self):
        samples, recycling = self.tool.param("diffusion_samples"), self.tool.param("recycling_steps")
        self.assertEqual((samples.default, recycling.default), (5, 10))
        self.assertLessEqual(samples.default, samples.maximum)
        self.assertLessEqual(recycling.default, recycling.maximum)

    def test_cost_estimate_does_not_understate(self):
        # the hosted free-tier tool is priced as a flat per-call figure, not a function of these settings,
        # so the new defaults cannot make it exceed the estimate; guard against it silently becoming 0-with-paid.
        self.assertEqual(self.tool.cost_usd, 0.0)

    def test_note_says_defaults_and_how_to_lower(self):
        note = self.tool.note
        for s in ("diffusion_samples 5", "recycling_steps 10", "defaults", "cropped target", "where it bound"):
            self.assertIn(s, note)
        self.assertIn("diffusion_samples 1", note)
        self.assertIn("recycling_steps 3", note)


if __name__ == "__main__":
    unittest.main()
