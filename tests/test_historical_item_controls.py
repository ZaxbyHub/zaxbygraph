"""Acceptance controls for historical item filtering and state, issues #217/#218."""
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fixtures import FakeGitHubSource, REPO, comment, issue, pull, review
from zaxbygraph import query
from zaxbygraph.cli import main as cli_main
from zaxbygraph.db import init_schema
from zaxbygraph.query import item_as_of, item_history
from zaxbygraph.store import ingest_item


START = "2026-01-01T12:00:00Z"
EDIT = "2026-01-01T12:00:30Z"
END = "2026-01-01T12:01:40Z"
AT = datetime(2026, 1, 1, 12, 0, 10, tzinfo=timezone.utc)
AFTER_END = datetime(2026, 1, 1, 12, 1, 40, tzinfo=timezone.utc)


def _new_store(number=1):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_schema(conn)
    source = FakeGitHubSource()
    raw = issue(number, kind="pr", created_at=START, updated_at=START)
    source.add_pr(raw, pull(number))
    return conn, source


def _ingest(conn, source, observed_at, *, number=1, issue_comments=(), review_comments=(), reviews=()):
    source.issues[number]["updated_at"] = observed_at
    with patch("zaxbygraph.store.utcnow", return_value=observed_at):
        ingest_item(
            conn, REPO, source.issues[number], pull_raw=source.pulls[number],
            issue_comments=list(issue_comments), review_comments=list(review_comments),
            reviews=list(reviews), files=[], include_patches=False,
            children_complete={
                "issue_comments": True, "review_comments": True, "reviews": True,
            },
        )
    conn.commit()


def _history_store():
    conn, source = _new_store()
    _ingest(
        conn, source, START,
        issue_comments=[
            comment(101, "BOT_COMMENT_V1", "robot[bot]", START),
            comment(102, "NULL_AUTHOR_LIVE", None, START),
            comment(201, "DELETED_COMMENT_V1", "former", START),
            comment(202, "OUTSIDE_WINDOW_COMMENT", "former", "2026-01-01T12:00:20Z"),
        ],
        reviews=[
            dict(review(301, "COMMENTED", "BOT_REVIEW_V1", "robot[bot]"), submitted_at=START),
            dict(review(401, "COMMENTED", "DELETED_REVIEW_SECRET", "former"), submitted_at=START),
        ],
    )
    _ingest(
        conn, source, EDIT,
        issue_comments=[
            comment(101, "BOT_COMMENT_V2", "robot[bot]", START),
            comment(102, "NULL_AUTHOR_LIVE", None, START),
            comment(201, "DELETED_COMMENT_V2", "former", START),
        ],
        reviews=[dict(review(301, "COMMENTED", "BOT_REVIEW_V2", "robot[bot]"), submitted_at=START)],
    )
    _ingest(
        conn, source, END,
        issue_comments=[
            comment(101, "BOT_COMMENT_V3", "robot[bot]", START),
            comment(102, "NULL_AUTHOR_LIVE", None, START),
        ],
        reviews=[dict(review(301, "COMMENTED", "BOT_REVIEW_V3", "robot[bot]"), submitted_at=START)],
    )
    return conn, source


def _set_current_state(conn, *, state, closed_at=None, state_reason=None,
                       merged_at=None, merged_by=None, merge_commit=None):
    conn.execute(
        "UPDATE items SET state = ?, closed_at = ?, state_reason = ?, "
        "merged_at = ?, merged_by = ?, merge_commit = ? "
        "WHERE repo = ? AND number = 1",
        (state, closed_at, state_reason, merged_at, merged_by, merge_commit, REPO),
    )
    conn.commit()


