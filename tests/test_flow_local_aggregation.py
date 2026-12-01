"""Offline tests for local.aggregation (AGGRESCAN sequence profile and Aggrescan3D score, pure Python).

Expected numbers are worked out by hand from the published scale (a3v of de Groot 2005 as used by AGGRESCAN, and the Aggrescan3D
matrix/constants) and written out as literals, not computed by the module. No reference program output was available, so these
tests pin the implementation to the published procedure, not to a third-party result."""

import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow import catalog as cat
from proteinrouter.flow.catalog import Ctx, StepError
from proteinrouter.flow.tools import local_aggregation as la

TOOL = {t.name: t for t in la.TOOLS}["local.aggregation"]
RUN = TOOL.handler
REPO = Path(__file__).resolve().parents[1]

N_STAR = (-0.931 + -1.240) / 2  # virtual residue 0: mean of K and R = -1.0855
C_STAR = (-1.836 + -1.412) / 2  # virtual residue n+1: mean of D and E = -1.624


def make_ctx(root: Path) -> Ctx:
    run = root / "run"
    step = run / "steps" / "s1"
    step.mkdir(parents=True, exist_ok=True)
    return Ctx(run_dir=run, step_dir=step, repo=REPO, idempotency_key="k")


def call(args: dict, ctx: Ctx | None = None) -> dict:
    if ctx is None:
        with tempfile.TemporaryDirectory() as d:
            return RUN(args, make_ctx(Path(d))).data
    return RUN(args, ctx).data


def atom(serial, name, resname, chain, num, xyz, element=None, record="ATOM  ", alt=" "):
    element = element or name[0]
    return (f"{record}{serial:5d} {name:<4}{alt}{resname:>3} {chain}{num:4d}    {xyz[0]:8.3f}{xyz[1]:8.3f}{xyz[2]:8.3f}  1.00 20.00"
            f"          {element:>2}")


ONE2THREE = {v: k for k, v in la.AA3.items()}


def backbone_pdb(chains: dict[str, str], extra: list[str] | None = None) -> str:
    """A straight-line chain of residues (N, CA, C, O only), CA 3.8 A apart; chains are offset in y so they do not overlap."""
    lines, serial = [], 1
    for ci, (cid, seq) in enumerate(chains.items()):
        for i, aa in enumerate(seq):
            x, y = 3.8 * i, 20.0 * ci
            for name, dx, dy in (("N", -1.2, 0.5), ("CA", 0.0, 0.0), ("C", 1.2, 0.5), ("O", 1.4, 1.7)):
                lines.append(atom(serial, name, ONE2THREE[aa], cid, i + 1, (x + dx, y + dy, 0.0)))
                serial += 1
    lines += extra or []
    return "\n".join(lines) + "\nEND\n"


class ScaleTests(unittest.TestCase):
    def test_scale_is_complete(self):
        self.assertEqual(set(la.A3V), set("ACDEFGHIKLMNPQRSTVWY"))
        self.assertEqual(set(la.A3D_SCALE), set(la.A3V))

    def test_spot_values_from_the_source(self):
        for aa, v in {"I": 1.822, "F": 1.754, "V": 1.594, "A": -0.036, "P": -0.334, "D": -1.836, "K": -0.931}.items():
            self.assertEqual(la.A3V[aa], v)
        self.assertEqual(la.HST, -0.02)

    def test_a3d_matrix_is_a3v_plus_a_constant_for_sixteen_residues(self):
        """The Aggrescan3D matrix and the AGGRESCAN table were read from two independent sources and agree up to +0.0916 except K, R, E, D."""
        for aa in "IFVLYWMCATSPGHQN":
            self.assertAlmostEqual(la.A3D_SCALE[aa] - la.A3V[aa], 0.0916, places=6, msg=aa)
        for aa in "KRED":
            self.assertGreater(abs(la.A3D_SCALE[aa] - la.A3V[aa] - 0.0916), 0.03, aa)

    def test_terminal_virtual_residues(self):
        self.assertAlmostEqual(la.N_TERM_VIRTUAL, -1.0855, places=9)
        self.assertAlmostEqual(la.C_TERM_VIRTUAL, -1.624, places=9)

    def test_window_by_length(self):
        for n, w in ((5, 5), (75, 5), (76, 7), (175, 7), (176, 9), (300, 9), (301, 11), (5000, 11)):
            self.assertEqual(la.window_for(n), w, n)


