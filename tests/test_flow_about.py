"""Public /about evaluation brief: static HTML, no scripts, no secrets."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ABOUT = ROOT / "src" / "proteinrouter" / "flow" / "static" / "about.html"
ALLOWED_URLS = {
    "https://github.com/crasyK/proteinrouter",
    "https://protein.nedilko.tech",
}


class AboutPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = ABOUT.read_text(encoding="utf-8")

    def test_is_one_local_page(self):
        self.assertTrue(ABOUT.is_file())
        self.assertIn("<!DOCTYPE html>", self.text[:40])
        self.assertEqual(self.text.count("<script"), 0)
        urls = set(re.findall(r"https?://[^\s'\"<>)]+", self.text))
        self.assertEqual(urls, ALLOWED_URLS)
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
            self.assertNotIn(sink, self.text)

    def test_covers_the_evaluation_brief(self):
        for needle in (
            "ProteinRouter",
            "provenance",
            "decision",
            "calibration",
            "Community License",
            "/skill",
            "/favicon.svg",
            "agents evaluating",
        ):
            self.assertIn(needle, self.text, needle)

    def test_route_is_public(self):
        from proteinrouter.flow import server as srv

        self.assertEqual(srv._TOP["about"], "about")
        self.assertEqual(srv.ROUTES["about"], (True, ("GET",)))
        self.assertEqual(srv.ABOUT, ABOUT)
        self.assertIn("script-src", srv.DASHBOARD_CSP)
        self.assertNotIn("script-src", srv.ABOUT_CSP)


if __name__ == "__main__":
    unittest.main()
