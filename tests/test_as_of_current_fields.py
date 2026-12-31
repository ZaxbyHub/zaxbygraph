"""Historical state and disclosure acceptance tests for issue #217."""
import json
import sqlite3
import unittest
from datetime import datetime, timezone
from fixtures import FakeGitHubSource, REPO, issue, pull
from zaxbygraph.db import init_schema
from zaxbygraph.query import item_as_of
from zaxbygraph.store import ingest_item

AT = datetime(2026, 1, 1, 12, 0, 10, tzinfo=timezone.utc)

def snapshot(closed_at, *, merged_at=None, pr=False):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_schema(conn)
    source = FakeGitHubSource()
    raw = issue(1, state="closed", kind="pr" if pr else "issue",
                created_at="2026-01-01T12:00:00Z", updated_at="2026-01-01T12:01:40Z")
    raw["closed_at"] = closed_at
    if pr:
        details = pull(1, merged=bool(merged_at))
        details["merged_at"] = merged_at
        source.add_pr(raw, details)
    else:
        source.add_issue(raw)
    try:
        ingest_item(conn, REPO, source.issues[1], pull_raw=source.pulls.get(1),
                    issue_comments=[], review_comments=[], reviews=[], files=[], include_patches=False)
        conn.commit()
        return item_as_of(conn, 1, AT, repo=REPO)
    finally:
        conn.close()

def test_later_close():
    data = snapshot("2026-01-01T12:01:40Z")
    assert data["state"] == "open", "state closed at 2026-01-01T12:00:10Z, but closed_at is 2026-01-01T12:01:40Z"
    assert data["closed_at"] is None
    pr = snapshot("2026-01-01T12:01:40Z", merged_at="2026-01-01T12:01:40Z", pr=True)
    assert pr["state"] == "open"
    assert pr["closed_at"] is None
    assert pr["merged_at"] is None

def test_earlier_close_control():
    data = snapshot("2026-01-01T12:00:05Z")
    assert data["state"] == "closed"
    assert data["closed_at"] == "2026-01-01T12:00:05Z"
    pr = snapshot("2026-01-01T12:00:05Z", merged_at="2026-01-01T12:00:05Z", pr=True)
    assert pr["state"] == "closed"
    assert pr["closed_at"] == "2026-01-01T12:00:05Z"
    assert pr["merged_at"] == "2026-01-01T12:00:05Z"

def test_later_merge_without_close():
    pr = snapshot(None, merged_at="2026-01-01T12:01:40Z", pr=True)
    assert pr["state"] == "open"
    assert pr["closed_at"] is None
    assert pr["merged_at"] is None

def test_current_fields_named():
    basis = json.dumps(snapshot("2026-01-01T12:01:40Z")["as_of_basis"]).lower()
    missing = [field for field in ("labels", "milestone", "state") if field not in basis]
    assert not missing, f"as_of_basis does not name {missing}"

def load_tests(loader, tests, pattern):
    for func in (test_later_close, test_earlier_close_control, test_later_merge_without_close, test_current_fields_named):
        tests.addTest(unittest.FunctionTestCase(func))
    return tests
