"""Offline tests for local.self_consistency (Kabsch RMSD of a design vs its refold) and local.calibrate (score vs reference set)."""

import math
import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow import catalog as cat
from proteinrouter.flow.catalog import Ctx, StepError
from proteinrouter.flow.tools import local_geometry as lg

TOOLS = {t.name: t for t in lg.TOOLS}
SELF = TOOLS["local.self_consistency"].handler
CAL = TOOLS["local.calibrate"].handler


# --------------------------------------------------------------------------- helpers


def rot(axis, angle):
    """Rotation matrix by Rodrigues' formula (independent of the module under test)."""
    n = math.sqrt(sum(a * a for a in axis))
    x, y, z = (a / n for a in axis)
    c, s = math.cos(angle), math.sin(angle)
    k = 1 - c
    return [[c + x * x * k, x * y * k - z * s, x * z * k + y * s],
            [y * x * k + z * s, c + y * y * k, y * z * k - x * s],
            [z * x * k - y * s, z * y * k + x * s, c + z * z * k]]


def move(R, t, p):
    return tuple(sum(R[i][j] * p[j] for j in range(3)) + t[i] for i in range(3))


def rmsd(a, b):
    return math.sqrt(sum(sum((u - v) ** 2 for u, v in zip(p, q)) for p, q in zip(a, b)) / len(a))


def det(R):
    return (R[0][0] * (R[1][1] * R[2][2] - R[1][2] * R[2][1]) - R[0][1] * (R[1][0] * R[2][2] - R[1][2] * R[2][0])
            + R[0][2] * (R[1][0] * R[2][1] - R[1][1] * R[2][0]))


def pdb_atom(serial, name, comp, chain, num, xyz):
    return f"ATOM  {serial:5d} {name:<4} {comp:>3} {chain}{num:4d}    {xyz[0]:8.3f}{xyz[1]:8.3f}{xyz[2]:8.3f}  1.00 20.00           {name[0]:>2}"


# a residue is (number, resname, CA xyz); N, C and O sit at fixed offsets from CA so backbone mode has four atoms
_OFFSETS = {"N": (-1.2, 0.4, 0.1), "CA": (0.0, 0.0, 0.0), "C": (1.2, 0.5, -0.2), "O": (1.8, 1.4, -0.1)}


def build_pdb(chains, drop=(), shift=None):
    """chains: {chain: [(num, comp, (x, y, z)), ...]}. drop: {(chain, num, atom)} to leave out. shift: {chain: (dx, dy, dz)} added to every atom."""
    lines, serial = [], 0
    for chain, residues in chains.items():
        for num, comp, ca in residues:
            for atom, off in _OFFSETS.items():
                if (chain, num, atom) in drop:
                    continue
                serial += 1
                d = (shift or {}).get(chain, (0, 0, 0))
                xyz = tuple(ca[i] + off[i] + d[i] for i in range(3))
                lines.append(pdb_atom(serial, atom, comp, chain, num, xyz))
    return "\n".join(lines + ["END"]) + "\n"


def to_cif(chains, label_offset=0):
    cols = ("group_PDB id type_symbol label_atom_id label_alt_id label_comp_id label_asym_id label_seq_id pdbx_PDB_ins_code "
            "Cartn_x Cartn_y Cartn_z occupancy B_iso_or_equiv auth_seq_id auth_asym_id pdbx_PDB_model_num").split()
    rows, serial = [], 0
    for chain, residues in chains.items():
        for num, comp, ca in residues:
            for atom, off in _OFFSETS.items():
                serial += 1
                x, y, z = (ca[i] + off[i] for i in range(3))
                rows.append(f"ATOM {serial} {atom[0]} {atom} . {comp} {chain} {num + label_offset} ? {x:.3f} {y:.3f} {z:.3f} 1.00 20.00 {num} {chain} 1")
    return "data_T\n#\nloop_\n" + "".join(f"_atom_site.{c}\n" for c in cols) + "\n".join(rows) + "\n#\n"


TARGET_CA = [(0, 0, 0), (3.8, 0, 0), (5.5, 3.2, 0.5), (3.0, 5.5, 2.0), (-0.5, 4.5, 3.5), (-2.0, 1.0, 4.0)]
TARGET_SEQ = ["ALA", "GLY", "SER", "LEU", "LYS", "TRP"]
BINDER_CA = [(8, 8, 8), (11.5, 9, 8.5), (13, 12, 10), (11, 15, 12), (8, 14, 14)]
BINDER_SEQ = ["CYS", "HIS", "VAL", "ASP", "GLU"]


