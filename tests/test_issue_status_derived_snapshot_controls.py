"""Derived full-view displays pair item data with one status revision."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import zaxbygraph.derive as derive
from fixtures import REPO
from test_issue_status_batch_snapshot_controls import (
    _NEW_REVISION,
    _OLD_REVISION,
    _assert_writer_revision_visible,
    _write_issue_revision,
)
from test_issue_status_display import _build_status_store
from zaxbygraph.db import connect


def _write_revision(writer, revision: tuple[str, str, str, str]) -> None:
    title, status_name, status_category, fetched_at = revision
    _write_issue_revision(
        writer,
        title=title,
        status_name=status_name,
        status_category=status_category,
        fetched_at=fetched_at,
    )


def _prepare_store(db_path: Path):
    _build_status_store(db_path)
    writer = connect(db_path)
    _write_revision(writer, _OLD_REVISION)
    return writer


def _status_projection_after_writer(writer, calls: list[str], commits: list[str]):
    real_issue_statuses = derive.issue_statuses

    def project_after_base_read(*args, **kwargs):
        calls.append("issue_statuses")
        if not commits:
            _write_revision(writer, _NEW_REVISION)
            commits.append("new")
        return real_issue_statuses(*args, **kwargs)

    return project_after_base_read


def _assert_coherent_revision(
    test: unittest.TestCase,
    title: object,
    status: dict,
) -> None:
    actual_revision = (
        _plain_text(title),
        _plain_text(status["name"]),
        _plain_text(status["category"]),
        status["observed_at"],
    )
    test.assertIn(
        actual_revision,
        (_OLD_REVISION, _NEW_REVISION),
        f"display title and status do not form one revision: {actual_revision!r}",
    )


def _plain_text(value: object) -> object:
    if isinstance(value, dict):
        return value.get("untrusted_text", value)
    return value


class TestIssueStatusDerivedSnapshotControls(unittest.TestCase):
    def _assert_brief_packet(self, packet: dict) -> None:
        self.assertEqual(packet["repo"], REPO)
        self.assertEqual(packet["number"], 301)
        features = packet["features"]
        status = features["issue_status"]
        _assert_coherent_revision(self, features["title"], status)
        title = _plain_text(features["title"])
        if "title" in packet:
            self.assertEqual(_plain_text(packet["title"]), title)
        if isinstance(packet.get("item"), dict) and "title" in packet["item"]:
            self.assertEqual(_plain_text(packet["item"]["title"]), title)

    def test_brief_full_current_view_pairs_item_and_status_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            writer = _prepare_store(db_path)
            reader = connect(db_path)
            observer = connect(db_path)
            calls: list[str] = []
            commits: list[str] = []
            try:
                with patch.object(
                    derive,
                    "issue_statuses",
                    side_effect=_status_projection_after_writer(writer, calls, commits),
                ):
                    packet = derive.brief(reader, REPO, 301, live=False, view="full")

                self.assertEqual(calls, ["issue_statuses"])
                self.assertEqual(commits, ["new"])
                _assert_writer_revision_visible(self, observer)
                self.assertFalse(reader.in_transaction)
                self._assert_brief_packet(packet)
            finally:
                reader.close()
                writer.close()
                observer.close()

    def test_brief_full_live_build_pairs_item_and_status_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            writer = _prepare_store(db_path)
            reader = connect(db_path)
            observer = connect(db_path)
            calls: list[str] = []
            commits: list[str] = []
            live_calls: list[tuple[str, tuple[int, ...], str]] = []
            try:
                def offline_live(repo: str, pr_numbers: list[int], gh_path: str):
                    self.assertFalse(reader.in_transaction)
                    live_calls.append((repo, tuple(pr_numbers), gh_path))
                    return None, None

                with (
                    patch.object(
                        derive,
                        "issue_statuses",
                        side_effect=_status_projection_after_writer(writer, calls, commits),
                    ),
                    patch.object(derive, "_brief_live", side_effect=offline_live),
                ):
                    packet = derive.brief(reader, REPO, 301, live=True, view="full")

                self.assertEqual(calls, ["issue_statuses"])
                self.assertEqual(commits, ["new"])
                self.assertEqual(len(live_calls), 1)
                _assert_writer_revision_visible(self, observer)
                self.assertFalse(reader.in_transaction)
                self._assert_brief_packet(packet)
            finally:
                reader.close()
                writer.close()
                observer.close()

    def test_current_triage_pairs_item_context_and_status_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            writer = _prepare_store(db_path)
            reader = connect(db_path)
            observer = connect(db_path)
            calls: list[str] = []
            commits: list[str] = []
            try:
                with patch.object(
                    derive,
                    "issue_statuses",
                    side_effect=_status_projection_after_writer(writer, calls, commits),
                ):
                    result = derive.triage(
                        reader,
                        REPO,
                        limit=20,
                        include_gated=True,
                    )

                self.assertEqual(calls, ["issue_statuses"])
                self.assertEqual(commits, ["new"])
                self.assertEqual(result["repo"], REPO)
                rows = [row for row in result["rows"] if row["number"] == 301]
                self.assertEqual(len(rows), 1)
                _assert_writer_revision_visible(self, observer)
                self.assertFalse(reader.in_transaction)
                self.assertIn("issue_status", rows[0])
                _assert_coherent_revision(self, rows[0]["title"], rows[0]["issue_status"])
            finally:
                reader.close()
                writer.close()
                observer.close()


if __name__ == "__main__":
    unittest.main()
