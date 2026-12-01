"""Offline tests for the Nebius Scientific AI tools (tools/sciai.py, tools/sciai_base.py).

A fake provider replaces the MCP client and artifact downloads. Parsing is checked against
real results saved under tests/fixtures/sciai/ (trimmed copies of what the workspace returned
for ubiquitin and the VHH). ESMFold2 and AlphaFold 3 have no saved real result yet, so their
tests use a synthetic output set and say so.
"""

import io
import json
import sys
import tarfile
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter import sciai as sciai_client
from proteinrouter.flow.catalog import Catalog, Ctx, StepError, default_catalog
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.tools import sciai as tools
from proteinrouter.flow.tools import sciai_base as base

FIX = Path(__file__).parent / "fixtures" / "sciai"
UBQ = "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
VHH = (
    "QVQLVESGGGLVQAGGSLRLSCAASGRTFSSYAMGWFRQAPGKEREFVAAISWSGGSTYYADSVKGRFTISRDNAKNTVYLQ"
    "MNSLKPEDTAVYYCAADLRGGYSGSYYYTDYDYWGQGTQVTVSS"
)


def load_fixture(name: str) -> tuple[dict, dict[str, bytes], dict[str, str]]:
    d = FIX / name
    result = json.loads((d / "result.json").read_text())
    sem_file = d / "semantic.json"
    semantic = json.loads(sem_file.read_text()) if sem_file.is_file() else {}
    files = {f.name: f.read_bytes() for f in d.iterdir() if f.name not in ("result.json", "semantic.json")}
    return result, files, semantic


class FakeProvider:
    """Stands in for sciai.SciAI plus artifact downloads and submit_batch."""

    def __init__(self, result=None, files=None, semantic=None, states=("running", "succeeded"), native=False, op_id="op-test"):
        self.result = result or {}
        self.files = files or {}
        self.semantic = semantic or {}
        self.states = list(states)
        self.native = native
        self.op_id = op_id
        self.calls: list[tuple[str, dict]] = []
        self.batches: list[tuple] = []
        self.submit_response: dict | None = None
        self.artifacts: dict[str, bytes] = {}
        if not native and self.files:
            entries = []
            for name, data in self.files.items():
                self.artifacts[f"art-{name}"] = data
                entries.append({"name": name, "semantic_type": self.semantic.get(name, ""), "artifact": {"artifact_id": f"art-{name}"}})
            self.artifacts["manifest"] = json.dumps({"entries": entries}).encode()
            self.result = {**self.result, "output_manifest": {"artifact_id": "manifest"}}

    # the MCP client surface used by sciai_base
    def call(self, name, args=None):
        args = args or {}
        self.calls.append((name, args))
        if name == "get_operation":
            state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            if self.native:
                return {"model_id": "m", "operation": {"id": self.op_id, "status": state.upper()}}
            return {"operation_id": self.op_id, "id": self.op_id, "state": state, "status": state.upper()}
        if name == "get_operation_result":
            return self.result
        if name == "cancel_operation":
            return {"cancel_requested": True}
        if name.endswith("_native"):
            return self.submit_response or {"operation": {"id": self.op_id, "status": "QUEUED"}}
        raise AssertionError(f"unexpected provider call {name}")

    def submit_batch(self, client, model_id, operation, parameters, entries, **kw):
        self.batches.append((model_id, operation, parameters, entries))
        return self.submit_response or {"operation_id": self.op_id, "state": "queued"}

    def download(self, artifact_id, max_bytes=0):
        return self.artifacts[artifact_id]

    def names(self):
        return [n for n, _ in self.calls]


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)
        self.step_dir = self.run_dir / "steps" / "s"
        self.step_dir.mkdir(parents=True)
        self.logs: list[str] = []
        self.cancel = False

    def ctx(self) -> Ctx:
        return Ctx(self.run_dir, self.step_dir, self.run_dir, "run:s:0", log=self.logs.append, cancelled=lambda: self.cancel)

    def patched(self, fake: FakeProvider):
        stack = mock.patch.multiple(
            base, client=lambda: fake, download=fake.download,
        )
        sub = mock.patch.object(sciai_client, "submit_batch", fake.submit_batch)
        nap = mock.patch.object(base.time, "sleep", lambda s: None)
        for p in (stack, sub, nap):
            p.start()
            self.addCleanup(p.stop)
        return fake

    def run_tool(self, name: str, args: dict, fake: FakeProvider):
        self.patched(fake)
        tool = default_catalog().get(name)
        result = tool.handler(args, self.ctx())
        for fname, text in result.files.items():
            self.assertNotIn("/", fname)
            (self.step_dir / fname).write_text(text)
        return result

    def assertConvention(self, data: dict, *, structure: bool = True):
        self.assertIn("job_id", data)
        self.assertIn("provider_state", data)
        if structure:
            path = self.run_dir / data["structure_file"]
            self.assertTrue(path.is_file(), data["structure_file"])
            self.assertFalse(data["structure_file"].startswith("/"))
            self.assertIn(data["structure_format"], ("pdb", "mmcif"))
            self.assertEqual(data["structure_format"], tools._fmt(path.read_text()))
            for key in ("ptm", "iptm", "plddt"):
                self.assertIn(key, data)
                v = data[key]
                self.assertTrue(v is None or 0.0 <= v <= 1.0, f"{key}={v}")


