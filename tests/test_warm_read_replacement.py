"""Replacement, stale results and bounded disconnects for #164."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from test_cli_warm_ipc_bridge import REPO, foreground, run_cli, seed
from zaxbygraph import cli


class WarmReadRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "history.db"
        seed(self.path, "Old title")

    def assert_recovers(self, session, path, alter):
        from zaxbygraph import warm_ipc

        exchange = warm_ipc.exchange
        observed = []

        def changed(*args, **kwargs):
            response = exchange(*args, **kwargs)
            observed.append(response)
            return alter(response)

        with (patch.object(warm_ipc, "exchange", changed),
              patch.object(cli, "item", wraps=cli.item) as local):
            result = run_cli(path, session, "item", "7")
            local.assert_called_once()
        self.assertEqual(len(observed), 1)
        self.assertIsNotNone(observed[0])
        self.assertEqual(result, run_cli(path, "", "item", "7", enabled=False))
        self.assertEqual(result[0], 0, result)
        return result

    def test_replace_after_reply_before_delivery(self):
        replacement = self.path.with_name("replacement.db")
        seed(replacement, "New title")

        def replace(reply):
            # Copy the old inventory token to require physical file identity
            # independently of the normal revision check.
            with (closing(sqlite3.connect(self.path)) as current,
                  closing(sqlite3.connect(replacement)) as other):
                token = current.execute("SELECT token FROM inventory_epoch").fetchone()
                other.execute("UPDATE inventory_epoch SET token=?", token)
                other.commit()
            os.replace(replacement, self.path)
            return reply

        with foreground(self.path) as (session, _):
            result = self.assert_recovers(session, self.path, replace)
            self.assertIn("New title", result[1])
            self.assertNotIn("Old title", result[1])

    def test_same_file_wal_commit_invalidates_the_reply(self):
        with (foreground(self.path) as (session, _),
              closing(sqlite3.connect(self.path)) as writer):
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            writer.execute("PRAGMA wal_autocheckpoint=0")

            def commit(reply):
                writer.execute("UPDATE items SET title='Committed title' WHERE number=7")
                writer.commit()
                return reply

            result = self.assert_recovers(session, self.path, commit)
            self.assertIn("Committed title", result[1])
            self.assertNotIn("Old title", result[1])

    def test_replayed_response_cannot_satisfy_another_request(self):
        from zaxbygraph import warm_ipc

        with foreground(self.path) as (session, _):
            exchange = warm_ipc.exchange
            old = []

            def keep(*args, **kwargs):
                old.append(exchange(*args, **kwargs))
                return old[-1]

            with patch.object(warm_ipc, "exchange", keep):
                self.assertEqual(run_cli(self.path, session, "item", "8")[0], 0)
            self.assertEqual(len(old), 1)
            self.assertIsNotNone(old[0])
            result = self.assert_recovers(session, self.path, lambda _reply: old[0])
            self.assertIn("Old title", result[1])
            self.assertNotIn("Maple leaf", result[1])

    def test_different_store_cannot_redirect_the_session(self):
        other = self.path.with_name("other.db")
        seed(other, "Other store")
        cold = run_cli(other, "", "item", "7", enabled=False)
        with foreground(self.path) as (session, _):
            with patch.object(cli, "item", wraps=cli.item) as local:
                self.assertEqual(run_cli(other, session, "item", "7"), cold)
                local.assert_called_once()
            self.assertIn("Old title", run_cli(self.path, session, "item", "7")[1])

    def test_dead_and_stalled_peer_are_bounded(self):
        from zaxbygraph import warm_ipc

        cold = run_cli(self.path, "", "item", "7", enabled=False)
        for stall in (False, True):
            with self.subTest(stall=stall), warm_ipc.listener() as endpoint:
                connected = threading.Event()
                release = threading.Event()
                failures = []

                def peer():
                    try:
                        with endpoint.accept(time.monotonic() + 6):
                            connected.set()
                            if stall:
                                release.wait(6)
                    except Exception as exc:
                        failures.append(str(exc))

                thread = threading.Thread(target=peer)
                thread.start()
                try:
                    started = time.monotonic()
                    result = run_cli(self.path, endpoint.session, "item", "7")
                    elapsed = time.monotonic() - started
                finally:
                    release.set()
                    thread.join(timeout=7)
                self.assertFalse(thread.is_alive())
                self.assertFalse(failures, failures)
                self.assertTrue(connected.is_set(), "the client never attempted IPC")
                self.assertLess(elapsed, 4)
                self.assertEqual(result, cold)


class WarmReadReplacementAcceptance(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "main.sqlite"
        seed(self.db)

    def change_title(self, db, title, restore_token=None):
        with closing(sqlite3.connect(db)) as conn, conn:
            cursor = conn.execute(
                "UPDATE items SET title = ? WHERE repo = ? AND number = 7",
                (title, REPO),
            )
            self.assertEqual(cursor.rowcount, 1)
            if restore_token is not None:
                conn.execute("UPDATE inventory_epoch SET token=? WHERE id=1", (restore_token,))

    def test_item_uses_peer_before_and_after_committed_writer(self):
        with foreground(self.db) as (session, proc):
            self.assertIsNone(proc.poll())
            cold_before = run_cli(self.db, session, "item", "7", enabled=False)
            with patch.object(cli, "item", side_effect=AssertionError("unexpected cold read")):
                warm_before = run_cli(self.db, session, "item", "7")
            self.assertEqual(warm_before, cold_before)
            self.assertIn("Maple", warm_before[1])

            self.change_title(self.db, "Cedar after commit")
            cold_after = run_cli(self.db, session, "item", "7", enabled=False)
            with patch.object(cli, "item", side_effect=AssertionError("unexpected cold read")):
                warm_after = run_cli(self.db, session, "item", "7")
            self.assertEqual(warm_after, cold_after)
            self.assertIn("Cedar after commit", warm_after[1])
            self.assertNotIn("Maple", warm_after[1])
            self.assertIsNone(proc.poll())

    def test_same_epoch_other_store_uses_cold_item(self):
        other = self.db.with_name("other.sqlite")
        with (closing(sqlite3.connect(self.db)) as source,
              closing(sqlite3.connect(other)) as target):
            source.backup(target)
            original = source.execute("SELECT token FROM inventory_epoch WHERE id=1").fetchone()
        self.change_title(other, "Birch other store", restore_token=original[0])
        with closing(sqlite3.connect(other)) as target:
            self.assertEqual(
                target.execute("SELECT token FROM inventory_epoch WHERE id=1").fetchone(), original,
            )
        with foreground(self.db) as (session, proc):
            expected = run_cli(other, session, "item", "7", enabled=False)
            with patch.object(cli, "item", wraps=cli.item) as cold_item:
                actual = run_cli(other, session, "item", "7")
            cold_item.assert_called_once()
            self.assertEqual(actual, expected)
            self.assertIn("Birch other store", actual[1])
            self.assertNotIn("Maple", actual[1])
            self.assertIsNone(proc.poll())
