"""The nine synthetic demo runs, written into a real run store and served by the real server.

write_demo_runs() goes into a TEMP directory (never the live runs/), the directory is opened with the real RunStore and the real HTTP
server (fake catalog, port 0), and every endpoint the dashboard reads must answer for the demo runs exactly like the mock server does
(scripts/flow_mock_server.py serves the same fixtures from the same module). Also: --clear removes only runs whose state.json says
demo true, no global event log and no _events/_health content is created, and what is written is what the engine lays out per run.

The `?demo=` and cancel/approve semantics belong to the server (agent A); their assertions are skipped with a message while the real
server lacks the key, the rest runs regardless.
"""

import http.client
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "src"))

from test_flow_contract import MOCK_TOKEN, load_mock  # noqa: E402
from test_flow_telemetry import TLIM, Srv  # noqa: E402

from proteinrouter.flow import demo_runs  # noqa: E402
from proteinrouter.flow.catalog import default_catalog  # noqa: E402
from proteinrouter.flow.engine import RunStore  # noqa: E402

IDS = list(demo_runs.DEMO_IDS.values())
TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00")
STATUS = {"failed": "failed", "cancelled": "cancelled"}


def norm(value):
    """Timestamps differ between two builds (each is relative to its own `now`); everything else must be equal."""
    return json.loads(TS.sub("T", json.dumps(value)))


def tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def make_run_dir(root: Path, run_id: str, demo, status="succeeded") -> Path:
    """A hand-made run directory as the engine would leave it (demo: True / False / None for no key)."""
    d = root / run_id
    (d / "steps" / "a").mkdir(parents=True)
    (d / "steps" / "a" / "output.json").write_text('{"value": "x"}')
    state = {"id": run_id, "name": "hand-made", "kind": None, "status": status, "submitted_by": "alice", "created": "2026-01-01T00:00:00+00:00", "started": "2026-01-01T00:00:01+00:00",
             "finished": "2026-01-01T00:00:02+00:00", "error": None, "spent_usd": 0.0, "calls": 0, "budget_usd": 1.0, "est_cost_usd": 0.0, "approved": [], "warnings": [],
             "steps": {"a": {"status": "done", "tool": "t.echo", "map": False}}}
    if demo is not None:
        state["demo"] = demo
    (d / "state.json").write_text(json.dumps(state))
    (d / "spec.json").write_text('{"spec_version": "0.1", "name": "hand-made", "steps": []}')
    (d / "inputs.json").write_text("{}")
    (d / "run.log").write_text("2026-01-01T00:00:01+00:00 run started\n")
    return d


