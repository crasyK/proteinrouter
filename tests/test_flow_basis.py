"""A blank is not a zero, a sample keeps its own matrix, and a rebuilt index still names a stale run."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Catalog, Param, Result, Tool
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.index import SubstrateIndex, reindex
from proteinrouter.flow.provenance import (
    SETTING_KEYS,
    PairingError,
    artifact_record,
    bind_samples,
    candidate_id,
    panel_refusal,
    read_metric,
)


def _spec(*steps):
    return {"spec_version": "0.1", "name": "basis", "steps": list(steps)}


CALLS: list[str] = []


def _note(args, ctx):
    CALLS.append(args["value"])
    return Result({"value": args["value"]}, {"note.txt": args["value"]})


class MetricBasisTest(unittest.TestCase):
    def test_zero_is_measured_and_a_blank_a_nan_and_a_bool_are_not(self):
        self.assertEqual(read_metric(0), {"state": "measured", "value": 0})
        for blank in ("", float("nan"), True):
            reading = read_metric(blank)
            self.assertEqual(reading["state"], "not_measured")
            self.assertIsNone(reading["value"])

    def test_a_structure_file_is_not_one_result_with_another_samples_matrix(self):
        records = [
            artifact_record("model_0.cif", b"ATOM"),
            artifact_record("model_4.cif", b"later"),
            artifact_record("pae_0.npz", b"rank-zero"),
        ]
        with self.assertRaises(PairingError):
            bind_samples(records, {"structure_file": "model_4.cif", "pae_file": "pae_0.npz"})
        paired = bind_samples(records, {"structure_file": "model_0.cif", "pae_file": "pae_0.npz"})
        by_rank = {sample["rank"]: sample for sample in paired}
        self.assertEqual(by_rank[0]["structure"]["name"], "model_0.cif")
        self.assertEqual(by_rank[0]["pae"]["name"], "pae_0.npz")
        self.assertEqual(by_rank[4]["structure"]["name"], "model_4.cif")
        self.assertEqual(by_rank[4]["pae"], {"state": "not_measured"})

    def test_the_same_sequence_keeps_one_id_across_case_and_whitespace(self):
        self.assertEqual(candidate_id("ACDE"), candidate_id("ac de"))
        self.assertEqual(candidate_id("  AcDe\n"), candidate_id("acde"))
        self.assertNotEqual(candidate_id("ACDE"), candidate_id("AAAA"))

    def test_panel_refusal_follows_the_setting_keys(self):
        matched = {
            "model": "boltz2",
            "diffusion_samples": 1,
            "recycling_steps": 3,
            "sampling_steps": 200,
            "use_msa": True,
        }
        self.assertIsNone(panel_refusal(dict(matched), matched))
        for key in SETTING_KEYS:
            changed = dict(matched)
            if key == "use_msa":
                changed[key] = False
            elif key == "model":
                changed[key] = "other"
            else:
                changed[key] = matched[key] + 1
            refusal = panel_refusal(changed, matched)
            self.assertIsNotNone(refusal)
            self.assertIn(key, refusal)


class ForkBasisTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        value = (Param("value", "string", "a value", required=True),)
        self.catalog = Catalog(
            [Tool("t.note", "note", "ok", value, {"value": "v"}, handler=_note)],
            version="0.1.0",
        )
        self.store = RunStore(self.tmp.name, self.catalog, 5.0)
        self.ex = Executor(self.store)
        CALLS.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_fork_reuses_only_the_unchanged_finished_step(self):
        run_id, _ = self.store.create(
            _spec(
                {"id": "a", "tool": "t.note", "args": {"value": "kept"}},
                {"id": "b", "tool": "t.note", "needs": ["a"], "args": {"value": "old"}},
            ),
            {},
        )
        state = self.ex.execute(run_id)
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        self.assertEqual(state["steps"]["a"]["status"], "done")
        self.assertEqual(state["steps"]["b"]["status"], "done")
        CALLS.clear()
        child, reused = self.store.fork(
            run_id,
            {"name": "forked", "fork_intent": "same_question_swap_model", "args": {"b": {"value": "new"}}},
        )
        self.assertEqual(reused, ["a"])
        note = self.store.path(child) / "steps" / "a" / "note.txt"
        self.assertEqual(note.read_text(), "kept")
        self.assertEqual(self.store.state(child)["steps"]["b"]["status"], "pending")
        final = self.ex.execute(child)
        self.assertEqual(final["status"], "succeeded", final.get("error"))
        self.assertEqual(CALLS, ["new"])
        self.assertEqual(note.read_text(), "kept")


class ReindexBasisTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        value = (Param("value", "string", "a value", required=True),)
        self.catalog = Catalog(
            [Tool("t.note", "note", "ok", value, {"value": "v"}, handler=_note)],
            version="0.1.0",
        )
        self.store = RunStore(self.tmp.name, self.catalog, 5.0)
        self.ex = Executor(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, text):
        run_id, _ = self.store.create(_spec({"id": "a", "tool": "t.note", "args": {"value": text}}), {})
        state = self.ex.execute(run_id)
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        return run_id

    def test_reindex_keeps_a_stale_run_and_the_decision_that_cites_it(self):
        first = self._run("same")
        second = self._run("same")
        independent = self._run("other")
        record = self.store.publish_decision(
            {
                "phase": "choice",
                "choice": "keep the first result",
                "reason": "it is the one the run recorded",
                "citations": [{"ref": f"run:{first}", "contribution": "the recorded result"}],
            },
            "ada",
        )
        self.assertFalse(record["stale"])
        self.store.invalidate(first, {"reason": "the sample was paired wrong"}, "ada")
        self.assertTrue(self.store.decision(record["id"])["stale"])
        root = Path(self.tmp.name)
        self.assertEqual(reindex(root), 3)
        rebuilt = SubstrateIndex(root / "_index" / "substrate.db")
        row = rebuilt.run(first)
        self.assertTrue(row["stale"])
        self.assertEqual(row["stale_by"], "ada")
        self.assertEqual(rebuilt.citing(first), [record["id"]])
        shared = rebuilt.run(second)
        self.assertTrue(shared["stale"])
        self.assertEqual(shared["stale_because"], first)
        self.assertEqual(shared["stale_by"], "ada")
        self.assertFalse(rebuilt.run(independent)["stale"])


if __name__ == "__main__":
    unittest.main()
