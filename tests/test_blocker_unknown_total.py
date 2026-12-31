"""Unknown dependency total with closed and explicitly unresolved blockers."""

import unittest

from tests import test_foreign_blocker_gate as fixture
from tests.test_blocker_coverage import _set_counts


def _closed_local(conn):
    fixture._remove_local_edge(conn)
    conn.execute(
        "UPDATE items SET state = 'closed' WHERE repo = ? AND number = 503",
        (fixture.fixtures.REPO,),
    )
    fixture._edge(conn, 502, 503)
    _set_counts(conn, 1, None)


def test_explicit_unknown_with_closed_local_and_no_total():
    with fixture._store() as (conn, path):
        _closed_local(conn)
        fixture._edge(conn, 502, "outside/project#42")
        conn.commit()
        fixture._assert_held(path)


def test_closed_local_alone_with_no_total_is_eligible():
    with fixture._store() as (conn, path):
        _closed_local(conn)
        conn.commit()
        row = fixture._triage(path)
        assert "blocked" not in row["gates"], row
        assert row["ranked"], row
        assert {501, 502} in fixture._bundle_members(path)


def test_reported_open_exceeds_known_items_with_no_total():
    with fixture._store() as (conn, path):
        _closed_local(conn)
        _set_counts(conn, 2, None)
        conn.commit()
        fixture._assert_held(path)


def load_tests(loader, tests, pattern):
    for test in (
        test_explicit_unknown_with_closed_local_and_no_total,
        test_closed_local_alone_with_no_total_is_eligible,
        test_reported_open_exceeds_known_items_with_no_total,
    ):
        tests.addTest(unittest.FunctionTestCase(test))
    return tests