class HistoricalItemControlsTests(unittest.TestCase):
    def test_later_merge_preserves_a_recorded_close_through_the_cutoff(self):
        for closed_at in ("2026-01-01T12:00:05Z", "2026-01-01T07:00:10-05:00"):
            with self.subTest(closed_at=closed_at):
                conn, source = _new_store()
                self.addCleanup(conn.close)
                # The listing and pull details can describe different instants.
                source.issues[1].update(
                    state="closed", closed_at=closed_at, state_reason="completed",
                )
                source.pulls[1].update(
                    merged=True, merged_at=END, merged_by={"login": "octocat"},
                    merge_commit_sha="0123456789abcdef",
                )
                _ingest(conn, source, END)
                data = item_as_of(conn, 1, AT, repo=REPO)
                self.assertEqual(data["state"], "closed")
                self.assertEqual(data["closed_at"], closed_at)
                self.assertEqual(data["state_reason"], "completed")
                self.assertIsNone(data["merged_at"])
                self.assertIsNone(data["merged_by"])
                self.assertIsNone(data["merge_commit"])
                current = item_as_of(conn, 1, AFTER_END, repo=REPO)
                self.assertEqual(current["merged_at"], END)
                self.assertEqual(current["merged_by"], "octocat")
                self.assertEqual(current["merge_commit"], "0123456789abcdef")

    def test_later_closure_does_not_erase_a_known_merge(self):
        conn, source = _new_store()
        self.addCleanup(conn.close)
        _ingest(conn, source, START)
        # Defensive control for inconsistent dates in an older stored row.
        _set_current_state(
            conn, state="closed", closed_at=END, state_reason="completed",
            merged_at=START, merged_by="octocat", merge_commit="0123456789abcdef",
        )
        data = item_as_of(conn, 1, AT, repo=REPO)
        self.assertEqual(data["state"], "closed")
        self.assertIsNone(data["closed_at"])
        self.assertIsNone(data["state_reason"])
        self.assertEqual(data["merged_at"], START)
        self.assertEqual(data["merged_by"], "octocat")
        self.assertEqual(data["merge_commit"], "0123456789abcdef")

    def test_later_closure_does_not_assume_invalid_merge_time_is_absent(self):
        conn, source = _new_store()
        self.addCleanup(conn.close)
        _ingest(conn, source, START)
        _set_current_state(
            conn, state="closed", closed_at=END, state_reason="completed",
            merged_at="invalid merge date", merged_by="octocat",
            merge_commit="0123456789abcdef",
        )

        data = item_as_of(conn, 1, AT, repo=REPO)

        self.assertEqual(data["state"], "closed")
        self.assertIsNone(data["closed_at"])
        self.assertIsNone(data["state_reason"])
        self.assertEqual(data["merged_at"], "invalid merge date")
        self.assertEqual(data["merged_by"], "octocat")
        self.assertEqual(data["merge_commit"], "0123456789abcdef")

    def test_later_merge_preserves_a_recorded_invalid_closure_time(self):
        conn, source = _new_store()
        self.addCleanup(conn.close)
        _ingest(conn, source, START)
        _set_current_state(
            conn, state="closed", closed_at="invalid closure date",
            state_reason="completed", merged_at=END, merged_by="octocat",
            merge_commit="0123456789abcdef",
        )

        data = item_as_of(conn, 1, AT, repo=REPO)

        self.assertEqual(data["state"], "closed")
        self.assertEqual(data["closed_at"], "invalid closure date")
        self.assertEqual(data["state_reason"], "completed")
        self.assertIsNone(data["merged_at"])
        self.assertIsNone(data["merged_by"])
        self.assertIsNone(data["merge_commit"])

    def test_merge_at_exact_offset_boundary_keeps_metadata(self):
        conn, source = _new_store()
        self.addCleanup(conn.close)
        _ingest(conn, source, START)
        same_instant = "2026-01-01T07:00:10-05:00"
        _set_current_state(
            conn, state="closed", closed_at=same_instant, state_reason="completed",
            merged_at=same_instant, merged_by="octocat", merge_commit="0123456789abcdef",
        )
        data = item_as_of(conn, 1, AT, repo=REPO)
        self.assertEqual(data["state"], "closed")
        self.assertEqual(data["state_reason"], "completed")
        self.assertEqual(data["closed_at"], same_instant)
        self.assertEqual(data["merged_at"], same_instant)
        self.assertEqual(data["merged_by"], "octocat")
        self.assertEqual(data["merge_commit"], "0123456789abcdef")

    def test_concurrent_sync_cannot_mix_bot_revisions_with_visible_children(self):
        during_edit = datetime(2026, 1, 1, 12, 1, tzinfo=timezone.utc)
        for read, args in ((item_history, ()), (item_as_of, (during_edit,))):
            with self.subTest(read=read.__name__), tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / "history.db"
                with closing(sqlite3.connect(db)) as writer, closing(sqlite3.connect(db)) as reader:
                    writer.row_factory = reader.row_factory = sqlite3.Row
                    self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
                    init_schema(writer)
                    source = FakeGitHubSource()
                    source.add_pr(issue(1, kind="pr", created_at=START, updated_at=START), pull(1))
                    _ingest(writer, source, START, issue_comments=[comment(101, "VISIBLE", "sam", START)])
                    revision_rows = query._revision_rows

                    def sync_between_reads(*params):
                        # Commit two edits after the reader selects the visible
                        # children. The first bot edit is now a past version.
                        for stamp, text in ((EDIT, "BOT_REVISION"), (END, "BOT_LIVE")):
                            row = comment(101, text, "sam", START)
                            row["user"]["type"] = "Bot"
                            row["updated_at"] = stamp
                            _ingest(writer, source, stamp, issue_comments=[row])
                        return revision_rows(*params)

                    with patch.object(query, "_revision_rows", side_effect=sync_between_reads) as fetch:
                        data = read(reader, 1, *args, repo=REPO, exclude_bots=True)
                    fetch.assert_called_once()
                    self.assertFalse(reader.in_transaction)
                    self.assertIn("BOT_REVISION", json.dumps(item_history(reader, 1, repo=REPO)))
                    self.assertEqual(item_history(reader, 1, repo=REPO, exclude_bots=True)["comments"], [])
                    self.assertNotIn("BOT_REVISION", json.dumps(data))
                    self.assertEqual(data["comments"][0]["body"], "VISIBLE")

    def test_history_reads_preserve_caller_transaction_and_release_own_on_error(self):
        conn, source = _new_store()
        self.addCleanup(conn.close)
        _ingest(conn, source, START)
        for read, args in ((item_history, ()), (item_as_of, (AT,))):
            with self.subTest(read=read.__name__):
                conn.execute("UPDATE items SET title = 'pending'")
                self.assertTrue(conn.in_transaction)
                read(conn, 1, *args, repo=REPO, exclude_bots=True)
                self.assertTrue(conn.in_transaction)
                conn.rollback()
                self.assertNotEqual(conn.execute("SELECT title FROM items").fetchone()[0], "pending")
                with patch.object(query, "_revision_rows", side_effect=sqlite3.OperationalError("read")):
                    with self.assertRaisesRegex(sqlite3.OperationalError, "read"):
                        read(conn, 1, *args, repo=REPO, exclude_bots=True)
                self.assertFalse(conn.in_transaction)

    def test_pc1_mixed_offset_exact_close_boundary_preserves_closed_state(self):
        conn, source = _new_store()
        self.addCleanup(conn.close)
        _ingest(conn, source, START)
        same_instant = "2026-01-01T07:00:10-05:00"
        _set_current_state(conn, state="closed", closed_at=same_instant, state_reason="completed")

        data = item_as_of(conn, 1, AT, repo=REPO)

        self.assertEqual(data["state"], "closed")
        self.assertEqual(data["closed_at"], same_instant)
        self.assertEqual(data["state_reason"], "completed")

    def test_pc2_deleted_omission_counts_distinct_missing_histories(self):
        conn, source = _history_store()
        self.addCleanup(conn.close)
        unfiltered = item_history(conn, 1, repo=REPO)
        versions = [r for r in unfiltered["revisions"]
                    if r["entity"] == "comment" and r["entity_id"] == 201]
        self.assertEqual(len(versions), 2, "fixture must have two versions of one deleted comment")

        history = item_history(conn, 1, repo=REPO, exclude_bots=True)
        snapshot = item_as_of(conn, 1, AT, repo=REPO, exclude_bots=True)
        history_text = json.dumps(history, sort_keys=True)
        snapshot_text = json.dumps(snapshot, sort_keys=True)
        self.assertEqual(history["deleted_histories_omitted"], 3)
        self.assertEqual(snapshot["deleted_histories_omitted"], 2)
        self.assertEqual(history["bots_omitted"], 2)
        self.assertEqual(snapshot["bots_omitted"], 2)
        for marker in (
            "BOT_COMMENT_V1", "BOT_COMMENT_V2", "BOT_COMMENT_V3",
            "BOT_REVIEW_V1", "BOT_REVIEW_V2", "BOT_REVIEW_V3",
            "DELETED_COMMENT_V1", "DELETED_COMMENT_V2", "DELETED_REVIEW_SECRET",
            "OUTSIDE_WINDOW_COMMENT",
        ):
            self.assertNotIn(marker, history_text)
            self.assertNotIn(marker, snapshot_text)

        null_author = next(r for r in snapshot["comments"] if r["github_id"] == 102)
        self.assertIsNone(null_author["author"])
        self.assertEqual(null_author["body"], "NULL_AUTHOR_LIVE")
        absent = {(r["entity"], r["entity_id"]) for r in snapshot["absent_entities"]}
        self.assertIn(("comment", 202), absent)

        after_tombstones = item_as_of(conn, 1, AFTER_END, repo=REPO, exclude_bots=True)
        self.assertEqual(after_tombstones["deleted_histories_omitted"], 0)
        missing = {(r["entity"], r["entity_id"]) for r in after_tombstones["absent_entities"]}
        self.assertIn(("review", 401), missing)
        self.assertNotIn(("review", 301), missing)
        self.assertNotIn(("comment", 101), missing)

    def test_pc3_reopen_with_erased_close_date_is_disclosed(self):
        conn, source = _new_store()
        self.addCleanup(conn.close)
        _ingest(conn, source, START)
        _set_current_state(conn, state="open")

        data = item_as_of(conn, 1, AT, repo=REPO)
        basis = json.dumps(data["as_of_basis"], sort_keys=True).lower()
        self.assertEqual(data["state"], "open")
        self.assertIsNone(data["closed_at"])
        self.assertIn("closed_at", basis)
        self.assertIn("reopen", basis)

    def test_pc4_later_merge_clears_actor_and_commit_metadata(self):
        conn, source = _new_store()
        self.addCleanup(conn.close)
        _ingest(conn, source, START)
        _set_current_state(
            conn, state="closed", closed_at=END, state_reason="completed",
            merged_at=END, merged_by="octocat", merge_commit="0123456789abcdef",
        )

        data = item_as_of(conn, 1, AT, repo=REPO)
        self.assertEqual(data["state"], "open")
        self.assertIsNone(data["closed_at"])
        self.assertIsNone(data["state_reason"])
        self.assertIsNone(data["merged_at"])
        self.assertIsNone(data["merged_by"])
        self.assertIsNone(data["merge_commit"])

    def test_pc5_pre_v8_as_of_applies_dated_state_without_fabricating_history(self):
        conn, source = _new_store()
        self.addCleanup(conn.close)
        _ingest(conn, source, START)
        _set_current_state(conn, state="closed", closed_at=END, state_reason="completed")
        conn.execute("PRAGMA user_version = 7")
        conn.commit()

        snapshot = item_as_of(conn, 1, AT, repo=REPO)
        history = item_history(conn, 1, repo=REPO)
        self.assertEqual(snapshot["state"], "open")
        self.assertIn("schema v8", snapshot["history_note"])
        self.assertEqual(snapshot["title_version"]["version_source"], "live")
        self.assertEqual(snapshot["body_version"]["version_source"], "live")
        self.assertNotIn("revisions", snapshot)
        self.assertEqual(history["revisions"], [])
        self.assertIn("schema v8", history["history_note"])

    def test_live_null_author_child_is_kept_by_no_bots(self):
        conn, source = _history_store()
        self.addCleanup(conn.close)
        snapshot = item_as_of(conn, 1, AT, repo=REPO, exclude_bots=True)
        row = next(r for r in snapshot["comments"] if r["github_id"] == 102)
        self.assertIsNone(row["author"])
        self.assertEqual(row["body"], "NULL_AUTHOR_LIVE")
        self.assertEqual(snapshot["bots_omitted"], 2)

    def test_kind_colliding_comment_ids_keep_deleted_history_separate(self):
        conn, source = _new_store()
        self.addCleanup(conn.close)
        _ingest(conn, source, START,
                issue_comments=[comment(501, "DELETED_ISSUE_KIND_SECRET", "former", START)])
        _ingest(conn, source, END,
                review_comments=[comment(501, "LIVE_INLINE_KIND_TEXT", "alice", START)])

        snapshot = item_as_of(conn, 1, AT, repo=REPO, exclude_bots=True)
        history = item_history(conn, 1, repo=REPO, exclude_bots=True)
        self.assertEqual(snapshot["deleted_histories_omitted"], 1)
        self.assertEqual(history["deleted_histories_omitted"], 1)
        self.assertEqual(snapshot["bots_omitted"], 0)
        self.assertNotIn("DELETED_ISSUE_KIND_SECRET", json.dumps(snapshot, sort_keys=True))
        self.assertNotIn("DELETED_ISSUE_KIND_SECRET", json.dumps(history, sort_keys=True))
        live = [r for r in snapshot["comments"]
                if r["github_id"] == 501 and r["body"] == "LIVE_INLINE_KIND_TEXT"]
        self.assertEqual(len(live), 1)

    def test_single_and_batch_cli_json_use_historical_readers(self):
        conn, source = _history_store()
        self.addCleanup(conn.close)

        def invoke(argv):
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = cli_main(argv)
            return code, stdout.getvalue(), stderr.getvalue()

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "history.sqlite"
            disk = sqlite3.connect(str(db_path))
            try:
                conn.backup(disk)
            finally:
                disk.close()
            common = ["--no-bots", "--db", str(db_path), "--repo", REPO, "--format", "json"]
            single_code, single_out, single_err = invoke(
                ["item", "1", "--as-of", AT.isoformat(), *common]
            )
            batch_code, batch_out, batch_err = invoke(
                ["item", "1", "999", "--history", *common]
            )

        self.assertEqual(single_code, 0, single_err)
        self.assertEqual(batch_code, 0, batch_err)
        single = json.loads(single_out)["data"]
        batch = json.loads(batch_out)["data"]
        self.assertEqual(single["number"], 1)
        self.assertEqual(single["deleted_histories_omitted"], 2)
        self.assertEqual(single["bots_omitted"], 2)
        self.assertEqual([r["number"] for r in batch], [1, 999])
        self.assertEqual(batch[0]["deleted_histories_omitted"], 3)
        self.assertEqual(batch[0]["bots_omitted"], 2)


if __name__ == "__main__":
    unittest.main()
