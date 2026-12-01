"""Binder extraction from japanfold.design_rfd4 when the design also carries kept target chains.

Reproduces run r-9196c07b18a8 (hsa-siteA-zn-rfd4) offline, shrunk: the real contig was
"70-80, /0, A3-77, 8, A86-385, /0, Z1" (Zn arms) and "70-80, /0, A3-77, 8, A86-385" (control).
In the saved outputs, chain A is the kept target plus the 8-residue linker (383 residues), chain B is the
70-residue binder, and the raw designed_sequence is A+B for the Zn arms but B+A for the control. The
contig-order split returned HSA's own first residues (Zn) or binder plus linker (control).
"""

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from proteinrouter.flow.catalog import default_catalog  # noqa: E402
from proteinrouter.flow.tools import japanfold as jf  # noqa: E402
from test_flow_japanfold import Base, FakeApi  # noqa: E402

_ONE = {v: k for k, v in jf._AA3.items() if k != "MSE"}
_COLS = (
    "group_PDB id type_symbol label_atom_id label_alt_id label_comp_id label_asym_id label_entity_id label_seq_id "
    "pdbx_PDB_ins_code Cartn_x Cartn_y Cartn_z occupancy B_iso_or_equiv auth_seq_id auth_asym_id pdbx_PDB_model_num"
).split()

# Shrunk HSA: target chain A = kept A3-7 (5) + linker (4) + kept A12-14 (3); binder chain B = 6 residues.
TARGET = "HKSEV" + "LLLL" + "DDD"
BINDER = "MWWYYK"
ZN_CONTIG = "5-7, /0, A3-7, 4, A12-14, /0, Z1"
NOZN_CONTIG = "5-7, /0, A3-7, 4, A12-14"


def cif(chains: list[tuple[str, str]], zinc: bool = False) -> str:
    lines = ["data_design", "loop_"] + [f"_atom_site.{c}" for c in _COLS]
    n = 0
    for chain, seq in chains:
        for i, aa in enumerate(seq, 1):
            n += 1
            lines.append(f"ATOM {n} C CA . {_ONE[aa]} {chain} 1 {i} ? {i}.0 0.0 0.0 1.00 50.0 {i} {chain} 1")
        if zinc and chain == "A":
            n += 1
            lines.append(f"HETATM {n} ZN ZN . ZN Z 2 1 ? 9.0 9.0 9.0 1.00 50.0 1 Z 1")
    return "\n".join(lines + ["#", ""])


class ScriptedApi(FakeApi):
    """FakeApi whose single design carries a chosen designed_sequence and structure."""

    def __init__(self, designed_sequence: str, structure: str):
        super().__init__("rfd4")
        self.structure = structure
        design = dict(self.fix["results"]["designs"][0], designed_sequence=designed_sequence, designed_length=len(designed_sequence))
        self.fix = json.loads(json.dumps(self.fix))
        self.fix["results"]["designs"] = [design]
        self.fix["results"]["artifacts"] = [a for a in self.fix["results"]["artifacts"] if a["path"] == design["structure"].split("/")[-1]] or self.fix["results"]["artifacts"][:1]

    def __call__(self, method, path, body=None, headers=None):
        if path.startswith("/v1/jobs/job1/artifacts/"):
            return 200, {}, self.structure.encode()
        return super().__call__(method, path, body, headers)


class BinderFromStructureTest(Base):
    def run_design(self, contig, full, structure):
        api = ScriptedApi(full, structure)
        return self.call("japanfold.design_rfd4", {"structure": "pdb:5o45", "contig": contig}, api).data["designs"][0], api

    def test_zn_arm_binder_comes_last_and_is_not_the_target(self):
        # raw sequence order is A + B (binder last), unlike the contig order
        full = TARGET + BINDER
        design, _ = self.run_design(ZN_CONTIG, full, cif([("A", TARGET), ("B", BINDER)], zinc=True))
        self.assertEqual(design["sequence"], BINDER)
        self.assertIs(design["binder_split"], True)

    def test_zn_arm_results_list_carries_binder(self):
        full = TARGET + BINDER
        api = ScriptedApi(full, cif([("A", TARGET), ("B", BINDER)], zinc=True))
        data = self.call("japanfold.design_rfd4", {"structure": "pdb:5o45", "contig": ZN_CONTIG}, api).data
        self.assertEqual(data["sequences"], [BINDER])
        self.assertEqual(data["full_sequences"], [full])

    def test_control_arm_excludes_linker(self):
        # raw sequence order is B + A; the old split returned the binder plus the 4-residue linker
        full = BINDER + TARGET
        design, _ = self.run_design(NOZN_CONTIG, full, cif([("B", BINDER), ("A", TARGET)]))
        self.assertEqual(design["sequence"], BINDER)
        self.assertIs(design["binder_split"], True)

    def test_falls_back_to_contig_split_without_a_usable_binder_chain(self):
        # the structure has only the kept chain: nothing to read the binder from, old behaviour stays
        full = BINDER + TARGET
        design, _ = self.run_design(NOZN_CONTIG, full, cif([("A", TARGET)]))
        self.assertEqual(design["sequence"], jf.split_binder(NOZN_CONTIG, full, len(full)))

    def test_structure_chain_not_in_sequence_is_ignored(self):
        # a structure chain that does not occur in the raw sequence is not trusted
        full = BINDER + TARGET
        design, _ = self.run_design(NOZN_CONTIG, full, cif([("B", "GGGGGG"), ("A", TARGET)]))
        self.assertEqual(design["sequence"], jf.split_binder(NOZN_CONTIG, full, len(full)))

    def test_saved_run_artifacts_when_present(self):
        base = Path(__file__).resolve().parents[1] / "runs" / "r-9196c07b18a8" / "steps"
        for step, contig in (("d_zn_hot", "70-80, /0, A3-77, 8, A86-385, /0, Z1"), ("d_nozn_hot", "70-80, /0, A3-77, 8, A86-385")):
            out = base / step / "output.json"
            if not out.exists():
                self.skipTest("run r-9196c07b18a8 not on disk")
            data = json.loads(out.read_text())
            for i, full in enumerate(data["full_sequences"]):
                text = (base / step / f"design_{i}.cif").read_text()
                api = ScriptedApi(full, text)
                design = self.call("japanfold.design_rfd4", {"structure": "pdb:5o45", "contig": contig}, api).data["designs"][0]
                self.assertEqual(design["sequence"], jf.chain_sequences(text)["B"])
                self.assertEqual(len(design["sequence"]), 70)


if __name__ == "__main__":
    unittest.main()
