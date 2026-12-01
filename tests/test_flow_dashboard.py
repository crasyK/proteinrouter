"""The live dashboard is the ledger page: one file, no remote assets, token stripped from the URL."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASH = ROOT / "src" / "proteinrouter" / "flow" / "static" / "dashboard.html"
ALLOWED_URLS = {"http://www.w3.org/2000/svg"}


class DashboardPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = DASH.read_text(encoding="utf-8")

    def test_is_one_local_page(self):
        self.assertTrue(DASH.is_file())
        self.assertIn("<!DOCTYPE html>", self.text[:40])
        self.assertEqual(self.text.count("<script"), 1)
        self.assertIsNone(re.search(r"<script[^>]+src=", self.text, re.I))
        urls = set(re.findall(r"https?://[^\s'\"<>)]+", self.text))
        self.assertLessEqual(urls, ALLOWED_URLS)
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
            self.assertNotIn(sink, self.text)

    def test_reads_the_ledger_and_draws_the_workflow(self):
        for needle in (
            '"/runs?limit=200&demo=include"',
            '"/decisions"',
            '"/panels"',
            "/spec",
            "/approve",
            "/cancel",
            "Workflow",
            "Decision",
            "PROTEINROUTER",
            "/digitalis.ttf",
            "history.replaceState",
        ):
            self.assertIn(needle, self.text, needle)
