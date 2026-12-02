"""Offline tests for the Nebius design tools (src/proteinrouter/flow/tools/sciai_design.py).

No network: the Nebius client is a fake. Result fixtures in tests/fixtures/sciai_design/
are small real outputs from 27 Nov (ProteinMPNN native, AntiFold, ESM-IF1, RFdiffusion).
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter import sciai
from proteinrouter.flow.catalog import Ctx, StepError, default_catalog
from proteinrouter.flow.tools import sciai_base as base
from proteinrouter.flow.tools import sciai_design as design

FIX = Path(__file__).parent / "fixtures" / "sciai_design"
REPO = Path(__file__).resolve().parents[1]


def fx(name: str) -> str:
    return (FIX / name).read_text()


def make_ctx(tmp: str, cancelled=lambda: False) -> Ctx:
    run_dir = Path(tmp)
    step_dir = run_dir / "steps" / "s"
    step_dir.mkdir(parents=True, exist_ok=True)
    logs: list[str] = []
    ctx = Ctx(run_dir=run_dir, step_dir=step_dir, repo=REPO, idempotency_key="k", log=logs.append, cancelled=cancelled)
    ctx.logs = logs  # type: ignore[attr-defined]
    return ctx


def outputs(files: dict[str, str] | None = None, result: dict | None = None, state: str = "succeeded") -> base.Outputs:
    return base.Outputs(
        op={"operation_id": "op-test", "state": state},
        result=result or {},
        files={k: v.encode() for k, v in (files or {}).items()},
    )


class ParseHelpersTest(unittest.TestCase):
    def test_fasta_joins_wrapped_lines(self):
        records = design.fasta_records(fx("antifold.fasta"))
        self.assertEqual(len(records), 3)
        self.assertTrue(records[1][1].startswith("EVQLVESGGGLVQPGNSLRL"))
        self.assertTrue(records[1][1].endswith("TLVTVSS"))
        self.assertNotIn("\n", records[1][1])

    def test_header_numbers(self):
        nums = design.header_numbers("seq1 T=0.20, sample=1, score=0.5133, global_score=0.4912, seq_recovery=0.9304, mutations=H:S36N")
        self.assertEqual((nums["score"], nums["global_score"], nums["seq_recovery"]), (0.5133, 0.4912, 0.9304))


class ProteinMPNNTest(unittest.TestCase):
    def run_tool(self, args, payload, ctx):
        out = base.Outputs(op={"operation_id": "op-mpnn", "state": "succeeded"}, result={"result": {"artifact": {"artifact_id": "a1"}}})
        seen = {}

        def fake_native(c, tool, call, timeout_s=0):
            seen.update(tool=tool, call=call)
            return out

        with mock.patch.object(base, "run_native", fake_native), mock.patch.object(base, "download", lambda aid: json.dumps(payload).encode()):
            result = design._proteinmpnn(args, ctx)
        return result, seen

    def test_success_matches_nvidia_field_names(self):
        payload = json.loads(fx("proteinmpnn_native.json"))
        with tempfile.TemporaryDirectory() as tmp:
            result, seen = self.run_tool({"structure": "pdb:8Z8V", "chain": "B", "num_sequences": 2}, payload, make_ctx(tmp))
        d = result.data
        self.assertEqual(seen["tool"], "infer_proteinmpnn_native")
        self.assertEqual(seen["call"]["input_pdb_chains"], ["B"])
        self.assertEqual(seen["call"]["num_seq_per_target"], 2)
        self.assertEqual(len(d["sequences"]), 2)
        self.assertEqual(len(d["scores"]), 2)
        self.assertEqual(d["count"], 2)
        self.assertTrue(d["native"].startswith("EVQLVESGGG"))
        self.assertAlmostEqual(d["scores"][0], 0.7622786, places=5)
        self.assertEqual(d["job_id"], "op-mpnn")
        self.assertEqual(d["provider_state"], "succeeded")
        self.assertIn("designs.fasta", result.files)
        for key in ("sequences", "scores", "count", "native"):  # fields of nvidia.proteinmpnn
            self.assertIn(key, d)

    def test_inline_result_body(self):
        """Small native results come inline in get_operation_result, large ones as an artifact."""
        payload = json.loads(fx("proteinmpnn_native.json"))
        out = base.Outputs(op={"operation_id": "op-mpnn"}, result={"operation": {"status": "SUCCEEDED"}, "result": payload})
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(base, "run_native", lambda *a, **k: out), mock.patch.object(
            base, "download", side_effect=AssertionError("should not download")
        ):
            result = design._proteinmpnn({"structure": "pdb:8Z8V", "chain": "B"}, make_ctx(tmp))
        self.assertEqual(result.data["count"], 2)
        self.assertEqual(result.data["provider_state"], "succeeded")

    def test_no_designs_is_a_step_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(StepError, "no designed sequences"):
                self.run_tool({"structure": "pdb:8Z8V", "chain": "B"}, {"mfasta": ">input\nAAAA\n", "scores": []}, make_ctx(tmp))

    def test_bad_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(StepError, "num_sequences"):
                design._proteinmpnn({"structure": "pdb:8Z8V", "num_sequences": 999}, make_ctx(tmp))
            with self.assertRaises(StepError):
                design._proteinmpnn({"structure": "pdb:8Z8V", "chain": "Z"}, make_ctx(tmp))


class InverseFoldTest(unittest.TestCase):
    def run_tool(self, fn, args, files):
        seen = {}

        def fake_batch(ctx, model, operation, params, entries, timeout_s=0):
            seen.update(model=model, operation=operation, params=params, entries=entries)
            return outputs(files)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(base, "run_batch", fake_batch):
            return fn(args, make_ctx(tmp)), seen

    def test_antifold_success(self):
        files = {"native-00000": fx("antifold_log_probs.csv"), "native-00001": fx("antifold.fasta"), "native-00003": "log"}
        result, seen = self.run_tool(
            design._antifold, {"structure": "pdb:8Z8V", "nanobody_chain": "B", "antigen_chain": "A", "num_sequences": 2}, files
        )
        d = result.data
        self.assertEqual(seen["model"], "antifold")
        self.assertEqual(seen["operation"], "inverse-fold")
        self.assertEqual(seen["params"]["nanobody_chain"], "B")
        self.assertEqual(seen["params"]["antigen_chain"], "A")
        self.assertTrue(seen["params"]["nanobody_mode"])
        self.assertEqual(seen["entries"][0][0], "workload")
        self.assertEqual(d["count"], 2)
        self.assertEqual(d["scores"], [0.5133, 0.4942])
        self.assertEqual(len(d["sequences"]), len(d["scores"]))
        self.assertEqual(d["seq_recovery"], [0.9304, 0.9217])
        self.assertIn("H:S36N", d["mutations"][0])
        self.assertTrue(d["native"].startswith("EVQL"))
        self.assertIn("log_probs.csv", result.files)
        self.assertTrue(d["log_probs_file"].endswith("log_probs.csv"))

    def test_esm_if1_uses_its_model_id(self):
        result, seen = self.run_tool(
            design._esm_if1,
            {"structure": "pdb:8Z8V", "nanobody_chain": "B", "antigen_chain": "A"},
            {"native-00001": fx("esm_if1.fasta")},
        )
        self.assertEqual(seen["model"], "esm-if1")
        self.assertEqual(result.data["count"], 2)
        self.assertEqual(result.data["scores"], [0.5690, 0.5975])

    def test_missing_chain_and_both_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp)
            with self.assertRaisesRegex(StepError, "not in the structure"):
                design._antifold({"structure": "pdb:8Z8V", "nanobody_chain": "Q"}, ctx)
            with self.assertRaisesRegex(StepError, "nanobody_chain"):
                design._antifold({"structure": "pdb:8Z8V"}, ctx)
            with self.assertRaisesRegex(StepError, "not both"):
                design._antifold({"structure": "pdb:8Z8V", "nanobody_chain": "B", "heavy_chain": "A"}, ctx)
            with self.assertRaisesRegex(StepError, "regions"):
                design._antifold({"structure": "pdb:8Z8V", "nanobody_chain": "B", "regions": "rm -rf"}, ctx)

    def test_no_fasta_in_output(self):
        with self.assertRaisesRegex(StepError, "no FASTA"):
            self.run_tool(design._antifold, {"structure": "pdb:8Z8V", "nanobody_chain": "B"}, {"native-00003": "log only"})


class RFdiffusionTest(unittest.TestCase):
    def files(self):
        return {
            "design-000-result": fx("rfdiffusion_design_000_result.json"),
            "design-000-structure": fx("rfdiffusion_design_000.pdb"),
        }

    def run_tool(self, args):
        seen = {}

        def fake_batch(ctx, model, operation, params, entries, timeout_s=0):
            seen.update(operation=operation, params=params, entries=entries)
            return outputs(self.files())

        fake_upload = mock.Mock(return_value={"artifact_id": "11111111-1111-5111-8111-111111111111"})
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(base, "run_batch", fake_batch), mock.patch.object(
            base.sciai, "upload", fake_upload
        ), mock.patch.object(base, "client", lambda: object()):
            result = design._rfdiffusion(args, make_ctx(tmp))
        return result, seen

    def test_unconditional(self):
        result, seen = self.run_tool({"contigs": "50-50", "diffuser_T": 20})
        d = result.data
        self.assertEqual(seen["operation"], "design-backbone")
        self.assertEqual(seen["entries"][0][0], "design_constraint")
        self.assertNotIn("hotspot_residues", seen["params"])
        self.assertEqual(d["structure_format"], "pdb")
        self.assertTrue(d["structure_file"].endswith("design_0.pdb"))
        self.assertEqual(d["n_designs"], 1)
        self.assertEqual(d["residue_count"], 50)
        self.assertEqual(d["chains"], ["A"])
        self.assertEqual(d["job_id"], "op-test")
        self.assertIn("design_0.pdb", result.files)

    def test_target_binder(self):
        result, seen = self.run_tool({"contigs": "B1-115/0 60-60", "structure": "pdb:8Z8V", "chain": "B", "hotspots": ["B30", "B50"]})
        self.assertEqual(seen["operation"], "scaffold-motif")
        self.assertEqual(seen["params"]["hotspot_residues"], ["B30", "B50"])
        self.assertEqual(seen["params"]["input_pdb_artifact_id"], "11111111-1111-5111-8111-111111111111")
        self.assertEqual(seen["entries"][0][0], "target_structure")
        self.assertEqual(seen["params"]["contigs"], ["B1-115/0 60-60"])

    def test_bad_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp)
            with self.assertRaisesRegex(StepError, "hotspots"):
                design._rfdiffusion({"contigs": "B1-115/0 60-60", "structure": "pdb:8Z8V", "chain": "B"}, ctx)
            with self.assertRaisesRegex(StepError, "only make sense"):
                design._rfdiffusion({"contigs": "50-50", "hotspots": ["B30"]}, ctx)
            with self.assertRaisesRegex(StepError, "contigs"):
                design._rfdiffusion({"contigs": "50-50; rm"}, ctx)
            with self.assertRaisesRegex(StepError, "hotspot"):
                design._rfdiffusion({"contigs": "A1-5/0 20-20", "structure": "pdb:8Z8V", "hotspots": ["x"]}, ctx)


class GenericDesignParseTest(unittest.TestCase):
    def test_structure_and_sequences_by_content(self):
        cif = "data_x\nloop_\n_atom_site.id\n1\n"
        out = outputs({"native-0": cif, "native-1": '{"designs": [{"sequence": "MKTAYIAKQRQISFVKSHFSRQ"}]}', "native-2": ">b\nMKTAYIAKQRQ\n"})
        with tempfile.TemporaryDirectory() as tmp:
            result = design._parse_generic_designs(out, make_ctx(tmp))
        self.assertEqual(result.data["structure_format"], "mmcif")
        self.assertEqual(result.data["n_designs"], 1)
        self.assertEqual(len(result.data["sequences"]), 2)

    def test_nothing_parseable(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(StepError, "nothing we can parse"):
            design._parse_generic_designs(outputs({"x": "hello"}), make_ctx(tmp))


class MosaicArgsTest(unittest.TestCase):
    def test_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(tmp)
            with self.assertRaisesRegex(StepError, "hotspots"):
                design._mosaic({"target_sequence": "MQIFVKTLTG", "hotspots": []}, ctx)
            with self.assertRaisesRegex(StepError, "hotspot must be between"):
                design._mosaic({"target_sequence": "MQIFVKTLTG", "hotspots": [99]}, ctx)
            with self.assertRaisesRegex(StepError, "amino-acid"):
                design._mosaic({"target_sequence": "MQIFVKTLTGZ", "hotspots": [2]}, ctx)

    def test_submits_fasta_and_sorted_hotspots(self):
        seen = {}

        def fake_batch(ctx, model, operation, params, entries, timeout_s=0):
            seen.update(params=params, entries=entries)
            return outputs({"d": ">b\nMKTAYIAKQRQ\n"})

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(base, "run_batch", fake_batch):
            result = design._mosaic({"target_sequence": ">t\nMQIFVKTLTG", "hotspots": [8, 3, 8]}, make_ctx(tmp))
        self.assertEqual(seen["params"]["hotspots"], [3, 8])
        self.assertEqual(seen["entries"][0][3], b">t\nMQIFVKTLTG\n")
        self.assertEqual(result.data["sequences"], ["MKTAYIAKQRQ"])


class Rfd4Test(unittest.TestCase):
    def test_unconditional_monomer_submits_glycine_cif(self):
        seen = {}

        def fake_batch(ctx, model, operation, params, entries, timeout_s=0):
            seen.update(model=model, params=params, entries=entries)
            return outputs({"d": ">b\nMKTAYIAKQRQ\n"})

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(base, "run_batch", fake_batch):
            design._rfd4({"length": 30}, make_ctx(tmp))
        self.assertEqual(seen["model"], "rfd4-proteina")
        self.assertEqual(seen["params"]["nsteps"], 60)
        self.assertIn(b"_atom_site", seen["entries"][0][3])


class CatalogTest(unittest.TestCase):
    """Generic inputs only in tests (docs/flow-conventions.md)."""

    def test_blocked_tools_say_why(self):
        cat = default_catalog()
        for name in ("sciai.bindcraft", "sciai.pyrosetta_interface", "sciai.boltzgen", "sciai.proteina_complexa", "sciai.openfold2"):
            tool = cat.get(name)
            self.assertEqual(tool.status, "blocked", name)
            self.assertTrue(tool.note, name)

    def test_every_returned_name_follows_conventions(self):
        cat = default_catalog()
        for name in ("sciai.proteinmpnn", "sciai.antifold", "sciai.esm_if1"):
            returns = cat.get(name).returns
            self.assertIn("sequences", returns)
            self.assertIn("scores", returns)
            self.assertIn("job_id", returns)
        self.assertIn("structure_file", cat.get("sciai.rfdiffusion").returns)


class PlumbingTest(unittest.TestCase):
    """A fake Nebius client through the real sciai_base: failure paths every tool inherits."""

    class Fake:
        def __init__(self, op: dict, result: dict):
            self.op, self.result, self.calls = op, result, []

        def call(self, name, args=None):
            self.calls.append(name)
            if name == "get_operation":
                return self.op
            if name == "get_operation_result":
                return self.result
            if name == "cancel_operation":
                return {"status": "CANCELLED"}
            raise AssertionError(name)

    def setUp(self):
        self.patches = []

    def tearDown(self):
        for p in self.patches:
            p.stop()
        base._client = None

    def install(self, op, result, submit=None):
        fake = self.Fake(op, result)
        base._client = fake
        for target, value in (
            (base.sciai, "submit_batch"),
        ):
            p = mock.patch.object(target, value, submit or (lambda *a, **k: {"operation_id": "op-test"}))
            p.start()
            self.patches.append(p)
        return fake

    def call_antifold(self, ctx):
        return design._antifold({"structure": "pdb:8Z8V", "nanobody_chain": "B"}, ctx)

    def test_error_object_inside_result(self):
        self.install({"operation_id": "op-test", "state": "succeeded"}, {"error": {"code": "REQUEST_REJECTED", "message": "nope"}})
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(StepError, "carries an error"):
            self.call_antifold(make_ctx(tmp))

    def test_provider_failure(self):
        self.install({"operation_id": "op-test", "state": "failed", "reason": "stage configure failed"}, {})
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(StepError, "failed: stage configure failed"):
            self.call_antifold(make_ctx(tmp))

    def test_submit_rejected(self):
        self.install({}, {}, submit=lambda *a, **k: {"error": {"code": "SCIENTIFIC_STAGE_ADMISSION_BLOCKED", "message": "asset not granted"}})
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(StepError, "submit rejected"):
            self.call_antifold(make_ctx(tmp))

    def test_cancel_cancels_the_remote_operation(self):
        fake = self.install({"operation_id": "op-test", "state": "running"}, {})
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(StepError, "cancelled"):
            self.call_antifold(make_ctx(tmp, cancelled=lambda: True))
        self.assertIn("cancel_operation", fake.calls)


if __name__ == "__main__":
    unittest.main()
