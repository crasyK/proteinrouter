"""Offline tests for local.crop_structure: chain and residue ranges in, renumbered mmCIF or PDB out. No network."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow import catalog as cat
from proteinrouter.flow.catalog import Ctx, StepError, default_catalog, load_structure
from proteinrouter.flow.tools import local

# chain A: auth 10-12 and 15-17 (13 and 14 unresolved), label_seq_id 1-6 (shifted on purpose);
# residue 11 has a second alt-loc CA; chain B: auth 1-2; one water and one ligand that must be dropped.
_COLS = ("group_PDB id type_symbol label_atom_id label_alt_id label_comp_id label_asym_id label_seq_id pdbx_PDB_ins_code "
         "Cartn_x Cartn_y Cartn_z occupancy B_iso_or_equiv auth_seq_id auth_asym_id pdbx_PDB_model_num").split()
_ROWS = []
_serial = 0


def _add(group, atom, comp, asym, label_seq, auth_seq, auth_chain, alt=".", x=0.0, model=1):
    global _serial
    _serial += 1
    el = atom[0]
    _ROWS.append(f"{group} {_serial} {el} {atom} {alt} {comp} {asym} {label_seq} ? {x:.3f} 1.000 2.000 1.00 20.00 {auth_seq} {auth_chain} {model}")


for label, auth, comp in [(1, 10, "ALA"), (2, 11, "GLY"), (3, 12, "SER"), (4, 15, "LEU"), (5, 16, "LYS"), (6, 17, "TRP")]:
    _add("ATOM", "N", comp, "A", label, auth, "A", x=auth)
    _add("ATOM", "CA", comp, "A", label, auth, "A", x=auth + 0.5)
    if auth == 11:
        _add("ATOM", "CA", comp, "A", label, auth, "A", alt="B", x=99.0)
_add("ATOM", "N", "CYS", "B", 1, 1, "B", x=1)
_add("ATOM", "CA", "CYS", "B", 1, 1, "B", x=1.5)
_add("ATOM", "N", "HIS", "B", 2, 2, "B", x=2)
_add("ATOM", "CA", "HIS", "B", 2, 2, "B", x=2.5)
_add("HETATM", "O", "HOH", "C", ".", 101, "A", x=5)
_add("HETATM", "ZN", "ZN", "D", ".", 102, "A", x=6)
_add("ATOM", "N", "ALA", "A", 1, 10, "A", x=777.0, model=2)  # second model, ignored

CIF = "data_TEST\n#\nloop_\n" + "".join(f"_atom_site.{c}\n" for c in _COLS) + "\n".join(_ROWS) + "\n#\n"


def pdb_line(serial, name, comp, chain, num, x, group="ATOM  "):
    return f"{group}{serial:5d} {name:<4} {comp:>3} {chain}{num:4d}    {x:8.3f}   1.000   2.000  1.00 20.00           {name[0]:>2}"


PDB = "\n".join(
    [pdb_line(1, "N", "ALA", "A", 10, 10), pdb_line(2, "CA", "ALA", "A", 10, 10.5), pdb_line(3, "N", "GLY", "A", 12, 12), pdb_line(4, "CA", "GLY", "A", 12, 12.5),
     pdb_line(5, "N", "SER", "A", 13, 13), pdb_line(6, "CA", "SER", "A", 13, 13.5), pdb_line(7, "O", "HOH", "A", 200, 5, "HETATM"), "END"]
) + "\n"


class CropTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)
        (self.run_dir / "steps" / "a").mkdir(parents=True)

    def ctx(self):
        return Ctx(run_dir=self.run_dir, step_dir=self.run_dir / "steps" / "a", repo=cat.REPO, idempotency_key="r:a")

    def crop(self, **args):
        return local._crop_structure(args, self.ctx())

    def written(self, res, name):
        return res.files[name]

    def rows(self, text):
        cols, rows = cat._cif_atom_rows(text)
        return [dict(zip(cols, r)) for r in rows]

    # ---- mmCIF in, mmCIF out
    def test_range_with_gap_reports_numbering_gaps_and_contig(self):
        res = self.crop(structure=CIF, chain="A", residues="10-17")
        d = res.data
        self.assertEqual(d["structure_file"], "steps/a/cropped.cif")
        self.assertEqual(d["structure_format"], "mmcif")
        self.assertEqual(d["size_chars"], len(res.files["cropped.cif"]))
        self.assertEqual(d["chains"], ["A"])
        self.assertEqual((d["residue_count"], d["atom_count"]), (6, 12))  # 6 N + 6 CA; alt B and model 2 dropped
        self.assertEqual(d["numbering"], {"A": [{"original": "10-12", "written": "1-3"}, {"original": "15-17", "written": "4-6"}]})
        self.assertEqual(d["gaps"], [{"chain": "A", "after_original": 12, "before_original": 15, "missing": [13, 14], "count": 2,
                                      "after_written": 3, "before_written": 4}])
        self.assertEqual(d["contigs"], {"A": "A1-3, 2, A4-6"})
        self.assertEqual(d["contig"], "A1-3, 2, A4-6")
        self.assertTrue(d["renumbered"])
        self.assertIn("renumber", d["note"].lower())

    def test_written_cif_is_renumbered_and_clean(self):
        text = self.crop(structure=CIF, chain="A", residues="10-17").files["cropped.cif"]
        self.assertTrue(text.startswith("data_"))
        rows = self.rows(text)
        self.assertEqual(sorted({int(r["label_seq_id"]) for r in rows}), [1, 2, 3, 4, 5, 6])
        self.assertEqual([r["auth_seq_id"] for r in rows], [r["label_seq_id"] for r in rows])
        self.assertEqual({r["label_asym_id"] for r in rows}, {"A"})
        self.assertEqual({r["auth_asym_id"] for r in rows}, {"A"})
        self.assertEqual({r["group_PDB"] for r in rows}, {"ATOM"})
        self.assertNotIn("99.000", text)  # alt-loc B
        self.assertNotIn("777.000", text)  # model 2
        self.assertNotIn("HOH", text)
        self.assertEqual([r["id"] for r in rows], [str(i) for i in range(1, len(rows) + 1)])
        # coordinates travel with the residue: auth 15 became 4
        r4 = [r for r in rows if r["label_seq_id"] == "4" and r["label_atom_id"] == "N"][0]
        self.assertEqual(float(r4["Cartn_x"]), 15.0)

    def test_multiple_ranges_and_sub_range(self):
        multi = self.crop(structure=CIF, chain="A", residues="10-12, 15-17").data
        self.assertEqual(multi["contig"], "A1-3, 2, A4-6")
        sub = self.crop(structure=CIF, chain="A", residues="11-16").data
        self.assertEqual(sub["numbering"]["A"], [{"original": "11-12", "written": "1-2"}, {"original": "15-16", "written": "3-4"}])
        self.assertEqual(sub["contig"], "A1-2, 2, A3-4")

    def test_range_edges_that_are_unresolved_are_reported_but_not_gaps(self):
        d = self.crop(structure=CIF, chain="A", residues="8-14").data  # 8, 9 absent before the start; 13, 14 absent after 12
        self.assertEqual(d["residue_count"], 3)
        self.assertEqual(d["gaps"], [])
        self.assertEqual(d["contig"], "A1-3")
        self.assertEqual(d["chain_summary"][0]["missing_requested"], "8-9,13-14")

    def test_single_residue_segment(self):
        d = self.crop(structure=CIF, chain="A", residues="12-15").data
        self.assertEqual(d["contig"], "A1, 2, A2")

    def test_all_chains_renumbered_per_chain(self):
        d = self.crop(structure=CIF).data
        self.assertEqual(d["chains"], ["A", "B"])
        self.assertEqual(d["residue_count"], 8)
        self.assertEqual(d["contigs"], {"A": "A1-3, 2, A4-6", "B": "B1-2"})
        self.assertNotIn("contig", d)  # only for a single chain
        self.assertEqual(d["numbering"]["B"], [{"original": "1-2", "written": "1-2"}])

    def test_chain_selection_drops_other_chains(self):
        res = self.crop(structure=CIF, chain="B")
        self.assertEqual({r["label_asym_id"] for r in self.rows(res.files["cropped.cif"])}, {"B"})

    def test_label_numbering_source(self):
        d = self.crop(structure=CIF, chain="A", residues="1-3", numbering="label").data
        self.assertEqual(d["residue_count"], 3)
        self.assertEqual(d["numbering"]["A"], [{"original": "1-3", "written": "1-3"}])
        self.assertEqual(d["gaps"], [])
        # auth numbering has no residue 1-3 in chain A
        with self.assertRaises(StepError):
            self.crop(structure=CIF, chain="A", residues="1-3")

    # ---- PDB paths
    def test_pdb_output_format(self):
        res = self.crop(structure=CIF, chain="A", residues="10-17", format="pdb")
        self.assertEqual(res.data["structure_file"], "steps/a/cropped.pdb")
        self.assertEqual(res.data["structure_format"], "pdb")
        lines = res.files["cropped.pdb"].splitlines()
        atoms = [ln for ln in lines if ln.startswith("ATOM")]
        self.assertEqual(len(atoms), 12)
        self.assertEqual(sorted({int(ln[22:26]) for ln in atoms}), [1, 2, 3, 4, 5, 6])
        self.assertEqual({ln[21] for ln in atoms}, {"A"})
        self.assertEqual(lines[-1], "END")
        self.assertEqual(res.data["size_chars"], len(res.files["cropped.pdb"]))

    def test_pdb_input_to_mmcif_and_gap(self):
        d = self.crop(structure=PDB, chain="A").data
        self.assertEqual(d["structure_format"], "mmcif")
        self.assertEqual(d["numbering"]["A"], [{"original": "10", "written": "1"}, {"original": "12-13", "written": "2-3"}])
        self.assertEqual(d["gaps"][0]["missing"], [11])
        self.assertEqual(d["contig"], "A1, 1, A2-3")
        self.assertEqual(d["atom_count"], 6)

    def test_pdb_to_pdb(self):
        res = self.crop(structure=PDB, chain="A", residues="12-13", format="pdb")
        atoms = [ln for ln in res.files["cropped.pdb"].splitlines() if ln.startswith("ATOM")]
        self.assertEqual([int(ln[22:26]) for ln in atoms], [1, 1, 2, 2])
        self.assertEqual(res.data["contig"], "A1-2")

    def test_pdb_7djn_matches_the_runner_example(self):
        res = self.crop(structure="pdb:7DJN", chain="A", residues="192-353")
        d = res.data
        self.assertEqual(d["contig"], "A1-107, 2, A108-160")
        self.assertEqual(d["gaps"][0]["missing"], [299, 300])
        self.assertEqual(d["residue_count"], 160)
        self.assertEqual(d["numbering"]["A"], [{"original": "192-298", "written": "1-107"}, {"original": "301-353", "written": "108-160"}])
        self.assertLess(d["size_chars"], 1_100_000)

    # ---- file: round trip
    def test_file_source_round_trip(self):
        first = self.crop(structure=CIF, chain="A", residues="10-17")
        out = self.run_dir / first.data["structure_file"]
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(first.files["cropped.cif"])
        self.assertEqual(load_structure("file:" + first.data["structure_file"], self.ctx()), first.files["cropped.cif"])
        second = self.crop(structure="file:" + first.data["structure_file"], residues="4-6")
        self.assertEqual(second.data["contig"], "A1-3")
        self.assertEqual(second.data["numbering"]["A"], [{"original": "4-6", "written": "1-3"}])

    # ---- validation
    def test_validation_errors(self):
        bad = [
            (dict(structure=CIF, chain="Z"), "chain Z"),
            (dict(structure=CIF, chain="A", residues="abc"), "residues"),
            (dict(structure=CIF, chain="A", residues="20-10"), "residues"),
            (dict(structure=CIF, chain="A", residues="100-200"), "no residues"),
            (dict(structure=CIF, residues="10-12"), "chain"),  # two chains and a residue range
            (dict(structure=CIF, chain="A", format="xyz"), "format"),
            (dict(structure=CIF, chain="A", numbering="foo"), "numbering"),
            (dict(structure=CIF, chain="AB!"), "chain"),
            (dict(structure="file:../outside.cif", chain="A"), "inside this run"),
            (dict(structure="pdb:ZZZZ", chain="A"), "ZZZZ"),
            (dict(structure=123, chain="A"), "structure"),
            (dict(chain="A"), "structure"),
        ]
        for args, needle in bad:
            with self.subTest(args={k: v for k, v in args.items() if k != "structure"}):
                with self.assertRaises(StepError) as cm:
                    self.crop(**args)
                self.assertIn(needle.lower(), str(cm.exception).lower())

    def test_registered_in_catalog(self):
        self.assertIsNotNone(default_catalog().get("local.crop_structure"))
        names = [t.name for t in local.TOOLS]
        self.assertIn("local.crop_structure", names)
        t = [t for t in local.TOOLS if t.name == "local.crop_structure"][0]
        self.assertEqual(t.cost_usd, 0.0)
        self.assertEqual(t.status, "ok")
        self.assertTrue({"structure_file", "size_chars", "numbering", "gaps", "contig"} <= set(t.returns))
        self.assertTrue(next(p for p in t.params if p.name == "structure").required)


if __name__ == "__main__":
    unittest.main()
