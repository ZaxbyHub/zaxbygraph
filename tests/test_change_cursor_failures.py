"""Failure-path acceptance checks for issue #110's resumable evidence feed.

These checks intentionally stay at the existing storage/query seams.  They do
not reach GitHub: the snapshot case uses the repository-local snapshot fixture,
and all corpus writes use the existing fake source.  The change-feed command is
expected to expose a reset-required response when a replacement invalidates a
repo-scoped cursor.
"""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport, NumberedSource
from fixtures import REPO, issue, pull as fixture_pull, ts
from test_snapshot import _bare
from zaxbygraph import store as store_mod
from zaxbygraph.db import connect, init_schema
from zaxbygraph.doctor import consolidate
from zaxbygraph.snapshot import pull as snapshot_pull, publish
from zaxbygraph.sync import sync_repo


OTHER_REPO = "acme/other"


class ChangeCursorFailureTests(ChangeCursorSupport, unittest.TestCase):
    def test_failed_snapshot_pull_preserves_cursor_and_corpus(self) -> None:
        """A failure after staged verification must not advance the feed.

        ``_install`` is the commit boundary in the public snapshot pull
        workflow.  Raising there models a disk/replace fault after all staged
        work completed, and proves that neither the destination bytes nor the
        cursor head were replaced.
        """
        source = self._seed()
        bare = _bare(Path(self._td.name), "failed-pull.git")
        publish(self.db, str(bare), publisher="issue-110-test")

        source.issues[1]["title"] = "local newer corpus"
        source.issues[1]["updated_at"] = ts(900)
        self._sync_numbers(source, 1)
        pre_pull_cursor = self._head()

        with patch(
            "zaxbygraph.snapshot._install",
            side_effect=RuntimeError("simulated replace failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "replace failure"):
                snapshot_pull(self.db, str(bare), force=True)

        code, after, err = self._changes(pre_pull_cursor)
        self.assertEqual(code, 0, err)
        data = self._data(after)
        self.assertEqual(data["events"], [])
        self.assertEqual(data["next_cursor"], pre_pull_cursor)
        conn = connect(self.db)
        try:
            row = conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["title"], "local newer corpus")

    def test_savepoint_rollback_does_not_leak_transient_journal(self) -> None:
        """The real extractor savepoint rolls back its mutation only."""
        source = self._seed()
        cursor = self._head()
        source.issues[1]["title"] = "committed outer change"
        source.comment_on(1, "comment extractor failure trigger")

        original_rebuild = store_mod.rebuild_edges

        def rebuild_with_fault(conn, repo, number, item_raw, *args, **kwargs):
            original_comment = store_mod.edges_from_comment

            def mutate_then_fail(comment_repo, comment_number, record):
                if comment_number == 1:
                    # This executes inside rebuild_edges' SAVEPOINT extract;
                    # the extractor wrapper must roll it back before the
                    # caller commits the item transaction.
                    conn.execute(
                        "UPDATE items SET body = ? WHERE repo = ? AND number = ?",
                        ("rolled back body", REPO, 1),
                    )
                    raise RuntimeError("simulated extraction failure")
                return original_comment(comment_repo, comment_number, record)

            with patch.object(store_mod, "edges_from_comment", mutate_then_fail):
                return original_rebuild(
                    conn, repo, number, item_raw, *args, **kwargs
                )

        with patch.object(store_mod, "rebuild_edges", rebuild_with_fault):
            self._sync_numbers(source, 1)

        code, result, err = self._changes(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(result)["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["number"], 1)
        self._assert_compact_event(events[0])

        conn = connect(self.db)
        try:
            row = conn.execute(
                "SELECT title, body FROM items WHERE repo = ? AND number = ?",
                (REPO, 1),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["title"], "committed outer change")
        self.assertEqual(row["body"], "body 1")

    def test_doctor_consolidation_resets_only_replaced_repo_cursor(self) -> None:
        """Replacing one repo's corpus cannot invalidate another repo's feed."""
        self._seed()
        other = NumberedSource()
        other.add_issue(
            issue(7, title="other repo", updated_at=ts(70), created_at=ts(70))
        )
        self._sync_numbers(other, 7, repo=OTHER_REPO)
        replaced_cursor = self._head()
        other_cursor = self._head(repo=OTHER_REPO)

        candidate = Path(self._td.name) / "candidate.db"
        candidate_conn = connect(candidate)
        try:
            init_schema(candidate_conn)
            replacement = NumberedSource()
            replacement.add_issue(
                issue(
                    1,
                    title="doctor replacement",
                    body="replacement body",
                    updated_at=ts(900),
                    created_at=ts(1),
                )
            )
            sync_repo(candidate_conn, replacement, REPO)
        finally:
            candidate_conn.close()

        consolidate(self.db, candidate, REPO)

        code, reset, err = self._changes(replaced_cursor)
        self.assertNotEqual(code, 0, err)
        self.assertEqual(reset.get("error", {}).get("code"), "reset_required")

        code, other_result, err = self._changes(other_cursor, repo=OTHER_REPO)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._data(other_result)["events"], [])
        self.assertEqual(self._data(other_result)["next_cursor"], other_cursor)

        conn = connect(self.db)
        try:
            row = conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = ?",
                (REPO, 1),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["title"], "doctor replacement")


class OpenWorkFilterTests(ChangeCursorSupport, unittest.TestCase):
    def _changes_open(self, since: str) -> tuple[int, dict, str]:
        out = io.StringIO()
        err = io.StringIO()
        argv = [
            "changes",
            "--since",
            since,
            "--open",
            "--repo",
            REPO,
            "--db",
            str(self.db),
            "--format",
            "json",
        ]
        with redirect_stdout(out), redirect_stderr(err):
            try:
                from zaxbygraph.cli import main

                code = main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 2
        text = out.getvalue()
        return code, json.loads(text) if text.strip() else {}, err.getvalue()

    def test_changes_open_filter_uses_real_pr_payload(self) -> None:
        """The proposed feed selector must exclude closed work, including PRs."""
        source = NumberedSource()
        source.add_issue(issue(1, title="open issue", updated_at=ts(10)))
        source.add_issue(issue(2, title="closed issue", state="closed", updated_at=ts(20)))
        source.add_pr(
            issue(3, title="open pull", kind="pr", updated_at=ts(30)),
            fixture_pull(3),
            files=[],
        )
        conn = connect(self.db)
        try:
            init_schema(conn)
            sync_repo(conn, source, REPO)
        finally:
            conn.close()
        cursor = self._head()

        for number in (1, 2, 3):
            source.issues[number]["title"] = f"changed {number}"
            source.issues[number]["updated_at"] = ts(100 + number)
        self._sync_numbers(source, 1, 2, 3)

        code, result, err = self._changes_open(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(result)["events"]
        self.assertEqual({event["number"] for event in events}, {1, 3})
        self.assertNotIn(2, {event["number"] for event in events})

    def test_changes_open_delivers_open_to_closed_transition(self) -> None:
        """Open work that closes is still a relevant open-filter transition."""
        source = NumberedSource()
        source.add_issue(issue(1, title="open issue", updated_at=ts(10)))
        conn = connect(self.db)
        try:
            init_schema(conn)
            sync_repo(conn, source, REPO)
        finally:
            conn.close()
        cursor = self._head()

        source.issues[1]["state"] = "closed"
        source.issues[1]["closed_at"] = ts(101)
        source.issues[1]["updated_at"] = ts(100)
        self._sync_numbers(source, 1)

        code, result, err = self._changes_open(cursor)
        self.assertEqual(code, 0, err)
        events = self._data(result)["events"]
        self.assertEqual([event["number"] for event in events], [1])
        self._assert_compact_event(events[0])