class Aggrescan1DTests(unittest.TestCase):
    def test_all_isoleucine_hand_computed(self):
        """IIIII, window 5. Padded: [N*, I x5, C*]. Centre residue 2 = (N* + 4 I)/5, 3 = I, 4 = (4 I + C*)/5; ends copy the nearest centre."""
        r = la.aggrescan_1d("IIIII")
        c2 = (N_STAR + 4 * 1.822) / 5  # 1.2405
        c4 = (4 * 1.822 + C_STAR) / 5  # 1.1328
        self.assertEqual(r["window"], 5)
        self.assertEqual(r["a3v"], [1.822] * 5)
        for got, want in zip(r["a4v"], [1.2405, 1.2405, 1.822, 1.1328, 1.1328]):
            self.assertAlmostEqual(got, want, places=4)
        self.assertAlmostEqual(c2, 1.2405, places=9)
        self.assertAlmostEqual(c4, 1.1328, places=9)
        self.assertEqual(r["summary"]["a4vSS"], 6.5686)
        self.assertEqual(r["total_score"], 6.5686)
        self.assertAlmostEqual(r["mean_score"], 1.3137, places=4)
        self.assertEqual(r["summary"]["Na4vSS"], 131.372)
        self.assertEqual(r["summary"]["a3vSA"], 1.822)
        self.assertEqual(r["max_score"], 1.822)
        self.assertEqual(r["summary"]["max_position"], 3)
        self.assertEqual(r["n_hot_spots"], 1)
        hs = r["hot_spots"][0]
        self.assertEqual((hs["start"], hs["end"], hs["length"], hs["sequence"]), (1, 5, 5, "IIIII"))
        self.assertEqual(hs["peak_position"], 3)
        # area: trapezoid over (a4v - HST) across the hot-spot residues = sum - half of both end values
        vals = [1.2605, 1.2605, 1.842, 1.1528, 1.1528]
        self.assertAlmostEqual(hs["area"], sum(vals) - 0.5 * (vals[0] + vals[-1]), places=3)

    def test_proline_splits_a_hot_spot(self):
        """IIIIIPIIIII: window values worked out by hand; the proline cannot belong to a hot spot, so two hot spots of 5 remain."""
        r = la.aggrescan_1d("IIIIIPIIIII")
        # positions 1..11: res1 copies res2; res2 (N*+4I)/5; res3 5I/5; res4..8 (4I+P)/5 = 1.3908; res9 5I/5; res10 (4I+C*)/5; res11 copies res10
        want = [1.2405, 1.2405, 1.822, 1.3908, 1.3908, 1.3908, 1.3908, 1.3908, 1.822, 1.1328, 1.1328]
        self.assertEqual(len(r["a4v"]), 11)
        for got, w in zip(r["a4v"], want):
            self.assertAlmostEqual(got, w, places=4)
        self.assertEqual([(h["start"], h["end"]) for h in r["hot_spots"]], [(1, 5), (7, 11)])
        self.assertEqual(r["n_hot_spots"], 2)
        self.assertTrue(all("P" not in h["sequence"] for h in r["hot_spots"]))

    def test_short_run_is_not_a_hot_spot(self):
        """Four isoleucines flanked by aspartates: the profile peaks above HST but the run stays under five residues."""
        r = la.aggrescan_1d("DDDDIIIIDDDD")
        self.assertEqual(r["n_hot_spots"], 0)
        self.assertEqual(r["worst_regions"], [])

    def test_polar_sequence_has_no_hot_spot(self):
        r = la.aggrescan_1d("DDDDDDDD")
        self.assertEqual(r["n_hot_spots"], 0)
        self.assertTrue(all(v < la.HST for v in r["a4v"]))
        # centre residue 2: (N* + 4 D)/5 = (-1.0855 - 7.344)/5 = -1.6859
        self.assertAlmostEqual(r["a4v"][1], -1.6859, places=4)
        self.assertAlmostEqual(r["summary"]["a3vSA"], -1.836, places=4)

    def test_edge_residues_copy_the_nearest_window_centre(self):
        r = la.aggrescan_1d("IFVLYWMCATSG" * 3)  # 36 residues, window 5
        a4v = r["a4v"]
        self.assertEqual(a4v[0], a4v[1])
        self.assertEqual(a4v[-1], a4v[-2])

    def test_window_seven_edges(self):
        """80 residues use window 7. The first window is virtual residue 0 .. residue 6 and belongs to residue 3 (paper: 2, 3, 4, 5 for
        windows 5, 7, 9, 11), so residues 1 and 2 copy residue 3; the last window ends at virtual residue 81, centre 78, copied by 79, 80."""
        seq = ("IFVLYWMCATSGNQHKRED" * 5)[:80]
        r = la.aggrescan_1d(seq)
        self.assertEqual(r["window"], 7)
        a4v = r["a4v"]
        self.assertEqual(a4v[0], a4v[2])
        self.assertEqual(a4v[1], a4v[2])
        self.assertNotEqual(a4v[2], a4v[3])
        self.assertEqual(a4v[-1], a4v[-3])
        self.assertEqual(a4v[-2], a4v[-3])
        self.assertNotEqual(a4v[-3], a4v[-4])
        want_first = (N_STAR + sum(la.A3V[c] for c in seq[:6])) / 7  # virtual 0 + residues 1..6
        want_last = (sum(la.A3V[c] for c in seq[-6:]) + C_STAR) / 7  # residues 75..80 + virtual 81
        self.assertAlmostEqual(a4v[2], want_first, places=4)
        self.assertAlmostEqual(a4v[-3], want_last, places=4)
        # an interior residue is a plain 7-residue mean of a3v: residue 10 = mean of residues 7..13
        self.assertAlmostEqual(a4v[9], sum(la.A3V[c] for c in seq[6:13]) / 7, places=4)

    def test_minimum_length_and_window_override(self):
        r = la.aggrescan_1d("IIIII", window=5)
        self.assertEqual(r["window"], 5)
        with self.assertRaises(StepError):
            la.aggrescan_1d("IIIIIIII", window=11)  # 11 needs at least 9 residues
        self.assertEqual(la.aggrescan_1d("I" * 9, window=11)["window"], 11)

    def test_worst_regions_ranked_by_area(self):
        r = la.aggrescan_1d("IIIIIPDDDDDDDDDDDDFFFFFFFFFFFPDDDD")
        self.assertGreaterEqual(len(r["hot_spots"]), 2)
        areas = [h["area"] for h in r["worst_regions"]]
        self.assertEqual(areas, sorted(areas, reverse=True))


