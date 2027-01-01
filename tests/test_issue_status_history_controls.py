"""Preserve the current-versus-history issue-status contract for #227."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from test_issue_status_as_of import _build_status_store, _run_cli, _OLDER_STATUS_NAME


class IssueStatusHistoryControls(unittest.TestCase):
    def test_single_history_omits_status_with_current_view_control(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "history.db"
            _build_status_store(db_path)
            current = _run_cli(db_path, "item", "401")["data"]
            historical = _run_cli(db_path, "item", "401", "--history")["data"]
            self.assertEqual(current["issue_status"]["name"], _OLDER_STATUS_NAME)
            self.assertNotIn("issue_status", historical)
            self.assertIn("revisions", historical)

    def test_multiple_history_omits_status_with_current_view_control(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "history.db"
            _build_status_store(db_path)
            current = _run_cli(db_path, "item", "401", "402")["data"]
            historical = _run_cli(db_path, "item", "401", "402", "--history")["data"]
            self.assertEqual([row["number"] for row in current], [401, 402])
            self.assertEqual(current[0]["issue_status"]["name"], _OLDER_STATUS_NAME)
            self.assertTrue(all("issue_status" in row for row in current))
            self.assertEqual([row["number"] for row in historical], [401, 402])
            self.assertTrue(all("issue_status" not in row for row in historical))
            self.assertTrue(all("revisions" in row for row in historical))
