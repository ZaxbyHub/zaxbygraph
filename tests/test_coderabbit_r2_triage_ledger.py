"""Immutable scope and recorded dispositions for PR #193 round two."""
from __future__ import annotations

import json
import unittest
from pathlib import Path


FIXTURES = Path(__file__).with_name("fixtures")
HEAD = "20295e95b00a084c06309a7d756436f36fcb7b76"
COMMENT_IDS = (
    4931334425, 4931334433, 4931334439, 4931334453,
    4933728353, 4933728371, 4933728392, 4933728402,
    4933728412, 4933728438, 4933728453, 4933728470,
)


class FeedbackLedgerTests(unittest.TestCase):
    def _index(self, filename):
        path = FIXTURES / filename
        self.assertTrue(path.is_file(), f"missing review evidence: {filename}")
        rows = json.loads(path.read_text(encoding="utf-8"))
        self.assertIsInstance(rows, list)
        # A set alone cannot expose repeated dispositions.
        self.assertCountEqual([r["id"] for r in rows], COMMENT_IDS)
        return {r["id"]: r for r in rows}

    def test_captured_round(self):
        comments = self._index("coderabbit_pr193_round2.json")
        for number, comment in comments.items():
            with self.subTest(comment=number):
                self.assertEqual(
                    comment["url"],
                    f"https://github.com/ZaxbyHub/zaxbygraph/pull/193#discussion_r{number}",
                )
                self.assertTrue(comment["topic"].strip())
                self.assertTrue(comment["created_at"].startswith("2026-12-15T"))

    def test_one_disposition_per_comment(self):
        ledger = self._index("coderabbit_pr193_round2_triage.json")
        self.assertEqual(ledger[4931334433]["verdict"], "fixed-at-head")
        for number, row in ledger.items():
            with self.subTest(comment=number):
                self.assertIn(row["verdict"], (
                    "fixed-at-head", "stale-anchor", "refuted", "valid-defect",
                ))
                self.assertEqual(row["head_sha"], HEAD)
                self.assertTrue(row["reason"].strip())
                self.assertIsInstance(row["evidence"], list)
                self.assertTrue(row["evidence"])
                for link in row["evidence"]:
                    prefix = f"https://github.com/ZaxbyHub/zaxbygraph/blob/{HEAD}/"
                    self.assertTrue(link.startswith(prefix), link)
                    relative, marker, line = link[len(prefix):].partition("#L")
                    self.assertTrue(relative.startswith(("src/zaxbygraph/", "tests/")))
                    self.assertTrue(relative.endswith(".py"))
                    self.assertNotIn("..", relative.split("/"))
                    self.assertEqual(marker, "#L")
                    self.assertTrue(line.isascii() and line.isdecimal() and int(line) > 0)
                if row["verdict"] == "valid-defect":
                    self.assertTrue(row["follow_up"].strip())
