"""Acceptance checks for rename-aware overlap and bundle collisions (#204)."""
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from tests import test_triage_bundle as fixtures
from zaxbygraph.db import connect, init_schema
from zaxbygraph.query import pr_overlap

@contextmanager
def _store():
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "store.db"
        conn = connect(path)
        try:
            init_schema(conn)
            fixtures.BundlePayloadTests._build(conn)
            yield conn, path
        finally:
            conn.close()

def _bundle(path):
    result = fixtures._cli_json(
        "bundle", "--db", str(path), "--repo", fixtures.REPO,
        "--format", "json", "--pool", "501,502", "--size", "2-2",
    )
    assert result["ok"], result
    assert result["data"]["bundles"], result
    return result["data"]

def _rename(conn, previous):
    conn.execute(
        "UPDATE pr_files SET path = 'src/new.py', status = 'renamed',"
        " previous_path = ? WHERE repo = ? AND number = 520"
        " AND path = 'src/core.py'",
        (previous, fixtures.REPO),
    )
    conn.commit()

def test_old_path_is_shared():
    with _store() as (conn, _):
        _rename(conn, "src/core.py")
        result = pr_overlap(conn, [520, 510], repo=fixtures.REPO)
        assert result["pairs"][0]["shared"] == ["src/core.py"]
        assert "unknown_rename_origins" not in result

def test_bundle_collision():
    with _store() as (conn, path):
        _rename(conn, "src/core.py")
        data = _bundle(path)
        collisions = data["bundles"][0]["open_pr_collisions"]
        assert any(c["path"] == "src/core.py" and 520 in c["prs"]
                   for c in collisions), collisions
        assert "unknown_rename_origins" not in data

def test_unknown_rename_origin_is_disclosed_once_per_pr():
    with _store() as (conn, path):
        _rename(conn, None)
        overlap = pr_overlap(conn, [520, 510, 520], repo=fixtures.REPO)
        assert overlap["unknown_rename_origins"] == 1, overlap
        data = _bundle(path)
        assert data["unknown_rename_origins"] == 1, data

def test_legacy_schema_and_non_rename_nulls():
    # Before v15, renamed rows have no previous_path column at all.
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript("""
            CREATE TABLE items (repo TEXT, number INTEGER);
            CREATE TABLE pr_files (repo TEXT, number INTEGER, path TEXT, status TEXT);
            INSERT INTO items VALUES ('owner/repo', 1), ('owner/repo', 2);
            INSERT INTO pr_files VALUES
                ('owner/repo', 1, 'src/a.py', 'renamed'),
                ('owner/repo', 2, 'src/a.py', 'modified');
        """)
        result = pr_overlap(conn, [1, 2], repo="owner/repo")
        assert result["pairs"][0]["shared"] == ["src/a.py"]
        assert result["unknown_rename_origins"] == 1, result
    finally:
        conn.close()

def load_tests(loader, tests, pattern):
    for test in (test_old_path_is_shared, test_bundle_collision,
                 test_unknown_rename_origin_is_disclosed_once_per_pr,
                 test_legacy_schema_and_non_rename_nulls):
        tests.addTest(unittest.FunctionTestCase(test))
    return tests