class WrittenStoreTest(unittest.TestCase):
    """One store with the nine runs, one real server on it, one mock to compare with."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name) / "runs"
        cls.written = demo_runs.write_demo_runs(cls.root)
        cls.listing_after_write = sorted(os.listdir(cls.root))
        cls.real = Srv(cls.root, TLIM)
        mod = load_mock()
        cls.mock = mod.Mock(0, 0, 0, False, MOCK_TOKEN)
        cls.mock_httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.make_handler(cls.mock))
        cls.mock_httpd.daemon_threads = True
        threading.Thread(target=cls.mock_httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.mock_httpd.shutdown()
        cls.mock_httpd.server_close()
        cls.real.httpd.shutdown()
        cls.real.httpd.server_close()
        cls.real.service.stop() if hasattr(cls.real.service, "stop") else None
        cls.tmp.cleanup()

    # ---- helpers
    def m(self, path, method="GET", body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.mock_httpd.server_address[1], timeout=10)
        c.request(method, path, body=None if body is None else json.dumps(body), headers={"Authorization": "Bearer " + MOCK_TOKEN})
        r = c.getresponse()
        out = (r.status, r.getheader("Content-Type", "").split(";")[0], r.read())
        c.close()
        return out

    def r(self, path, method="GET", body=None):
        resp = self.real.req(method, path, body=body)
        return resp.status, resp.headers.get("content-type", "").split(";")[0], resp.body

    def both(self, path):
        return self.m(path), self.r(path)

    def has_demo_param(self):
        rows = json.loads(self.r("/runs?demo=include")[2])["runs"]
        return bool(rows) and "demo" in rows[0]

    # ---- what was written

    def test_write_returns_the_nine_ids_and_creates_nothing_else(self):
        self.assertEqual(self.written, IDS)
        self.assertEqual(self.listing_after_write, sorted(IDS), "no _events, no _health, no _idempotency, no temp directory: only the nine run directories")
        for run_id in IDS:
            self.assertEqual(sorted(os.listdir(self.root / run_id)), sorted(["spec.json", "inputs.json", "state.json", "run.log", "steps"] + (["outputs.json"] if run_id not in (IDS[7], IDS[8]) else []) + (["CANCEL"] if run_id == IDS[8] else [])))

    def test_no_event_log_is_created_by_serving_the_runs(self):
        for run_id in IDS:
            for path in ("", "/spec", "/inputs", "/log", "/files"):
                self.assertEqual(self.r(f"/runs/{run_id}{path}")[0], 200)
        events = self.real.events("/events", after=0, limit=1000)["events"]
        self.assertEqual([e for e in events if e["run_id"] in IDS], [], "no event was ever recorded for a demo run")
        self.assertEqual(self.real.events(f"/runs/{IDS[0]}/events")["events"], [])
        self.assertFalse((self.root / "_health").exists() and any((self.root / "_health").iterdir()), "no lane health recorded")
        names = [n for n in os.listdir(self.root) if n not in IDS]
        for n in names:  # the server may create its own bookkeeping, but never anything about a demo run
            for p in (self.root / n).rglob("*"):
                if p.is_file():
                    self.assertFalse(any(i in p.read_text(errors="replace") for i in IDS), p)

    def test_layout_is_what_the_engine_writes(self):
        runs = {r["id"]: r for r in demo_runs.build_demo_runs()}
        for run_id in IDS:
            run, d = runs[run_id], self.root / run_id
            state = json.loads((d / "state.json").read_text())
            self.assertIs(state["demo"], True)
            self.assertEqual(list(state).index("demo"), list(state).index("kind") + 1)
            required = {"id", "name", "kind", "demo", "status", "submitted_by", "created", "started", "finished", "error", "spent_usd", "calls", "budget_usd",
                        "est_cost_usd", "approved", "steps", "warnings"}
            self.assertTrue(required <= set(state), required - set(state))
            self.assertFalse(set(state) - required - {"parent_run_id", "fork_intent", "branch"})
            self.assertEqual(norm(state), norm(demo_runs.state_json(run)))
            self.assertEqual(json.loads((d / "spec.json").read_text()), run["spec"])
            self.assertEqual(json.loads((d / "inputs.json").read_text()), run["inputs"])
            self.assertEqual((d / "outputs.json").exists(), run["status"] == "succeeded")
            if run["status"] == "succeeded":
                self.assertEqual(json.loads((d / "outputs.json").read_text()), run["outputs"])
            log = (d / "run.log").read_text().splitlines()
            self.assertTrue(all(TS.match(line) and line[25] == " " for line in log), run_id)
            self.assertTrue(any("SYNTHETIC DEMO DATA" in line for line in log))
            for s in run["spec"]["steps"]:
                step_dir = d / "steps" / s["id"]
                out = run["outs"].get(s["id"])
                if out is None:
                    self.assertFalse(step_dir.exists(), s["id"])
                elif "map_over" in s:
                    names = sorted(p.name for p in (step_dir / "items").iterdir())
                    self.assertEqual(names, sorted(f"{i}.json" for i in range(len(out["items"]))))
                    self.assertFalse((step_dir / "output.json").exists())
                    self.assertEqual(json.loads((step_dir / "items" / "0.json").read_text()), out["items"][0])
                else:
                    self.assertEqual(json.loads((step_dir / "output.json").read_text()), out)
            # every artifact a step output points at is on disk, inside steps/
            for text in (json.dumps(run["outs"]),):
                for rel in set(re.findall(r'"(steps/[^"]+\.(?:cif|pdb|npz|a3m|csv|fasta))"', text)):
                    self.assertTrue((d / rel).is_file(), rel)
        self.assertEqual((self.root / IDS[8] / "CANCEL").read_text(), json.loads((self.root / IDS[8] / "state.json").read_text())["finished"])

    def test_real_run_store_reads_them(self):
        store = RunStore(self.root, default_catalog(), 5.0, TLIM)
        for run_id in IDS:
            state = store.state(run_id)
            self.assertIs(state["demo"], True)
            self.assertEqual(list(state).index("demo"), list(state).index("kind") + 1)
            self.assertTrue(store.files(run_id))
        self.assertEqual(store.owner(IDS[0]), "anonymous", "a demo run is never an open run of some submitter")
        self.assertEqual(store.unfinished(), [], "a restart never picks a demo run up again")
        rows = store.summaries()
        self.assertEqual(sorted(s["id"] for s in rows), sorted(IDS))
        for s in rows:
            self.assertIs(s["demo"], True)

    # ---- served like the mock

    def test_runs_list_and_demo_parameter(self):
        if not self.has_demo_param():
            self.skipTest("the real server does not honour ?demo= yet; the other endpoints are compared in the other tests")
        include = json.loads(self.r("/runs?demo=include")[2])["runs"]
        self.assertEqual(sorted(x["id"] for x in include), sorted(IDS))
        self.assertEqual(json.loads(self.r("/runs")[2]), {"runs": []}, "default exclude: demo runs are not returned")
        self.assertEqual(json.loads(self.r("/runs?demo=exclude")[2]), {"runs": []})
        self.assertEqual(sorted(x["id"] for x in json.loads(self.r("/runs?demo=only")[2])["runs"]), sorted(IDS))
        self.assertEqual(self.r("/runs?demo=nope")[0], 400)
        mock_rows = {x["id"]: x for x in json.loads(self.m("/runs?demo=include")[2])["runs"]}
        for row in include:
            want = mock_rows[row["id"]]
            self.assertEqual(set(row), set(want), "the same keys as the mock (their order in a JSON object carries no meaning)")
            self.assertEqual((row["demo"], row["kind"], row["name"], row["status"], row["error"], row["submitted_by"]),
                             (True, want["kind"], want["name"], want["status"], want["error"], want["submitted_by"]))
            self.assertEqual((row["items_done"], row["items_total"], row["steps_done"], row["steps_total"], row["spent_usd"], row["budget_usd"]),
                             (want["items_done"], want["items_total"], want["steps_done"], want["steps_total"], want["spent_usd"], want["budget_usd"]))
            self.assertEqual(row["status"], STATUS.get(next(k for k, v in demo_runs.DEMO_IDS.items() if v == row["id"]), "succeeded"))

    def test_run_state_matches_the_mock(self):
        for run_id in IDS:
            ms, _, mb = self.m(f"/runs/{run_id}")
            rs, _, rb = self.r(f"/runs/{run_id}")
            self.assertEqual((ms, rs), (200, 200))
            real, mock = json.loads(rb), json.loads(mb)
            self.assertEqual(norm(real), norm(mock), run_id)
            self.assertEqual(list(real), list(mock))
            if "demo" in real:
                self.assertIs(real["demo"], True)

    def test_spec_inputs_outputs_steps_log_files_match_the_mock(self):
        runs = {r["id"]: r for r in demo_runs.build_demo_runs()}
        for run_id in IDS:
            run = runs[run_id]
            (ms, mc, mb), (rs, rc, rb) = self.both(f"/runs/{run_id}/spec")
            self.assertEqual((ms, rs, mc, rc), (200, 200, "application/json", "application/json"))
            self.assertEqual(json.loads(rb), json.loads(mb))
            self.assertEqual(json.loads(rb), run["spec"])
            (ms, _, mb), (rs, _, rb) = self.both(f"/runs/{run_id}/inputs")
            self.assertEqual((ms, rs), (200, 200))
            self.assertEqual(json.loads(rb), json.loads(mb))
            self.assertEqual(set(json.loads(rb)), {"inputs"})
            (ms, _, mb), (rs, _, rb) = self.both(f"/runs/{run_id}/outputs")
            self.assertEqual(ms, rs, run_id)
            self.assertEqual(rs, 200 if run["status"] == "succeeded" else 409)
            if rs == 200:
                self.assertEqual(json.loads(rb), json.loads(mb))
                self.assertEqual(set(json.loads(rb)), set(run["spec"]["outputs"]))
            for s in run["spec"]["steps"]:
                (ms, _, mb), (rs, _, rb) = self.both(f"/runs/{run_id}/steps/{s['id']}")
                self.assertEqual((ms, rs), (rs, ms), (run_id, s["id"]))
                self.assertEqual(rs, 200 if run["outs"].get(s["id"]) is not None else 404, (run_id, s["id"]))
                if rs == 200:
                    self.assertEqual(json.loads(rb), json.loads(mb), (run_id, s["id"]))
            (ms, mc, mb), (rs, rc, rb) = self.both(f"/runs/{run_id}/log")
            self.assertEqual((ms, rs, mc, rc), (200, 200, "text/plain", "text/plain"))
            real_lines, mock_lines = rb.decode().splitlines(), mb.decode().splitlines()
            self.assertEqual([x.split(" ", 1)[1] for x in real_lines], [x.split(" ", 1)[1] for x in mock_lines])
            self.assertEqual(rb.decode().splitlines()[-1].split(" ", 1)[1], mb.decode().splitlines()[-1].split(" ", 1)[1])
            tail = self.r(f"/runs/{run_id}/log?tail=3")[2].decode().splitlines()
            self.assertEqual(tail, real_lines[-3:])
            (ms, _, mb), (rs, _, rb) = self.both(f"/runs/{run_id}/files")
            self.assertEqual((ms, rs), (200, 200))
            self.assertEqual(json.loads(rb), json.loads(mb), "the same file names, sorted, output.json and items/<n>.json included")
            files = json.loads(rb)["files"]
            self.assertEqual(files, sorted(files))
            for rel in files[:: max(1, len(files) // 9)] + files[-3:]:  # a spread of files: text artifacts, JSON, PAE placeholders
                (ms, mc, mb), (rs, rc, rb) = self.both(f"/runs/{run_id}/files/{rel}")
                self.assertEqual((ms, rs, mc, rc), (200, 200, "text/plain", "text/plain"), rel)
                self.assertEqual(rb, mb, rel)
            self.assertEqual(self.r(f"/runs/{run_id}/files/steps/nope/x.cif")[0], 404)
            self.assertEqual(self.r(f"/runs/{run_id}/steps/no-such-step")[0], 404)

    def test_every_file_of_the_small_runs_is_identical(self):
        for run_id in (IDS[7], IDS[8], IDS[1]):
            for rel in json.loads(self.r(f"/runs/{run_id}/files")[2])["files"]:
                (ms, _, mb), (rs, _, rb) = self.both(f"/runs/{run_id}/files/{rel}")
                self.assertEqual((ms, rs, mb), (200, 200, rb), rel)

    def test_stats_leave_demo_runs_out(self):
        status, _, body = self.r("/stats")
        self.assertEqual(status, 200)
        stats = json.loads(body)
        if "demo_runs" not in stats:
            self.skipTest("the real server has no `demo_runs` in /stats yet")
        self.assertEqual(stats["demo_runs"], 9)
        self.assertEqual(sum(stats["runs"].values()), 0)
        self.assertEqual(stats["spent_usd_total"], 0)

    def test_cancel_and_approve_answer_409(self):
        for run_id in IDS:
            status, _, body = self.r(f"/runs/{run_id}/cancel", method="POST", body={})
            self.assertEqual(status, 409, run_id)
            status2, _, body2 = self.r(f"/runs/{run_id}/approve", method="POST", body={"step": "fold"})
            self.assertEqual(status2, 409, run_id)
            if self.has_demo_param():
                self.assertIn("demo run", json.loads(body)["error"])
                self.assertIn("demo run", json.loads(body2)["error"])
            self.assertEqual(self.m(f"/runs/{run_id}/cancel", "POST", {})[0], 409)
        self.assertEqual(self.r("/runs/r-000000000000/cancel", method="POST", body={})[0], 404)
        self.assertEqual(json.loads(self.r(f"/runs/{IDS[0]}")[2])["status"], "succeeded", "nothing changed")
        self.assertFalse((self.root / IDS[0] / "CANCEL").exists())
        self.assertFalse((self.root / IDS[0] / "approvals").exists())

    # ---- clear semantics

    def test_clear_removes_only_demo_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            demo_runs.write_demo_runs(root)
            stale = make_run_dir(root, "r-d3a0c0000099", True)             # an old demo run (an older fixture set): goes
            real_runs = [make_run_dir(root, "r-0123456789ab", False),      # a real run: stays
                         make_run_dir(root, "r-0123456789ac", None),       # an old run written before the flag existed: stays
                         make_run_dir(root, "r-0123456789ad", False, status="running")]
            odd = root / "r-0123456789ae"                                  # no state.json at all: stays
            odd.mkdir()
            (odd / "note.txt").write_text("not a run")
            corrupt = root / "r-0123456789af"
            corrupt.mkdir()
            (corrupt / "state.json").write_text("{not json")
            wrong_id = make_run_dir(root, "r-0123456789b0", True)          # state.json whose id does not match its directory: stays (not a demo run of ours)
            state = json.loads((wrong_id / "state.json").read_text())
            state["id"] = "r-0123456789b1"
            (wrong_id / "state.json").write_text(json.dumps(state))
            (root / "_events").mkdir()
            (root / "_events" / "log.jsonl").write_text("{}\n")
            (root / "notes.txt").write_text("hello")
            keep = {p: tree(p) for p in [*real_runs, odd, corrupt, wrong_id]}
            outside = tree(root / "_events"), (root / "notes.txt").read_bytes()
            removed = demo_runs.clear_demo_dirs(root)
            self.assertEqual(sorted(removed), sorted(IDS + ["r-d3a0c0000099"]))
            self.assertFalse(stale.exists())
            self.assertEqual(sorted(p.name for p in root.iterdir() if p.name.startswith("r-d3a0")), [])
            for p, files in keep.items():
                self.assertEqual(tree(p), files, p.name)
            self.assertEqual((tree(root / "_events"), (root / "notes.txt").read_bytes()), outside)
            # --clear through write_demo_runs: the nine come back, the rest is untouched, an obsolete demo dir is gone
            stale = make_run_dir(root, "r-d3a0c0000098", True)
            ids = demo_runs.write_demo_runs(root, clear=True)
            self.assertEqual(ids, IDS)
            self.assertFalse(stale.exists())
            for p, files in keep.items():
                self.assertEqual(tree(p), files, p.name)
            self.assertEqual(sorted(p.name for p in root.iterdir() if p.name.startswith("r-d3a0")), sorted(IDS))
            self.assertEqual(sorted(os.listdir(root)), sorted(IDS + [p.name for p in keep] + ["_events", "notes.txt"]), "nothing else was created (no _health, no temp directory)")

    def test_writing_again_replaces_demo_runs_and_never_a_real_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            demo_runs.write_demo_runs(root, now=1.8e9)
            first = (root / IDS[0] / "state.json").read_text()
            (root / IDS[0] / "steps" / "leftover.txt").parent.mkdir(exist_ok=True)
            (root / IDS[0] / "steps" / "leftover.txt").write_text("x")
            demo_runs.write_demo_runs(root, now=1.8e9)  # without clear: each demo run is replaced as a whole
            self.assertEqual((root / IDS[0] / "state.json").read_text(), first)
            self.assertFalse((root / IDS[0] / "steps" / "leftover.txt").exists())
            shutil.rmtree(root / IDS[3])
            real = make_run_dir(root, IDS[3], False)  # a real run that happens to hold a demo id
            before = tree(real)
            with self.assertRaises(FileExistsError):
                demo_runs.write_demo_runs(root, now=1.8e9)
            self.assertEqual(tree(real), before)
            self.assertFalse(any(p.name.startswith(".tmp-") for p in root.iterdir()), "no half-written directory is left")

    def test_timestamps_are_relative_to_now_so_the_list_sorts(self):
        runs = demo_runs.build_demo_runs(1.8e9)
        created = [r["created"] for r in runs]
        self.assertTrue(all(r["created"] < r["started"] <= r["finished"] for r in runs))
        self.assertEqual(len(set(created)), 9)
        newest_first = sorted(runs, key=lambda r: r["created"], reverse=True)
        self.assertEqual(newest_first[0]["key"], "validation", "the first demo (the most useful one) is the freshest")
        for r in runs:
            self.assertLess(r["finished"], demo_runs.iso(1.8e9))


if __name__ == "__main__":
    unittest.main()
