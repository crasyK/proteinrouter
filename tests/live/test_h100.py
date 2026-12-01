"""Live tests against the Nebius H100 box (ssh nebius-h100, BindCraft). Needs the ssh host entry and key on this machine.

Cost: US$0 in credits, but it occupies the one shared GPU.
  - status: read-only, a second.
  - cancel: launches the smallest BindCraft job and cancels it after about a minute (kills only its own tmux session, removes its dir).
  - tiny run: a 57-residue slice of 7DJN chain A, binder 40-50 aa, 1 trajectory, reduced settings. Takes roughly 10 to 30 minutes.
    Skipped unless H100_LIVE_RUN=1.

    PYTHONPATH=src python3 -m unittest discover -s tests/live -v
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from proteinrouter.flow.catalog import default_catalog
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.tools import h100

ARGS = {"target": "pdb:7DJN", "chain": "A", "residues": "4-60", "hotspots": ["A30"], "min_length": 40, "max_length": 50,
        "n_designs": 1, "max_trajectories": 1, "reduced": True, "filters": "none", "max_wall_s": 3000}


def run(steps, outputs=None):
    spec = {"spec_version": "0.1", "name": "h100-live", "budget": {"usd_max": 0}, "steps": steps}
    if outputs:
        spec["outputs"] = outputs
    tmp = tempfile.TemporaryDirectory()
    store = RunStore(tmp.name, default_catalog(), 5.0)
    rid, _ = store.create(spec, {})
    return tmp, store, rid


class H100Live(unittest.TestCase):
    def test_status(self):
        tmp, store, rid = run([{"id": "box", "tool": "h100.status", "args": {}}], {"busy": "${steps.box.busy}", "disk": "${steps.box.disk_free_gb}"})
        with tmp:
            state = Executor(store).execute(rid)
            self.assertEqual(state["status"], "succeeded", state.get("error"))
            out = json.loads((store.path(rid) / "outputs.json").read_text())
            self.assertIsInstance(out["busy"], bool)
            self.assertGreater(out["disk"], 10)

    def test_cancel_cleans_up(self):
        tmp, store, rid = run([{"id": "bc", "tool": "h100.bindcraft", "args": ARGS}])
        with tmp:
            threading.Timer(60, lambda: store.cancel(rid)).start()
            state = Executor(store).execute(rid)
            self.assertEqual(state["status"], "cancelled")
            rc, out = h100._ctl("box")
            self.assertEqual(rc, 0)
            self.assertFalse(h100.parse_box(out)["flow_run_dirs"] and any(d["age_min"] < 5 for d in h100.parse_box(out)["flow_run_dirs"]))

    @unittest.skipUnless(os.environ.get("H100_LIVE_RUN") == "1", "set H100_LIVE_RUN=1 to run a real (minutes-long) BindCraft job")
    def test_tiny_bindcraft_run(self):
        tmp, store, rid = run([{"id": "bc", "tool": "h100.bindcraft", "timeout_s": 5400, "args": ARGS}],
                              {"sequences": "${steps.bc.sequences}", "pdb": "${steps.bc.structure_file}"})
        with tmp:
            state = Executor(store).execute(rid)
            self.assertEqual(state["status"], "succeeded", state.get("error"))
            out = json.loads((store.path(rid) / "outputs.json").read_text())
            self.assertTrue(out["sequences"])
            self.assertTrue((store.path(rid) / out["pdb"]).read_text().startswith("ATOM"))


if __name__ == "__main__":
    unittest.main()
