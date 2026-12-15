"""Temporal replay regressions for independently reported feedback."""

import tempfile
import unittest
from pathlib import Path

from fixtures import REPO
from test_eval_time_visible import (
    _build_store, FIX_PR, LATE_PR, MID_COMMENT_ID, MID_PATH, TARGET_ISSUE,
)
from zaxbygraph import derive, evaluate
from zaxbygraph.db import connect, init_schema


class TemporalFeedbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = connect(Path(self.tmp.name) / "test.db")
        init_schema(self.conn)
        _build_store(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_visible_closing_declaration_not_reported_held_out(self):
        self.conn.execute(
            "UPDATE items SET created_at = ? WHERE repo = ? AND number = ?",
            ("2027-01-05T00:00:00Z", REPO, LATE_PR),
        )
        self.conn.execute(
            "UPDATE edges SET evidence = 'closingIssuesReferences' WHERE repo = ?"
            " AND src_id = ? AND rel = 'closes'",
            (REPO, str(LATE_PR)),
        )
        cutoff = "2027-01-06T00:00:00Z"
        cases = [{"case_id": "21", "pr": FIX_PR, "targets": [TARGET_ISSUE],
                  "exclude_pr": FIX_PR, "item_cutoff": cutoff,
                  "comment_cutoff": cutoff}]
        adapters = {name: [] for name in ("triage", "similar", "localize", "bundle")}
        visibility = evaluate._visibility_diagnostics(
            self.conn, REPO, cases, mode="triage", result={}, adapters=adapters, fix_cases=[],
        )
        held = visibility["held_out_identities"]
        self.assertNotIn(f"{LATE_PR}:{TARGET_ISSUE}:closes", {
            str(row["id"]) for row in held if row["kind"] == "closing_link"
        })
        evaluate.prepare_snapshot(self.conn, REPO, cutoff, exclude_pr=FIX_PR)
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM edges WHERE repo = ? AND src_id = ? AND dst_id = ?"
            " AND rel = 'closes' AND source = 'closing_ref'",
            (REPO, str(LATE_PR), str(TARGET_ISSUE)),
        ).fetchone())

    def test_retained_keyword_is_not_reported_as_held_out(self):
        self.conn.execute(
            "UPDATE items SET created_at = ?, updated_at = ?, merged_at = NULL,"
            " state = 'open', body = ? WHERE repo = ? AND number = ?",
            ("2027-01-05T00:00:00Z", "2027-01-05T00:00:00Z",
             f"Fixes #{TARGET_ISSUE}", REPO, LATE_PR),
        )
        self.conn.execute(
            "UPDATE edges SET rel = 'closes_keyword', source = 'keyword',"
            " evidence = 'body@0' WHERE repo = ? AND src_id = ? AND rel = 'closes'",
            (REPO, str(LATE_PR)),
        )
        self.conn.commit()
        prepared = evaluate.prepare_snapshot(
            self.conn, REPO, "2027-01-06T00:00:00Z", exclude_pr=FIX_PR, reopen=True,
        )
        try:
            self.assertIsNotNone(prepared.execute(
                "SELECT 1 FROM edges WHERE repo = ? AND src_id = ? AND dst_id = ?"
                " AND rel = 'closes_keyword' AND source = 'keyword'",
                (REPO, str(LATE_PR), str(TARGET_ISSUE)),
            ).fetchone())
        finally:
            evaluate.drop_snapshot(prepared)
            self.conn.commit()
        try:
            result = evaluate.run_eval(self.conn, REPO, "triage")
        except evaluate.NoGroundTruthError as exc:
            result = exc.payload
        case = next(entry for entry in result["per_fix_pr"] if entry["pr"] == FIX_PR)
        self.assertIn(
            (str(LATE_PR), str(TARGET_ISSUE), "closes_keyword", "keyword"),
            case["retained_closing_links"],
        )
        held = result["visibility"]["held_out_identities"]
        self.assertNotIn(f"{LATE_PR}:{TARGET_ISSUE}:closes_keyword", {
            str(row["id"]) for row in held if row["pr"] == FIX_PR and row["kind"] == "closing_link"
        })

    def test_malformed_discussion_timestamps_never_enter_snapshot(self):
        self.conn.execute("UPDATE comments SET created_at = '!' WHERE repo = ? AND github_id = ?",
                          (REPO, MID_COMMENT_ID))
        self.conn.execute(
            "INSERT INTO reviews (id, repo, number, submitted_at, body, raw_json)"
            " VALUES (?, ?, ?, '!', 'undated review', '{}')",
            (888001, REPO, TARGET_ISSUE),
        )
        evaluate.prepare_snapshot(self.conn, REPO, "2027-01-06T00:00:00Z")
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM comments WHERE repo = ? AND github_id = ?", (REPO, MID_COMMENT_ID)
        ).fetchone())
        self.assertIsNone(self.conn.execute("SELECT 1 FROM reviews WHERE id = 888001").fetchone())

    def test_localize_excludes_unparseable_origin_timestamp(self):
        self.conn.execute("UPDATE comments SET created_at = '!' WHERE repo = ? AND github_id = ?",
                          (REPO, MID_COMMENT_ID))
        paths = set()
        derive.localize_files(
            self.conn, REPO, TARGET_ISSUE, cutoff="2027-01-05T00:00:00Z",
            comment_cutoff="2027-01-06T00:00:00Z", _target_paths=paths,
        )
        self.assertNotIn(MID_PATH, paths)
