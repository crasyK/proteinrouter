"""Provenance on a finished step, and the checks a blank or a mismatched sample must fail."""

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Catalog, Ctx, Param, Result, Tool
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.index import SubstrateIndex, reindex
from proteinrouter.flow.provenance import (
    PairingError,
    bind_samples,
    candidate_id,
    labels_with_two_sequences,
    panel_refusal,
    read_metric,
)
from proteinrouter.flow.tools.local import _filter


def _spec(*steps):
    return {"spec_version": "0.1", "name": "provenance", "steps": list(steps)}


def _fold(args, ctx):
    return Result(
        {
            "structure_file": ctx.rel("model_0.cif"),
            "pae_file": ctx.rel("pae_0.npz"),
            "job_id": "job-1",
            "iptm": {"state": "measured", "value": 0.5},
        },
        {"model_0.cif": "ATOM", "pae_0.npz": b"rank-zero"},
    )


def _split_samples(args, ctx):
    return Result(
        {"structure_file": ctx.rel("model_4.cif"), "pae_file": ctx.rel("pae_0.npz")},
        {"model_4.cif": "ATOM", "pae_0.npz": b"other"},
    )


def _two_structures(args, ctx):
    return Result(
        {"n": 2},
        {"model_0.cif": "best", "model_4.cif": "later", "pae_0.npz": b"rank-zero"},
    )


class MetricAndIdentityTest(unittest.TestCase):
    def test_a_blank_is_not_measured_and_zero_is_measured(self):
        for blank in (None, "", float("nan")):
            reading = read_metric(blank)
            self.assertEqual(reading["state"], "not_measured")
            self.assertIsNone(reading["value"])
        self.assertEqual(read_metric(0), {"state": "measured", "value": 0})
        self.assertEqual(read_metric({"state": "failed", "value": 0})["state"], "failed")

    def test_a_filter_drops_a_blank_metric_and_keeps_a_measured_zero(self):
        ctx = Ctx(Path("."), Path("."), Path("."), "k")
        out = _filter(
            {
                "items": [
                    {"name": "blank", "iptm": {"state": "not_measured", "value": None}},
                    {"name": "zero", "iptm": {"state": "measured", "value": 0}},
                    {"name": "high", "iptm": 0.8},
                ],
                "key": "iptm",
                "op": ">=",
                "threshold": 0,
            },
            ctx,
        )
        self.assertEqual([item["name"] for item in out.data["items"]], ["zero", "high"])
        self.assertEqual(out.data["dropped"], 1)

    def test_one_display_name_cannot_mean_two_sequences(self):
        rows = [
            {"label": "cand_1", "sequence": "ACDE"},
            {"label": "cand_1", "sequence": "AAAA"},
            {"label": "cand_2", "sequence": "ACDE"},
            {"label": "cand_2", "sequence": "ACDE"},
        ]
        self.assertEqual(labels_with_two_sequences(rows), ["cand_1"])
        self.assertNotEqual(candidate_id("ACDE"), candidate_id("AAAA"))
        self.assertEqual(candidate_id("ACDE"), candidate_id("ac de"))

    def test_an_official_panel_needs_controls_scored_the_same_way(self):
        candidates = {"model": "boltz2", "diffusion_samples": 1, "recycling_steps": 3}
        controls = {"model": "boltz2", "diffusion_samples": 5, "recycling_steps": 10}
        self.assertIn("diffusion_samples", panel_refusal(candidates, controls))
        self.assertIsNone(panel_refusal(controls, dict(controls)))
        self.assertIn("official panel", panel_refusal(controls, None))

    def test_a_matrix_is_not_paired_with_a_different_sample(self):
        structure = {"name": "model_4.cif", "sha256": "a", "bytes": 1, "kind": "structure", "rank": 4}
        matrix = {"name": "pae_0.npz", "sha256": "b", "bytes": 1, "kind": "pae", "rank": 0}
        with self.assertRaises(PairingError):
            bind_samples([structure, matrix])
        with self.assertRaises(PairingError):
            bind_samples(
                [
                    {"name": "model_0.cif", "sha256": "a", "bytes": 1, "kind": "structure", "rank": 0},
                    {"name": "model_4.cif", "sha256": "c", "bytes": 1, "kind": "structure", "rank": 4},
                    matrix,
                ],
                {"structure_file": "model_4.cif", "pae_file": "pae_0.npz"},
            )
        paired = bind_samples(
            [
                {"name": "model_0.cif", "sha256": "a", "bytes": 1, "kind": "structure", "rank": 0},
                {"name": "model_4.cif", "sha256": "c", "bytes": 1, "kind": "structure", "rank": 4},
                {"name": "pae_0.npz", "sha256": "b", "bytes": 1, "kind": "pae", "rank": 0},
            ]
        )
        self.assertEqual(paired[0]["pae"]["sha256"], "b")
        self.assertEqual(paired[1]["pae"], {"state": "not_measured"})


class EngineProvenanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        v = (Param("value", "string", "a value"),)
        self.catalog = Catalog(
            [
                Tool("t.fold", "fold", "ok", v, {"iptm": "m"}, handler=_fold),
                Tool("t.split", "split", "ok", v, {}, handler=_split_samples),
                Tool("t.multi", "multi", "ok", v, {}, handler=_two_structures),
            ],
            version="0.1.0",
        )
        self.store = RunStore(self.tmp.name, self.catalog, 5.0)
        self.ex = Executor(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_finished_step_records_the_args_the_hash_and_the_job(self):
        run_id, _ = self.store.create(_spec({"id": "fold", "tool": "t.fold", "args": {"value": "x"}}), {})
        state = self.ex.execute(run_id)
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        call = state["steps"]["fold"]["provenance"]["calls"][0]
        self.assertEqual(call["tool"], "t.fold")
        self.assertEqual(call["tool_version"], "0.1.0")
        self.assertEqual(call["job_id"], "job-1")
        self.assertEqual(call["resolved_args"], {"value": "x"})
        self.assertEqual(call["resolved_args_sha256"], hashlib.sha256(b'{"value":"x"}').hexdigest())
        sample = call["samples"][0]
        self.assertEqual(sample["rank"], 0)
        self.assertEqual(sample["structure"]["sha256"], hashlib.sha256(b"ATOM").hexdigest())
        self.assertEqual(sample["pae"]["sha256"], hashlib.sha256(b"rank-zero").hexdigest())
        saved = json.loads((self.store.path(run_id) / "steps" / "fold" / "output.json").read_text())
        self.assertNotIn("provenance", saved)

    def test_naming_two_ranks_as_one_result_fails_the_step(self):
        run_id, _ = self.store.create(_spec({"id": "fold", "tool": "t.split", "args": {}}), {})
        state = self.ex.execute(run_id)
        self.assertEqual(state["status"], "failed")
        self.assertIn("sample 4", state["error"])
        self.assertIn("sample 0", state["error"])

    def test_a_later_structure_keeps_its_own_unmeasured_matrix(self):
        run_id, _ = self.store.create(_spec({"id": "fold", "tool": "t.multi", "args": {}}), {})
        state = self.ex.execute(run_id)
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        samples = state["steps"]["fold"]["provenance"]["calls"][0]["samples"]
        self.assertEqual(samples[0]["rank"], 0)
        self.assertEqual(samples[0]["pae"]["sha256"], hashlib.sha256(b"rank-zero").hexdigest())
        self.assertEqual(samples[1]["rank"], 4)
        self.assertEqual(samples[1]["structure"]["sha256"], hashlib.sha256(b"later").hexdigest())
        self.assertEqual(samples[1]["pae"], {"state": "not_measured"})


CALLS: list[str] = []


def _note(args, ctx):
    CALLS.append(args["value"])
    return Result({"value": args["value"]}, {"note.txt": args["value"]})


class StoreSliceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        v = (Param("value", "string", "a value", required=True),)
        self.catalog = Catalog([Tool("t.note", "note", "ok", v, {"value": "v"}, handler=_note)], version="0.1.0")
        self.store = RunStore(self.tmp.name, self.catalog, 5.0)
        self.ex = Executor(self.store)
        CALLS.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *steps):
        run_id, _ = self.store.create(_spec(*steps), {})
        state = self.ex.execute(run_id)
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        return run_id, state

    def test_the_same_bytes_are_stored_once_and_the_index_finds_them(self):
        first, _ = self._run({"id": "a", "tool": "t.note", "args": {"value": "same"}})
        second, _ = self._run({"id": "a", "tool": "t.note", "args": {"value": "same"}})
        stored = [p for p in (Path(self.tmp.name) / "_cas").rglob("*") if p.is_file()]
        self.assertEqual(len(stored), 1)
        digest = hashlib.sha256(b"same").hexdigest()
        found = self.ex.index.runs_for_sha(digest)
        self.assertEqual(sorted(row["run_id"] for row in found), sorted([first, second]))
        db = Path(self.tmp.name) / "_index" / "substrate.db"
        db.unlink()
        self.assertEqual(reindex(Path(self.tmp.name)), 2)
        self.assertEqual(len(SubstrateIndex(db).runs_for_sha(digest)), 2)

    def test_a_fork_reuses_the_unchanged_step_and_records_its_parent(self):
        parent, _ = self._run(
            {"id": "a", "tool": "t.note", "args": {"value": "kept"}},
            {"id": "b", "tool": "t.note", "needs": ["a"], "args": {"value": "old"}},
        )
        CALLS.clear()
        child, reused = self.store.fork(parent, {"name": "forked", "fork_intent": "same_question_swap_model", "args": {"b": {"value": "new"}}})
        self.assertEqual(reused, ["a"])
        state = self.store.state(child)
        self.assertEqual(state["parent_run_id"], parent)
        self.assertEqual(state["fork_intent"], "same_question_swap_model")
        self.assertEqual(state["steps"]["a"]["status"], "done")
        self.assertEqual((self.store.path(child) / "steps" / "a" / "note.txt").read_text(), "kept")
        self.assertEqual(state["steps"]["b"]["status"], "pending")
        final = self.ex.execute(child)
        self.assertEqual(final["status"], "succeeded", final.get("error"))
        self.assertEqual(CALLS, ["new"])
        self.assertEqual(self.ex.index.run(child)["parent_run_id"], parent)


class ForkHttpTest(unittest.TestCase):
    def test_post_fork_returns_the_child(self):
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer

        from proteinrouter.flow.server import FlowService, make_handler

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        v = (Param("value", "string", "a value", required=True),)
        store = RunStore(tmp.name, Catalog([Tool("t.note", "note", "ok", v, {"value": "v"}, handler=_note)]), 5.0)
        service = FlowService(store, workers=1)
        service.start()
        token = "t" * 32
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, {token: "tester"}, "http://127.0.0.1"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def call(method, path, body=None):
            data = None if body is None else json.dumps(body).encode()
            req = urllib.request.Request(base + path, data=data, headers={"Authorization": f"Bearer {token}"}, method=method)
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode())

        run_id, _ = store.create(_spec({"id": "a", "tool": "t.note", "args": {"value": "kept"}}), {})
        Executor(store).execute(run_id)
        status, body = call("POST", f"/runs/{run_id}/fork", {"fork_intent": "same_question_swap_model", "args": {"a": {"value": "other"}}})
        self.assertEqual(status, 202)
        self.assertEqual(body["parent_run_id"], run_id)
        self.assertEqual(body["reused"], [])
        self.assertTrue(body["id"].startswith("r-"))


if __name__ == "__main__":
    unittest.main()
