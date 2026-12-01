"""Regression coverage for an interrupted listing's recovery obligation.

An item-specific refresh is useful after a listing fails, but it cannot prove
that the listing window was drained.  In particular, it must not clear the
failure that makes ``export-corpus --require-complete`` refuse stale output.
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from fixtures import FakeGitHubSource, REPO, issue

from test_mcp import pin_env_for, run_cli
from zaxbygraph import cli as cli_mod
from zaxbygraph import mcp_server
from zaxbygraph import snapshot as snapshot_mod
from zaxbygraph.db import connect, init_schema, open_existing
from zaxbygraph.export import ExportError, write_corpus
from zaxbygraph.github import GitHubError
from zaxbygraph.query import status as query_status
from zaxbygraph.sync import SyncError, _pin_listing_floor, sync_repo


class InterruptedListingSource(FakeGitHubSource):
    """Fixture source that fails while streaming the listing, not a lookup."""

    def __init__(self) -> None:
        super().__init__()
        self.interrupt_at: int | None = None
        self.list_calls = 0
        self.exact_calls: list[tuple[int, ...]] = []

    def list_issues(self, since: str | None):
        self.list_calls += 1
        for row in super().list_issues(since):
            if self.interrupt_at == row["number"]:
                raise GitHubError("fixture listing unavailable", status=502)
            yield row

    def get_issues(self, numbers: list[int]):
        wanted = tuple(numbers)
        self.exact_calls.append(wanted)
        return {
            number: (deepcopy(self.issues[number]), 200)
            for number in wanted
        }

    def factory(self, owner: str, repo: str):
        return self


class BlockingInterruptedListingSource(InterruptedListingSource):
    """Stops after an early row commits, before recording the stream fault."""

    def __init__(self) -> None:
        super().__init__()
        self.blocked = threading.Event()
        self.release = threading.Event()

    def list_issues(self, since: str | None):
        self.list_calls += 1
        for row in FakeGitHubSource.list_issues(self, since):
            if self.interrupt_at == row["number"]:
                self.blocked.set()
                if not self.release.wait(timeout=10):
                    raise AssertionError("test did not release blocked listing")
                raise GitHubError("fixture listing unavailable", status=502)
            yield row


class MalformedTargetSource(InterruptedListingSource):
    """A target refresh whose GitHub payload cannot name an item."""

    def get_issues(self, numbers: list[int]):
        wanted = tuple(numbers)
        self.exact_calls.append(wanted)
        return {number: ({"number": True}, 200) for number in wanted}


def _issue(number: int, title: str, updated_at: str) -> dict:
    return issue(number, title=title, updated_at=updated_at)


class ListingInterruptionCoverageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._td.cleanup)
        self.db_path = Path(self._td.name) / "history.db"
        self.conn = connect(self.db_path)
        self.addCleanup(self.conn.close)
        init_schema(self.conn)
        self.source = InterruptedListingSource()

    def _export(self) -> bytes:
        out = io.BytesIO()
        write_corpus(
            self.conn,
            REPO,
            out,
            None,
            frozenset(),
            True,
            str(self.db_path),
        )
        return out.getvalue()

    def _seed_then_change(self) -> None:
        self.source.add_issue(_issue(1, "one", "2026-01-01T00:00:00Z"))
        self.source.add_issue(_issue(3, "old three", "2026-01-01T00:00:00Z"))
        sync_repo(self.conn, self.source, REPO)
        self.source.add_issue(_issue(2, "two", "2026-01-02T00:00:00Z"))
        self.source.add_issue(_issue(3, "new three", "2026-01-03T00:00:00Z"))
        self.source.add_issue(_issue(4, "four", "2026-01-04T00:00:00Z"))

    def test_targeted_refresh_cannot_launder_interrupted_listing(self) -> None:
        """#107: strict export stays blocked until the listing re-drains."""
        self._seed_then_change()
        self.source.interrupt_at = 3
        with self.assertRaises(SyncError):
            sync_repo(self.conn, self.source, REPO)

        before_targeted = self.conn.execute(
            "SELECT last_error, listing_floor_active FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertIsNotNone(before_targeted["last_error"])
        with self.assertRaises(ExportError):
            self._export()

        list_calls_before_targeted = self.source.list_calls
        sync_repo(self.conn, self.source, REPO, numbers=[1])
        self.assertEqual(self.source.exact_calls, [(1,)])
        self.assertEqual(
            self.source.list_calls,
            list_calls_before_targeted,
            "the targeted refresh must not re-list the recovery window",
        )
        # The externally visible contract: an unrelated exact refresh cannot
        # make strict export emit a corpus whose listing window is incomplete.
        with self.assertRaises(ExportError):
            self._export()
        state = self.conn.execute(
            "SELECT last_error, listing_floor_active FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertIsNotNone(state["last_error"])
        self.assertEqual(state["listing_floor_active"], 1)

        self.source.interrupt_at = None
        sync_repo(self.conn, self.source, REPO)
        state = self.conn.execute(
            "SELECT last_error, listing_floor_active FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertIsNone(state["last_error"])
        self.assertEqual(state["listing_floor_active"], 0)
        exported = self._export().decode("ascii")
        self.assertIn('"title":"new three"', exported)
        self.assertIn('"number":4', exported)

    def test_cli_refresh_failure_reports_pre_refresh_freshness(self) -> None:
        """A real failed refresh reports the freshness observed before it."""
        self._seed_then_change()
        before = "2020-01-01T00:00:00Z"
        self.conn.execute(
            "UPDATE sync_state SET last_full_sync_at = ?, last_incr_sync_at = ?"
            " WHERE repo = ?",
            (before, before, REPO),
        )
        self.conn.commit()
        self.source.interrupt_at = 3
        pin_env_for(self, Path(self._td.name), db=self.db_path)
        argv = [
            "status", "--max-age", "1", "--repo", REPO,
            "--db", str(self.db_path), "--format", "json",
        ]
        with patch.object(cli_mod, "GhApiSource", self.source.factory), \
                patch.object(cli_mod, "GhRestSource", self.source.factory):
            code, out, err = run_cli(argv)
        self.assertEqual(code, 1, err)
        envelope = json.loads(out)
        self.assertIs(envelope.get("ok"), False)
        self.assertEqual(envelope.get("error", {}).get("code"), "refresh_failed")
        freshness = envelope.get("freshness") or {}
        self.assertEqual(freshness.get("synced_at"), before)
        self.assertIs(freshness.get("complete"), True)
        self.assertEqual(
            freshness.get("observation"),
            "pre_refresh",
            "the envelope must identify its snapshot as pre-refresh",
        )
        state = self.conn.execute(
            "SELECT last_error, listing_floor_active FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertIsNotNone(state["last_error"])
        self.assertEqual(state["listing_floor_active"], 1)

    def test_successful_refresh_does_not_label_later_item_failure_pre_refresh(self) -> None:
        self._seed_then_change()
        self.conn.execute(
            "UPDATE sync_state SET last_full_sync_at = ?, last_incr_sync_at = ?"
            " WHERE repo = ?",
            ("2020-01-01T00:00:00Z", "2020-01-01T00:00:00Z", REPO),
        )
        self.conn.commit()
        pin_env_for(self, Path(self._td.name), db=self.db_path)
        argv = [
            "item", "999", "--max-age", "1", "--repo", REPO,
            "--db", str(self.db_path), "--format", "json",
        ]
        with patch.object(cli_mod, "GhApiSource", self.source.factory), \
                patch.object(cli_mod, "GhRestSource", self.source.factory):
            code, out, err = run_cli(argv)
        self.assertEqual(code, 1, err)
        envelope = json.loads(out)
        self.assertEqual(envelope.get("error", {}).get("code"), "not_found")
        self.assertNotIn("observation", envelope.get("freshness") or {})

    def test_nonstrict_export_manifest_marks_active_listing_floor_incomplete(self) -> None:
        self._seed_then_change()
        self.conn.execute(
            "UPDATE sync_state SET listing_floor_active = 1 WHERE repo = ?",
            (REPO,),
        )
        self.conn.commit()
        manifest = write_corpus(
            self.conn, REPO, io.BytesIO(), None, frozenset(), False,
            str(self.db_path),
        )
        self.assertFalse(manifest["store"]["complete"])
        self.assertEqual(manifest["store"]["listing_floor_active"], 1)
        with self.assertRaises(snapshot_mod.SnapshotError):
            snapshot_mod._check_completeness(self.conn, REPO)
        self.assertFalse(query_status(self.conn, REPO)["repos"][0]["complete"])

    def test_force_sync_commits_reset_and_listing_floor_together(self) -> None:
        self._seed_then_change()
        sync_repo(self.conn, self.source, REPO, force=True)
        state = self.conn.execute(
            "SELECT issues_since, last_error, listing_floor_active"
            " FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertIsNotNone(state["issues_since"])
        self.assertIsNone(state["last_error"])
        self.assertEqual(0, state["listing_floor_active"])

    def test_from_beginning_candidate_supersedes_existing_timestamp_floor(self) -> None:
        """An unusable targeted/malformed boundary must never skip old data."""
        floor = "2026-01-01T00:00:00Z"
        self.conn.execute(
            "INSERT INTO sync_state(repo, issues_since, listing_floor,"
            " listing_floor_active) VALUES (?, ?, ?, 1)",
            (REPO, floor, floor),
        )
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        _pin_listing_floor(self.conn, REPO, None)
        self.conn.commit()
        state = self.conn.execute(
            "SELECT listing_floor, listing_floor_active FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertIsNone(state["listing_floor"])
        self.assertEqual(1, state["listing_floor_active"])

    def test_targeted_malformed_response_supersedes_floor_and_recovers_old_item(self) -> None:
        source = MalformedTargetSource()
        source.add_issue(_issue(1, "old unseen", "2026-01-01T00:00:00Z"))
        source.add_issue(_issue(2, "new", "2026-01-02T00:00:00Z"))
        floor = "2026-01-01T00:00:00Z"
        self.conn.execute(
            "INSERT INTO sync_state(repo, issues_since, listing_floor,"
            " listing_floor_active) VALUES (?, ?, ?, 1)",
            (REPO, "2026-01-03T00:00:00Z", floor),
        )
        self.conn.commit()
        result = sync_repo(self.conn, source, REPO, numbers=[99])
        self.assertIsNotNone(result["last_error"])
        state = self.conn.execute(
            "SELECT listing_floor, listing_floor_active FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertIsNone(state["listing_floor"])
        self.assertEqual(1, state["listing_floor_active"])
        sync_repo(self.conn, source, REPO)
        self.assertEqual(
            "old unseen",
            self.conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
            ).fetchone()["title"],
        )

    def test_force_interruption_recovers_from_beginning_before_or_after_commit(self) -> None:
        for interrupt_at in (1, 3):
            with self.subTest(interrupt_at=interrupt_at):
                self._seed_then_change()
                self.source.interrupt_at = interrupt_at
                writer = connect(self.db_path)
                try:
                    with self.assertRaises(SyncError):
                        sync_repo(writer, self.source, REPO, force=True)
                finally:
                    writer.close()
                reopened = connect(self.db_path)
                state = reopened.execute(
                    "SELECT issues_since, full_sync_pending, listing_floor,"
                    " listing_floor_active FROM sync_state WHERE repo = ?",
                    (REPO,),
                ).fetchone()
                self.assertIsNone(state["listing_floor"])
                self.assertEqual(1, state["listing_floor_active"])
                self.assertEqual(1, state["full_sync_pending"])
                self.source.interrupt_at = None
                sync_repo(reopened, self.source, REPO)
                state = reopened.execute(
                    "SELECT full_sync_pending, listing_floor_active FROM sync_state"
                    " WHERE repo = ?",
                    (REPO,),
                ).fetchone()
                self.assertEqual(0, state["full_sync_pending"])
                self.assertEqual(0, state["listing_floor_active"])
                reopened.close()

    def test_mcp_schema_declares_refresh_observation(self) -> None:
        """CLI's additive freshness label is visible to MCP clients too."""
        freshness = mcp_server._output_schema_for("graph_status")["properties"][
            "freshness"
        ]["properties"]
        self.assertEqual(
            freshness["observation"],
            {
                "type": "string",
                "enum": ["pre_refresh"],
            },
        )

    def test_mcp_explicit_sync_runner_retains_listing_obligation(self) -> None:
        """The MCP explicit-sync adapter keeps the same failure evidence."""
        self._seed_then_change()
        self.source.interrupt_at = 3
        with patch.object(mcp_server, "GhApiSource", self.source.factory), \
                patch.object(mcp_server, "GhRestSource", self.source.factory):
            with self.assertRaises(SyncError):
                mcp_server._default_sync_runner(self.db_path, REPO)
        state = self.conn.execute(
            "SELECT last_error, listing_floor_active FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertIsNotNone(state["last_error"])
        self.assertEqual(state["listing_floor_active"], 1)

    def test_background_refresh_preserves_partial_listing_failure(self) -> None:
        """MCP's isolated background wrapper must retain issue #107 evidence."""
        self._seed_then_change()
        self.source.interrupt_at = 3

        def background_refresh(db_path: Path, slug: str) -> None:
            conn = connect(db_path)
            try:
                sync_repo(conn, self.source, slug)
            finally:
                conn.close()

        runner = mcp_server._isolated_refresh_runner(background_refresh)
        with self.assertRaises(SyncError):
            runner(self.db_path, REPO)

        row = self.conn.execute(
            "SELECT listing_floor_active, last_error FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertEqual(1, row["listing_floor_active"])
        self.assertIn("fixture listing unavailable", row["last_error"])
        with self.assertRaises(ExportError):
            self._export()

    def test_concurrent_reader_refuses_partial_listing_before_transport_error(self) -> None:
        """A reader must not export while a listing has committed only a prefix."""
        source = BlockingInterruptedListingSource()
        self.source = source
        self._seed_then_change()
        source.interrupt_at = 3
        outcome: list[BaseException] = []

        def writer() -> None:
            conn = connect(self.db_path)
            try:
                sync_repo(conn, source, REPO)
            except BaseException as exc:
                outcome.append(exc)
            finally:
                conn.close()

        worker = threading.Thread(target=writer, daemon=True)
        worker.start()
        try:
            self.assertTrue(source.blocked.wait(timeout=10), "listing never blocked")
            reader = open_existing(self.db_path)
            try:
                with self.assertRaises(ExportError):
                    write_corpus(
                        reader, REPO, io.BytesIO(), None, frozenset(), True,
                        str(self.db_path),
                    )
            finally:
                reader.close()
        finally:
            source.release.set()
            worker.join(timeout=10)
        self.assertFalse(worker.is_alive(), "writer must finish after release")
        self.assertEqual(len(outcome), 1)
        self.assertIsInstance(outcome[0], SyncError)


if __name__ == "__main__":
    unittest.main()