class A3DScoreTests(unittest.TestCase):
    AAS = ["I", "F", "D", "F"]
    XYZ = [(0, 0, 0), (5, 0, 0), (-8, 0, 0), (0, 3, 0)]
    RSA = [80.0, 30.0, 20.0, 5.0]

    def test_hand_computed_radius_10(self):
        """agg_sup = scale * 0.0599 * exp(0.0521 * min(RSA, 55)): I(80 -> 55) 2.01256, F(30) 0.52768, D(20) -0.28891, F(5, buried) 0.
        Neighbour weight 1.2915 * exp(-0.256 * d): d=5 -> 0.359085, d=8 -> 0.166594."""
        s = la.a3d_scores(self.AAS, self.XYZ, self.RSA, 10)
        self.assertAlmostEqual(s[0], 2.01256 + 0.52768 * 0.359085 + (-0.28891) * 0.166594, places=3)  # buried F adds 0
        self.assertAlmostEqual(s[0], 2.153909, places=4)
        self.assertAlmostEqual(s[1], 1.250356, places=4)  # F: own + I at 5 A; D at 13 A is outside the sphere
        self.assertAlmostEqual(s[2], 0.046367, places=4)  # D: own + I at 8 A
        self.assertEqual(s[3], 0.0)  # buried centre residue is 0 whatever its neighbours

    def test_radius_is_a_strict_cutoff_and_scales_the_decay(self):
        s5 = la.a3d_scores(self.AAS, self.XYZ, self.RSA, 5)
        self.assertAlmostEqual(s5[0], 2.01256, places=4)  # F at exactly 5.0 A is not inside a 5 A sphere
        self.assertAlmostEqual(s5[1], 0.52768, places=4)
        pair5 = la.a3d_scores(["I", "F"], [(0, 0, 0), (4, 0, 0)], [55.0, 55.0], 5)
        self.assertAlmostEqual(pair5[0], 2.335926, places=4)  # 2.01256 + 1.94104 * 1.2915 * exp(-0.512 * 4)
        self.assertAlmostEqual(pair5[1], 2.276324, places=4)
        pair10 = la.a3d_scores(["I", "F"], [(0, 0, 0), (4, 0, 0)], [55.0, 55.0], 10)
        self.assertAlmostEqual(pair10[0], 2.912911, places=4)  # decay -0.256 per A at radius 10

    def test_rsa_threshold_and_cap(self):
        lone = lambda rsa: la.a3d_scores(["I"], [(0, 0, 0)], [rsa], 10)[0]
        self.assertEqual(lone(9.99), 0.0)
        self.assertAlmostEqual(lone(10.0), 0.192995, places=5)  # weight ~0.1 at RSA 10
        self.assertAlmostEqual(lone(55.0), 2.01256, places=4)  # weight ~1.05 at RSA 55, times 1.9136
        self.assertEqual(lone(55.0), lone(140.0))  # capped

    def test_identical_coordinates_do_not_count_as_neighbours(self):
        s = la.a3d_scores(["I", "F"], [(1, 1, 1), (1, 1, 1)], [55.0, 55.0], 10)
        self.assertAlmostEqual(s[0], 2.01256, places=4)