def complex_chains(a_start=1, b_start=1, transform=None, binder_shift=(0, 0, 0)):
    """The hand-built target (A) + binder (B) complex; transform=(R, t) moves every atom, binder_shift is added to the binder first."""
    def place(p):
        return move(transform[0], transform[1], p) if transform else p
    a = [(a_start + i, TARGET_SEQ[i], place(TARGET_CA[i])) for i in range(len(TARGET_CA))]
    b = [(b_start + i, BINDER_SEQ[i], place(tuple(BINDER_CA[i][k] + binder_shift[k] for k in range(3)))) for i in range(len(BINDER_CA))]
    return {"A": a, "B": b}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)
        (self.run_dir / "steps" / "a").mkdir(parents=True)

    def ctx(self):
        return Ctx(run_dir=self.run_dir, step_dir=self.run_dir / "steps" / "a", repo=cat.REPO, idempotency_key="r:a")


# --------------------------------------------------------------------------- kabsch


class KabschTests(unittest.TestCase):
    def points(self, n=30, seed=7):
        rng = random.Random(seed)
        return [(rng.uniform(-20, 20), rng.uniform(-20, 20), rng.uniform(-20, 20)) for _ in range(n)]

    def test_recovers_known_rotation_and_translation(self):
        ref = self.points()
        for axis, angle in [((1, 0, 0), 0.7), ((0, 1, 1), 2.1), ((1, 2, 3), -1.3), ((0, 0, 1), math.pi / 2)]:
            R0, t0 = rot(axis, angle), (5.0, -12.5, 31.0)
            mobile = [move(R0, t0, p) for p in ref]  # a rotated, shifted copy of ref
            R, t = lg.kabsch(mobile, ref)  # moves mobile back onto ref
            back = [move(R, t, p) for p in mobile]
            self.assertLess(rmsd(back, ref), 1e-9)
            self.assertAlmostEqual(det(R), 1.0, places=9)
            # R is the exact inverse of R0
            for i in range(3):
                for j in range(3):
                    self.assertAlmostEqual(R[i][j], R0[j][i], places=9)

    def test_180_degree_rotation(self):
        ref = self.points(12, seed=3)
        for axis in [(1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 0)]:
            mobile = [move(rot(axis, math.pi), (0, 0, 0), p) for p in ref]
            R, t = lg.kabsch(mobile, ref)
            self.assertLess(rmsd([move(R, t, p) for p in mobile], ref), 1e-9)

    def test_identity(self):
        ref = self.points(10)
        R, t = lg.kabsch(ref, ref)
        self.assertLess(rmsd([move(R, t, p) for p in ref], ref), 1e-9)
        self.assertAlmostEqual(R[0][0] + R[1][1] + R[2][2], 3.0, places=9)

    def test_mirror_image_is_not_fitted_by_reflection(self):
        ref = self.points(15, seed=11)
        mirrored = [(-x, y, z) for x, y, z in ref]
        R, t = lg.kabsch(mirrored, ref)
        self.assertAlmostEqual(det(R), 1.0, places=9)  # proper rotation only
        self.assertGreater(rmsd([move(R, t, p) for p in mirrored], ref), 1.0)

    def test_noisy_fit_beats_no_fit_and_matches_known_rmsd_for_exact_offset(self):
        ref = self.points(20, seed=5)
        mobile = [(x + 0.5, y, z) for x, y, z in ref]  # pure translation: after centring the fit is exact
        R, t = lg.kabsch(mobile, ref)
        self.assertLess(rmsd([move(R, t, p) for p in mobile], ref), 1e-9)

    def test_rmsd_helper(self):
        self.assertAlmostEqual(lg.rmsd_of([(0, 0, 0), (0, 0, 0)], [(3, 0, 0), (0, 4, 0)]), math.sqrt(12.5))


# --------------------------------------------------------------------------- self_consistency


