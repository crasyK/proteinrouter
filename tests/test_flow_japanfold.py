"""Offline tests for the JapanFold flow tools: a fake HTTP layer replays small real results.

Fixtures under tests/fixtures/japanfold/ are trimmed copies of the job, results and usage
JSON that the API returned for generic targets (ubiquitin, PD-L1 5O45) on 2026-11-27.
"""

import io
import json
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow import catalog as cat
from proteinrouter.flow.catalog import Ctx, StepError, default_catalog
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.tools import japanfold as jf

FIX = Path(__file__).parent / "fixtures" / "japanfold"
TINY_CIF = (FIX / "tiny.cif").read_text()
UBQ = "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"


def fixture(name):
    return json.loads((FIX / f"{name}.json").read_text())


def npz(dim=4):
    def npy(values):
        header = "{'descr': '<f4', 'fortran_order': False, 'shape': (%d,), }" % len(values)
        header += " " * (62 - len(header)) + "\n"
        return b"\x93NUMPY\x01\x00" + struct.pack("<H", len(header)) + header.encode() + struct.pack(f"<{len(values)}f", *values)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("pooled.npy", npy([0.5, -1.0, 2.0, 0.25][:dim]))
    return buf.getvalue()


class FakeApi:
    """Stands in for jf._http. Scripts the submit answers and the job's states."""

    def __init__(self, name, *, submit=(), states=("running",), final=None, cancel_after=None):
        self.fix = fixture(name)
        self.submit_answers = list(submit)  # (status, headers, body) tuples served before success
        self.states = list(states)
        self.final = final or self.fix["job"]
        self.calls = []
        self.bodies = []
        self.keys = []
        self.cancelled_jobs = []

    def __call__(self, method, path, body=None, headers=None):
        self.calls.append((method, path))
        if method == "POST" and path == "/v1/jobs":
            self.bodies.append(body)
            self.keys.append((headers or {}).get("Idempotency-Key"))
            if self.submit_answers:
                return self.submit_answers.pop(0)
            return 202, {}, json.dumps({"id": "job1", "status": "queued"}).encode()
        if method == "POST" and path.endswith("/cancel"):
            self.cancelled_jobs.append(path)
            return 200, {}, b'{"canceled": true}'
        if path.startswith("/v1/jobs/job1?wait="):
            state = self.states.pop(0) if self.states else None
            doc = {"id": "job1", "status": state} if state else dict(self.final, id="job1")
            return 200, {}, json.dumps(doc).encode()
        if path == "/v1/jobs/job1/results":
            return 200, {}, json.dumps(self.fix["results"]).encode()
        if path == "/v1/jobs/job1/usage":
            return 200, {}, json.dumps(self.fix["usage"]).encode()
        if path.startswith("/v1/jobs/job1/artifacts/"):
            return 200, {}, npz() if path.endswith(".npz") else TINY_CIF.encode()
        return 404, {}, b'{"detail":"no such route"}'


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.tmp.name)
        self.logs = []
        self.cancel = False
        patcher = mock.patch.object(jf.time, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def ctx(self, cancelled=None):
        return Ctx(
            run_dir=self.run_dir,
            step_dir=self.run_dir / "steps" / "a",
            repo=cat.REPO,
            idempotency_key="r-1:a",
            log=self.logs.append,
            cancelled=cancelled or (lambda: self.cancel),
        )

    def call(self, tool, args, api):
        with mock.patch.object(jf, "_http", api):
            return default_catalog().get(tool).handler(args, self.ctx())


class FoldTest(Base):
    def test_esmfold2_single_chain(self):
        api = FakeApi("esmfold2")
        res = self.call("japanfold.fold", {"model": "esmfold2", "sequence": UBQ}, api)
        d = res.data
        self.assertEqual(d["structure_file"], "steps/a/model_0.cif")
        self.assertEqual(d["structure_format"], "mmcif")
        self.assertEqual((d["ptm"], d["plddt"]), (0.7488, 0.8056))
        self.assertIsNone(d["iptm"])  # single chain: null, never 0
        self.assertIsNone(d["confidence"])
        self.assertEqual((d["job_id"], d["provider_state"]), ("job1", "succeeded"))
        self.assertEqual(d["billed_usd"], 0.0026)
        self.assertEqual(res.files["model_0.cif"], TINY_CIF)
        body = api.bodies[0]
        self.assertEqual((body["model"], body["input"]), ("esmfold2", UBQ))
        self.assertTrue(any("submitted JapanFold job job1" in m for m in self.logs))

    def test_boltz2_complex(self):
        api = FakeApi("boltz2")
        res = self.call("japanfold.fold", {"model": "boltz2", "chains": {"A": UBQ, "B": UBQ[:40]}}, api)
        d = res.data
        self.assertEqual((d["iptm"], d["ptm"], d["plddt"], d["confidence"]), (0.2701, 0.7, 0.8588, 0.7411))
        self.assertEqual(d["n_chains"], 2)
        self.assertIn("pair_chains_iptm", d)
        self.assertIn("sequences:\n  - protein: {id: A, sequence: " + UBQ + "}\n  - protein: {id: B,", api.bodies[0]["input"])

    def test_percent_scale_is_divided(self):
        self.assertEqual(jf._unit(83.5), 0.835)
        self.assertEqual(jf._unit(0.5), 0.5)
        self.assertIsNone(jf._unit(None))
        self.assertIsNone(jf._unit("nan"))

    def test_input_validation_is_free(self):
        api = FakeApi("esmfold2")
        for args in ({}, {"sequence": UBQ, "chains": {"A": UBQ}}, {"sequence": "MK1"}, {"chains": {"toolongid": UBQ}}):
            with self.assertRaises(StepError):
                self.call("japanfold.fold", args, api)
        self.assertEqual(api.calls, [])

    def test_idempotency_key_is_stable_per_call(self):
        a, b = FakeApi("esmfold2"), FakeApi("esmfold2")
        self.call("japanfold.fold", {"sequence": UBQ}, a)
        self.call("japanfold.fold", {"sequence": UBQ}, b)
        self.call("japanfold.fold", {"sequence": UBQ[:30]}, c := FakeApi("esmfold2"))
        self.assertEqual(a.keys, b.keys)
        self.assertNotEqual(a.keys, c.keys)


def served_npz_payload(blob):
    """The array inside an npz as FakeApi serves it (the zip bytes carry a timestamp, so compare the member, not the archive)."""
    return zipfile.ZipFile(io.BytesIO(blob)).read("pooled.npy")


class FoldPaeTest(Base):
    """japanfold.fold write_pae: the Boltz-2 PAE matrix comes back as the binary artifact pae.npz."""

    def fold(self, api, **extra):
        args = {"model": "boltz2", "chains": {"A": UBQ, "B": UBQ[:40]}, **extra}
        return self.call("japanfold.fold", args, api)

    def test_write_pae_sends_param_and_returns_the_bytes(self):
        api = FakeApi("boltz2_pae")
        res = self.fold(api, write_pae=True)
        self.assertIs(api.bodies[0]["params"]["write_pae"], True)
        self.assertIsInstance(res.files["pae.npz"], bytes)
        self.assertEqual(res.files["pae.npz"][:2], b"PK")
        self.assertEqual(served_npz_payload(res.files["pae.npz"]), served_npz_payload(npz()))
        self.assertEqual(res.data["pae_file"], "steps/a/pae.npz")
        self.assertEqual(res.data["n_structures"], 1)  # the PAE file is not counted as a model
        self.assertIn("model_0.cif", res.files)
        self.assertIn(("GET", "/v1/jobs/job1/artifacts/cap-boltz2_pae.npz"), api.calls)

    def test_no_param_and_null_pae_file_when_not_requested(self):
        for extra in ({}, {"write_pae": False}):
            api = FakeApi("boltz2")
            res = self.fold(api, **extra)
            self.assertNotIn("write_pae", api.bodies[0]["params"])
            self.assertIsNone(res.data["pae_file"])
            self.assertNotIn("pae.npz", res.files)

    def test_missing_pae_artifact_names_the_returned_types(self):
        with self.assertRaises(StepError) as cm:
            self.fold(FakeApi("boltz2"), write_pae=True)
        msg = str(cm.exception)
        self.assertIn("no PAE artifact", msg)
        self.assertIn("structure", msg)
        self.assertIn("confidence", msg)

    def test_esmfold2_with_write_pae_is_refused_before_any_call(self):
        api = FakeApi("esmfold2")
        with self.assertRaisesRegex(StepError, "write_pae needs model boltz2"):
            self.call("japanfold.fold", {"model": "esmfold2", "sequence": UBQ, "write_pae": True}, api)
        self.assertEqual(api.calls, [])

    def test_pae_list_fallback_and_model_0_preference(self):
        api = FakeApi("boltz2")
        api.fix["results"]["pae"] = [{"path": "cap_pae_model_1.npz"}, {"path": "x.npz", "native_path": "pae_model_0.npz"}]
        res = self.fold(api, write_pae=True)
        self.assertEqual(served_npz_payload(res.files["pae.npz"]), served_npz_payload(npz()))
        self.assertIn(("GET", "/v1/jobs/job1/artifacts/x.npz"), api.calls)
        self.assertNotIn(("GET", "/v1/jobs/job1/artifacts/cap_pae_model_1.npz"), api.calls)

    def test_pae_matrix_saved_by_the_fold_tool_scores_in_local_ipsae(self):
        from proteinrouter.flow.tools import local_ipsae as ip
        from test_flow_local_ipsae import cif, line_complex, npy
        from test_flow_local_ipsae import npz as pae_npz

        na, nb = 7, 5  # target A, binder B; the PAE rows follow the submission order A then B
        n = na + nb
        pae = [[1.0 if (i < na) == (j < na) else 2.0 for j in range(n)] for i in range(n)]
        pae_bytes = pae_npz({"pae": npy(pae)})
        structure = cif(line_complex(na, nb, gap=8.0))

        class RealisticApi(FakeApi):
            def __call__(self, method, path, body=None, headers=None):
                if method == "GET" and path.startswith("/v1/jobs/job1/artifacts/"):
                    self.calls.append((method, path))
                    return 200, {}, pae_bytes if path.endswith(".npz") else structure.encode()
                return super().__call__(method, path, body, headers)

        res = self.call("japanfold.fold", {"model": "boltz2", "chains": {"A": "M" * na, "B": "K" * nb}, "write_pae": True}, RealisticApi("boltz2_pae"))
        step = self.run_dir / "steps" / "a"
        step.mkdir(parents=True)
        for name, body in res.files.items():  # what the engine does with a Result
            (step / name).write_bytes(body if isinstance(body, bytes) else body.encode())
        data = ip._ipsae({"structure": res.data["structure_file"], "pae": f"file:{res.data['pae_file']}"}, self.ctx()).data
        self.assertIsInstance(data["ipsae_min"], float)
        self.assertTrue(0.0 < data["ipsae_min"] < 1.0, data["ipsae_min"])
        self.assertAlmostEqual(data["ipsae_min"], 0.2, places=6)  # PAE 2 across the interface, d0 = 1: 1/(1+4)


class EmbedTest(Base):
    def test_pooled_vectors(self):
        api = FakeApi("esmc")
        # the fixture holds one sequence; the tool asks for one
        res = self.call("japanfold.embed", {"model": "esmc-300m", "sequence": UBQ}, api)
        d = res.data
        self.assertEqual((d["count"], d["dim"], d["lengths"]), (1, 4, [76]))
        payload = json.loads(res.files["embeddings.json"])
        self.assertEqual(payload["vectors"], [[0.5, -1.0, 2.0, 0.25]])
        self.assertEqual(d["embeddings_file"], "steps/a/embeddings.json")
        self.assertEqual(api.bodies[0]["input"], [{"id": "s0", "sequence": UBQ}])
        self.assertEqual(api.bodies[0]["params"], {"pool": "mean", "format": "npz"})

    def test_count_mismatch_is_an_error(self):
        with self.assertRaises(StepError):
            self.call("japanfold.embed", {"sequences": [UBQ, UBQ]}, FakeApi("esmc"))


class DesignTest(Base):
    def test_rfd4_splits_binder_and_ranks(self):
        api = FakeApi("rfd4")
        res = self.call(
            "japanfold.design_rfd4",
            {"structure": "pdb:5o45", "contig": "60-60, /0, A1-129", "hotspots": ["A56", "A115"], "num_designs": 99},
            api,
        )
        d = res.data
        body = api.bodies[0]
        self.assertEqual(body["model"], "rfd4-binder")
        self.assertEqual(body["input"], "pdb:5O45")  # passed as an id; JapanFold fetches the mmCIF
        self.assertEqual(body["params"]["num_designs"], 8)  # capped
        self.assertEqual(body["params"]["hotspots"], "A56,A115")
        self.assertEqual(d["count"], 2)
        self.assertEqual([x["id"] for x in d["designs"]], ["design_1", "design_0"])  # final_rank 1 first
        self.assertEqual(d["structure_file"], "steps/a/design_0.cif")
        self.assertEqual([len(s) for s in d["sequences"]], [60, 60])  # 189 residues minus the kept 129
        self.assertEqual([len(s) for s in d["full_sequences"]], [189, 189])
        self.assertEqual(len(d["scores"]), len(d["sequences"]))
        self.assertEqual(d["scores"], [0.323, 0.417])
        self.assertTrue(set(res.files) == {"design_0.cif", "design_1.cif"})
        self.assertEqual((d["ptm"], d["iptm"], d["plddt"]), (None, None, None))

    def test_rfd4_refuses_pdb_text_before_submitting(self):
        api = FakeApi("rfd4")
        pdb = "ATOM      1  N   MET A   1      11.104   6.134  -6.504  1.00  0.00           N\nEND\n"
        with self.assertRaises(StepError) as cm:
            self.call("japanfold.design_rfd4", {"structure": pdb, "contig": "60-60, /0, A1-129"}, api)
        self.assertIn("mmCIF", str(cm.exception))
        self.assertEqual(api.calls, [])

    def test_rfd4_accepts_mmcif_from_an_earlier_step(self):
        (self.run_dir / "steps" / "x").mkdir(parents=True)
        (self.run_dir / "steps" / "x" / "model_0.cif").write_text(TINY_CIF)
        api = FakeApi("rfd4")
        self.call("japanfold.design_rfd4", {"structure": "file:steps/x/model_0.cif", "contig": "60-60, /0, A1-129"}, api)
        self.assertEqual(api.bodies[0]["input"], TINY_CIF)

    def test_contig_rejects_odd_characters(self):
        for bad in ("", "60-60; rm -rf /", "$(x)"):
            with self.assertRaises(StepError):
                self.call("japanfold.design_rfd4", {"structure": "pdb:5O45", "contig": bad}, FakeApi("rfd4"))

    def test_rfd3_sequences_cut_to_binder(self):
        api = FakeApi("rfd3")
        res = self.call("japanfold.design_rfd3", {"structure": "pdb:5O45", "contig": "A17-131,60-80", "num_designs": 50}, api)
        self.assertEqual(api.bodies[0]["params"]["num_designs"], 5)
        self.assertEqual(api.bodies[0]["model"], "rfd3-binder")
        self.assertEqual([len(s) for s in res.data["sequences"]], [70, 70])  # 185 - 115 kept
        self.assertEqual(res.data["scores"], [0.0, 0.0])

    def test_pxdesign_has_no_sequences(self):
        api = FakeApi("pxdesign")
        res = self.call(
            "japanfold.design_pxdesign",
            {"structure": "pdb:5O45", "chains": "A", "hotspots": "A56,A115,A123", "binder_length": 60, "num_designs": 2},
            api,
        )
        self.assertEqual(res.data["sequences"], [])
        self.assertEqual(res.data["scores"], [])
        self.assertEqual(len(res.data["fit_rmsd"]), 2)
        self.assertEqual(api.bodies[0]["params"]["hotspots"], "A56,A115,A123")
        self.assertEqual(len(res.files), 2)

    def test_pxdesign_requires_hotspots(self):
        with self.assertRaises(StepError):
            self.call("japanfold.design_pxdesign", {"structure": "pdb:5O45", "chains": "A"}, FakeApi("pxdesign"))

    def test_boltzgen_spec_and_scores(self):
        api = FakeApi("boltzgen")
        res = self.call(
            "japanfold.design_boltzgen",
            {"target_sequence": UBQ, "binding_residues": "45..52", "binder_length_min": 60, "binder_length_max": 80, "num_designs": 2},
            api,
        )
        body = api.bodies[0]
        self.assertEqual(body["model"], "protein-anything")
        self.assertIn("binding_types: {binding: '45..52'}", body["input"])
        self.assertIn("id: B, sequence: 60..80", body["input"])
        self.assertEqual(body["params"]["num_designs"], 2)
        d = res.data
        self.assertEqual(d["scores"], [0.12824, 0.19378])  # design_to_target_iptm, rank order kept
        self.assertEqual((d["iptm"], d["ptm"]), (0.1282, 0.7339))
        self.assertEqual([len(s) for s in d["sequences"]], [74, 62])
        self.assertEqual(d["designs"][0]["liability_num_violations"], 15.0)

    def test_boltzgen_reads_target_from_structure_chain(self):
        (self.run_dir / "steps" / "x").mkdir(parents=True)
        (self.run_dir / "steps" / "x" / "model_0.cif").write_text(TINY_CIF)
        api = FakeApi("boltzgen")
        self.call("japanfold.design_boltzgen", {"structure": "file:steps/x/model_0.cif", "chain": "B"}, api)
        self.assertIn("id: A, sequence: KTL}", api.bodies[0]["input"])
        with self.assertRaises(StepError):
            self.call("japanfold.design_boltzgen", {"structure": "file:steps/x/model_0.cif"}, FakeApi("boltzgen"))  # two chains, none named

    def test_num_designs_capped(self):
        api = FakeApi("boltzgen")
        self.call("japanfold.design_boltzgen", {"target_sequence": UBQ, "num_designs": 500, "budget": 500}, api)
        self.assertEqual((api.bodies[0]["params"]["num_designs"], api.bodies[0]["params"]["budget"]), (10, 10))


class JobControlTest(Base):
    def test_failure_carries_provider_reason(self):
        failed = dict(fixture("esmfold2")["job"], status="failed", error="chip ran out of device memory at 1600 residues")
        api = FakeApi("esmfold2", final=failed)
        with self.assertRaises(StepError) as cm:
            self.call("japanfold.fold", {"sequence": UBQ}, api)
        self.assertIn("chip ran out of device memory", str(cm.exception))
        self.assertIn("job1", str(cm.exception))

    def test_refused_at_submit_shows_detail(self):
        api = FakeApi("esmfold2", submit=[(400, {}, json.dumps({"title": "Bad", "detail": "a contig matching no atoms"}).encode())])
        with self.assertRaises(StepError) as cm:
            self.call("japanfold.fold", {"sequence": UBQ}, api)
        self.assertIn("a contig matching no atoms", str(cm.exception))
        self.assertIn("400", str(cm.exception))

    def test_out_of_credit(self):
        api = FakeApi("esmfold2", submit=[(402, {}, b'{"detail":"balance spent","out_of_credit":true}')])
        with self.assertRaises(StepError) as cm:
            self.call("japanfold.fold", {"sequence": UBQ}, api)
        self.assertIn("balance is spent", str(cm.exception))

    def test_concurrency_limit_backs_off_then_succeeds(self):
        busy = (429, {"retry-after": "7"}, b'{"detail":"two jobs at a time"}')
        api = FakeApi("esmfold2", submit=[busy, busy])
        res = self.call("japanfold.fold", {"sequence": UBQ}, api)
        self.assertEqual(len(api.bodies), 3)
        self.assertEqual(len(set(api.keys)), 1)  # same idempotency key on every retry
        self.assertEqual(res.data["provider_state"], "succeeded")
        self.assertEqual(sum("busy" in m for m in self.logs), 2)

    def test_busy_forever_gives_up_politely(self):
        busy = (503, {}, b'{"detail":"no chip"}')
        api = FakeApi("esmfold2", submit=[busy] * 100)
        with mock.patch.object(jf, "MAX_SUBMIT_TRIES", 3):
            with self.assertRaises(StepError) as cm:
                self.call("japanfold.fold", {"sequence": UBQ}, api)
        self.assertIn("busy", str(cm.exception))
        self.assertEqual(len(api.bodies), 3)

    def test_cancel_cancels_the_remote_job(self):
        api = FakeApi("esmfold2", states=("running", "running", "running"))
        seen = {"n": 0}

        def cancelled():
            seen["n"] += 1
            return any(c[1].startswith("/v1/jobs/job1?wait=") for c in api.calls)  # true after the first poll

        with mock.patch.object(jf, "_http", api):
            with self.assertRaises(StepError) as cm:
                default_catalog().get("japanfold.fold").handler({"sequence": UBQ}, self.ctx(cancelled))
        self.assertIn("cancelled", str(cm.exception))
        self.assertEqual(api.cancelled_jobs, ["/v1/jobs/job1/cancel"])

    def test_cancel_before_submit_spends_nothing(self):
        api = FakeApi("esmfold2")
        self.cancel = True
        with mock.patch.object(jf, "_http", api):
            with self.assertRaises(StepError):
                default_catalog().get("japanfold.fold").handler({"sequence": UBQ}, self.ctx())
        self.assertEqual(api.bodies, [])

    def test_transient_poll_errors_are_retried(self):
        api = FakeApi("esmfold2")
        real = api.__call__
        state = {"n": 0}

        def flaky(method, path, body=None, headers=None):
            if path.startswith("/v1/jobs/job1?wait=") and state["n"] < 2:
                state["n"] += 1
                raise jf._NetError("connection reset")
            return real(method, path, body, headers)

        with mock.patch.object(jf, "_http", flaky):
            res = default_catalog().get("japanfold.fold").handler({"sequence": UBQ}, self.ctx())
        self.assertEqual(res.data["provider_state"], "succeeded")


class CatalogTest(unittest.TestCase):
    def test_design_tools_need_no_approval(self):
        catalog = default_catalog()
        for name in ("design_rfd4", "design_rfd3", "design_pxdesign", "design_boltzgen"):
            tool = catalog.get(f"japanfold.{name}")
            self.assertIsNone(tool.gate, name)
            self.assertFalse(tool.requires_approval, name)
            self.assertGreater(tool.cost_usd, 0)
        for name in ("fold", "embed"):
            tool = catalog.get(f"japanfold.{name}")
            self.assertIsNone(tool.gate)
            self.assertFalse(tool.requires_approval)
            self.assertTrue(tool.runnable)


class ParserTest(unittest.TestCase):
    def test_split_binder(self):
        self.assertEqual(jf.split_binder("60-60, /0, A1-129", "B" * 60 + "T" * 129, 189), "B" * 60)
        self.assertEqual(jf.split_binder("A17-131,/0,60-80", "T" * 115 + "B" * 70, 185), "B" * 70)
        self.assertEqual(jf.split_binder("A9-40, 8, A50-93, /0, B3-15", "x" * 32 + "L" * 8 + "y" * 44 + "z" * 13, 97), "L" * 8)
        self.assertIsNone(jf.split_binder("10-20, A1-5, 30-40", "x" * 50))  # two ranges: cannot tell

    def test_chain_sequences(self):
        self.assertEqual(jf.chain_sequences(TINY_CIF), {"A": "MQIF", "B": "KTL"})
        pdb = "ATOM      2  CA  MET A   1      11.0   6.0  -6.0  1.00  0.00           C\nATOM      9  CA  GLY A   2      11.0   6.0  -6.0  1.00  0.00           C\n"
        self.assertEqual(jf.chain_sequences(pdb), {"A": "MG"})


if __name__ == "__main__":
    unittest.main()