class ParsingFromRealResults(Harness):
    def test_esm2(self):
        result, files, sem = load_fixture("esm2")
        fake = FakeProvider(result, files, sem)
        out = self.run_tool("sciai.esm2", {"sequences": [UBQ, VHH]}, fake)
        d = out.data
        self.assertConvention(d, structure=False)
        self.assertEqual(d["sequences"], [UBQ, VHH])
        self.assertEqual(len(d["scores"]), 2)
        self.assertAlmostEqual(d["scores"][0], -43.9633, places=3)
        self.assertAlmostEqual(d["mean_scores"][1], -1.1612, places=3)
        self.assertEqual(d["lengths"], [76, 126])
        self.assertTrue((self.run_dir / d["scores_file"]).is_file())
        # request recipe: tar with the FASTA under the manifest entry name `workload`
        model, op, params, entries = fake.batches[0]
        self.assertEqual((model, op), ("esm2-650m", "score-sequences"))
        self.assertEqual(entries[0][0], "workload")
        with tarfile.open(fileobj=io.BytesIO(entries[0][3])) as t:
            self.assertEqual(t.extractfile("seqs.fasta").read().decode(), f">s0\n{UBQ}\n>s1\n{VHH}\n")

    def test_esm2_missing_row_is_an_error(self):
        result, files, sem = load_fixture("esm2")
        with self.assertRaises(StepError) as cm:
            self.run_tool("sciai.esm2", {"sequences": [UBQ, VHH, "ACDEFGHIK"]}, FakeProvider(result, files, sem))
        self.assertIn("sequence 2", str(cm.exception))

    def test_chai1(self):
        result, files, sem = load_fixture("chai1")
        fake = FakeProvider(result, files, sem)
        out = self.run_tool("sciai.chai1", {"chains": {"A": UBQ}}, fake)
        d = out.data
        self.assertConvention(d)
        self.assertEqual(d["structure_format"], "mmcif")
        self.assertAlmostEqual(d["ptm"], 0.8905, places=3)
        self.assertIsNone(d["iptm"])  # single chain
        self.assertAlmostEqual(d["plddt"], 0.9088, places=3)  # mean of plddt.npy
        self.assertEqual(list(out.files), ["model_0.cif"])
        model, op, params, entries = fake.batches[0]
        self.assertEqual((model, op, entries[0][0]), ("chai1", "predict", "complex"))
        with tarfile.open(fileobj=io.BytesIO(entries[0][3])) as t:
            self.assertEqual(t.extractfile("input.fasta").read().decode(), f">protein|name=A\n{UBQ}\n")
        self.assertIs(params["use_msa_server"], False)

    def test_nanobodybuilder2(self):
        result, files, sem = load_fixture("nanobodybuilder2")
        fake = FakeProvider(result, files, sem)
        out = self.run_tool("sciai.nanobodybuilder2", {"sequence": VHH}, fake)
        d = out.data
        self.assertConvention(d)
        self.assertEqual(d["structure_format"], "pdb")
        self.assertEqual(d["modelled_sequence"], VHH)
        self.assertIsNone(d["plddt"])
        self.assertGreater(d["uncertainty_angstrom"], 0)
        self.assertEqual(fake.batches[0][3][0][0], "sequence")
        self.assertEqual(fake.batches[0][3][0][3], f">H\n{VHH}\n".encode())

    def test_protenix(self):
        result, files, sem = load_fixture("protenix")
        fake = FakeProvider(result, files, sem)
        out = self.run_tool("sciai.protenix", {"chains": {"A": UBQ}}, fake)
        d = out.data
        self.assertConvention(d)
        self.assertAlmostEqual(d["plddt"], 0.6551, places=3)  # reported 65.5, divided by 100
        self.assertAlmostEqual(d["ptm"], 0.6442, places=3)
        self.assertIsNone(d["iptm"])
        payload = json.loads(fake.batches[0][3][0][3])
        self.assertEqual(payload[0]["sequences"][0]["proteinChain"], {"count": 1, "sequence": UBQ})
        self.assertEqual(fake.batches[0][2]["msa_mode"], "none")

    def test_boltz2_native(self):
        result, _, _ = load_fixture("boltz2")
        fake = FakeProvider(result, native=True)
        out = self.run_tool("sciai.boltz2", {"chains": {"A": UBQ}}, fake)
        d = out.data
        self.assertConvention(d)
        self.assertAlmostEqual(d["ptm"], 0.9148, places=3)
        self.assertAlmostEqual(d["confidence"], 0.9291, places=3)
        self.assertTrue(0.5 < d["plddt"] <= 1.0)  # from the B-factor column
        self.assertEqual(d["structure_files"], [d["structure_file"]])
        name, args = fake.calls[0]
        self.assertEqual(name, "boltz2_predict_native")
        self.assertEqual(args["wait_seconds"], 0)
        self.assertTrue(args["idempotency_key"].startswith("jb-"))
        poly = args["polymers"][0]
        self.assertEqual(poly["msa"]["msa_search"]["a3m"]["alignment"], f">query\n{UBQ}\n")

    def test_boltz2_passes_supplied_msa(self):
        result, _, _ = load_fixture("boltz2")
        fake = FakeProvider(result, native=True)
        a3m = f">query\n{UBQ}\n>hit\n{UBQ}\n"
        self.run_tool("sciai.boltz2", {"chains": {"A": UBQ}, "msas": {"A": a3m}}, fake)
        self.assertEqual(fake.calls[0][1]["polymers"][0]["msa"]["msa_search"]["a3m"]["alignment"], a3m)

    def test_openfold3_native(self):
        result, _, _ = load_fixture("openfold3")
        fake = FakeProvider(result, native=True)
        out = self.run_tool("sciai.openfold3", {"chains": {"A": UBQ}}, fake)
        d = out.data
        self.assertConvention(d)
        self.assertAlmostEqual(d["plddt"], 0.7033, places=3)  # reported 70.33
        self.assertAlmostEqual(d["ptm"], 0.6065, places=3)
        args = fake.calls[0][1]
        self.assertRegex(args["request_id"], r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
        self.assertEqual(args["inputs"][0]["molecules"][0], {"type": "protein", "id": "A", "sequence": UBQ})

    def test_msa_search_native(self):
        result, _, _ = load_fixture("msa_search")
        fake = FakeProvider(result, native=True)
        out = self.run_tool("sciai.msa_search", {"sequence": UBQ}, fake)
        d = out.data
        self.assertConvention(d, structure=False)
        self.assertTrue(d["a3m"].startswith(">query\n"))
        self.assertEqual(d["depth"], d["a3m"].count(">"))
        self.assertEqual(d["database"], "pdb70_220313")
        self.assertEqual(out.files["msa.a3m"], d["a3m"])
        self.assertTrue((self.run_dir / d["a3m_file"]).is_file())
        self.assertEqual(fake.calls[0][1]["databases"], ["pdb70_220313"])


class SyntheticOutputs(Harness):
    """No real ESMFold2 or AlphaFold 3 result exists yet: these use a made-up but plausible output set."""

    CIF = (
        "data_x\nloop_\n_atom_site.group_PDB\n_atom_site.id\n_atom_site.label_atom_id\n_atom_site.B_iso_or_equiv\n"
        "ATOM 1 N 80.0\nATOM 2 CA 90.0\nATOM 3 CA 70.0\n#\n"
    )

    def test_esmfold2_generic(self):
        files = {"structure": self.CIF.encode(), "confidence": json.dumps({"plddt": 80.0, "ptm": 0.7}).encode()}
        sem = {"structure": "protein-structure-mmcif/v1", "confidence": "structure-confidence-json/v1"}
        fake = FakeProvider({"status": "succeeded"}, files, sem)
        out = self.run_tool("sciai.esmfold2", {"sequence": UBQ, "fast": True}, fake)
        self.assertConvention(out.data)
        self.assertEqual(out.data["model"], "esmfold2-fast")
        self.assertAlmostEqual(out.data["plddt"], 0.8)
        self.assertEqual(fake.batches[0][:2], ("esmfold2-fast", "predict-protein-structure"))
        self.assertEqual(fake.batches[0][3][0][0], "esmfold2-fast-input")

    def test_esmfold2_plddt_from_bfactor_when_json_lacks_it(self):
        fake = FakeProvider({"status": "succeeded"}, {"structure": self.CIF.encode()}, {"structure": "protein-structure-mmcif/v1"})
        out = self.run_tool("sciai.esmfold2", {"chains": {"A": UBQ}}, fake)
        self.assertAlmostEqual(out.data["plddt"], 0.8)  # mean of CA B-factors 90 and 70
        self.assertEqual(fake.batches[0][:2], ("esmfold2", "predict-structure"))

    def test_esmfold2_rejects_two_chains(self):
        with self.assertRaises(StepError):
            self.run_tool("sciai.esmfold2", {"chains": {"A": UBQ, "B": VHH}}, FakeProvider())

    def test_alphafold3_generic(self):
        files = {"model": self.CIF.encode(), "summary": json.dumps({"ptm": 0.5, "iptm": 0.4, "ranking_score": 0.9}).encode()}
        sem = {"model": "protein-structure-mmcif/v1", "summary": "structure-summary-json/v1"}
        fake = FakeProvider({"status": "succeeded"}, files, sem)
        out = self.run_tool("sciai.alphafold3", {"chains": {"A": UBQ, "B": VHH}}, fake)
        self.assertConvention(out.data)
        self.assertAlmostEqual(out.data["iptm"], 0.4)
        fold = json.loads(fake.batches[0][3][0][3])
        self.assertEqual([s["protein"]["id"] for s in fold["sequences"]], ["A", "B"])

    def test_no_structure_is_an_error(self):
        fake = FakeProvider({"status": "succeeded"}, {"misc": b"{}"}, {"misc": "misc-json/v1"})
        with self.assertRaises(StepError) as cm:
            self.run_tool("sciai.esmfold2", {"sequence": UBQ}, fake)
        self.assertIn("no structure", str(cm.exception))


class Failures(Harness):
    def test_error_object_in_result(self):
        fake = FakeProvider({"error": {"code": "bad_input", "message": "sequence rejected"}}, {"x": b"1"}, {})
        with self.assertRaises(StepError) as cm:
            self.run_tool("sciai.esm2", {"sequences": [UBQ]}, fake)
        self.assertIn("sequence rejected", str(cm.exception))

    def test_error_inside_native_payload(self):
        fake = FakeProvider({"operation": {"status": "SUCCEEDED"}, "result": {"error": "model crashed"}}, native=True)
        with self.assertRaises(StepError) as cm:
            self.run_tool("sciai.boltz2", {"chains": {"A": UBQ}}, fake)
        self.assertIn("model crashed", str(cm.exception))

    def test_upstream_failure_flag(self):
        fake = FakeProvider({"operation": {"status": "SUCCEEDED"}, "upstream_success": False, "result": {"detail": "422"}}, native=True)
        with self.assertRaises(StepError) as cm:
            self.run_tool("sciai.msa_search", {"sequence": UBQ}, fake)
        self.assertIn("failure", str(cm.exception))

    def test_provider_failure_reports_stage_reason(self):
        fake = FakeProvider(states=("running", "failed"))
        orig = fake.call

        def call(name, args=None):
            r = orig(name, args)
            if name == "get_operation" and r["state"] == "failed":
                r["graph"] = {"stages": [{"id": "fold", "status": "FAILED", "reason": "out of memory"}]}
            return r

        fake.call = call
        with self.assertRaises(StepError) as cm:
            self.run_tool("sciai.nanobodybuilder2", {"sequence": VHH}, fake)
        self.assertIn("failed", str(cm.exception))
        self.assertIn("out of memory", str(cm.exception))

    def test_native_failed_state(self):
        fake = FakeProvider(states=("running", "failed"), native=True)
        with self.assertRaises(StepError):
            self.run_tool("sciai.openfold3", {"chains": {"A": UBQ}}, fake)

    def test_submit_rejected(self):
        fake = FakeProvider()
        fake.submit_response = {"error": {"code": "not_granted", "message": "asset not granted"}}
        with self.assertRaises(StepError) as cm:
            self.run_tool("sciai.nanobodybuilder2", {"sequence": VHH}, fake)
        self.assertIn("submit rejected", str(cm.exception))

    def test_submit_without_operation_id(self):
        fake = FakeProvider()
        fake.submit_response = {"state": "queued"}
        with self.assertRaises(StepError) as cm:
            self.run_tool("sciai.nanobodybuilder2", {"sequence": VHH}, fake)
        self.assertIn("no operation id", str(cm.exception))

    def test_submit_client_error_becomes_step_error(self):
        self.patched(FakeProvider())
        with mock.patch.object(sciai_client, "submit_batch", side_effect=sciai_client.SciAIError("HTTP 502")):
            with self.assertRaises(StepError) as cm:
                default_catalog().get("sciai.esm2").handler({"sequences": [UBQ]}, self.ctx())
        self.assertIn("submit failed", str(cm.exception))

    def test_cancel_cancels_remote_job(self):
        fake = FakeProvider(states=("running",))
        self.cancel = True
        with self.assertRaises(StepError) as cm:
            self.run_tool("sciai.nanobodybuilder2", {"sequence": VHH}, fake)
        self.assertEqual(str(cm.exception), "cancelled")
        self.assertIn(("cancel_operation", {"operation_id": "op-test"}), fake.calls)

    def test_cancel_midway(self):
        fake = FakeProvider(states=("running",), native=True)
        self.patched(fake)
        polls = []
        orig = fake.call

        def call(name, args=None):
            if name == "get_operation":
                polls.append(1)
                if len(polls) == 3:
                    self.cancel = True
            return orig(name, args)

        fake.call = call
        with self.assertRaises(StepError) as cm:
            default_catalog().get("sciai.msa_search").handler({"sequence": UBQ}, self.ctx())
        self.assertEqual(str(cm.exception), "cancelled")
        self.assertEqual(len(polls), 3)
        self.assertIn("cancel_operation", fake.names())

    def test_timeout_cancels_and_raises(self):
        fake = FakeProvider(states=("running",))
        self.patched(fake)
        with self.assertRaises(StepError) as cm:
            base.wait_for(self.ctx(), "op-test", timeout_s=-1)
        self.assertIn("still running", str(cm.exception))
        self.assertIn("cancel_operation", fake.names())

    def test_poll_errors_are_retried_then_give_up(self):
        fake = FakeProvider()
        self.patched(fake)
        start = mock.Mock()
        fake.start = start

        def call(name, args=None):
            raise sciai_client.SciAIError("HTTP 500")

        fake.call = call
        with self.assertRaises(StepError) as cm:
            base.wait_for(self.ctx(), "op-test", timeout_s=3600)
        self.assertIn("unreachable", str(cm.exception))
        start.assert_called()  # tried to reopen the session

    def test_poll_error_then_success(self):
        fake = FakeProvider(states=("succeeded",))
        self.patched(fake)
        orig = fake.call
        n = []

        def call(name, args=None):
            n.append(1)
            if len(n) == 1:
                raise sciai_client.SciAIError("blip")
            return orig(name, args)

        fake.call = call
        op = base.wait_for(self.ctx(), "op-test", timeout_s=3600)
        self.assertEqual(base._state(op), "succeeded")

    def test_state_reads_native_and_batch_shapes(self):
        self.assertEqual(base._state({"state": "running"}), "running")
        self.assertEqual(base._state({"status": "SUCCEEDED"}), "succeeded")
        self.assertEqual(base._state({"operation": {"id": "op-1", "status": "SUCCEEDED"}}), "succeeded")
        self.assertEqual(base.op_id_of({"operation": {"id": "op-1"}}), "op-1")
        self.assertEqual(base.op_id_of({"operation_id": "op-2", "id": "op-2"}), "op-2")
        self.assertEqual(base._state(None), "")

    def test_download_error_never_contains_the_signed_url(self):
        secret = "https://storage.example/obj?X-Amz-Signature=SECRETSIG"

        class C:
            def call(self, name, args=None):
                return {"handle": {"url": secret, "headers": {}}}

        err = urllib.error.HTTPError(secret, 403, "Forbidden", {}, None)
        with mock.patch.object(base, "client", lambda: C()), mock.patch.object(base.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(StepError) as cm:
                base.download("art-1")
        self.assertNotIn("SECRETSIG", str(cm.exception))
        self.assertIn("403", str(cm.exception))

    def test_logs_carry_no_urls(self):
        result, files, sem = load_fixture("esm2")
        self.run_tool("sciai.esm2", {"sequences": [UBQ, VHH]}, FakeProvider(result, files, sem))
        self.assertTrue(self.logs)
        self.assertFalse([m for m in self.logs if "http" in m])


class Inputs(Harness):
    def test_bad_sequences(self):
        for name, args in [
            ("sciai.esm2", {"sequences": [UBQ, "MQIF1"]}),
            ("sciai.esm2", {"sequences": []}),
            ("sciai.esm2", {"sequences": ["A"] * 501}),
            ("sciai.chai1", {"chains": {"A": "HELLO WORLD"}}),
            ("sciai.chai1", {"chains": {}}),
            ("sciai.chai1", {"chains": ["A"]}),
            ("sciai.chai1", {"chains": {"A very long id": UBQ}}),
            ("sciai.protenix", {"chains": {chr(65 + i): UBQ for i in range(9)}}),
            ("sciai.nanobodybuilder2", {"sequence": "A" * 400}),
            ("sciai.msa_search", {"sequence": "MQI"}),
            ("sciai.boltz2", {"chains": {"A": UBQ}, "msas": {"B": ">q\nAA"}}),
            ("sciai.boltz2", {"chains": {"A": UBQ}, "msas": {"A": "not an alignment"}}),
            ("sciai.openfold3", {"chains": {"A": "MQIFX"}}),
        ]:
            with self.subTest(tool=name, args=str(args)[:50]):
                fake = self.patched(FakeProvider())
                with self.assertRaises(StepError):
                    default_catalog().get(name).handler(args, self.ctx())
                self.assertEqual(fake.calls, [])  # nothing was submitted

    def test_sequences_are_cleaned(self):
        self.assertEqual(tools._clean_seq(" mqif\nvk ", "s"), "MQIFVK")

    def test_unit_conversion(self):
        self.assertIsNone(tools._unit(None))
        self.assertIsNone(tools._unit(1.7))
        self.assertIsNone(tools._unit(True))
        self.assertEqual(tools._unit(65.5, percent=True), 0.655)
        self.assertEqual(tools._to_unit_auto(87.0), 0.87)
        self.assertEqual(tools._to_unit_auto(0.87), 0.87)

    def test_npy(self):
        import struct

        header = b"{'descr': '<f4', 'fortran_order': False, 'shape': (1, 3), }".ljust(118, b" ")
        data = b"\x93NUMPY\x01\x00" + struct.pack("<H", len(header)) + header + struct.pack("<3f", 0.5, 0.25, 1.0)
        self.assertEqual(tools._npy_floats(data), [0.5, 0.25, 1.0])
        with self.assertRaises(StepError):
            tools._npy_floats(b"nope")


class CatalogEntries(unittest.TestCase):
    def test_tools_are_registered_and_documented(self):
        cat = default_catalog()
        names = [n for n in cat.tools if n.startswith("sciai.") and cat.get(n).handler]
        for want in ("sciai.esm2", "sciai.chai1", "sciai.nanobodybuilder2", "sciai.protenix", "sciai.esmfold2",
                     "sciai.openfold3", "sciai.boltz2", "sciai.msa_search", "sciai.alphafold3"):
            self.assertIn(want, names)
        for n in names:
            t = cat.get(n)
            self.assertIn(t.status, ("ok", "untested"))
            self.assertTrue(t.summary and t.returns, n)
            self.assertEqual(len({p.name for p in t.params}), len(t.params), n)
            self.assertIn("job_id", t.returns, n)
            if t.status == "untested":
                self.assertTrue(t.note, f"{n} is untested and needs a note saying why")

    def test_boltz2_and_msa_match_the_nvidia_tools(self):
        cat = default_catalog()
        for ours, theirs in (("sciai.boltz2", "nvidia.boltz2"), ("sciai.msa_search", "nvidia.msa_search")):
            if cat.get(theirs) is None:
                self.skipTest(f"{theirs} not in catalog")
            self.assertTrue(set(cat.get(theirs).returns) <= set(cat.get(ours).returns), ours)
        a, b = cat.get("sciai.boltz2"), cat.get("nvidia.boltz2")
        self.assertTrue({"chains", "msas"} <= {p.name for p in a.params} & {p.name for p in b.params})


class ThroughTheEngine(Harness):
    """One spec through the real Executor with the fake provider, as a spec author would run it."""

    def test_esm2_then_reference(self):
        result, files, sem = load_fixture("esm2")
        fake = self.patched(FakeProvider(result, files, sem))
        cat = default_catalog()
        sub = Catalog([t for t in cat.tools.values() if t.name == "sciai.esm2"])
        store = RunStore(self.tmp.name + "/runs", sub, 5.0)
        spec = {
            "spec_version": "0.1", "name": "t", "inputs": {"seqs": {"type": "list", "default": [UBQ, VHH]}},
            "steps": [{"id": "score", "tool": "sciai.esm2", "args": {"sequences": "${inputs.seqs}"}}],
        }
        run_id, _ = store.create(spec, None)
        final = Executor(store).execute(run_id)
        self.assertEqual(final["status"], "succeeded", final)
        out = store.step_output(run_id, "score")
        self.assertEqual(len(out["scores"]), 2)
        self.assertTrue(store.file(run_id, "steps/score/scores.csv").is_file())


if __name__ == "__main__":
    unittest.main()
