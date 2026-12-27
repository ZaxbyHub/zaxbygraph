"""Acceptance checks for unresolved GitHub blockers (#205)."""
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from tests import test_triage_bundle as fixtures
from zaxbygraph.db import connect, init_schema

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

def _set_count(conn, value):
    conn.execute("UPDATE items SET dependencies_blocked_by = ? "
                 "WHERE repo = ? AND number = 502", (value, fixtures.REPO))

def _remove_local_edge(conn):
    conn.execute("DELETE FROM edges WHERE repo = ? AND src_type = 'item' "
                 "AND src_id = '502' AND rel = 'blocked_by'",
                 (fixtures.REPO,))

def _edge(conn, src, dst):
    fixtures._insert_edge(conn, fixtures.REPO, src, "blocked_by", dst)

def _triage(path):
    result = fixtures._cli_json(
        "triage", "--db", str(path), "--repo", fixtures.REPO,
        "--format", "json", "--include-gated",
    )
    assert result["ok"], result
    return next(row for row in result["data"]["rows"] if row["number"] == 502)

def _bundle_members(path):
    result = fixtures._cli_json(
        "bundle", "--db", str(path), "--repo", fixtures.REPO,
        "--format", "json", "--pool", "501,502", "--size", "2-2",
    )
    assert result["ok"], result
    return [{member["number"] for member in bundle["members"]}
            for bundle in result["data"]["bundles"]]

def _assert_held(path):
    row = _triage(path)
    assert "blocked" in row["gates"], row
    assert not row["ranked"], row
    assert all(502 not in members for members in _bundle_members(path))

def test_blocked_by_other_repo():
    with _store() as (conn, path):
        _remove_local_edge(conn)
        _edge(conn, 502, "outside/project#501")
        _set_count(conn, 1)
        conn.commit()
        _assert_held(path)

def test_unresolved_local_blocker():
    with _store() as (conn, path):
        _remove_local_edge(conn)
        _edge(conn, 502, 999999)
        _set_count(conn, 1)
        conn.commit()
        _assert_held(path)

def test_missing_edge_with_unrelated_dependency():
    with _store() as (conn, path):
        _remove_local_edge(conn)
        _edge(conn, 503, 501)
        _set_count(conn, 1)
        conn.commit()
        _assert_held(path)

def test_in_pool_blocker_does_not_relax_unresolved_blocker():
    with _store() as (conn, path):
        # 502 already depends on open 501; the second blocker is foreign.
        _edge(conn, 502, "outside/project#42")
        _set_count(conn, 2)
        conn.commit()
        _assert_held(path)

def test_closed_local_blocker_control():
    with _store() as (conn, path):
        _remove_local_edge(conn)
        conn.execute("UPDATE items SET state = 'closed' "
                     "WHERE repo = ? AND number = 503", (fixtures.REPO,))
        _edge(conn, 502, 503)
        _set_count(conn, 1)  # stale open count, contradicted by local state
        conn.commit()
        row = _triage(path)
        assert "blocked" not in row["gates"], row
        assert row["ranked"], row
        assert {501, 502} in _bundle_members(path)

def load_tests(loader, tests, pattern):
    for test in (test_blocked_by_other_repo, test_unresolved_local_blocker,
                 test_missing_edge_with_unrelated_dependency,
                 test_in_pool_blocker_does_not_relax_unresolved_blocker,
                 test_closed_local_blocker_control):
        tests.addTest(unittest.FunctionTestCase(test))
    return tests
