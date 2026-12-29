from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from fixtures import REPO, FakeGitHubSource, issue, pull, review, sync_repo
from zaxbygraph.cli import main
from zaxbygraph.db import connect, init_schema
from zaxbygraph.store import insert_edge


def _open_pr_row(db_path: Path) -> dict:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = main([
            "open", "--kind", "pr", "--repo", REPO,
            "--db", str(db_path), "--format", "json",
        ])
    assert code == 0, stderr.getvalue()
    rows = json.loads(stdout.getvalue())["data"]
    return next(row for row in rows if row["number"] == 901)


def _build_open_pr_store(db_path: Path) -> None:
    conn = connect(db_path)
    try:
        init_schema(conn)
        source = FakeGitHubSource()
        source.add_issue(issue(902, title="keyword closing target"))
        source.add_issue(issue(903, title="reported closing target"))
        pr = issue(
            901,
            kind="pr",
            title="draft with close and review history",
            body="Fixes #902",
            created_at="2026-01-01T10:00:00Z",
            updated_at="2026-01-01T12:00:00Z",
        )
        pull_raw = pull(901)
        pull_raw["draft"] = True
        source.add_pr(pr, pull_raw)

        older_bob = review(900, "CHANGES_REQUESTED", author="bob")
        older_bob["submitted_at"] = "2026-01-02T10:00:00Z"
        newer_bob = review(1, "APPROVED", author="bob")
        newer_bob["submitted_at"] = "2026-01-03T10:00:00Z"
        carol = review(2, "COMMENTED", author="carol")
        carol["submitted_at"] = "2026-01-02T12:00:00Z"
        source.reviews[901] = [older_bob, newer_bob, carol]

        sync_repo(conn, source, REPO)
        insert_edge(
            conn,
            REPO,
            (
                "item", "901", "closes", "item", "903",
                "timeline closed event", "timeline",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_fields() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "history.db"
        _build_open_pr_store(db_path)
        row = _open_pr_row(db_path)

        missing = sorted({"closes", "draft", "latest_reviews"} - row.keys())
        assert not missing, f"missing fields: {missing}"

        assert row["draft"] is True
        assert "created_at" in row
        assert "closes_keyword" in row
        reported_closes = json.dumps(row["closes"], ensure_ascii=False)
        keyword_closes = json.dumps(row["closes_keyword"], ensure_ascii=False)
        assert "903" in reported_closes, reported_closes
        assert "902" not in reported_closes, reported_closes
        assert "902" in keyword_closes, keyword_closes
        assert "903" not in keyword_closes, keyword_closes


def test_latest_review() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "history.db"
        _build_open_pr_store(db_path)
        row = _open_pr_row(db_path)

        assert "latest_reviews" in row, "missing field: latest_reviews"
        latest = row["latest_reviews"]
        assert isinstance(latest, (dict, list)), (
            f"unexpected latest_reviews: {latest!r}"
        )
        assert len(latest) == 2, f"expected one latest review per reviewer: {latest!r}"
        rendered = json.dumps(latest, ensure_ascii=False)
        assert "bob" in rendered
        assert "carol" in rendered
        assert "APPROVED" in rendered
        assert "2026-01-03T10:00:00Z" in rendered
        assert "CHANGES_REQUESTED" not in rendered
        assert "2026-01-02T10:00:00Z" not in rendered


_CHECKS = (test_fields, test_latest_review)


def load_tests(loader, standard_tests, pattern):
    """Expose the pytest acceptance functions to stdlib unittest discovery."""
    suite = unittest.TestSuite(standard_tests)
    for check in _CHECKS:
        suite.addTest(unittest.FunctionTestCase(check))
    return suite