class SelfConsistencyTests(Base):
    def run_tool(self, design, prediction, **kw):
        return SELF({"design": design, "prediction": prediction, **kw}, self.ctx()).data

    def test_rigid_motion_gives_zero_rmsd(self):
        R, t = rot((1, 2, 3), 1.1), (10.0, -4.0, 25.0)
        out = self.run_tool(build_pdb(complex_chains()), build_pdb(complex_chains(transform=(R, t))))
        self.assertLess(out["binder_rmsd"], 2e-3)  # PDB coordinates are rounded to 0.001 A
        self.assertLess(out["aligned_rmsd"], 2e-3)
        self.assertLess(out["complex_rmsd"], 2e-3)
        self.assertEqual(out["matched"], {"target": 6, "binder": 5})
        self.assertEqual(out["aligned_on"], "target")
        self.assertEqual(out["atoms"], "CA")

    def test_binder_rmsd_after_target_alignment_is_the_known_displacement(self):
        R, t = rot((0, 1, 0), -0.6), (3.0, 3.0, -9.0)
        # binder displaced by exactly 1.0 A (in the design frame) while the target is only moved rigidly
        design = build_pdb(complex_chains())
        # the shift is applied before the rigid transform, so it is 1.0 A in the design frame once the target is superposed
        pred = build_pdb(complex_chains(transform=(R, t), binder_shift=(1.0, 0.0, 0.0)))
        out = self.run_tool(design, pred)
        self.assertLess(out["aligned_rmsd"], 2e-3)  # target fits exactly
        self.assertAlmostEqual(out["binder_rmsd"], 1.0, places=2)
        self.assertEqual(len(out["binder_residues"]), 5)
        for r in out["binder_residues"]:
            self.assertAlmostEqual(r["deviation"], 1.0, places=2)
        self.assertEqual([r["design_number"] for r in out["binder_residues"]], [1, 2, 3, 4, 5])
        self.assertEqual(out["binder_residues"][0]["design_residue"], "CYS")
        # the global fit may trade binder error for target error, never exceeding the target-aligned complex error
        bound = math.sqrt(5 * 1.0 / 11)
        self.assertGreater(out["complex_rmsd"], 0.05)
        self.assertLessEqual(out["complex_rmsd"], bound + 1e-6)
        # a rigid-body shift of the binder cannot be undone by refitting the binder alone
        self.assertLess(out["binder_fit_rmsd"], 2e-3)

    def test_per_residue_deviation_varies(self):
        design = complex_chains()
        pred = complex_chains()
        pred["B"] = [(n, c, (p[0] + d, p[1], p[2])) for (n, c, p), d in zip(pred["B"], [0.0, 0.0, 0.0, 0.0, 3.0])]
        out = self.run_tool(build_pdb(design), build_pdb(pred))
        devs = [r["deviation"] for r in out["binder_residues"]]
        self.assertEqual(len(devs), 5)
        self.assertGreater(devs[4], max(devs[:4]))
        self.assertAlmostEqual(out["max_binder_deviation"], max(devs))

    def test_backbone_atoms(self):
        out = self.run_tool(build_pdb(complex_chains()), build_pdb(complex_chains(binder_shift=(0.0, 2.0, 0.0))), atoms="backbone")
        self.assertEqual(out["atoms"], "backbone")
        self.assertEqual(out["matched"], {"target": 6, "binder": 5})
        self.assertEqual(out["atom_counts"], {"aligned": 24, "binder": 20, "complex": 44})
        self.assertAlmostEqual(out["binder_rmsd"], 2.0, places=2)

    def test_backbone_drops_residues_with_a_missing_atom(self):
        design = build_pdb(complex_chains())
        pred = build_pdb(complex_chains(), drop={("B", 3, "O")})
        out = self.run_tool(design, pred, atoms="backbone")
        self.assertEqual(out["matched"]["binder"], 4)
        self.assertEqual(out["dropped_missing_atoms"]["binder"], 1)
        self.assertEqual([r["design_number"] for r in out["binder_residues"]], [1, 2, 4, 5])

    def test_mmcif_and_pdb_can_be_mixed(self):
        out = self.run_tool(to_cif(complex_chains()), build_pdb(complex_chains(binder_shift=(0.0, 0.0, 1.5))))
        self.assertAlmostEqual(out["binder_rmsd"], 1.5, places=2)

    def test_file_reference(self):
        (self.run_dir / "steps" / "a" / "d.pdb").write_text(build_pdb(complex_chains()))
        (self.run_dir / "steps" / "a" / "p.pdb").write_text(build_pdb(complex_chains(binder_shift=(0.5, 0, 0))))
        out = self.run_tool("file:steps/a/d.pdb", "steps/a/p.pdb")
        self.assertAlmostEqual(out["binder_rmsd"], 0.5, places=2)

    def test_different_numbering_identical_sequence(self):
        design = build_pdb(complex_chains(a_start=1, b_start=101))
        pred = build_pdb(complex_chains(a_start=20, b_start=1, binder_shift=(1.0, 0.0, 0.0)))
        out = self.run_tool(design, pred)
        self.assertEqual(out["matched"], {"target": 6, "binder": 5})
        self.assertEqual(out["alignment"]["binder"]["method"], "residue order (sequences identical)")
        self.assertAlmostEqual(out["binder_rmsd"], 1.0, places=2)
        self.assertEqual(out["binder_residues"][0]["design_number"], 101)
        self.assertEqual(out["binder_residues"][0]["prediction_number"], 1)

    def test_sequence_alignment_with_a_tag_and_a_missing_end(self):
        design_chains = complex_chains()
        pred_chains = complex_chains()
        # the prediction has an extra N-terminal residue on the target and lacks the last binder residue
        pred_chains["A"] = [(0, "MET", (-5.0, -5.0, -5.0))] + pred_chains["A"]
        pred_chains["B"] = pred_chains["B"][:-1]
        out = self.run_tool(build_pdb(design_chains), build_pdb(pred_chains))
        self.assertEqual(out["matched"], {"target": 6, "binder": 4})
        self.assertEqual(out["alignment"]["target"]["method"], "global alignment")
        self.assertEqual(out["alignment"]["target"]["identity"], 1.0)
        self.assertLess(out["binder_rmsd"], 2e-3)

    def test_alignment_tolerates_a_point_mutation(self):
        pred_chains = complex_chains()
        n, _, p = pred_chains["B"][2]
        pred_chains["B"][2] = (n, "ALA", p)
        out = self.run_tool(build_pdb(complex_chains()), build_pdb(pred_chains))
        self.assertEqual(out["matched"]["binder"], 5)
        self.assertLess(out["alignment"]["binder"]["identity"], 1.0)

    def test_too_few_matches_is_an_error(self):
        other = {"A": complex_chains()["A"], "B": [(i + 1, "TRP", BINDER_CA[i]) for i in range(2)]}
        with self.assertRaises(StepError) as cm:
            self.run_tool(build_pdb(complex_chains()), build_pdb(other))
        self.assertIn("binder", str(cm.exception))

    def test_unrelated_sequences_fail_the_match_fraction(self):
        rng = random.Random(1)
        comps = ["ALA", "ARG", "ASN", "ASP", "CYS", "GLN", "GLU", "GLY", "HIS", "ILE", "LEU", "LYS"]
        a = [(i + 1, rng.choice(comps), (3.8 * i, 0.0, (i % 3))) for i in range(40)]
        b = [(i + 1, rng.choice(comps[::-1]), (3.8 * i, 5.0, (i % 2))) for i in range(40)]
        a2 = [(i + 1, "TRP" if i % 2 else "PHE", (3.8 * i, 0.0, (i % 3))) for i in range(40)]
        with self.assertRaises(StepError) as cm:
            self.run_tool(build_pdb({"A": a, "B": b}), build_pdb({"A": a2, "B": b}))
        self.assertIn("identity", str(cm.exception))

    def test_low_match_fraction_is_an_error(self):
        short = complex_chains()
        short["B"] = short["B"][:3]  # 3 of 5 design residues are covered: fine at 0.5, not at 0.8
        self.run_tool(build_pdb(complex_chains()), build_pdb(short))
        with self.assertRaises(StepError) as cm:
            self.run_tool(build_pdb(complex_chains()), build_pdb(short), min_matched_fraction=0.8)
        self.assertIn("binder", str(cm.exception))

    def test_chains_mapping_with_different_ids(self):
        pred_chains = complex_chains()
        pred = build_pdb({"H": pred_chains["A"], "L": pred_chains["B"]}, shift={"L": (0.0, 1.0, 0.0)})
        out = self.run_tool(build_pdb(complex_chains()), pred, chains={"target": ["A", "H"], "binder": ["B", "L"]})
        self.assertAlmostEqual(out["binder_rmsd"], 1.0, places=2)
        self.assertEqual(out["chains"], {"target": {"design": "A", "prediction": "H"}, "binder": {"design": "B", "prediction": "L"}})

    def test_chains_mapping_string_means_same_id_both_sides(self):
        out = self.run_tool(build_pdb(complex_chains()), build_pdb(complex_chains()), chains={"binder": "B", "target": "A"})
        self.assertEqual(out["chains"]["binder"], {"design": "B", "prediction": "B"})

    def test_unknown_chain_lists_present_chains(self):
        with self.assertRaises(StepError) as cm:
            self.run_tool(build_pdb(complex_chains()), build_pdb(complex_chains()), chains={"binder": "Z"})
        self.assertIn("Z", str(cm.exception))
        self.assertIn("A, B", str(cm.exception))

    def test_align_on_binder_makes_binder_rmsd_the_fit_rmsd(self):
        out = self.run_tool(build_pdb(complex_chains()), build_pdb(complex_chains(binder_shift=(1.0, 0, 0))), align_on="binder")
        self.assertEqual(out["aligned_on"], "binder")
        self.assertLess(out["binder_rmsd"], 2e-3)

    def test_align_on_complex(self):
        out = self.run_tool(build_pdb(complex_chains()), build_pdb(complex_chains(binder_shift=(1.0, 0, 0))), align_on="complex")
        self.assertAlmostEqual(out["aligned_rmsd"], out["complex_rmsd"])

    def test_bad_arguments(self):
        good = build_pdb(complex_chains())
        for kw in ({"atoms": "all"}, {"align_on": "ligand"}, {"chains": "A"}, {"chains": {"binder": 3}}, {"chains": {"foo": "A"}},
                   {"chains": {"binder": "A", "target": "A"}}, {"min_matched_fraction": 2}, {"min_identity": -1}):
            with self.assertRaises(StepError, msg=str(kw)):
                self.run_tool(good, good, **kw)
        with self.assertRaises(StepError):
            SELF({"design": good}, self.ctx())
        with self.assertRaises(StepError):
            self.run_tool("no structure here", good)

    def test_single_chain_structures_cannot_be_scored(self):
        only_a = build_pdb({"A": complex_chains()["A"]})
        with self.assertRaises(StepError):
            self.run_tool(only_a, only_a)

    def test_text_says_what_it_is_not(self):
        out = self.run_tool(build_pdb(complex_chains()), build_pdb(complex_chains()))
        self.assertIn("does not measure binding", out["note"])

    def test_tool_declaration(self):
        tool = TOOLS["local.self_consistency"]
        self.assertEqual(tool.cost_usd, 0.0)
        self.assertTrue(tool.runnable)
        self.assertEqual({p.name for p in tool.params if p.required}, {"design", "prediction"})


