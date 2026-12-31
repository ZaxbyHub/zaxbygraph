"""Bot filtering of historical text, issue #218."""
import json
import sqlite3
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from fixtures import FakeGitHubSource, REPO, comment, issue, pull, review
from zaxbygraph.db import init_schema
from zaxbygraph.query import item_as_of, item_history
from zaxbygraph.store import ingest_item

START = "2026-01-01T12:00:00Z"
END = "2026-01-01T12:01:40Z"
AT = datetime(2026, 1, 1, 12, 0, 10, tzinfo=timezone.utc)

def build(deleted=False):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_schema(conn)
    src = FakeGitHubSource()
    raw = issue(1, kind="pr", created_at=START, updated_at=START)
    src.add_pr(raw, pull(1))
    comments = [comment(101, "BOT_COMMENT_OLD", "robot[bot]", START),
                comment(102, "HUMAN_COMMENT_OLD", "alice", START)]
    reviews = [dict(review(201, "COMMENTED", "BOT_REVIEW_OLD", "robot[bot]"), submitted_at=START),
               dict(review(202, "COMMENTED", "HUMAN_REVIEW_OLD", "alice"), submitted_at=START)]
    if deleted:
        comments = [comment(103, "DELETED_COMMENT_SECRET", "former", START)]
        reviews = [dict(review(203, "COMMENTED", "DELETED_REVIEW_SECRET", "former"), submitted_at=START)]
    def ingest(cs, rs):
        ingest_item(conn, REPO, src.issues[1], pull_raw=src.pulls[1],
                    issue_comments=cs, review_comments=[], reviews=rs, files=[],
                    include_patches=False, children_complete={"issue_comments": True, "reviews": True})
        conn.commit()
    with patch("zaxbygraph.store.utcnow", return_value=END):
        ingest(comments, reviews)
        src.issues[1]["updated_at"] = END
        if deleted:
            ingest([], [])
        else:
            ingest([dict(c, body=c["body"].replace("_OLD", "_NEW"), updated_at=END)
                    for c in comments],
                   [dict(r, body=r["body"].replace("_OLD", "_NEW")) for r in reviews])
    return conn

def render(data):
    return json.dumps(data, sort_keys=True)

def test_snapshot_text():
    conn = build()
    try:
        data = item_as_of(conn, 1, AT, repo=REPO, exclude_bots=True)
        text = render(data)
        assert "BOT_COMMENT_OLD" not in text, "bot text is returned"
        assert "BOT_REVIEW_OLD" not in text, "bot review text is returned"
        assert "HUMAN_COMMENT_OLD" in text
        assert "HUMAN_REVIEW_OLD" in text
    finally:
        conn.close()

def test_history_text():
    conn = build()
    try:
        data = item_history(conn, 1, repo=REPO, exclude_bots=True)
        text = render(data["revisions"])
        assert "BOT_COMMENT_OLD" not in text, "bot text is returned in revisions"
        assert "BOT_REVIEW_OLD" not in text
        assert "HUMAN_COMMENT_OLD" in text
        assert "HUMAN_REVIEW_OLD" in text
    finally:
        conn.close()

def omission_counts(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if "omitted" in key.lower() and isinstance(child, int) and not isinstance(child, bool):
                yield child
            yield from omission_counts(child)
    elif isinstance(value, list):
        for child in value:
            yield from omission_counts(child)

def test_deleted_comment():
    conn = build(deleted=True)
    try:
        for data in (item_as_of(conn, 1, AT, repo=REPO, exclude_bots=True),
                     item_history(conn, 1, repo=REPO, exclude_bots=True)):
            text = render(data)
            assert "DELETED_COMMENT_SECRET" not in text, "text of a deleted comment is returned"
            assert "DELETED_REVIEW_SECRET" not in text, "text of a deleted review is returned"
            assert 2 in omission_counts(data), "the two unknown-author histories must be counted"
    finally:
        conn.close()

def test_unfiltered_history_and_snapshot():
    for deleted in (False, True):
        conn = build(deleted=deleted)
        try:
            history = render(item_history(conn, 1, repo=REPO))
            snapshot = render(item_as_of(conn, 1, AT, repo=REPO))
            expected = (("DELETED_COMMENT_SECRET", "DELETED_REVIEW_SECRET") if deleted else
                        ("BOT_COMMENT_OLD", "HUMAN_COMMENT_OLD", "BOT_REVIEW_OLD", "HUMAN_REVIEW_OLD"))
            for marker in expected:
                assert marker in history
                assert marker in snapshot
        finally:
            conn.close()

def load_tests(loader, tests, pattern):
    for func in (test_snapshot_text, test_history_text, test_deleted_comment,
                 test_unfiltered_history_and_snapshot):
        tests.addTest(unittest.FunctionTestCase(func))
    return tests
