"""Supplemental recovery coverage for zero-number exact responses."""

from __future__ import annotations

import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from fixtures import FakeGitHubSource, REPO, issue
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo
from zaxbygraph.store import pending_numbers, write_pending


class ZeroNumberSource(FakeGitHubSource):
    def __init__(self) -> None:
        super().__init__()
        self.zero_for: int | None = None

    def get_issues(self, numbers: list[int]):
        results = {}
        for number in numbers:
            row = deepcopy(self.issues[number])
            if number == self.zero_for:
                row["number"] = 0
            results[number] = (row, 200)
        return results


class CanonicalZeroNumberSource(ZeroNumberSource):
    def canonical_repository(self) -> str:
        return REPO


class TornZeroNumberSource(FakeGitHubSource):
    def __init__(self) -> None:
        super().__init__()
        self.exact_calls: list[tuple[int, ...]] = []

    def canonical_repository(self) -> str:
        return REPO

    def get_issues(self, numbers: list[int]):
        self.exact_calls.append(tuple(numbers))
        results = {}
        for number in numbers:
            row = issue(
                number, title="torn malformed response",
                updated_at="2026-01-03T00:00:00Z",
            )
            row["number"] = 0
            results[number] = (row, 200)
        return results


class ZeroNumberRecoverySupplementalTests(unittest.TestCase):
    def test_target_99_number_zero_pins_floor_and_recovers_old_item(self) -> None:
        for source_type in (ZeroNumberSource, CanonicalZeroNumberSource):
            with self.subTest(source=source_type.__name__):
                with tempfile.TemporaryDirectory() as temp_dir:
                    conn = connect(Path(temp_dir) / "history.db")
                    try:
                        init_schema(conn)
                        source = source_type()
                        source.add_issue(
                            issue(1, title="watermark", updated_at="2026-01-10T00:00:00Z")
                        )
                        sync_repo(conn, source, REPO)
                        source.add_issue(
                            issue(99, title="old unseen", updated_at="2026-01-02T00:00:00Z")
                        )
                        source.zero_for = 99

                        target_refresh = sync_repo(
                            conn, source, REPO, numbers=[99]
                        )
                        self.assertTrue(
                            target_refresh["last_error"].startswith("malformed_listing_row")
                        )
                        self.assertEqual(target_refresh["target_refresh"]["unresolved"], [99])

                        state = conn.execute(
                            "SELECT last_error, listing_floor, listing_floor_active "
                            "FROM sync_state WHERE repo = ?",
                            (REPO,),
                        ).fetchone()
                        self.assertTrue(state["last_error"])
                        self.assertIsNone(state["listing_floor"])
                        self.assertEqual(state["listing_floor_active"], 1)

                        source.zero_for = None
                        sync_repo(conn, source, REPO)
                        recovered = conn.execute(
                            "SELECT title FROM items WHERE repo = ? AND number = 99",
                            (REPO,),
                        ).fetchone()
                        self.assertEqual(recovered["title"], "old unseen")
                    finally:
                        conn.close()

    def test_torn_retry_zero_number_is_recorded_and_keeps_obligation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            conn = connect(Path(temp_dir) / "history.db")
            try:
                init_schema(conn)
                source = TornZeroNumberSource()
                source.add_issue(
                    issue(1, title="watermark", updated_at="2026-01-01T00:00:00Z")
                )
                sync_repo(conn, source, REPO)
                write_pending(conn, REPO, [99], "torn")

                target_retry = sync_repo(conn, source, REPO)

                self.assertTrue(
                    target_retry["last_error"].startswith("malformed_listing_row")
                )
                self.assertEqual(pending_numbers(conn, REPO, "torn")["torn"], [99])
                self.assertEqual(source.exact_calls, [(99,)])
                state = conn.execute(
                    "SELECT listing_floor_active FROM sync_state WHERE repo = ?",
                    (REPO,),
                ).fetchone()
                self.assertEqual(state["listing_floor_active"], 1)
            finally:
                conn.close()

    def test_legacy_exact_target_zero_still_accepts_zero(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            conn = connect(Path(temp_dir) / "history.db")
            try:
                init_schema(conn)
                source = ZeroNumberSource()
                source.add_issue(
                    issue(0, title="legacy zero", updated_at="2026-01-01T00:00:00Z")
                )

                sync_repo(conn, source, REPO, numbers=[0])

                stored = conn.execute(
                    "SELECT title FROM items WHERE repo = ? AND number = 0",
                    (REPO,),
                ).fetchone()
                self.assertEqual(stored["title"], "legacy zero")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