class SasaTests(unittest.TestCase):
    def test_isolated_atom_is_the_full_expanded_sphere(self):
        (a,) = la.sasa_per_atom([(0.0, 0.0, 0.0, 1.7)], n_points=100)
        self.assertAlmostEqual(a, 4 * math.pi * 3.1 ** 2, places=6)

    def test_two_overlapping_spheres_match_the_analytic_cap(self):
        """R = 1.7 + 1.4 = 3.1 each, centres 3 A apart: exposed = 4 pi R^2 - 2 pi R (R - d/2) = 89.598 A^2 each."""
        a, b = la.sasa_per_atom([(0.0, 0.0, 0.0, 1.7), (3.0, 0.0, 0.0, 1.7)], n_points=4000)
        self.assertAlmostEqual(a, 89.598, delta=89.598 * 0.01)
        self.assertAlmostEqual(b, 89.598, delta=89.598 * 0.01)

    def test_buried_atom_has_zero_area(self):
        atoms = [(0.0, 0.0, 0.0, 1.7)] + [(x, y, z, 1.7) for x, y, z in ((2, 0, 0), (-2, 0, 0), (0, 2, 0), (0, -2, 0), (0, 0, 2), (0, 0, -2))]
        self.assertEqual(la.sasa_per_atom(atoms, n_points=300)[0], 0.0)

    def test_empty(self):
        self.assertEqual(la.sasa_per_atom([]), [])

    def test_radius_table_matches_the_naccess_classifier(self):
        self.assertEqual(la._atom_radius("LYS", "NZ", "N"), 1.50)
        self.assertEqual(la._atom_radius("ARG", "NH1", "N"), 1.65)
        self.assertEqual(la._atom_radius("ASP", "CG", "C"), 1.76)
        self.assertEqual(la._atom_radius("ILE", "CD1", "C"), 1.87)
        self.assertEqual(la._atom_radius("SER", "OG", "O"), 1.40)
        self.assertEqual(la._atom_radius("CYS", "SG", "S"), 1.85)
        self.assertEqual(la._atom_radius("GLY", "CA", "C"), 1.87)
        self.assertEqual(la._atom_radius("ALA", "N", "N"), 1.65)
        self.assertEqual(la._atom_radius("ALA", "C", "C"), 1.76)
        self.assertEqual(la._atom_radius("ALA", "O", "O"), 1.40)
        self.assertEqual(la._atom_radius("ALA", "XX", "N"), 1.55)  # unknown atom: element radius

    def test_reference_areas(self):
        self.assertEqual(la.REF_TOTAL_AREA["ALA"], 102.31)
        self.assertEqual(la.REF_TOTAL_AREA["GLY"], 71.50)
        self.assertEqual(la.REF_TOTAL_AREA["TRP"], 226.33)
        self.assertEqual(len(la.REF_TOTAL_AREA), 20)

    def test_a_lone_free_residue_is_fully_exposed(self):
        """Isolated, a residue has no neighbours except its own atoms; its RSA is high (above 60 %) for a backbone-only glycine."""
        res, _ = la._read_residues(backbone_pdb({"A": "G"}))
        self.assertGreater(la.relative_sasa(res)[0], 60.0)


