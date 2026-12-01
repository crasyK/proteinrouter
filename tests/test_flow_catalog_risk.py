"""Risk severity on untested tools, the skill's legend and calibration section, and the documented preferences."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow import skillgen
from proteinrouter.flow.catalog import Catalog, Tool, default_catalog

LEVELS = ("low", "medium", "high")


def _tool(name: str, status: str, **kw) -> Tool:
    return Tool(name, f"summary of {name}", status, **kw)


class RiskField(unittest.TestCase):
    def test_default_is_empty_and_an_untested_tool_without_one_is_medium(self):
        self.assertEqual(_tool("x.a", "ok").risk, "")
        self.assertEqual(_tool("x.a", "ok").effective_risk, "")
        self.assertEqual(_tool("x.b", "untested").effective_risk, "medium")
        self.assertEqual(_tool("x.c", "untested", risk="high").effective_risk, "high")

    def test_an_unknown_level_is_refused(self):
        with self.assertRaises(ValueError):
            _tool("x.d", "untested", risk="severe")

    def test_ok_tool_renders_as_before(self):
        text = skillgen._tool_block(_tool("x.ok", "ok", risk="high", risk_reason="ignored for an ok tool"))
        self.assertTrue(text.startswith("### `x.ok`\n"), text[:60])
        self.assertNotIn("risk", text.split("\n", 1)[0])

    def test_untested_heading_carries_level_and_reason(self):
        head = skillgen._tool_block(_tool("x.u", "untested", risk="high", risk_reason="queued two hours")).split("\n", 1)[0]
        self.assertEqual(head, "### `x.u`  *(untested, risk: high: queued two hours)*")

    def test_untested_without_reason_or_level_still_renders_a_level(self):
        head = skillgen._tool_block(_tool("x.v", "untested")).split("\n", 1)[0]
        self.assertEqual(head, "### `x.v`  *(untested, risk: medium)*")

    def test_catalog_json_carries_risk(self):
        j = skillgen.catalog_json(Catalog([_tool("x.u", "untested", risk="low", risk_reason="r"), _tool("x.ok", "ok")]))
        rows = {t["name"]: t for t in j["tools"]}
        self.assertEqual((rows["x.u"]["risk"], rows["x.u"]["risk_reason"]), ("low", "r"))
        self.assertEqual(rows["x.ok"]["risk"], "")


class RealCatalog(unittest.TestCase):
    def setUp(self):
        self.cat = default_catalog()
        self.untested = [t for t in self.cat.tools.values() if t.status == "untested"]

    def test_there_are_untested_tools_to_check(self):
        self.assertGreaterEqual(len(self.untested), 10)

    def test_every_untested_tool_has_a_level_and_a_one_line_reason(self):
        for t in self.untested:
            self.assertIn(t.risk, LEVELS, f"{t.name}: untested needs an explicit risk level")
            self.assertTrue(t.risk_reason.strip(), f"{t.name}: untested needs a risk reason")
            self.assertNotIn("\n", t.risk_reason, t.name)
            self.assertLessEqual(len(t.risk_reason), 260, f"{t.name}: keep the reason to one line")

    def test_only_untested_tools_carry_a_risk(self):
        for t in self.cat.tools.values():
            if t.status != "untested":
                self.assertEqual(t.risk, "", f"{t.name} is {t.status}: risk belongs to untested tools")

    def test_the_skill_renders_each_marker(self):
        text = skillgen.render(self.cat)
        for t in self.untested:
            self.assertIn(f"### `{t.name}`  *(untested, risk: {t.risk}: {t.risk_reason})*", text, t.name)

    def test_blocked_table_is_unchanged_and_the_legend_sits_beside_it(self):
        text = skillgen.render(self.cat)
        head = text.index("## Tools that do not work")
        table = text.index("| Tool | Status | Why |")
        rules = text.index("\n## Rules")
        self.assertTrue(head < text.index(skillgen.RISK_LEGEND_TITLE, head) < rules)
        self.assertIn("| `sciai.bindcraft` | blocked |", text[table:rules])
        for lvl in LEVELS:
            self.assertIn(f"`{lvl}`", text[head:rules])
        self.assertEqual(text.count(skillgen.RISK_LEGEND_TITLE), 1)

    def test_known_ratings(self):
        by = {t.name: t for t in self.untested}
        self.assertEqual(by["sciai.rfd4"].risk, "high")
        self.assertEqual(by["tamarind.run"].risk, "medium")
        for name in ("sciai.esmfold2", "sciai.alphafold3", "sciai.mosaic"):
            self.assertEqual(by[name].risk, "high", name)  # sat QUEUED for a GPU for 25 min to 2 h

    def test_skill_describes_the_scale_once_in_skillgen(self):
        self.assertEqual(set(skillgen.RISK_LEGEND), set(LEVELS))


class Preferences(unittest.TestCase):
    def setUp(self):
        self.cat = default_catalog()
        self.text = skillgen.render(self.cat)

    def test_soluble_preference_is_in_both_notes(self):
        for name in ("nvidia.proteinmpnn", "sciai.proteinmpnn"):
            note = self.cat.get(name).note
            self.assertIn("Prefer nvidia.proteinmpnn when soluble design matters", note, name)
        self.assertIn("soluble", self.cat.get("sciai.proteinmpnn").note)

    def test_user_agent_rule_asks_for_an_honest_client_name(self):
        line = next(ln for ln in self.text.splitlines() if "`User-Agent`" in ln)
        self.assertIn("honest", line)
        self.assertIn("descriptive client name", line)
        self.assertIn("browser", line)
        self.assertIn("wrong", line)

    def test_pdb_restriction_texts_point_to_crop_structure(self):
        hits = 0
        for t in self.cat.tools.values():
            if t.name.startswith("local."):
                continue  # local.crop_structure is the tool the others point to
            for p in t.params:
                if "8OI2" in p.description and p.type == "structure":
                    hits += 1
                    self.assertIn("local.crop_structure", p.description, f"{t.name}.{p.name}")
        self.assertGreater(hits, 5)
        self.assertIn("local.crop_structure", self.text.split("## Rules", 1)[1])
        self.assertIn("6QIO", self.text)

    def test_target_examples_that_name_pdb_ids_point_to_crop_structure(self):
        for name, arg in (("nvidia.rfdiffusion_binder", "target"), ("h100.bindcraft", "target"), ("inxbio.bindcraft2", "target")):
            self.assertIn("local.crop_structure", self.cat.get(name).param(arg).description, name)


class ScoringCaution(unittest.TestCase):
    def setUp(self):
        self.text = skillgen.render(default_catalog())
        self.section = self.text.split("## Scoring caution and calibration", 1)[1].split("\n## ", 1)[0]

    def test_section_exists_and_names_the_evidence_and_the_tool(self):
        for needle in ("not measured binding", "ipSAE", "AF2-IG", "none of 25", "27", "0.70", "0.32", "62-residue", "local.calibrate",
                       "known-binder reference set", "cropped"):
            self.assertIn(needle, self.section)

    def test_docs_carry_the_same_section(self):
        doc = (Path(__file__).resolve().parents[1] / "docs" / "flow-conventions.md").read_text()
        self.assertIn("## Scoring caution and calibration", doc)
        self.assertIn("local.calibrate", doc)


if __name__ == "__main__":
    unittest.main()
