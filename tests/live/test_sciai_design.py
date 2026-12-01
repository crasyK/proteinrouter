"""Live tests for the Nebius design tools (sciai.proteinmpnn, antifold, esm_if1, rfdiffusion, rfd4).

Run: PYTHONPATH=src python3 -m unittest discover -s tests/live -v -k sciai_design

Cost: US$0 on the hackathon workspace (budget shows unlimited; four tiny jobs, no billing seen on
get_account_budget, spend after the first runs was about US$0.12 in total). Time: a cold start is
1 to 10 minutes per model, so each test takes 2 to 8 minutes; they run one after another here.
Inputs are generic (chain B of 8Z8V, the ALB8 VHH): never albumin design jobs.
Needs SCIAI_MCP_URL and SCIAI_API_KEY in .env (tests are skipped without them).
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from proteinrouter import envfile  # noqa: E402

envfile.load_env()

from proteinrouter.flow.catalog import default_catalog  # noqa: E402
from proteinrouter.flow.engine import Executor, RunStore  # noqa: E402


@unittest.skipUnless(os.environ.get("SCIAI_API_KEY") and os.environ.get("SCIAI_MCP_URL"), "SCIAI_* not set")
class SciaiDesignLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.store = RunStore(cls.tmp.name, default_catalog(), 5.0)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_tool(self, tool, args):
        spec = {"spec_version": "0.1", "name": "live-" + tool, "steps": [{"id": "s", "tool": tool, "args": args}]}
        run_id, _ = self.store.create(spec, {})
        state = Executor(self.store).execute(run_id)
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        run_dir = self.store.path(run_id)
        return json.loads((run_dir / "steps" / "s" / "output.json").read_text()), run_dir

    def check_sequences(self, out, n):
        self.assertEqual(len(out["sequences"]), n)
        self.assertEqual(len(out["scores"]), n)
        self.assertTrue(all(set(s) <= set("ACDEFGHIKLMNPQRSTVWY") and len(s) > 50 for s in out["sequences"]))
        self.assertTrue(out["job_id"].startswith("op-"))
        self.assertEqual(out["provider_state"], "succeeded")

    def test_proteinmpnn(self):
        out, _ = self.run_tool("sciai.proteinmpnn", {"structure": "pdb:8Z8V", "chain": "B", "num_sequences": 2})
        self.check_sequences(out, 2)
        self.assertEqual(out["count"], 2)

    def test_antifold(self):
        out, run_dir = self.run_tool(
            "sciai.antifold", {"structure": "pdb:8Z8V", "nanobody_chain": "B", "antigen_chain": "A", "num_sequences": 2}
        )
        self.check_sequences(out, 2)
        self.assertTrue((run_dir / out["log_probs_file"]).is_file())

    def test_esm_if1(self):
        out, _ = self.run_tool(
            "sciai.esm_if1", {"structure": "pdb:8Z8V", "nanobody_chain": "B", "antigen_chain": "A", "num_sequences": 2}
        )
        self.check_sequences(out, 2)

    def test_rfdiffusion_unconditional(self):
        out, run_dir = self.run_tool("sciai.rfdiffusion", {"contigs": "50-50", "diffuser_T": 20})
        self.assertEqual(out["structure_format"], "pdb")
        self.assertEqual(out["residue_count"], 50)
        self.assertIn("ATOM", (run_dir / out["structure_file"]).read_text())

    def test_rfdiffusion_generic_target(self):
        """Binder backbone against chain B of 8Z8V (a generic target, not albumin)."""
        out, run_dir = self.run_tool(
            "sciai.rfdiffusion",
            {"contigs": "B1-115/0 60-60", "structure": "pdb:8Z8V", "chain": "B", "hotspots": ["B30", "B50"], "diffuser_T": 20},
        )
        self.assertEqual(out["structure_format"], "pdb")
        self.assertIn("ATOM", (run_dir / out["structure_file"]).read_text())


if __name__ == "__main__":
    unittest.main()