class InputTests(unittest.TestCase):
    def test_exactly_one_input(self):
        for args in ({}, {"sequence": "IIIII", "sequences": ["IIIII"]}, {"sequence": "IIIII", "structure": "x"}):
            with self.assertRaises(StepError):
                call(args)

    def test_bad_letters(self):
        with self.assertRaises(StepError) as e:
            call({"sequence": "IIXIIBZ"})
        self.assertIn("B, X, Z", str(e.exception))
        self.assertIn("position 3", str(e.exception))
        for bad in ("II-II", "II*II", "II1II"):
            with self.assertRaises(StepError):
                call({"sequence": bad})

    def test_empty_short_and_long(self):
        for bad in ("   ", "IIII"):
            with self.assertRaises(StepError):
                call({"sequence": bad})
        with self.assertRaises(StepError) as e:
            call({"sequence": "I" * 5001})
        self.assertIn("5000", str(e.exception))
        self.assertEqual(call({"sequence": "I" * 5000})["window"], 11)

    def test_not_a_string(self):
        with self.assertRaises(StepError):
            call({"sequence": 12345})
        with self.assertRaises(StepError):
            call({"sequences": ["IIIII", None]})
        with self.assertRaises(StepError):
            call({"sequences": "IIIII"})

    def test_lowercase_and_whitespace_are_accepted(self):
        r = call({"sequence": "iiiii\n IIII"})
        self.assertEqual(r["sequence"], "I" * 9)

    def test_bad_options(self):
        with self.assertRaises(StepError):
            call({"sequence": "IIIII", "window": 6})
        with self.assertRaises(StepError):
            call({"sequence": "IIIII", "method": "tango"})
        with self.assertRaises(StepError):
            call({"sequence": "IIIII", "method": "a3d"})
        with self.assertRaises(StepError):
            call({"sequence": "IIIII", "per_residue": "yes"})

    def test_single_sequence_result_shape(self):
        r = call({"sequence": "IIIIIPIIIII"})
        for key in ("method", "n_residues", "sequence", "a3v", "a4v", "total_score", "mean_score", "max_score", "n_hot_spots", "hot_spots", "worst_regions", "summary"):
            self.assertIn(key, r)
        self.assertEqual(r["method"], "aggrescan1d")
        self.assertEqual(r["n_residues"], 11)

    def test_per_residue_false_drops_the_arrays(self):
        r = call({"sequence": "IIIIIPIIIII", "per_residue": False})
        self.assertNotIn("a4v", r)
        self.assertNotIn("a3v", r)
        self.assertEqual(r["n_hot_spots"], 2)

    def test_batch(self):
        r = call({"sequences": ["IIIIIPIIIII", "DDDDDDDD", "iiiii"], "ids": ["a", "b", "c"]})
        self.assertEqual(r["count"], 3)
        self.assertEqual(r["n_hot_spots"], [2, 0, 1])
        self.assertEqual([x["id"] for x in r["results"]], ["a", "b", "c"])
        self.assertEqual(r["mean_scores"], [x["mean_score"] for x in r["results"]])
        with self.assertRaises(StepError) as e:
            call({"sequences": ["IIIII", "II"]})
        self.assertIn("sequences[1]", str(e.exception))
        with self.assertRaises(StepError):
            call({"sequences": ["IIIII"], "ids": ["a", "b"]})
        with self.assertRaises(StepError):
            call({"sequences": ["IIIII"] * 501})

    def test_tool_declaration(self):
        self.assertEqual(TOOL.name, "local.aggregation")
        self.assertEqual(TOOL.cost_usd, 0.0)
        self.assertFalse(TOOL.requires_approval)
        self.assertIsNotNone(TOOL.handler)
        self.assertIn("PREDICTOR", TOOL.summary)
        self.assertIn("AGGRESCAN", TOOL.summary)
        for name in ("sequence", "sequences", "structure", "chain", "method"):
            self.assertIsNotNone(TOOL.param(name), name)
        self.assertTrue(all(p.type in cat.PARAM_TYPES for p in TOOL.params))
        self.assertTrue(TOOL.runnable)


