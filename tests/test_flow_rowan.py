"""Offline tests for the Rowan flow tools: a fake HTTP layer replays real response shapes.

Fixtures under tests/fixtures/rowan/ are trimmed copies of what api.rowansci.com returned on
2026-11-27 for ubiquitin (user/me, a finished protein_cofolding workflow, its structure), with
account names and ids removed.
"""

import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow import catalog as cat
from proteinrouter.flow import spec as specmod
from proteinrouter.flow.catalog import Ctx, StepError, default_catalog
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.tools import rowan

FIX = Path(__file__).parent / "fixtures" / "rowan"
UBQ = "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
KEY = "rowan-test-key-0123456789abcdef"
WF = "45050285-0f82-4482-9749-daaaa7948a73"
PROT = "38ca0529-4fb3-4004-9ace-026b4ab503cc"


def fx(name):
    return json.loads((FIX / f"{name}.json").read_text())


def reply(status, body):
    return status, json.dumps(body).encode()


class FakeRowan:
    """Stands in for rowan._http."""

    def __init__(self, *, user=None, states=(1, 2), final=None, submit=None, protein=None, cancel_after=None):
        self.user = user or fx("user_me")
        self.states = list(states)
        self.final = final or fx("workflow_cofold_done")
        self.submit = submit
        self.protein = protein or fx("protein_ubiquitin_head")
        self.calls = []
        self.bodies = []
        self.polls = 0

    def __call__(self, method, path, body=None):
        self.calls.append((method, path))
        if method == "GET" and path == "/user/me":
            return reply(200, self.user)
        if method == "POST" and path == "/workflow":
            self.bodies.append(body)
            return self.submit or reply(200, {"uuid": WF, "object_status": 0, "credits_charged": 0.0})
        if method == "POST" and path == f"/workflow/{WF}/stop":
            return reply(200, {})
        if method == "GET" and path == f"/workflow/{WF}":
            state = self.states[min(self.polls, len(self.states) - 1)]
            self.polls += 1
            wf = copy.deepcopy(self.final)
            wf["object_status"] = state
            return reply(200, wf)
        if method == "GET" and path.startswith(f"/protein/{PROT}"):
            return reply(200, self.protein)
        return reply(404, {"detail": "no such route"})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)
        self.logs = []
        self.cancel = False
        env = mock.patch.dict(os.environ, {"ROWAN_API_KEY": KEY}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("ROWAN_MAX_CREDITS_PER_JOB", None)
        for patch in (mock.patch.object(rowan.time, "sleep", lambda s: None), mock.patch.object(rowan, "POLL_S", 0)):
            patch.start()
            self.addCleanup(patch.stop)

    def ctx(self):
        return Ctx(self.run_dir, self.run_dir / "steps" / "a", cat.REPO, "r-1:a", log=self.logs.append, cancelled=lambda: self.cancel)

    def call(self, tool, args, api):
        with mock.patch.object(rowan, "_http", api):
            return default_catalog().get(tool).handler(args, self.ctx())

    def low_balance(self, user_credits=0.0, org=1.0, weekly=1.0):
        user = fx("user_me")
        user["credits"] = user_credits
        user["organization"]["credits"] = org
        user["organization"]["weekly_credits"] = weekly
        return user


class BalanceTest(Base):
    def test_adds_up_the_three_numbers(self):
        out = self.call("rowan.balance", {}, FakeRowan()).data
        self.assertEqual(out["user_credits"], 0.0)
        self.assertEqual(out["organization_credits"], 500.0)
        self.assertEqual(out["organization_weekly_credits"], 85.86)
        self.assertEqual(out["credits_available"], 585.86)
        self.assertEqual(out["plan"], "Free Academic")
        self.assertIn("protein_cofolding", out["enabled_workflows"])
        self.assertIn("protein_binder_design", out["enabled_workflows"])

    def test_http_error_is_a_step_error_with_the_reason(self):
        api = lambda method, path, body=None: reply(401, {"detail": "Invalid API key"})  # noqa: E731
        with self.assertRaisesRegex(StepError, r"HTTP 401: Invalid API key.*ROWAN_API_KEY"):
            self.call("rowan.balance", {}, api)

    def test_missing_key(self):
        with mock.patch.dict(os.environ, {"ROWAN_API_KEY": ""}):
            with self.assertRaisesRegex(StepError, "ROWAN_API_KEY is not set"):
                default_catalog().get("rowan.balance").handler({}, self.ctx())

    def test_response_size_cap(self):
        with mock.patch.object(rowan, "MAX_BYTES", 100):
            with self.assertRaisesRegex(StepError, "larger than"):
                self.call("rowan.balance", {}, FakeRowan())

    def test_network_error(self):
        def api(method, path, body=None):
            raise rowan._NetError("connection refused")

        with self.assertRaisesRegex(StepError, "network error: connection refused"):
            self.call("rowan.balance", {}, api)


class CofoldTest(Base):
    def test_success_parses_scores_and_converts_the_structure(self):
        api = FakeRowan(states=(0, 1, 2))
        out = self.call("rowan.cofold", {"chains": {"A": UBQ}, "max_credits": 20}, api)
        d = out.data
        self.assertEqual(d["ptm"], 0.918)
        self.assertIsNone(d["iptm"])  # Rowan says 0.0 for one chain; the convention says null
        self.assertEqual(d["plddt"], 0.94)
        self.assertEqual(d["confidence"], 0.935)
        self.assertEqual(d["structure_format"], "pdb")
        self.assertEqual(d["structure_file"], "steps/a/model_0.pdb")
        self.assertEqual(d["job_id"], WF)
        self.assertEqual(d["provider_state"], "completed")
        self.assertEqual(d["credits_charged"], 3.27)
        pdb = out.files["model_0.pdb"]
        self.assertTrue(pdb.startswith("ATOM"))
        self.assertNotIn(" H\n", pdb.replace("\n", " \n"))
        self.assertTrue(pdb.endswith("END\n"))
        body = api.bodies[0]
        self.assertEqual(body["workflow_type"], "protein_cofolding")
        self.assertEqual(body["max_credits"], 20)
        self.assertEqual(body["workflow_data"]["initial_protein_sequences"], [UBQ])
        self.assertEqual(body["workflow_data"]["model"], "boltz_2")
        self.assertTrue(any("submitted" in line for line in self.logs))
        self.assertTrue(any("completed" in line for line in self.logs))

    def test_balance_is_read_before_the_submit(self):
        api = FakeRowan()
        self.call("rowan.cofold", {"chains": {"A": UBQ}}, api)
        self.assertEqual(api.calls[0], ("GET", "/user/me"))
        self.assertEqual(api.calls[1], ("POST", "/workflow"))

    def test_insufficient_credits_refuses_before_any_submit(self):
        api = FakeRowan(user=self.low_balance(0.0, 1.0, 0.5))
        with self.assertRaisesRegex(StepError, r"insufficient Rowan credits: 1\.5 available"):
            self.call("rowan.cofold", {"chains": {"A": UBQ}}, api)
        self.assertNotIn(("POST", "/workflow"), api.calls)

    def test_zero_balance_refuses(self):
        api = FakeRowan(user=self.low_balance(0.0, 0.0, 0.0))
        with self.assertRaisesRegex(StepError, "insufficient Rowan credits"):
            self.call("rowan.cofold", {"chains": {"A": UBQ}}, api)

    def test_per_job_cap_refuses(self):
        api = FakeRowan()
        with mock.patch.dict(os.environ, {"ROWAN_MAX_CREDITS_PER_JOB": "3"}):
            with self.assertRaisesRegex(StepError, "above the per-job cap of 3"):
                self.call("rowan.cofold", {"chains": {"A": UBQ}}, api)
        self.assertEqual(api.calls, [])  # refused before even reading the balance

    def test_argument_cap_cannot_exceed_the_env_cap(self):
        self.assertEqual(rowan.credit_cap(500), 20)
        self.assertEqual(rowan.credit_cap(8), 8)
        with self.assertRaises(StepError):
            rowan.credit_cap(0)

    def test_failed_job_reports_the_providers_reason(self):
        final = fx("workflow_cofold_done")
        final["object_data"]["messages"] = [{"title": "Bad sequence", "body": "unknown residue in chain A", "type": "error"}]
        api = FakeRowan(states=(1, 3), final=final)
        with self.assertRaisesRegex(StepError, r"failed .*Bad sequence: unknown residue in chain A"):
            self.call("rowan.cofold", {"chains": {"A": UBQ}}, api)

    def test_failed_job_without_messages_uses_the_log_tail(self):
        final = fx("workflow_cofold_done")
        final["object_data"]["messages"] = []
        final["object_logfile"] = "Starting\nRuntimeError: CUDA out of memory\n"
        api = FakeRowan(states=(3,), final=final)
        with self.assertRaisesRegex(StepError, "CUDA out of memory"):
            self.call("rowan.cofold", {"chains": {"A": UBQ}}, api)

    def test_stopped_job_is_an_error(self):
        with self.assertRaisesRegex(StepError, "stopped"):
            self.call("rowan.cofold", {"chains": {"A": UBQ}}, FakeRowan(states=(4,)))

    def test_cancel_stops_the_remote_workflow(self):
        api = FakeRowan(states=(1,))
        ctx = self.ctx()
        polls = []

        def cancelled():
            polls.append(1)
            return len(polls) > 2  # let the submit and one poll through

        ctx.cancelled = cancelled
        with mock.patch.object(rowan, "_http", api):
            with self.assertRaisesRegex(StepError, "cancelled"):
                default_catalog().get("rowan.cofold").handler({"chains": {"A": UBQ}}, ctx)
        self.assertIn(("POST", f"/workflow/{WF}/stop"), api.calls)

    def test_run_longer_than_the_limit_is_stopped(self):
        api = FakeRowan(states=(1,))
        clock = iter([0.0, 0.0, 1.0, rowan.MAX_RUN_S + 5, rowan.MAX_RUN_S + 6, rowan.MAX_RUN_S + 7, rowan.MAX_RUN_S + 8])
        with mock.patch.object(rowan.time, "monotonic", lambda: next(clock)):
            with self.assertRaisesRegex(StepError, "ran longer than"):
                self.call("rowan.cofold", {"chains": {"A": UBQ}}, api)
        self.assertIn(("POST", f"/workflow/{WF}/stop"), api.calls)

    def test_submit_refusal_by_the_plan_is_clear(self):
        api = FakeRowan(submit=reply(400, {"detail": "You do not have access to this feature. Upgrade your subscription for access."}))
        with self.assertRaisesRegex(StepError, r"HTTP 400: You do not have access.*Upgrade"):
            self.call("rowan.cofold", {"chains": {"A": UBQ}}, api)

    def test_bad_inputs(self):
        for args, pattern in (
            ({"chains": {}}, "chains must be"),
            ({"chains": {"A": "MKV1"}}, "protein sequence of letters"),
            ({"chains": {"A": "M" * 5000}}, "longer than"),
            ({"chains": {str(i): "MKV" for i in range(9)}}, "at most 8 chains"),
            ({"chains": {"A": UBQ}, "ligand_smiles": "C C;rm -rf"}, "SMILES looks wrong"),
            ({"chains": {"A": UBQ}, "num_samples": 9}, "num_samples"),
        ):
            with self.subTest(args=args):
                with self.assertRaisesRegex(StepError, pattern):
                    self.call("rowan.cofold", args, FakeRowan())

    def test_ligand_and_two_chains_keep_iptm_and_scale_percent_scores(self):
        final = fx("workflow_cofold_done")
        r = final["object_data"]["cofolding_results"][0]
        r["scores"] = {"ptm": 91.8, "iptm": 80.0, "avg_lddt": 94.0, "confidence_score": None}
        r["affinity_score"] = {"pred_value": -1.5, "probability_binary": 0.4, "pred_value1": None}
        api = FakeRowan(final=final)
        out = self.call("rowan.cofold", {"chains": {"A": UBQ}, "ligand_smiles": "CCO", "affinity": True}, api).data
        self.assertEqual(out["iptm"], 0.8)
        self.assertEqual(out["ptm"], 0.918)
        self.assertEqual(out["plddt"], 0.94)
        self.assertIsNone(out["confidence"])
        self.assertEqual(out["affinity"], {"pred_value": -1.5, "probability_binary": 0.4})
        body = api.bodies[0]["workflow_data"]
        self.assertEqual(body["initial_smiles_list"], ["CCO"])
        self.assertEqual(body["ligand_binding_affinity_index"], 0)

    def test_no_structure_is_an_error(self):
        final = fx("workflow_cofold_done")
        final["object_data"]["cofolding_results"] = []
        final["object_data"].pop("predicted_structure_uuid")
        with self.assertRaisesRegex(StepError, "no structure"):
            self.call("rowan.cofold", {"chains": {"A": UBQ}}, FakeRowan(final=final))

    def test_no_key_in_errors_logs_or_output(self):
        def api(method, path, body=None):
            if path == "/user/me":
                return reply(500, {"detail": f"upstream said key {KEY} is bad"})
            return reply(404, {})

        spec = {"spec_version": "0.1", "name": "leak", "budget": {"usd_max": 0}, "steps": [{"id": "f", "tool": "rowan.cofold", "args": {"chains": {"A": UBQ}}}]}
        with mock.patch.object(rowan, "_http", api):
            state, text = run_engine(spec)
        self.assertEqual(state["status"], "failed")
        self.assertNotIn(KEY, json.dumps(state) + text)


class PdbTest(unittest.TestCase):
    def test_fixture_converts(self):
        pdb = rowan.protein_json_to_pdb(fx("protein_ubiquitin_head"))
        lines = pdb.splitlines()
        self.assertEqual(lines[-1], "END")
        atoms = [l for l in lines if l.startswith("ATOM")]
        self.assertGreater(len(atoms), 20)
        self.assertTrue(all(l[76:78].strip() != "H" for l in atoms))
        self.assertEqual(atoms[0][12:16], " N  ")  # null name falls back to the element
        self.assertEqual(atoms[0][17:20], "MET")
        self.assertEqual(atoms[0][21], "A")
        self.assertEqual(atoms[0][22:26].strip(), "1")
        self.assertAlmostEqual(float(atoms[0][30:38]), -11.785)
        self.assertEqual(rowan.protein_json_to_pdb(fx("protein_ubiquitin_head"), keep_hydrogens=True).count("\nATOM") + 1 > len(atoms), True)

    def test_ligand_becomes_hetatm_with_its_chain(self):
        prot = fx("protein_ubiquitin_head")
        prot["data"]["models"][0]["non_polymer"] = {
            "B.1": {"name": "LIG", "polymer": "B", "internal_id": "B", "atoms": {"9001": {"x": 1.0, "y": 2.0, "z": 3.0, "element": "C", "name": "C1"}}}
        }
        pdb = rowan.protein_json_to_pdb(prot)
        het = [l for l in pdb.splitlines() if l.startswith("HETATM")]
        self.assertEqual(len(het), 1)
        self.assertEqual(het[0][17:20], "LIG")
        self.assertEqual(het[0][21], "B")

    def test_bad_structures(self):
        with self.assertRaisesRegex(StepError, "no models"):
            rowan.protein_json_to_pdb({"data": {"models": []}})
        with self.assertRaisesRegex(StepError, "coordinates"):
            rowan.protein_json_to_pdb({"data": {"models": [{"polymer": {"A": {"internal_id": "A", "residues": {"A.1": {"name": "GLY", "atoms": {"1": {"element": "C"}}}}}}}]}})
        with mock.patch.object(rowan, "MAX_ATOMS", 3):
            with self.assertRaisesRegex(StepError, "too many atoms"):
                rowan.protein_json_to_pdb(fx("protein_ubiquitin_head"))


class BinderDesignTest(Base):
    def done(self):
        final = fx("workflow_cofold_done")
        final["object_type"] = "protein_binder_design"
        final["object_data"] = {
            "generated_binders": [
                {"binder_sequences": [{"sequence": "AAAAKKKK"}], "bound_structure": PROT, "scores": {"quality_score": 0.4, "iptm": 0.7, "design_ptm": 0.8, "min_interaction_pae": 5.5, "num_filters_passed": 3}},
                {"binder_sequences": [{"sequence": "CCCCDDDD"}], "bound_structure": PROT, "scores": {"quality_score": 0.9, "iptm": 0.85}},
            ]
        }
        return final

    def test_ranks_by_quality_score_and_aligns_everything(self):
        api = FakeRowan(final=self.done())
        out = self.call("rowan.binder_design", {"target_sequence": UBQ, "num_designs": 4, "budget": 2}, api)
        d = out.data
        self.assertEqual(d["sequences"], ["CCCCDDDD", "AAAAKKKK"])
        self.assertEqual(d["scores"], [0.9, 0.4])
        self.assertEqual(d["design_metrics"][0]["iptm"], 0.85)
        self.assertEqual(d["design_metrics"][1]["min_interaction_pae"], 5.5)
        self.assertEqual(d["structure_file"], "steps/a/design_1.pdb")
        self.assertEqual(set(out.files), {"design_0.pdb", "design_1.pdb"})
        body = api.bodies[0]
        self.assertEqual(body["workflow_type"], "protein_binder_design")
        self.assertEqual(body["workflow_data"]["binder_design_settings"], {"protocol": "protein-anything", "num_designs": 4, "budget": 2})
        entities = body["workflow_data"]["binder_design_input"]["protein_entities"]
        self.assertEqual(entities[0], {"id": "B", "sequence": "70..100"})

    def test_guards(self):
        api = FakeRowan(user=self.low_balance(0, 1, 1))
        with self.assertRaisesRegex(StepError, "insufficient Rowan credits"):
            self.call("rowan.binder_design", {"target_sequence": UBQ}, api)
        with self.assertRaisesRegex(StepError, "binder_length"):
            self.call("rowan.binder_design", {"target_sequence": UBQ, "binder_length": "70-100"}, FakeRowan())
        with self.assertRaisesRegex(StepError, "num_designs"):
            self.call("rowan.binder_design", {"target_sequence": UBQ, "num_designs": 30}, FakeRowan())
        with mock.patch.dict(os.environ, {"ROWAN_MAX_CREDITS_PER_JOB": "5"}):
            with self.assertRaisesRegex(StepError, "above the per-job cap"):
                self.call("rowan.binder_design", {"target_sequence": UBQ, "num_designs": 10}, FakeRowan())

    def test_no_designs_is_an_error(self):
        final = self.done()
        final["object_data"]["generated_binders"] = []
        with self.assertRaisesRegex(StepError, "no designs"):
            self.call("rowan.binder_design", {"target_sequence": UBQ}, FakeRowan(final=final))


def run_engine(spec):
    with tempfile.TemporaryDirectory() as tmp:
        store = RunStore(tmp, default_catalog(), 5.0)
        run_id, _ = store.create(spec, {})
        state = Executor(store).execute(run_id)
        text = (store.path(run_id) / "run.log").read_text()
        return state, text


class EngineTest(Base):
    def test_cofold_through_the_flow_engine_and_a_chain_into_a_local_step(self):
        spec = {
            "spec_version": "0.1",
            "name": "rowan-offline",
            "budget": {"usd_max": 0},
            "steps": [
                {"id": "bal", "tool": "rowan.balance", "args": {}},
                {"id": "fold", "tool": "rowan.cofold", "needs": ["bal"], "args": {"chains": {"A": UBQ}}},
            ],
            "outputs": {"file": "${steps.fold.structure_file}", "plddt": "${steps.fold.plddt}", "credits": "${steps.bal.credits_available}"},
        }
        catalog = default_catalog()
        self.assertTrue(specmod.validate(spec, catalog, {})["ok"])
        with mock.patch.object(rowan, "_http", FakeRowan()):
            with tempfile.TemporaryDirectory() as tmp:
                store = RunStore(tmp, catalog, 5.0)
                run_id, _ = store.create(spec, {})
                state = Executor(store).execute(run_id)
                self.assertEqual(state["status"], "succeeded", state.get("error"))
                outputs = json.loads((store.path(run_id) / "outputs.json").read_text())
                self.assertEqual(outputs["file"], "steps/fold/model_0.pdb")
                self.assertEqual(outputs["plddt"], 0.94)
                self.assertTrue((store.path(run_id) / "steps" / "fold" / "model_0.pdb").is_file())

    def test_catalog_entries(self):
        cat_ = default_catalog()
        self.assertEqual(cat_.get("rowan.balance").status, "ok")
        self.assertEqual(cat_.get("rowan.cofold").status, "ok")
        self.assertEqual(cat_.get("rowan.binder_design").status, "untested")
        for name in ("rowan.balance", "rowan.cofold", "rowan.binder_design"):
            self.assertEqual(cat_.get(name).cost_usd, 0.0)
        self.assertEqual(cat_.get("rowan.cofold").param("chains").type, "json")  # same shape as nvidia.boltz2


if __name__ == "__main__":
    unittest.main()
