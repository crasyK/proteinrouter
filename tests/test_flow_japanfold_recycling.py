"""japanfold.fold: optional `recycling_steps`, passed in `params` only when given.

JapanFold's public https://japanfold.aiand.com/skill.md lists `recycling_steps` (trunk recycles, range 1-10,
"leave empty to use each model's recommended value": Boltz-2 uses 3, ESMFold-2 10) in the prediction params
table next to `diffusion_samples`. Leaving it out keeps the provider default, so the request is unchanged.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from proteinrouter.flow.catalog import StepError, default_catalog  # noqa: E402
from test_flow_japanfold import UBQ, Base, FakeApi  # noqa: E402


class RecyclingStepsTest(Base):
    def test_omitted_when_not_given(self):
        # esmfold2 keeps the provider default (recycling_steps left out); boltz2 now defaults to 10 and 5 samples
        api = FakeApi("esmfold2")
        self.call("japanfold.fold", {"model": "esmfold2", "chains": {"A": UBQ, "B": UBQ[:40]}}, api)
        self.assertNotIn("recycling_steps", api.bodies[0]["params"])
        self.assertEqual(api.bodies[0]["params"]["diffusion_samples"], 1)
        api = FakeApi("boltz2")
        self.call("japanfold.fold", {"model": "boltz2", "chains": {"A": UBQ, "B": UBQ[:40]}}, api)
        self.assertEqual((api.bodies[0]["params"]["recycling_steps"], api.bodies[0]["params"]["diffusion_samples"]), (10, 5))

    def test_passed_through_in_params(self):
        api = FakeApi("boltz2")
        self.call(
            "japanfold.fold",
            {"model": "boltz2", "chains": {"A": UBQ, "B": UBQ[:40]}, "diffusion_samples": 5, "recycling_steps": 10},
            api,
        )
        params = api.bodies[0]["params"]
        self.assertEqual((params["recycling_steps"], params["diffusion_samples"]), (10, 5))

    def test_capped_at_ten(self):
        api = FakeApi("boltz2")
        self.call("japanfold.fold", {"model": "boltz2", "sequence": UBQ, "recycling_steps": 99}, api)
        self.assertEqual(api.bodies[0]["params"]["recycling_steps"], 10)

    def test_bad_value_is_refused_before_submitting(self):
        api = FakeApi("boltz2")
        for bad in (0, -1, "many"):
            with self.assertRaises(StepError):
                self.call("japanfold.fold", {"model": "boltz2", "sequence": UBQ, "recycling_steps": bad}, api)
        self.assertEqual(api.calls, [])

    def test_declared_and_note_updated(self):
        tool = default_catalog().get("japanfold.fold")
        names = {p.name for p in tool.params}
        self.assertTrue({"diffusion_samples", "recycling_steps"} <= names)
        self.assertNotIn("no `recycling_steps` argument", tool.note)
        self.assertIn("recycling_steps", tool.note)


if __name__ == "__main__":
    unittest.main()
