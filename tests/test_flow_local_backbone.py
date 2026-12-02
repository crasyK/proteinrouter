"""Ramachandran boxes and Smith–Waterman. Expected angles and scores are worked out by hand. No network."""

import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Ctx, StepError
from proteinrouter.flow.tools import local_geometry as geo


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _unit(a):
    n = math.sqrt(_dot(a, a))
    return (a[0] / n, a[1] / n, a[2] / n)


def _place(a, b, c, length, angle_deg, torsion_deg):
    """Fourth atom from a-b-c. angle is the bond angle at c. torsion is the dihedral a-b-c-d."""
    bc = _unit(_sub(c, b))
    n = _unit(_cross(_sub(b, a), _sub(c, b)))
    m = _cross(n, bc)
    angle, torsion = math.radians(angle_deg), math.radians(torsion_deg)
    ca, sa = math.cos(math.pi - angle), math.sin(math.pi - angle)
    ct, st = math.cos(torsion), math.sin(torsion)
    return tuple(c[i] + length * (ca * bc[i] + sa * (ct * m[i] + st * n[i])) for i in range(3))


def backbone(phi, psi, n=4, aa="ALA"):
    """n residues of ideal trans peptide with the same phi and psi, as PDB text."""
    # Seed the first N-CA-C in the xy plane. Later atoms follow the requested torsions.
    atoms = {
        (1, "N"): (0.0, 0.0, 0.0),
        (1, "CA"): (1.46, 0.0, 0.0),
        (1, "C"): (2.0, 1.4, 0.0),
    }
    for i in range(1, n + 1):
        n_i, ca, c = atoms[(i, "N")], atoms[(i, "CA")], atoms[(i, "C")]
        if i < n:
            atoms[(i + 1, "N")] = _place(n_i, ca, c, 1.33, 116.0, psi)
            atoms[(i + 1, "CA")] = _place(ca, c, atoms[(i + 1, "N")], 1.46, 122.0, 180.0)
            atoms[(i + 1, "C")] = _place(c, atoms[(i + 1, "N")], atoms[(i + 1, "CA")], 1.52, 111.0, phi)
    lines = []
    serial = 1
    for i in range(1, n + 1):
        for name in ("N", "CA", "C"):
            x, y, z = atoms[(i, name)]
            lines.append(f"ATOM  {serial:5d}  {name:<3} {aa:>3} A{i:4d}    {x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00           {name[0]}")
            serial += 1
    return "\n".join(lines) + "\nEND\n"


def ctx():
    root = Path("/tmp")
    return Ctx(run_dir=root, step_dir=root, repo=root, idempotency_key="k")


class RamachandranTest(unittest.TestCase):
    def test_boxes(self):
        self.assertEqual(geo.ramachandran_class(-57, -47, "A"), "favored")
        self.assertEqual(geo.ramachandran_class(-120, 120, "A"), "favored")
        self.assertEqual(geo.ramachandran_class(0, 0, "A"), "outlier")
        self.assertEqual(geo.ramachandran_class(0, 0, "G"), "outlier")
        self.assertEqual(geo.ramachandran_class(80, 0, "G"), "favored")
        self.assertEqual(geo.ramachandran_class(-60, -40, "P"), "favored")
        self.assertEqual(geo.ramachandran_class(60, 40, "P"), "outlier")

    def test_a_helix_is_favored_and_the_ends_are_not_scored(self):
        data = geo._ramachandran({"structure": backbone(-57, -47)}, ctx()).data
        self.assertEqual(data["n_residues"], 4)
        self.assertEqual(data["n_scored"], 2)
        self.assertEqual(data["n_favored"], 2)
        self.assertEqual(data["n_outlier"], 0)
        self.assertEqual([row["class"] for row in data["residues"]], ["favored", "favored"])

    def test_an_outlier_backbone_is_counted(self):
        data = geo._ramachandran({"structure": backbone(10, 10), "per_residue": False}, ctx()).data
        self.assertEqual(data["n_outlier"], data["n_scored"])
        self.assertNotIn("residues", data)

    def test_a_missing_chain_is_refused(self):
        with self.assertRaisesRegex(StepError, "chain must be one of"):
            geo._ramachandran({"structure": backbone(-57, -47), "chain": "B"}, ctx())


class IdentityTest(unittest.TestCase):
    def test_identical_short_sequences_score_two_per_residue(self):
        data = geo._identity({"query": "ACDE", "target": "ac de"}, ctx()).data
        self.assertEqual(data["score"], 8)
        self.assertEqual(data["identity"], 1.0)
        self.assertEqual(data["matches"], 4)
        self.assertEqual(data["query_aligned"], "ACDE")
        self.assertEqual((data["query_start"], data["query_end"]), (1, 4))

    def test_one_mismatch_inside_a_local_alignment(self):
        # ACDE vs ACAE: 2+2-1+2 = 5, three matches in four columns.
        data = geo._identity({"query": "ACDE", "target": "ACAE"}, ctx()).data
        self.assertEqual(data["score"], 5)
        self.assertEqual(data["matches"], 3)
        self.assertEqual(data["alignment_length"], 4)
        self.assertEqual(data["identity"], 0.75)
        self.assertEqual(data["query_aligned"], "ACDE")
        self.assertEqual(data["target_aligned"], "ACAE")

    def test_a_shared_motif_ignores_the_flanks(self):
        data = geo._identity({"query": "QQQACDEQQQ", "target": "WWWACDEWWW"}, ctx()).data
        self.assertEqual(data["query_aligned"], "ACDE")
        self.assertEqual(data["target_aligned"], "ACDE")
        self.assertEqual((data["query_start"], data["query_end"]), (4, 7))
        self.assertEqual((data["target_start"], data["target_end"]), (4, 7))
        self.assertEqual(data["identity"], 1.0)

    def test_a_blank_sequence_is_refused(self):
        with self.assertRaisesRegex(StepError, "query"):
            geo._identity({"query": "A1", "target": "AAAA"}, ctx())

    def test_both_tools_are_ok(self):
        names = {tool.name: tool for tool in geo.TOOLS}
        for name in ("local.ramachandran", "local.identity"):
            self.assertEqual(names[name].status, "ok")
            self.assertEqual(names[name].risk, "")
            self.assertTrue(names[name].runnable)


if __name__ == "__main__":
    unittest.main()
