"""Inventory epochs are transactional and survive schema upgrades."""

import sqlite3
import unittest

from zaxbygraph.db import CURRENT_USER_VERSION, init_schema


class InventoryEpochSchemaTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        init_schema(self.conn)

    def epoch(self):
        return self.conn.execute("SELECT token FROM inventory_epoch WHERE id = 1").fetchone()[0]

    def test_singleton_and_idempotent_open(self):
        token = self.epoch()
        self.assertIsInstance(token, bytes)
        self.assertEqual(len(token), 16)
        init_schema(self.conn)
        self.assertEqual(token, self.epoch())
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("INSERT INTO inventory_epoch VALUES (2, randomblob(16))")
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE inventory_epoch SET token = x'00'")

    def test_every_source_write_changes_epoch_and_rollback_restores_it(self):
        inserts = {
            "actors": "INSERT INTO actors(login) VALUES ('alice')",
            "items": "INSERT INTO items(id,repo,number,kind,title,state,raw_json) VALUES (1,'a/b',1,'pr','t','open','{}')",
            "labels": "INSERT INTO labels(repo,number,name) VALUES ('a/b',1,'bug')",
            "assignees": "INSERT INTO assignees(repo,number,login) VALUES ('a/b',1,'alice')",
            "comments": "INSERT INTO comments(github_id,repo,number,kind,raw_json) VALUES (1,'a/b',1,'issue_comment','{}')",
            "reviews": "INSERT INTO reviews(id,repo,number,raw_json) VALUES (1,'a/b',1,'{}')",
            "pr_files": "INSERT INTO pr_files(repo,number,path) VALUES ('a/b',1,'x')",
            "edges": "INSERT INTO edges(repo,src_type,src_id,rel,dst_type,dst_id,confidence,source) VALUES ('a/b','item','1','mentions','item','2','EXTRACTED','keyword')",
        }
        for table, sql in inserts.items():
            with self.subTest(table=table):
                column = 'login' if table == 'actors' else 'repo'
                for statement in (sql, f"UPDATE {table} SET {column}={column}", f"DELETE FROM {table}"):
                    before = self.epoch()
                    self.conn.execute(statement)
                    self.assertNotEqual(before, self.epoch(), statement)
                self.conn.commit()
        before = self.epoch()
        self.conn.execute(inserts['items'])
        self.assertNotEqual(before, self.epoch())
        self.conn.rollback()
        self.assertEqual(before, self.epoch())

    def test_upgrade_v13_recreates_epoch_without_reseeding_on_reopen(self):
        triggers = [r[0] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'inventory_epoch_%'"
        )]
        for name in triggers:
            self.conn.execute(f'DROP TRIGGER "{name}"')
        self.conn.execute("DROP TABLE inventory_epoch")
        self.conn.execute("PRAGMA user_version=13")
        self.conn.commit()
        init_schema(self.conn)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], CURRENT_USER_VERSION)
        restored = {r[0] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'inventory_epoch_%'"
        )}
        self.assertEqual(restored, set(triggers))
        self.assertEqual(len(restored), 24)
        token = self.epoch()
        init_schema(self.conn)
        self.assertEqual(token, self.epoch())