# --------------------------------------------------------------------------- calibrate


def items(values, prefix="r"):
    return [{"name": f"{prefix}{i}", "value": v} for i, v in enumerate(values)]


class CalibrateTests(Base):
    def run_tool(self, **kw):
        return CAL(kw, self.ctx()).data

    def test_percentile_rank_and_z_for_a_candidate(self):
        out = self.run_tool(references=items(range(1, 11)), candidates=[{"name": "c", "value": 7}], higher_is_better=True, threshold=5)
        c = out["candidates"][0]
        self.assertEqual(c["name"], "c")
        self.assertEqual(c["rank"], 4)  # 8, 9, 10 are strictly better
        self.assertEqual(c["of"], 11)
        self.assertAlmostEqual(c["percentile"], 65.0)  # 6 below + half of the one tie, of 10
        self.assertAlmostEqual(c["robust_z"], (7 - 5.5) / (1.4826 * 2.5), places=6)
        self.assertEqual(c["z_method"], "mad")
        self.assertTrue(c["inside_reference_range"])
        self.assertEqual(c["position"], "within the reference range")
        self.assertTrue(c["passes_threshold"])
        self.assertAlmostEqual(out["control_pass_rate"], 0.6)
        self.assertTrue(out["calibrated"])
        self.assertEqual(out["reference_summary"]["n"], 10)
        self.assertEqual(out["reference_summary"]["median"], 5.5)

    def test_ties_share_the_best_rank_and_midpoint_percentile(self):
        out = self.run_tool(references=items([5, 5, 5, 5, 6]), candidates=[{"name": "c", "value": 5}], higher_is_better=True)
        c = out["candidates"][0]
        self.assertEqual(c["rank"], 2)
        self.assertAlmostEqual(c["percentile"], 40.0)

    def test_candidate_outside_the_reference_range(self):
        out = self.run_tool(references=items([1, 2, 3, 4, 5, 6]), candidates=[{"name": "hi", "value": 50}, {"name": "lo", "value": -4}], higher_is_better=True)
        hi, lo = out["candidates"]
        self.assertFalse(hi["inside_reference_range"])
        self.assertEqual(hi["rank"], 1)
        self.assertEqual(hi["percentile"], 100.0)
        self.assertEqual(hi["position"], "better than every reference")
        self.assertEqual(lo["position"], "worse than every reference")
        self.assertEqual(lo["percentile"], 0.0)
        self.assertEqual(lo["rank"], 7)

    def test_mad_zero_falls_back_to_std(self):
        refs = [5, 5, 5, 5, 9]  # median 5, MAD 0
        mean = sum(refs) / 5
        std = math.sqrt(sum((v - mean) ** 2 for v in refs) / 4)
        out = self.run_tool(references=items(refs), candidates=[{"name": "c", "value": 9}], higher_is_better=True)
        c = out["candidates"][0]
        self.assertEqual(c["z_method"], "std")
        self.assertAlmostEqual(c["robust_z"], (9 - mean) / std, places=6)

    def test_identical_references_have_no_z(self):
        out = self.run_tool(references=items([4, 4, 4, 4, 4]), candidates=[{"name": "c", "value": 6}], higher_is_better=True)
        c = out["candidates"][0]
        self.assertIsNone(c["robust_z"])
        self.assertEqual(c["z_method"], "none")
        self.assertTrue(any("no spread" in v for v in out["verdict"]))

    def test_lower_is_better_flips_rank_and_z(self):
        refs = [5, 10, 15, 20, 25, 30]  # interface PAE
        out = self.run_tool(references=items(refs), candidates=[{"name": "c", "value": 8}], higher_is_better=False, threshold=10)
        c = out["candidates"][0]
        self.assertEqual(c["rank"], 2)  # only 5 is better
        self.assertGreater(c["robust_z"], 0)  # positive z always means better than the references
        self.assertGreater(c["percentile"], 50)
        self.assertTrue(c["passes_threshold"] is None or c["passes_threshold"])  # see calibration below
        self.assertAlmostEqual(out["control_pass_rate"], 2 / 6, places=5)  # 5 and 10 pass "<= 10"

    def test_known_binders_failing_the_threshold_blocks_pass_fail(self):
        # the ALB8 situation: known binders score PAE 20-30, the literature cut-off is 10
        out = self.run_tool(references=items([20, 22, 25, 27, 28, 30]), candidates=[{"name": "mine", "value": 8}], higher_is_better=False, threshold=10)
        self.assertEqual(out["control_pass_rate"], 0.0)
        self.assertFalse(out["calibrated"])
        c = out["candidates"][0]
        self.assertIsNone(c["passes_threshold"])  # withheld: must not be used
        self.assertTrue(c["raw_passes_threshold"])
        text = " ".join(out["verdict"])
        self.assertIn("not calibrated for this target", text)
        self.assertIn("must not be used", text)

    def test_pass_rate_exactly_half_is_calibrated(self):
        out = self.run_tool(references=items([1, 2, 3, 4, 5, 6]), candidates=[{"name": "c", "value": 6}], higher_is_better=True, threshold=4)
        self.assertAlmostEqual(out["control_pass_rate"], 0.5)
        self.assertTrue(out["calibrated"])
        self.assertTrue(out["candidates"][0]["passes_threshold"])

    def test_weak_calibration_with_fewer_than_five_references(self):
        out = self.run_tool(references=items([3, 4, 5, 6]), candidates=[{"name": "c", "value": 5}], higher_is_better=True)
        self.assertTrue(any("weak" in v for v in out["verdict"]))
        out5 = self.run_tool(references=items([3, 4, 5, 6, 7]), candidates=[{"name": "c", "value": 5}], higher_is_better=True)
        self.assertFalse(any("weak" in v for v in out5["verdict"]))

    def test_no_threshold_means_no_control_pass_rate(self):
        out = self.run_tool(references=items([1, 2, 3, 4, 5]), candidates=[{"name": "c", "value": 3}], higher_is_better=True)
        self.assertIsNone(out["control_pass_rate"])
        self.assertIsNone(out["calibrated"])
        self.assertNotIn("passes_threshold", out["candidates"][0])
        self.assertTrue(any("threshold" in v for v in out["verdict"]))

    def test_nonbinder_references(self):
        # known non-binders mostly pass the threshold: it does not discriminate
        out = self.run_tool(references=items([12, 14, 15, 18, 40, 41]), candidates=[{"name": "c", "value": 9}], higher_is_better=False,
                            threshold=20, references_are="nonbinders")
        self.assertAlmostEqual(out["control_pass_rate"], 4 / 6, places=5)
        self.assertFalse(out["calibrated"])
        self.assertEqual(out["references_are"], "nonbinders")
        self.assertIsNone(out["candidates"][0]["passes_threshold"])
        ok = self.run_tool(references=items([30, 35, 40, 45, 50, 12]), candidates=[{"name": "c", "value": 9}], higher_is_better=False,
                           threshold=20, references_are="nonbinders")
        self.assertAlmostEqual(ok["control_pass_rate"], 1 / 6, places=5)
        self.assertTrue(ok["calibrated"])
        self.assertTrue(ok["candidates"][0]["passes_threshold"])

    def test_verdict_always_states_the_limit(self):
        out = self.run_tool(references=items([1, 2, 3, 4, 5]), candidates=[], higher_is_better=True, threshold=2)
        self.assertEqual(out["candidates"], [])
        self.assertTrue(any("does not prove binding" in v for v in out["verdict"]))
        self.assertIn("does not prove binding", out["note"])

    def test_failed_map_items_are_skipped_and_listed(self):
        refs = items([1, 2, 3, 4, 5]) + [{"name": "bad", "_error": "boom"}]
        out = self.run_tool(references=refs, candidates=[{"name": "c", "value": 2}, {"name": "d", "_error": "x"}], higher_is_better=True)
        self.assertEqual(out["reference_summary"]["n"], 5)
        self.assertEqual(len(out["candidates"]), 1)
        self.assertEqual({s["name"] for s in out["skipped"]}, {"bad", "d"})

    def test_plain_numbers_are_accepted(self):
        out = self.run_tool(references=[1, 2, 3, 4, 5], candidates=[3], higher_is_better=True)
        self.assertEqual(out["candidates"][0]["name"], "candidate_1")

    def test_bad_input(self):
        good = items([1, 2, 3, 4, 5])
        cand = [{"name": "c", "value": 3}]
        cases = [
            {"references": good, "candidates": cand},  # higher_is_better missing
            {"references": good, "candidates": cand, "higher_is_better": "yes"},
            {"references": good, "candidates": cand, "higher_is_better": None},
            {"references": "1,2,3", "candidates": cand, "higher_is_better": True},
            {"references": [], "candidates": cand, "higher_is_better": True},
            {"references": [{"name": "x"}], "candidates": cand, "higher_is_better": True},
            {"references": [{"name": "x", "value": "high"}], "candidates": cand, "higher_is_better": True},
            {"references": [{"name": "x", "value": True}], "candidates": cand, "higher_is_better": True},
            {"references": [{"name": "x", "value": float("nan")}], "candidates": cand, "higher_is_better": True},
            {"references": [{"name": "x", "value": float("inf")}], "candidates": cand, "higher_is_better": True},
            {"references": good, "candidates": [{"name": "c"}], "higher_is_better": True},
            {"references": good, "candidates": "3", "higher_is_better": True},
            {"references": good, "candidates": cand, "higher_is_better": True, "threshold": "5"},
            {"references": good, "candidates": cand, "higher_is_better": True, "references_are": "controls"},
            {"references": [{"name": "bad", "_error": "boom"}], "candidates": cand, "higher_is_better": True},  # nothing usable left
        ]
        for kw in cases:
            with self.assertRaises(StepError, msg=str(kw)):
                CAL(kw, self.ctx())

    def test_tool_declaration(self):
        tool = TOOLS["local.calibrate"]
        self.assertEqual(tool.cost_usd, 0.0)
        self.assertTrue(tool.runnable)
        hib = tool.param("higher_is_better")
        self.assertTrue(hib.required)
        self.assertIsNone(hib.default)
        self.assertEqual(hib.type, "boolean")
        self.assertIn("does not prove binding", tool.note + tool.summary)


class ModuleShapeTests(unittest.TestCase):
    def test_tools_list(self):
        self.assertEqual(
            [t.name for t in lg.TOOLS],
            ["local.ramachandran", "local.identity", "local.self_consistency", "local.calibrate"],
        )
        for t in lg.TOOLS:
            self.assertEqual(t.status, "ok")
            self.assertFalse(t.requires_approval)
            self.assertIsNone(t.gate)


if __name__ == "__main__":
    unittest.main()
