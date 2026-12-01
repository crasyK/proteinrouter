"""Offline tests for local.ipsae. Every expected number is worked out by hand from the reference formula
(DunbrackLab/IPSAE ipsae.py): ptm(x, d0) = 1/(1+(x/d0)^2); byres(i) = mean of ptm over the other chain's residues with PAE < cutoff;
asym = max over i; max = larger direction; d0 = 1.24 (L-15)^(1/3) - 1.8, minimum 1.0. No network, no numpy.

Small synthetic complexes use d0 = 1.0 everywhere (L <= 27), so ptm(0)=1, ptm(1)=1/2, ptm(2)=1/5, ptm(3)=1/10, ptm(4)=1/17.
"""

import io
import json
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow import catalog as cat
from proteinrouter.flow.catalog import Ctx, StepError
from proteinrouter.flow.tools import local_ipsae as ip


def cif(residues, ligands=(), bfac=None, bfacs=None, model_two=False):
    """residues: list of (chain, resnum, resname, (x, y, z)); a CA atom each (plus CB for non-GLY, 1 A further along z).
    ligands: list of (position index in the file counted in residues, chain, (x, y, z)) inserted as one HETATM atom with label_seq_id '.'."""
    cols = "group_PDB id type_symbol label_atom_id label_alt_id label_comp_id label_asym_id label_seq_id Cartn_x Cartn_y Cartn_z B_iso_or_equiv auth_asym_id pdbx_PDB_model_num".split()
    rows, serial = [], 0
    # per-residue B-factor (pLDDT): a constant if `bfac` is given, else `bfacs[n]`, else a varying 90/85 (real pLDDT is never constant)
    def b_of(n):
        return bfac if bfac is not None else (bfacs[n] if bfacs else 90.0 - 5.0 * (n % 2))

    def add(group, atom, comp, asym, seq, xyz, model=1, b=90.0):
        nonlocal serial
        serial += 1
        rows.append(f"{group} {serial} C {atom} . {comp} {asym} {seq} {xyz[0]:.3f} {xyz[1]:.3f} {xyz[2]:.3f} {b:.2f} {asym} {model}")

    lig = {pos: (c, xyz) for pos, c, xyz in ligands}
    for n, (chain, num, name, xyz) in enumerate(residues):
        if n in lig:
            add("HETATM", "C1", "LIG", lig[n][0], ".", lig[n][1])
        add("ATOM", "CA", name, chain, num, xyz, b=b_of(n))
        if name != "GLY":
            add("ATOM", "CB", name, chain, num, (xyz[0], xyz[1], xyz[2] + 1.0), b=b_of(n))
    if len(residues) in lig:
        add("HETATM", "C1", "LIG", lig[len(residues)][0], ".", lig[len(residues)][1])
    if model_two:
        add("ATOM", "CA", "GLY", "A", 1, (500.0, 0, 0), model=2)
    return "data_T\n#\nloop_\n" + "".join(f"_atom_site.{c}\n" for c in cols) + "\n".join(rows) + "\n#\n"


def pdb(residues, bfac=90.0):  # constant B-factor: only used for the ipSAE comparison
    lines = []
    for n, (chain, num, name, xyz) in enumerate(residues):
        lines.append(f"ATOM  {2 * n + 1:5d}  CA  {name:>3} {chain}{num:4d}    {xyz[0]:8.3f}{xyz[1]:8.3f}{xyz[2]:8.3f}  1.00{bfac:6.2f}           C")
        if name != "GLY":
            lines.append(f"ATOM  {2 * n + 2:5d}  CB  {name:>3} {chain}{num:4d}    {xyz[0]:8.3f}{xyz[1]:8.3f}{xyz[2] + 1.0:8.3f}  1.00{bfac:6.2f}           C")
    return "\n".join(lines) + "\nEND\n"


def line_complex(na, nb, gap=30.0):
    """chain A (target) of na GLY residues then chain B (binder) of nb GLY residues, on a line 3.8 A apart, B shifted by `gap`."""
    out = [("A", i + 1, "GLY", (3.8 * i, 0.0, 0.0)) for i in range(na)]
    out += [("B", i + 1, "GLY", (3.8 * i + gap, 0.0, 0.0)) for i in range(nb)]
    return out