class StructureTests(unittest.TestCase):
    def test_chain_sequence_matches_the_sequence_profile(self):
        pdb = backbone_pdb({"A": "IIIIIPIIIII", "B": "DDDDDDDD"})
        a = call({"structure": pdb, "chain": "A", "method": "aggrescan1d"})
        b = call({"sequence": "IIIIIPIIIII"})
        self.assertEqual(a["a4v"], b["a4v"])
        self.assertEqual(a["hot_spots"], b["hot_spots"])
        self.assertEqual(a["chain"], "A")
        self.assertEqual(a["residue_ids"][:2], ["A:1", "A:2"])
        d = call({"structure": pdb, "chain": "B", "method": "aggrescan1d"})
        self.assertEqual(d["sequence"], "DDDDDDDD")

    def test_chain_errors(self):
        pdb = backbone_pdb({"A": "IIIIIPIIIII", "B": "DDDDDDDD"})
        with self.assertRaises(StepError) as e:
            call({"structure": pdb, "method": "aggrescan1d"})
        self.assertIn("A, B", str(e.exception))
        with self.assertRaises(StepError) as e:
            call({"structure": pdb, "chain": "Z"})
        self.assertIn("Z", str(e.exception))
        with self.assertRaises(StepError):
            call({"structure": pdb, "radius": 7})

    def test_hetatm_waters_hydrogens_and_second_altloc_are_ignored(self):
        extra = [
            atom(900, "O", "HOH", "A", 500, (1, 1, 1), record="HETATM"),
            atom(901, "ZN", "ZN", "A", 501, (2, 2, 2), element="ZN", record="HETATM"),
            atom(902, "CA", "ALA", "A", 3, (50, 50, 50), alt="B"),  # second alt-loc of a CA: dropped
            atom(903, "H", "ILE", "A", 1, (1, 1, 1), element="H"),
        ]
        res, skipped = la._read_residues(backbone_pdb({"A": "IIIIII"}, extra))
        self.assertEqual(len(res), 6)
        self.assertEqual(skipped, [])
        self.assertEqual(res[2].ca, (3.8 * 2, 0.0, 0.0))
        self.assertTrue(all(a[0] != "H" for r in res for a in r.atoms))

    def test_non_standard_atom_residues_are_skipped_and_reported(self):
        extra = [atom(950, "CA", "UNK", "A", 77, (0, 9, 9))]
        out = call({"structure": backbone_pdb({"A": "IIIIII"}, extra), "chain": "A"})
        self.assertEqual(out["skipped_non_standard_residues"], ["UNK A:77"])
        self.assertEqual(out["n_residues"], 6)

    def test_second_model_is_ignored(self):
        text = backbone_pdb({"A": "IIIII"}).replace("END\n", "ENDMDL\n") + backbone_pdb({"A": "DDDDD"})
        res, _ = la._read_residues(text)
        self.assertEqual("".join(la.AA3[r.name] for r in res), "IIIII")

    def test_empty_structure(self):
        with self.assertRaises(StepError):
            call({"structure": "ATOM  1 junk\nEND\n"})
        with self.assertRaises(StepError):
            call({"structure": "HETATM    1  ZN   ZN A   1       1.000   1.000   1.000  1.00 20.00          ZN\nATOM"})

    def test_a3d_on_a_synthetic_chain(self):
        out = call({"structure": backbone_pdb({"A": "IFVLYWDDKK"}), "chain": "A"})
        self.assertEqual(out["method"], "a3d")
        self.assertEqual(out["n_residues"], 10)
        self.assertEqual(len(out["residue_scores"]), 10)
        self.assertEqual(len(out["rsa"]), 10)
        self.assertEqual(out["residue_ids"][0], "A:1")
        self.assertEqual(out["summary"]["radius"], 10)
        # backbone-only residues are mostly exposed (a straight chain), so every residue is scored
        self.assertTrue(all(r >= 10.0 for r in out["rsa"]))
        self.assertAlmostEqual(out["total_score"], sum(out["residue_scores"]), delta=0.002)
        self.assertEqual(out["max_score"], max(out["residue_scores"]))
        self.assertGreater(out["max_score"], 0)  # the hydrophobic end
        self.assertLess(out["residue_scores"][-1], 0)  # the K end
        self.assertIn("worst_residues", out)
        self.assertEqual(out["worst_residues"][0]["score"], out["max_score"])

    def test_a3d_requires_chain_for_several_chains_unless_in_complex(self):
        pdb = backbone_pdb({"A": "IFVLY", "B": "WDDKK"})
        with self.assertRaises(StepError):
            call({"structure": pdb})
        out = call({"structure": pdb, "in_complex": True})
        self.assertEqual(out["n_residues"], 10)
        self.assertTrue(out["in_complex"])

    def test_chain_alone_versus_in_complex_changes_exposure(self):
        """Chain B sits 6 A from chain A in this layout: with in_complex the neighbour chain covers some of A's surface."""
        lines, serial = [], 1
        for ci, (cid, seq) in enumerate({"A": "IIIII", "B": "FFFFF"}.items()):
            for i, aa in enumerate(seq):
                for name, dx, dy in (("N", -1.2, 0.5), ("CA", 0.0, 0.0), ("C", 1.2, 0.5), ("O", 1.4, 1.7)):
                    lines.append(atom(serial, name, ONE2THREE[aa], cid, i + 1, (3.8 * i + dx, 4.0 * ci + dy, 0.0)))
                    serial += 1
        pdb = "\n".join(lines) + "\nEND\n"
        alone = call({"structure": pdb, "chain": "A"})
        cplx = call({"structure": pdb, "chain": "A", "in_complex": True})
        self.assertLess(sum(cplx["rsa"]), sum(alone["rsa"]))
        self.assertEqual(alone["residue_ids"], cplx["residue_ids"])

    def test_atom_limit(self):
        old = la.MAX_ATOMS
        la.MAX_ATOMS = 10
        try:
            with self.assertRaises(StepError) as e:
                call({"structure": backbone_pdb({"A": "IIIII"}), "chain": "A"})
            self.assertIn("atoms", str(e.exception))
        finally:
            la.MAX_ATOMS = old

    def test_mmcif_input(self):
        pdb = backbone_pdb({"A": "IIIIIPIIIII"})
        rows = []
        for line in pdb.splitlines():
            if not line.startswith("ATOM"):
                continue
            rows.append(f"ATOM {line[6:11].strip()} {line[12:16].strip()} {line[17:20]} {line[21]} {int(line[22:26])} "
                        f"{float(line[30:38])} {float(line[38:46])} {float(line[46:54])} 1.0 20.0 {line[77]} 1")
        cif = ("data_t\nloop_\n_atom_site.group_PDB\n_atom_site.id\n_atom_site.label_atom_id\n_atom_site.label_comp_id\n"
               "_atom_site.auth_asym_id\n_atom_site.auth_seq_id\n_atom_site.Cartn_x\n_atom_site.Cartn_y\n_atom_site.Cartn_z\n"
               "_atom_site.occupancy\n_atom_site.B_iso_or_equiv\n_atom_site.type_symbol\n_atom_site.pdbx_PDB_model_num\n"
               + "\n".join(rows) + "\n#\n")
        out = call({"structure": cif, "chain": "A", "method": "aggrescan1d"})
        self.assertEqual(out["sequence"], "IIIIIPIIIII")
        self.assertEqual(out["n_hot_spots"], 2)

    def test_file_reference_and_run_path(self):
        with tempfile.TemporaryDirectory() as d:
            ctx = make_ctx(Path(d))
            (ctx.step_dir / "model.pdb").write_text(backbone_pdb({"A": "IIIIIPIIIII"}))
            rel = ctx.rel("model.pdb")
            for ref in (f"file:{rel}", rel):
                out = call({"structure": ref, "method": "aggrescan1d"}, ctx)
                self.assertEqual(out["sequence"], "IIIIIPIIIII")
            with self.assertRaises(StepError):
                call({"structure": "file:../../../etc/passwd"}, ctx)


