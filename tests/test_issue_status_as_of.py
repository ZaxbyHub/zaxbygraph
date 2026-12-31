from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from fixtures import REPO, FakeGitHubSource, issue, sync_repo
from zaxbygraph.cli import main
from zaxbygraph.db import connect, init_schema


_AS_OF = "2026-06-01T00:00:00Z"
_OLDER_STATUS_NAME = "Snapshot-only in progress"
_OLDER_STATUS_CATEGORY = "SNAPSHOT_IN_PROGRESS"


def _build_status_store(db_path: Path) -> None:
    conn = connect(db_path)
    try:
        init_schema(conn)
        source = FakeGitHubSource()
        older = issue(
            401,
            title="as-of status fixture",
            body="crash on submit",
            created_at="2026-05-01T00:00:00Z",
            updated_at="2026-05-02T00:00:00Z",
        )
        older["status"] = {
            "name": _OLDER_STATUS_NAME,
            "category": _OLDER_STATUS_CATEGORY,
        }
        source.add_issue(older)

        newer = issue(
            402,
            title="post-snapshot status fixture",
            body="crash on submit",
            created_at="2026-05-01T00:00:00Z",
            updated_at="2026-06-02T00:00:00Z",
        )
        newer["status"] = {"name": "Post-snapshot review", "category": "IN_REVIEW"}
        source.add_issue(newer)
        sync_repo(conn, source, REPO)
    finally:
        conn.close()


def _run_cli(db_path: Path, *args: str) -> dict:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = main([
            *args, "--repo", REPO, "--db", str(db_path), "--format", "json",
        ])
    assert code == 0, stderr.getvalue()
    return json.loads(stdout.getvalue())


def test_as_of_omits_undated_status_from_untouched_item() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "history.db"
        _build_status_store(db_path)

        triage_args = ("triage", "--include-gated", "--limit", "20", "--top-k", "20")
        current_rows = _run_cli(db_path, *triage_args)["data"]["rows"]
        current = next(row for row in current_rows if row["number"] == 401)
        assert current["issue_status"]["name"] == _OLDER_STATUS_NAME, current
        assert current["issue_status"]["category"] == _OLDER_STATUS_CATEGORY, current

        payload = _run_cli(db_path, *triage_args, "--as-of", _AS_OF)
        data = payload["data"]
        rows = data["rows"]
        assert any(row.get("number") == 401 for row in rows), (
            "fixture item was updated before --as-of and must remain in the answer"
        )

        rendered = json.dumps(payload, ensure_ascii=False).casefold()
        assert _OLDER_STATUS_NAME.casefold() not in rendered
        assert _OLDER_STATUS_CATEGORY.casefold() not in rendered


_CHECKS = (test_as_of_omits_undated_status_from_untouched_item,)


def load_tests(loader, standard_tests, pattern):
    """Expose the pytest acceptance functions to stdlib unittest discovery."""
    suite = unittest.TestSuite(standard_tests)
    for check in _CHECKS:
        suite.addTest(unittest.FunctionTestCase(check))
    return suite
