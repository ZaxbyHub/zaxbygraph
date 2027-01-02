"""Coverage of partially resolved blocker counts and bundle relaxation (#205)."""

import unittest

from tests import test_foreign_blocker_gate as fixture


def _set_counts(conn, opened, total):
    conn.execute(
        "UPDATE items SET dependencies_blocked_by = ?, "
        "dependencies_total_blocked_by = ? WHERE repo = ? AND number = 502",
        (opened, total, fixture.fixtures.REPO),
    )


def test_missing_link_beyond_in_pool_open_blocker():
    with fixture._store() as (conn, path):
        # The fixture already reports 502 -> 501, which is open and in pool.
        _set_counts(conn, 2, 2)
        conn.commit()
        fixture._assert_held(path)


def test_closed_local_blocker_with_unresolved_open_count():
    with fixture._store() as (conn, path):
        fixture._remove_local_edge(conn)
        conn.execute(
            "UPDATE items SET state = 'closed' WHERE repo = ? AND number = 503",
            (fixture.fixtures.REPO,),
        )
        fixture._edge(conn, 502, 503)
        _set_counts(conn, 1, 2)
        conn.commit()
        fixture._assert_held(path)


def test_closed_local_blocker_with_stale_count_is_eligible():
    with fixture._store() as (conn, path):
        fixture._remove_local_edge(conn)
        conn.execute(
            "UPDATE items SET state = 'closed' WHERE repo = ? AND number = 503",
            (fixture.fixtures.REPO,),
        )
        fixture._edge(conn, 502, 503)
        _set_counts(conn, 1, 1)
        conn.commit()
        row = fixture._triage(path)
        assert "blocked" not in row["gates"], row
        assert row["ranked"], row
        assert {501, 502} in fixture._bundle_members(path)


def test_foreign_link_with_all_open_count_locally_accounted_can_relax():
    with fixture._store() as (conn, path):
        fixture._edge(conn, 502, "outside/project#42")
        _set_counts(conn, 1, 2)
        conn.commit()
        row = fixture._triage(path)
        assert "blocked" in row["gates"], row
        assert not row["ranked"], row
        assert {501, 502} in fixture._bundle_members(path)


def load_tests(loader, tests, pattern):
    for test in (
        test_missing_link_beyond_in_pool_open_blocker,
        test_closed_local_blocker_with_unresolved_open_count,
        test_closed_local_blocker_with_stale_count_is_eligible,
        test_foreign_link_with_all_open_count_locally_accounted_can_relax,
    ):
        tests.addTest(unittest.FunctionTestCase(test))
    return tests
