"""Every Boltz-2 lane uses the same strong defaults as nvidia.boltz2 (diffusion_samples 5, recycling_steps 10).

Reason (owner decision 2026-11-28): the old 1/3 failed to recognise the known binder ALB8 (ipTM 0.252 vs 0.625), and a
router that fails over between lanes must not silently return weaker science. Offline only: every provider is faked.

Lanes without such a parameter are pinned too, so nobody adds one half-way:
- inxbio.boltz2 has `diffusion_samples` (default 5) but no `recycling_steps` (nothing in the held InXBio tool schema documents one).
- rowan.cofold keeps `num_samples` default 1 (outside this change; Rowan bills credits and has no recycling argument).
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from proteinrouter import nvidia_nim  # noqa: E402
from proteinrouter.flow.catalog import StepError, default_catalog  # noqa: E402
from test_flow_inxbio import UBQ as INX_UBQ  # noqa: E402
from test_flow_inxbio import Boltz2Test as InxBoltz2Base  # noqa: E402
from test_flow_japanfold import UBQ, Base as JapanFoldBase, FakeApi  # noqa: E402
from test_flow_sciai import Harness as SciaiBase, FakeProvider, load_fixture  # noqa: E402


def tool(name):
    return default_catalog().get(name)


class SciaiBoltz2Test(SciaiBase):
    def sent(self, **extra):
        result, _, _ = load_fixture("boltz2")
        fake = FakeProvider(result, native=True)
        self.run_tool("sciai.boltz2", {"chains": {"A": UBQ}, **extra}, fake)
        return fake.calls[0][1]

    def test_omitted_args_send_5_and_10(self):
        args = self.sent()
        self.assertEqual((args["diffusion_samples"], args["recycling_steps"], args["sampling_steps"]), (5, 10, 50))

    def test_explicit_values_win_including_old_defaults(self):
        args = self.sent(diffusion_samples=1, recycling_steps=3)
        self.assertEqual((args["diffusion_samples"], args["recycling_steps"]), (1, 3))

    def test_declared_defaults(self):
        t = tool("sciai.boltz2")
        self.assertEqual((t.param("diffusion_samples").default, t.param("recycling_steps").default), (5, 10))
        self.assertIn("diffusion_samples 5", t.note)
        self.assertIn("recycling_steps 10", t.note)


class JapanFoldBoltz2Test(JapanFoldBase):
    def params(self, model, **extra):
        api = FakeApi(model)
        self.call("japanfold.fold", {"model": model, "chains": {"A": UBQ, "B": UBQ[:40]}, **extra}, api)
        return api.bodies[0]["params"]

    def test_boltz2_omitted_args_send_5_and_10(self):
        params = self.params("boltz2")
        self.assertEqual((params["diffusion_samples"], params["recycling_steps"]), (5, 10))

    def test_boltz2_explicit_values_win(self):
        params = self.params("boltz2", diffusion_samples=1, recycling_steps=3)
        self.assertEqual((params["diffusion_samples"], params["recycling_steps"]), (1, 3))

    def test_esmfold2_request_is_unchanged(self):
        params = self.params("esmfold2")
        self.assertEqual(params["diffusion_samples"], 1)
        self.assertNotIn("recycling_steps", params)

    def test_declared_params_are_optional_and_say_what_unset_means(self):
        t = tool("japanfold.fold")
        for name in ("diffusion_samples", "recycling_steps"):
            p = t.param(name)
            self.assertIsNone(p.default)  # resolved per model in the handler, so esmfold2 is not bumped
            self.assertIn("5 for boltz2" if name == "diffusion_samples" else "10 for boltz2", p.description)


class InxbioBoltz2Test(InxBoltz2Base):
    def sent_inputs(self, **extra):
        api = self.api()
        self.call("inxbio.boltz2", {"chains": {"A": INX_UBQ}, **extra}, api)
        return dict(api.tool_calls)["run_tool"]["inputs"]

    def test_omitted_sends_5_samples(self):
        self.assertEqual(self.sent_inputs()["diffusion_samples"], 5)

    def test_explicit_value_wins_and_is_capped(self):
        self.assertEqual(self.sent_inputs(diffusion_samples=1)["diffusion_samples"], 1)
        self.assertEqual(self.sent_inputs(diffusion_samples=99)["diffusion_samples"], 5)

    def test_bad_value_is_refused_before_submitting(self):
        api = self.api()
        for bad in (0, "many"):
            with self.assertRaises(StepError):
                self.call("inxbio.boltz2", {"chains": {"A": INX_UBQ}, "diffusion_samples": bad}, api)
        self.assertEqual(api.tool_calls, [])

    def test_declared_and_no_recycling_argument(self):
        t = tool("inxbio.boltz2")
        self.assertEqual(t.param("diffusion_samples").default, 5)
        self.assertNotIn("recycling_steps", {p.name for p in t.params})
        self.assertIn("no recycling_steps argument", t.note)


class NvidiaNimHelperTest(unittest.TestCase):
    def test_helper_defaults_match_the_tool(self):
        sent = []
        with mock.patch.object(nvidia_nim, "post", lambda path, body, **kw: sent.append(body) or {}):
            nvidia_nim.boltz2_predict({"A": "MKT"})
        self.assertEqual((sent[0]["diffusion_samples"], sent[0]["recycling_steps"], sent[0]["sampling_steps"]), (5, 10, 50))


class OutOfScopeLanesStayPinned(unittest.TestCase):
    def test_rowan_cofold_unchanged(self):
        self.assertEqual(tool("rowan.cofold").param("num_samples").default, 1)

    def test_nvidia_is_the_reference(self):
        t = tool("nvidia.boltz2")
        self.assertEqual((t.param("diffusion_samples").default, t.param("recycling_steps").default), (5, 10))


if __name__ == "__main__":
    unittest.main()