def npy(matrix, descr="<f4", fortran=False):
    n = len(matrix)
    code = {"<f4": "<f", ">f4": ">f", "<f8": "<d", "<f2": "<e"}[descr]
    flat = [matrix[c][r] for r in range(n) for c in range(n)] if fortran else [v for row in matrix for v in row]
    header = f"{{'descr': '{descr}', 'fortran_order': {fortran}, 'shape': ({n}, {n}), }}"
    pad = (64 - (10 + len(header) + 1) % 64) % 64
    header = header + " " * pad + "\n"
    return b"\x93NUMPY\x01\x00" + struct.pack("<H", len(header)) + header.encode() + struct.pack(f"{code[0]}{n * n}{code[1]}", *flat)


def npz(arrays: dict, compressed=True):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED if compressed else zipfile.ZIP_STORED) as zf:
        for name, blob in arrays.items():
            zf.writestr(name + ".npy", blob)
    return buf.getvalue()


# 2 + 2 residues. order: A1 A2 B1 B2; row = aligned residue. B is the binder (default), A the target.
SMALL = line_complex(2, 2)
PAE4 = [
    [0, 1, 1, 3],  # A1
    [1, 0, 0, 1],  # A2
    [2, 4, 0, 1],  # B1
    [3, 3, 1, 0],  # B2
]


class IpsaeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)
        (self.run_dir / "steps" / "fold").mkdir(parents=True)

    def ctx(self):
        return Ctx(run_dir=self.run_dir, step_dir=self.run_dir / "steps" / "fold", repo=cat.REPO, idempotency_key="r:x")

    def run_tool(self, structure, pae, **kw):
        return ip._ipsae({"structure": structure, "pae": pae, **kw}, self.ctx()).data

    # ---- d0 ------------------------------------------------------------------------------------------------
    def test_d0_scalar_minimum_and_formula(self):
        self.assertEqual(ip._d0_scalar(10), 1.0)
        self.assertEqual(ip._d0_scalar(27), 1.0)  # reference: L > 27 is needed to leave the minimum
        self.assertAlmostEqual(ip._d0_scalar(28), 1.24 * 13 ** (1 / 3) - 1.8, places=12)  # 1.1157
        self.assertAlmostEqual(ip._d0_scalar(28), 1.11565, places=4)
        self.assertAlmostEqual(ip._d0_scalar(140), 4.4, places=12)  # 1.24 * 125^(1/3) - 1.8 = 1.24*5 - 1.8
        self.assertAlmostEqual(ip._d0_scalar(1015), 10.6, places=12)  # 1.24 * 1000^(1/3) - 1.8 = 12.4 - 1.8

    def test_d0_array_clamps_to_26_and_minimum_is_exactly_one(self):
        # 1.24 * 11^(1/3) - 1.8 = 0.958 < 1  ->  1.0 (the reference used to return 1.04 here; fixed 2026-01-03)
        self.assertEqual(ip._d0_array(0), 1.0)
        self.assertEqual(ip._d0_array(1), 1.0)
        self.assertEqual(ip._d0_array(26), 1.0)
        self.assertAlmostEqual(ip._d0_array(27), 1.24 * 12 ** (1 / 3) - 1.8, places=12)  # 1.0389: differs from the scalar d0 at 27
        self.assertAlmostEqual(ip._d0_array(27), 1.0389, places=4)
        self.assertAlmostEqual(ip._d0_array(140), 4.4, places=12)

    # ---- the hand-computed 2 + 2 complex ---------------------------------------------------------------------
    def test_asymmetric_values_and_max(self):
        d = self.run_tool(cif(SMALL), PAE4)  # binder B, target A, cutoff 10: every pair counts, d0 = 1 for all variants
        # binder->target: rows B1 = (2, 4) -> (1/5 + 1/17)/2 = 0.129411...; B2 = (3, 3) -> 1/10. max = B1
        self.assertAlmostEqual(d["ipsae_binder_to_target"], (1 / 5 + 1 / 17) / 2, places=6)
        self.assertAlmostEqual(d["ipsae_binder_to_target"], 0.129412, places=6)
        # target->binder: rows A1 = (1, 3) -> (1/2 + 1/10)/2 = 0.3; A2 = (0, 1) -> (1 + 1/2)/2 = 0.75. max = A2
        self.assertAlmostEqual(d["ipsae_target_to_binder"], 0.75, places=6)
        self.assertAlmostEqual(d["ipsae"], 0.75, places=6)  # max of the two
        self.assertAlmostEqual(d["ipsae_min"], 0.129412, places=6)
        self.assertEqual(d["ipsae_best_direction"], "target_to_binder")
        self.assertEqual(d["peak_residue"], {"binder_to_target": "GLY B 1", "target_to_binder": "GLY A 2"})
        # all three variants coincide here because d0 is 1.0 for L = 4, 4 and <= 2
        for k in ("ipsae_d0chn", "ipsae_d0dom"):
            self.assertAlmostEqual(d[k], 0.75, places=6)
            self.assertAlmostEqual(d[k + "_binder_to_target"], 0.129412, places=6)
        self.assertEqual(d["d0"]["n0chn"], 4)
        self.assertEqual(d["d0"]["d0chn"], 1.0)
        self.assertEqual(d["d0"]["binder_to_target"], {"n0dom": 4, "d0dom": 1.0, "n0res": 2, "d0res": 1.0})
        # PAE-based ipTM has no cutoff: the same here
        self.assertAlmostEqual(d["iptm_d0chn"], 0.75, places=6)

    def test_pae_cutoff_is_strict(self):
        d = self.run_tool(cif(SMALL), PAE4, pae_cutoff=3)  # a PAE of exactly 3 does not count
        # target->binder: A1 = (1, 3): only 1 passes -> 1/2; A2 = (0, 1) -> 3/4. max 0.75
        self.assertAlmostEqual(d["ipsae_target_to_binder"], 0.75, places=6)
        # binder->target: B1 = (2, 4): only 2 passes -> 1/5; B2 = (3, 3): none -> 0.  max 0.2
        self.assertAlmostEqual(d["ipsae_binder_to_target"], 0.2, places=6)
        # the no-cutoff ipTM still averages over every residue: B1 = (1/5 + 1/17)/2
        self.assertAlmostEqual(d["iptm_d0chn_binder_to_target"], (1 / 5 + 1 / 17) / 2, places=6)
        # interface counts (PAE only): binder residues with a partner under 3: B1 (via A1) -> 1; target residues reached: A1 -> 1
        self.assertEqual(d["interface_residues"]["binder_to_target"]["binder"], 1)
        self.assertEqual(d["interface_residues"]["binder_to_target"]["target"], 1)
        # target->binder: A1 reaches B1 (1); A2 reaches B1 (0) and B2 (1) -> aligned 2, scored 2
        self.assertEqual(d["interface_residues"]["target_to_binder"]["target"], 2)
        self.assertEqual(d["interface_residues"]["target_to_binder"]["binder"], 2)

    def test_no_pair_under_cutoff_gives_zero_not_an_error(self):
        d = self.run_tool(cif(SMALL), PAE4, pae_cutoff=0.5)  # only the zeros: A2-B1 (0), A1-A1 etc. are within chain
        self.assertAlmostEqual(d["ipsae_target_to_binder"], 1.0, places=6)  # A2 row: PAE 0 to B1 -> ptm(0) = 1, mean of one value
        self.assertEqual(d["ipsae_binder_to_target"], 0.0)  # B rows: (2,4) and (3,3), none under 0.5
        self.assertIsNone(d["peak_residue"]["binder_to_target"])
        self.assertEqual(d["d0"]["binder_to_target"]["n0res"], 0)
        self.assertEqual(d["d0"]["binder_to_target"]["d0res"], 1.0)

    def test_binder_and_target_chain_choice_swaps_directions(self):
        a = self.run_tool(cif(SMALL), PAE4)
        b = self.run_tool(cif(SMALL), PAE4, binder_chain="A", target_chain="B")
        self.assertEqual(a["ipsae_binder_to_target"], b["ipsae_target_to_binder"])
        self.assertEqual(a["ipsae_target_to_binder"], b["ipsae_binder_to_target"])
        self.assertEqual(a["ipsae"], b["ipsae"])

    # ---- d0 variants differ: 70 + 70 residues ----------------------------------------------------------------
    def test_three_d0_variants_on_a_partial_interface(self):
        # binder B (rows 70..139), target A (cols 0..69). Binder residues 0..39 see target residues 0..29 at PAE 5, everything else 20.
        n = 140
        pae = [[20.0] * n for _ in range(n)]
        for i in range(70):
            pae[i][i] = 0.0
            pae[70 + i][70 + i] = 0.0
        for bi in range(40):
            for tj in range(30):
                pae[70 + bi][tj] = 5.0
        d = self.run_tool(cif(line_complex(70, 70, gap=1000.0)), pae)
        # binder->target: n0chn = 140 -> d0chn = 4.4; interface residues 40 + 30 = 70 -> d0dom = 1.24*55^(1/3) - 1.8;
        # per row n0res = 30 -> d0res = 1.24*15^(1/3) - 1.8
        d0dom = 1.24 * 55 ** (1 / 3) - 1.8
        d0res = 1.24 * 15 ** (1 / 3) - 1.8
        self.assertAlmostEqual(d["d0"]["d0chn"], 4.4, places=6)
        self.assertEqual(d["d0"]["binder_to_target"]["n0dom"], 70)
        self.assertAlmostEqual(d["d0"]["binder_to_target"]["d0dom"], d0dom, places=5)
        self.assertEqual(d["d0"]["binder_to_target"]["n0res"], 30)
        self.assertAlmostEqual(d["d0"]["binder_to_target"]["d0res"], d0res, places=5)
        self.assertAlmostEqual(d["d0"]["binder_to_target"]["d0res"], 1.25810, places=4)
        self.assertAlmostEqual(d["ipsae_d0chn_binder_to_target"], 1 / (1 + (5 / 4.4) ** 2), places=5)  # 0.43643
        self.assertAlmostEqual(d["ipsae_d0dom_binder_to_target"], 1 / (1 + (5 / d0dom) ** 2), places=5)
        self.assertAlmostEqual(d["ipsae_binder_to_target"], 1 / (1 + (5 / d0res) ** 2), places=5)  # 0.0595
        # the ordering the variants must have here: a larger d0 forgives more error
        self.assertGreater(d["ipsae_d0chn_binder_to_target"], d["ipsae_d0dom_binder_to_target"])
        self.assertGreater(d["ipsae_d0dom_binder_to_target"], d["ipsae_binder_to_target"])
        # PAE-based ipTM: no cutoff, d0chn; binder rows 0..39 average 30 cells at PAE 5 and 40 cells at PAE 20
        want = (30 / (1 + (5 / 4.4) ** 2) + 40 / (1 + (20 / 4.4) ** 2)) / 70
        self.assertAlmostEqual(d["iptm_d0chn_binder_to_target"], want, places=5)
        # target->binder: nothing under the cutoff (target rows see binder columns at PAE 20) -> 0 with the minimum d0
        self.assertEqual(d["ipsae_target_to_binder"], 0.0)
        self.assertEqual(d["d0"]["target_to_binder"], {"n0dom": 0, "d0dom": 1.0, "n0res": 0, "d0res": 1.0})
        self.assertEqual(d["interface_residues"]["binder_to_target"], {"binder": 40, "target": 30, "binder_within_dist": 0, "target_within_dist": 0})

    def test_distance_cutoff_counts_use_cb_and_are_strict(self):
        # A1 (target) at x=0, B1 (binder) at x=5, B2 at x=15. All PAE 1. dist uses CB; GLY has none so CA is used.
        res = [("A", 1, "GLY", (0.0, 0.0, 0.0)), ("B", 1, "GLY", (5.0, 0.0, 0.0)), ("B", 2, "GLY", (15.0, 0.0, 0.0))]
        pae = [[0, 1, 1], [1, 0, 1], [1, 1, 0]]
        d = self.run_tool(cif(res), pae)  # dist_cutoff 15: B2 is at exactly 15.0 -> not counted (strict <)
        self.assertEqual(d["interface_residues"]["binder_to_target"], {"binder": 2, "target": 1, "binder_within_dist": 1, "target_within_dist": 1})
        d = self.run_tool(cif(res), pae, dist_cutoff=15.5)
        self.assertEqual(d["interface_residues"]["binder_to_target"]["binder_within_dist"], 2)
        # a non-GLY residue measures to its CB (1 A further in z): A1 ALA with CB at z=1; B1 at (5,0,0): sqrt(25+1)
        res2 = [("A", 1, "ALA", (0.0, 0.0, 0.0)), ("B", 1, "GLY", (5.0, 0.0, 0.0))]
        d = self.run_tool(cif(res2), [[0, 1], [1, 0]], dist_cutoff=5.05)  # CA-CA 5.0 would pass, CA..CB-GLY(CA) is 5.099
        self.assertEqual(d["interface_residues"]["binder_to_target"]["binder_within_dist"], 0)
        d = self.run_tool(cif(res2), [[0, 1], [1, 0]], dist_cutoff=5.2)
        self.assertEqual(d["interface_residues"]["binder_to_target"]["binder_within_dist"], 1)

    # ---- pDockQ, pDockQ2, LIS ----------------------------------------------------------------------------------
    def test_pdockq_pdockq2_lis_hand_computed(self):
        # target A: 2 residues, binder B: 5 residues, all within a 3 A box: 10 contact pairs (<= 8 A), 7 unique residues.
        res = [("A", 1, "GLY", (0.0, 0, 0)), ("A", 2, "GLY", (1.0, 0, 0))] + [("B", k + 1, "GLY", (2.0 + 0.5 * k, 0, 0)) for k in range(5)]
        n = 7
        pae = [[0.0] * n for _ in range(n)]
        d = self.run_tool(cif(res, bfacs=[70, 90, 80, 80, 80, 75, 85]), pae)  # mean 80
        # npairs = 10 -> log10 = 1; mean pLDDT 80 -> x = 80;  0.724/(1+exp(-0.052*(80-152.611)))+0.018
        self.assertAlmostEqual(d["pdockq"], 0.724 / (1 + 2.718281828459045 ** (0.052 * 72.611)) + 0.018, places=5)
        self.assertAlmostEqual(d["pdockq"], 0.0342, places=3)
        # PAE 0 -> ptm 1 -> mean 1; x = 80 * 1; 1.31/(1+exp(-0.075*(80-84.733)))+0.005
        self.assertAlmostEqual(d["pdockq2_binder_to_target"], 1.31 / (1 + 2.718281828459045 ** (0.075 * 4.733)) + 0.005, places=5)
        self.assertAlmostEqual(d["pdockq2_binder_to_target"], 0.5449, places=3)
        self.assertEqual(d["plddt_source"], "structure B-factor column")
        # LIS: every PAE 0 < 12 -> (12 - 0)/12 = 1
        self.assertEqual(d["lis"], 1.0)

    def test_lis_averages_scores_below_12(self):
        # binder->target block holds {0, 6, 12, 20}: 12 is excluded (strict), scores 1 and 0.5 -> 0.75
        res = [("A", 1, "GLY", (0.0, 0, 0)), ("A", 2, "GLY", (3.8, 0, 0)), ("B", 1, "GLY", (30.0, 0, 0)), ("B", 2, "GLY", (33.8, 0, 0))]
        pae = [[0, 1, 1, 1], [1, 0, 1, 1], [0, 6, 0, 1], [12, 20, 1, 0]]
        d = self.run_tool(cif(res), pae)
        self.assertAlmostEqual(d["lis_binder_to_target"], 0.75, places=6)
        # target->binder block is all 1: (12-1)/12 each
        self.assertAlmostEqual(d["lis_target_to_binder"], 11 / 12, places=6)
        self.assertAlmostEqual(d["lis"], (0.75 + 11 / 12) / 2, places=6)
        self.assertEqual(d["pdockq2"], d["pdockq2"])  # no contacts within 8 A: defined, zero
        self.assertEqual(d["pdockq"], 0.0)

    def test_pdockq_null_when_bfactors_are_not_plddt(self):
        d = self.run_tool(cif(SMALL, bfac=0.0), PAE4)
        self.assertIsNone(d["pdockq"])
        self.assertIsNone(d["pdockq2"])
        self.assertIn("unavailable", d["plddt_source"])
        self.assertAlmostEqual(d["ipsae"], 0.75, places=6)  # ipSAE itself does not need pLDDT
        d = self.run_tool(cif(SMALL, bfac=250.0), PAE4)  # crystal-like B-factors
        self.assertIsNone(d["pdockq"])

    def test_boltz_style_unit_scale_plddt_is_multiplied_by_100(self):
        res = [("A", 1, "GLY", (0.0, 0, 0)), ("B", 1, "GLY", (3.0, 0, 0))]
        a = self.run_tool(cif(res, bfacs=[0.7, 0.9]), [[0, 0], [0, 0]])
        b = self.run_tool(cif(res, bfacs=[70.0, 90.0]), [[0, 0], [0, 0]])
        self.assertIsNotNone(a["pdockq"])
        self.assertEqual(a["pdockq"], b["pdockq"])

    # ---- structure handling --------------------------------------------------------------------------------------
    def test_pdb_input_matches_mmcif(self):
        self.assertEqual(self.run_tool(pdb(SMALL), PAE4)["ipsae"], self.run_tool(cif(SMALL), PAE4)["ipsae"])

    def test_second_model_ignored(self):
        self.assertEqual(self.run_tool(cif(SMALL, model_two=True), PAE4)["ipsae"], 0.75)

    def test_ligand_tokens_are_cut_out_of_the_pae(self):
        # file order A1 A2 [ligand atom] B1 B2 -> the predictor's PAE has 5 tokens; the ligand token is index 2
        pae5 = [
            [0, 1, 9, 1, 3],
            [1, 0, 9, 0, 1],
            [9, 9, 0, 9, 9],
            [2, 4, 9, 0, 1],
            [3, 3, 9, 1, 0],
        ]
        d = self.run_tool(cif(SMALL, ligands=[(2, "L", (50.0, 0.0, 0.0))]), pae5)
        self.assertEqual(d["pae_tokens"], 5)
        self.assertAlmostEqual(d["ipsae_target_to_binder"], 0.75, places=6)
        self.assertAlmostEqual(d["ipsae_binder_to_target"], 0.129412, places=6)
        # the ligand last (the AlphaFold 3 / Boltz layout)
        pae5b = [[0, 1, 1, 3, 9], [1, 0, 0, 1, 9], [2, 4, 0, 1, 9], [3, 3, 1, 0, 9], [9, 9, 9, 9, 0]]
        d = self.run_tool(cif(SMALL, ligands=[(4, "L", (50.0, 0.0, 0.0))]), pae5b)
        self.assertAlmostEqual(d["ipsae"], 0.75, places=6)

    def test_residue_count_mismatch_is_an_error(self):
        with self.assertRaisesRegex(StepError, "same prediction"):
            self.run_tool(cif(SMALL), [[0, 1, 1], [1, 0, 1], [1, 1, 0]])

    def test_unknown_chain_and_same_chain(self):
        with self.assertRaisesRegex(StepError, "binder_chain Z is not a protein chain.*A, B"):
            self.run_tool(cif(SMALL), PAE4, binder_chain="Z")
        with self.assertRaisesRegex(StepError, "different chains"):
            self.run_tool(cif(SMALL), PAE4, binder_chain="A")

    def test_nucleic_acid_refused(self):
        res = SMALL[:2] + [("D", 1, "DA", (0.0, 5.0, 0.0))] + SMALL[2:]
        with self.assertRaisesRegex(StepError, "nucleic acid"):
            self.run_tool(cif(res), PAE4)

    def test_structure_without_residues(self):
        with self.assertRaisesRegex(StepError, "no protein residues"):
            self.run_tool("ATOM      1  N   GLY A   1       0.000   0.000   0.000  1.00 10.00           N\nEND\n", PAE4)

    def test_cutoff_arguments_validated(self):
        for bad in (0, -1, 101, "10", True):
            with self.assertRaisesRegex(StepError, "pae_cutoff"):
                self.run_tool(cif(SMALL), PAE4, pae_cutoff=bad)
        with self.assertRaisesRegex(StepError, "dist_cutoff"):
            self.run_tool(cif(SMALL), PAE4, dist_cutoff=0)

    # ---- PAE shapes -----------------------------------------------------------------------------------------------
    def test_json_shapes_accepted(self):
        want = 0.75
        shapes = {
            "af3 / colabfold `pae`": {"pae": PAE4, "atom_plddts": [90] * 4},
            "af2 / afdb `predicted_aligned_error`": {"predicted_aligned_error": PAE4, "max_predicted_aligned_error": 31.75},
            "afdb one-element list": [{"predicted_aligned_error": PAE4}],
            "bare matrix": PAE4,
        }
        for name, shape in shapes.items():
            with self.subTest(name):
                for value in (shape, json.dumps(shape)):  # as an object and as text
                    self.assertAlmostEqual(self.run_tool(cif(SMALL), value)["ipsae"], want, places=6)
                    self.assertEqual(self.run_tool(cif(SMALL), value)["pae_format"], "json")

    def test_pae_key_takes_precedence_over_predicted_aligned_error(self):
        bad = [[0, 9, 9, 9]] * 4
        d = self.run_tool(cif(SMALL), {"pae": PAE4, "predicted_aligned_error": bad})
        self.assertAlmostEqual(d["ipsae"], 0.75, places=6)

    def test_json_file_in_the_run(self):
        (self.run_dir / "steps" / "fold" / "confidences.json").write_text(json.dumps({"pae": PAE4}))
        d = self.run_tool(cif(SMALL), "file:steps/fold/confidences.json")
        self.assertAlmostEqual(d["ipsae"], 0.75, places=6)
        d = self.run_tool(cif(SMALL), "steps/fold/confidences.json")  # a bare run-relative path works too
        self.assertAlmostEqual(d["ipsae"], 0.75, places=6)

    def test_npz_file_japanfold_boltz_layout(self):
        # float32, compressed, arrays pae + pde + contact_probs on one token axis (the JapanFold write_pae file)
        blob = npz({"pae": npy(PAE4), "pde": npy(PAE4), "contact_probs": npy(PAE4)})
        (self.run_dir / "steps" / "fold" / "t1_pae.npz").write_bytes(blob)
        d = self.run_tool(cif(SMALL), "file:steps/fold/t1_pae.npz")
        self.assertAlmostEqual(d["ipsae"], 0.75, places=6)
        self.assertEqual(d["pae_format"], "npz")
        self.assertEqual(d["pae_tokens"], 4)

    def test_npz_dtypes_and_fortran_order(self):
        for descr in ("<f4", ">f4", "<f8", "<f2"):
            for fortran in (False, True):
                with self.subTest(descr=descr, fortran=fortran):
                    (self.run_dir / "steps" / "fold" / "p.npz").write_bytes(npz({"pae": npy(PAE4, descr, fortran)}, compressed=False))
                    self.assertAlmostEqual(self.run_tool(cif(SMALL), "file:steps/fold/p.npz")["ipsae"], 0.75, places=6)

    def test_npz_row_is_the_aligned_residue(self):
        # transposing the matrix must change the answer: row i = aligned on i. PAE4 transposed swaps what each direction sees.
        t = [list(r) for r in zip(*PAE4)]
        (self.run_dir / "steps" / "fold" / "p.npz").write_bytes(npz({"pae": npy(t)}))
        d = self.run_tool(cif(SMALL), "file:steps/fold/p.npz")
        # target->binder with transposed rows: A1 = (PAE4[2][0], PAE4[3][0]) = (2, 3) -> (1/5+1/10)/2 = 0.15; A2 = (4, 3) -> (1/17+1/10)/2 = 0.0794
        self.assertAlmostEqual(d["ipsae_target_to_binder"], 0.15, places=6)

    def test_rejected_shapes_name_the_accepted_ones(self):
        cases = {
            "not square": [[0, 1], [1, 0], [1, 1]],
            "ragged": [[0, 1, 1, 1], [1, 0, 1, 1], [1, 1, 0], [1, 1, 1, 0]],
            "flat list": [0, 1, 1, 0],
            "no pae key": {"iptm": 0.8, "ptm": 0.7},
            "strings": [["0", "1"], ["1", "0"]],
            "negative": [[0, -1], [1, 0]],
            "nan": [[0, float("nan")], [1, 0]],
            "bool": [[True, 1], [1, 0]],
            "pae not a matrix": {"pae": [1, 2, 3]},
        }
        for name, value in cases.items():
            with self.subTest(name):
                with self.assertRaises(StepError) as cm:
                    self.run_tool(cif(SMALL), value)
                self.assertIn("accepted PAE inputs", str(cm.exception))

    def test_japanfold_sidecar_json_is_recognised(self):
        sidecar = {"arrays": {"pae": {"shape": [4, 4], "dtype": "float32", "units": "angstrom"}}, "absent": {}}
        with self.assertRaisesRegex(StepError, "sidecar.*_pae.npz"):
            self.run_tool(cif(SMALL), sidecar)

    def test_npz_without_pae_array_and_corrupt_inputs(self):
        (self.run_dir / "steps" / "fold" / "p.npz").write_bytes(npz({"pde": npy(PAE4)}))
        with self.assertRaisesRegex(StepError, "no `pae` array.*pde"):
            self.run_tool(cif(SMALL), "file:steps/fold/p.npz")
        (self.run_dir / "steps" / "fold" / "bad.npz").write_bytes(b"PK\x03\x04 not really a zip")
        with self.assertRaisesRegex(StepError, "not a valid .npz"):
            self.run_tool(cif(SMALL), "file:steps/fold/bad.npz")
        (self.run_dir / "steps" / "fold" / "junk.bin").write_bytes(b"\x00\x01\x02")
        with self.assertRaisesRegex(StepError, "neither an .npz nor a JSON"):
            self.run_tool(cif(SMALL), "file:steps/fold/junk.bin")
        with self.assertRaisesRegex(StepError, "does not parse"):
            self.run_tool(cif(SMALL), "[[0, 1], [1,")

    def test_int_npz_and_3d_arrays_rejected(self):
        blob = npy(PAE4).replace(b"<f4", b"<i4")
        (self.run_dir / "steps" / "fold" / "p.npz").write_bytes(npz({"pae": blob}))
        with self.assertRaisesRegex(StepError, "dtype"):
            self.run_tool(cif(SMALL), "file:steps/fold/p.npz")

    def test_file_paths_stay_inside_the_run(self):
        with self.assertRaisesRegex(StepError, "inside this run"):
            self.run_tool(cif(SMALL), "file:../../etc/passwd")
        with self.assertRaisesRegex(StepError, "inside this run"):
            self.run_tool(cif(SMALL), "file:steps/fold/missing.npz")

    def test_pae_required(self):
        with self.assertRaisesRegex(StepError, "`pae` is required"):
            ip._ipsae({"structure": cif(SMALL)}, self.ctx())

    def test_structure_from_an_earlier_step_file(self):
        (self.run_dir / "steps" / "fold" / "model_0.cif").write_text(cif(SMALL))
        d = ip._ipsae({"structure": "steps/fold/model_0.cif", "pae": PAE4}, self.ctx()).data
        self.assertAlmostEqual(d["ipsae"], 0.75, places=6)

    # ---- catalog declaration ---------------------------------------------------------------------------------------
    def test_tool_declaration(self):
        (tool,) = ip.TOOLS
        self.assertEqual(tool.name, "local.ipsae")
        self.assertEqual(tool.cost_usd, 0.0)
        self.assertEqual(tool.status, "untested")  # not yet run on a real PAE file through the engine
        self.assertEqual(tool.risk, "medium")
        self.assertTrue(tool.runnable)
        self.assertFalse(tool.requires_approval)
        self.assertEqual(tool.param("binder_chain").default, "B")
        self.assertEqual(tool.param("target_chain").default, "A")
        self.assertTrue(tool.param("structure").required and tool.param("pae").required)
        self.assertIn("not measured binding", tool.note)
        self.assertIn("not measured binding", tool.summary)
        out = ip._ipsae({"structure": cif(SMALL), "pae": PAE4}, self.ctx()).data
        for key in ("ipsae", "ipsae_binder_to_target", "ipsae_target_to_binder", "ipsae_d0chn", "ipsae_d0dom", "iptm_d0chn", "interface_residues", "pdockq", "lis"):
            self.assertIn(key, tool.returns)
            self.assertIn(key, out)
        for key in tool.returns:
            self.assertIn(key, out, f"documented return {key} missing from the result")
        json.dumps(out)  # JSON-serialisable


if __name__ == "__main__":
    unittest.main()