class RealStructureTests(unittest.TestCase):
    """Bundled human serum albumin (7DJN, chains A and B): checks the pipeline on a real, folded protein."""

    @classmethod
    def setUpClass(cls):
        cls.out = call({"structure": "pdb:7DJN", "chain": "A"})

    def test_chain_and_sequence(self):
        self.assertEqual(self.out["chain"], "A")
        self.assertGreater(self.out["n_residues"], 500)
        self.assertEqual(len(self.out["sequence"]), self.out["n_residues"])
        self.assertEqual(len(self.out["residue_scores"]), self.out["n_residues"])

    def test_exposure_is_plausible(self):
        rsa = self.out["rsa"]
        self.assertGreaterEqual(min(rsa), 0.0)
        self.assertLess(max(rsa), 200.0)
        mean = sum(rsa) / len(rsa)
        self.assertTrue(20.0 < mean < 45.0, mean)  # typical for a globular protein
        buried = sum(1 for r in rsa if r < 10.0)
        self.assertTrue(0.25 * len(rsa) < buried < 0.75 * len(rsa), buried)

    def test_buried_residues_score_zero_and_score_is_finite(self):
        for r, s in zip(self.out["rsa"], self.out["residue_scores"]):
            if r < 10.0:
                self.assertEqual(s, 0.0)
            self.assertTrue(math.isfinite(s))

    def test_summary_consistency(self):
        s = self.out["summary"]
        self.assertAlmostEqual(s["total"], sum(self.out["residue_scores"]), delta=0.05)
        self.assertAlmostEqual(s["mean"], s["total"] / self.out["n_residues"], places=3)
        self.assertEqual(s["max"], max(self.out["residue_scores"]))
        self.assertEqual(s["min"], min(self.out["residue_scores"]))

    def test_worst_regions_are_ranked_runs_of_positive_residues(self):
        regions = self.out["worst_regions"]
        self.assertTrue(regions)
        sums = [r["sum_score"] for r in regions]
        self.assertEqual(sums, sorted(sums, reverse=True))
        top = self.out["worst_residues"][0]
        self.assertEqual(top["score"], self.out["max_score"])

    def test_sequence_profile_of_the_same_chain(self):
        out = call({"structure": "pdb:7DJN", "chain": "A", "method": "aggrescan1d"})
        self.assertEqual(out["sequence"], self.out["sequence"])
        self.assertEqual(out["window"], 11)  # more than 300 residues


if __name__ == "__main__":
    unittest.main()
