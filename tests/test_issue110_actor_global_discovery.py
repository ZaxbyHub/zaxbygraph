"""Regression contracts for bounded actor-first cross-repository discovery."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_migrations import V4_SCHEMA_SQL
from zaxbygraph import change_tracking, changes, store
from zaxbygraph.db import connect, init_schema


_ACTOR_DISCOVERY_INDEXES = {
    "idx_items_author_repo_number": ("author", "repo", "number"),
    "idx_items_merged_by_repo_number": ("merged_by", "repo", "number"),
    "idx_comments_author_repo_number": ("author", "repo", "number"),
    "idx_reviews_author_repo_number": ("author", "repo", "number"),
    "idx_assignees_login_repo_number": ("login", "repo", "number"),
    "idx_edges_actor_src_lookup": ("src_type", "src_id", "dst_type", "repo", "dst_id"),
    "idx_edges_actor_dst_lookup": ("dst_type", "dst_id", "src_type", "repo", "src_id"),
}


class ActorGlobalDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "history.db"
        self.conn = connect(self.path)
        init_schema(self.conn)
        self.addCleanup(self.conn.close)

    def _repo(self, repo: str, number: int, author: str | None = None) -> None:
        self.conn.execute("INSERT INTO sync_state(repo) VALUES (?)", (repo,))
        self.conn.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, author, raw_json) "
            "VALUES (?, ?, ?, 'issue', 'item', 'open', ?, '{}')",
            (100_000 + number, repo, number, author),
        )

    def test_capture_does_not_probe_unrelated_repositories(self) -> None:
        """One actor owner must not issue seven lookups for every stored repo."""
        target = "acme/target"
        self._repo(target, 1, "alice")
        for number in range(2, 42):
            self._repo(f"acme/unrelated-{number}", number, "someone-else")
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            change_tracking.begin_tracking(self.conn)
            with patch.object(changes, "_actor_refs", wraps=changes._actor_refs) as refs:
                changes.capture_actor(self.conn, "alice")
            probed = {call.args[2] for call in refs.call_args_list}
            self.assertTrue(probed.issubset({target}), probed)
            self.assertEqual(
                [tuple(row) for row in self.conn.execute(
                    "SELECT repo, number FROM zc_actor_refs WHERE login = 'alice'"
                )],
                [(target, 1)],
            )
        finally:
            self.conn.rollback()

    def test_actor_repo_scratch_is_released_after_each_fanout(self) -> None:
        """Actor repository candidates remain bounded across changed actors."""
        alice_repos = ("acme/alice-one", "acme/alice-two")
        bob_repos = ("acme/bob-one", "acme/bob-two")
        for number, repo in enumerate(alice_repos + bob_repos, start=1):
            self._repo(repo, number, "alice" if repo in alice_repos else "bob")
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            change_tracking.begin_tracking(self.conn)
            alice = changes._actor_repos(self.conn, "alice")
            self.assertEqual(next(alice), alice_repos[0])
            alice.close()
            self.assertEqual(
                self.conn.execute("SELECT COUNT(*) FROM zc_actor_repos").fetchone()[0],
                0,
            )
            self.assertEqual(tuple(changes._actor_repos(self.conn, "bob")), bob_repos)
            self.assertEqual(
                self.conn.execute("SELECT COUNT(*) FROM zc_actor_repos").fetchone()[0],
                0,
            )
        finally:
            self.conn.rollback()

    def test_global_scan_budget_caps_across_repositories(self) -> None:
        """The scan bound applies to the changed actor, not independently per repo."""
        for number in range(1, 4):
            self._repo(f"acme/owner-{number}", number, "alice")
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            change_tracking.begin_tracking(self.conn)
            with patch.object(changes, "_TRACKER_SCAN_ROW_BUDGET", 2):
                with self.assertRaises(changes.TrackerCapacity):
                    changes.capture_actor(self.conn, "alice")
        finally:
            self.conn.rollback()

    def test_global_scan_budget_counts_actor_owned_edges(self) -> None:
        """The global bound includes graph-only actor ownership paths."""
        for number in range(1, 4):
            repo = f"acme/edge-owner-{number}"
            self._repo(repo, number)
            self.conn.execute(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, "
                "confidence, source) VALUES (?, 'actor', 'alice', 'authored', "
                "'item', ?, 'EXTRACTED', 'payload')",
                (repo, str(number)),
            )
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            change_tracking.begin_tracking(self.conn)
            with patch.object(changes, "_TRACKER_SCAN_ROW_BUDGET", 2):
                with self.assertRaises(changes.TrackerCapacity):
                    changes.capture_actor(self.conn, "alice")
        finally:
            self.conn.rollback()

    def test_old_ledger_repository_budget_uses_bulk_fallback(self) -> None:
        """A bounded old-reference candidate rolls back then retries safely."""
        target = "acme/" + "x" * 3000
        self._repo(target, 1, "alice")
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        calls = []

        def mutate() -> None:
            calls.append("called")
            if change_tracking.active(self.conn):
                change_tracking.track_item(self.conn, target, 1)
            self.conn.execute(
                "UPDATE items SET author = 'bob' WHERE repo = ? AND number = 1",
                (target,),
            )
            store.upsert_actor(self.conn, "alice", "https://example.test/alice")

        try:
            with patch.object(changes, "_TRACKER_ACTOR_REPO_BYTES", 1024), patch.object(
                change_tracking, "capture_bulk", wraps=change_tracking.capture_bulk
            ) as bulk:
                change_tracking.run_tracked(self.conn, mutate)
                self.assertEqual(calls, ["called", "called"])
                self.assertGreaterEqual(bulk.call_count, 2)
            self.assertEqual(
                self.conn.execute("SELECT author FROM items WHERE repo = ? AND number = 1", (target,)).fetchone()[0],
                "bob",
            )
        finally:
            self.conn.rollback()

    def test_candidate_repositories_rollback_with_nested_savepoint(self) -> None:
        """Candidate lookup is scoped, while actor evidence rolls back with its savepoint."""
        self._repo("acme/rollback", 1, "alice")
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            change_tracking.begin_tracking(self.conn)
            self.conn.execute("SAVEPOINT candidate")
            changes.capture_actor(self.conn, "alice")
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM zc_actor_repos").fetchone()[0], 0)
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM zc_actor_refs").fetchone()[0], 1)
            self.conn.execute("ROLLBACK TO candidate")
            self.conn.execute("RELEASE candidate")
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM zc_actor_repos").fetchone()[0], 0)
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM zc_actor_refs").fetchone()[0], 0)
        finally:
            self.conn.rollback()

    def test_removed_owner_from_old_ref_ledger_is_retained(self) -> None:
        """Actor discovery must retain an owner deleted before actor upsert."""
        target = "acme/removed-owner"
        self._repo(target, 1, "alice")
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            change_tracking.begin_tracking(self.conn)
            change_tracking.track_item(self.conn, target, 1)
            self.conn.execute(
                "UPDATE items SET author = 'bob' WHERE repo = ? AND number = 1",
                (target,),
            )
            store.upsert_actor(self.conn, "alice", "https://example.test/alice")
            events, resets = changes.collect_actor_changes(self.conn)
            self.assertEqual(resets, set())
            self.assertEqual(set(events), {target})
            self.assertEqual([row["number"] for row in events[target]], [1])
            self.assertTrue(events[target][0]["open_before"])
            self.assertFalse(events[target][0]["open_after"])
        finally:
            self.conn.rollback()


class ActorGlobalDiscoveryMigrationTests(unittest.TestCase):
    def _assert_indexes(self, conn: sqlite3.Connection) -> None:
        for name, columns in _ACTOR_DISCOVERY_INDEXES.items():
            with self.subTest(index=name):
                self.assertEqual(
                    tuple(row[2] for row in conn.execute(f"PRAGMA index_info({name})")),
                    columns,
                )

    def test_v4_upgrade_keeps_actor_discovery_edge_indexes_after_rebuild(self) -> None:
        """Current DDL runs before v4->v5; its rebuilt edges need repair too."""
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "legacy.db"
        legacy = sqlite3.connect(path)
        try:
            legacy.executescript(V4_SCHEMA_SQL)
            legacy.execute("PRAGMA user_version = 4")
            legacy.commit()
        finally:
            legacy.close()
        conn = connect(path)
        self.addCleanup(conn.close)
        init_schema(conn)
        self._assert_indexes(conn)

    def test_stamped_v13_store_converges_actor_discovery_indexes(self) -> None:
        """An intermediate v13 store cannot rely on a new schema.sql alone."""
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "v13.db"
        conn = connect(path)
        try:
            init_schema(conn)
            for name in _ACTOR_DISCOVERY_INDEXES:
                conn.execute(f"DROP INDEX IF EXISTS {name}")
            conn.execute("PRAGMA user_version = 13")
            conn.commit()
        finally:
            conn.close()
        reopened = connect(path)
        self.addCleanup(reopened.close)
        init_schema(reopened)
        self._assert_indexes(reopened)


if __name__ == "__main__":
    unittest.main()
