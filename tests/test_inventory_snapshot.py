"""Inventory pages keep revision, items and metadata in one read snapshot."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_inventory_membership import (
    REPO, SHARED_PATH, FakeGitHubSource, add_inventory, call_tool,
    make_context, sync_store,
)
from zaxbygraph import mcp_server
from zaxbygraph.db import open_existing


class InventorySnapshotTests(unittest.TestCase):
    def test_writer_after_epoch_read_is_visible_only_to_next_page(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "inventory.db"
            source = FakeGitHubSource()
            add_inventory(source)
            sync_store(path, source)
            ctx, out = make_context(path, root)
            begin = mcp_server._inventory_page

            def race(conn, *args):
                page = begin(conn, *args)
                self.assertTrue(conn.in_transaction)
                with sqlite3.connect(path) as writer:
                    writer.execute("UPDATE items SET state='closed' WHERE number=6")
                writer.close()
                return page

            with patch.object(mcp_server, "_inventory_page", side_effect=race):
                first = call_tool(ctx, out, "open_items", {"limit": 3})["envelope"]
            self.assertTrue(first["ok"], first)
            self.assertEqual([r["number"] for r in first["data"]["items"]], [6, 5, 4])
            later = call_tool(ctx, out, "open_items",
                              {"limit": 3, "cursor": first["data"]["next_cursor"]})["envelope"]
            self.assertEqual(later["error"]["code"], "restart_required")
            self.assertIn("store_changed", later["error"]["message"])
            rejected = call_tool(ctx, out, "sql", {"statement": "BEGIN"})
            self.assertTrue(rejected["result"]["isError"], rejected)

    def test_backup_restored_into_same_file_then_diverged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "inventory.db"
            source = FakeGitHubSource()
            add_inventory(source)
            sync_store(path, source)
            writer = sqlite3.connect(path)
            backup = sqlite3.connect(":memory:")
            try:
                writer.backup(backup)
                with writer:
                    writer.execute("UPDATE items SET title='before restore' WHERE number=6")
                ctx, output = make_context(path, root)
                args = {"limit": 2}
                first = call_tool(ctx, output, "open_items", args)["envelope"]
                token = first["data"]["next_cursor"]
                backup.backup(writer)
                with writer:
                    writer.execute("UPDATE items SET title='after restore' WHERE number=6")
                changed = call_tool(ctx, output, "open_items",
                                    {**args, "cursor": token})["envelope"]
                self.assertEqual(changed["error"]["code"], "restart_required")
                self.assertIn("store_changed", changed["error"]["message"])
            finally:
                backup.close()
                writer.close()

    def test_legacy_store_returns_partial_page_without_cursor(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "inventory.db"
            source = FakeGitHubSource()
            add_inventory(source)
            sync_store(path, source)
            writer = sqlite3.connect(path)
            try:
                with writer:
                    names = writer.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE type='trigger' AND sql LIKE '%UPDATE inventory_epoch%'"
                    ).fetchall()
                    for (name,) in names:
                        self.assertRegex(name, r"^[a-z_]+$")
                        writer.execute(f"DROP TRIGGER {name}")
                    writer.execute("DROP TABLE inventory_epoch")
                    writer.execute("PRAGMA user_version=13")
            finally:
                writer.close()
            ctx, out = make_context(path, root)
            for tool, args in (
                ("open_items", {}),
                ("search", {"query": "needle widget"}),
                ("file_history", {"path": SHARED_PATH}),
            ):
                with self.subTest(tool=tool):
                    page = call_tool(ctx, out, tool, {"limit": 2, **args})["envelope"]
                    self.assertTrue(page["ok"], page)
                    self.assertTrue(page["truncated"], page)
                    self.assertNotIn("next_cursor", page["data"])
                    self.assertEqual(page["data"]["continuation_status"], "upgrade_required")

    def test_read_tables_match_triggers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "inventory.db"
            source = FakeGitHubSource()
            add_inventory(source)
            sync_store(path, source)
            with open_existing(path) as conn:
                conn_reads = set()

                def trace(action, table, _column, _db, _source):
                    if action == sqlite3.SQLITE_READ:
                        conn_reads.add(table)
                    return sqlite3.SQLITE_OK

                original = mcp_server._open_corpus
                for tool, args in [
                    ("search", {"query": "widget needle absent", "exclude_bots": True, "limit": 2}),
                    ("search", {"query": "needle widget", "limit": 2}),
                    ("file_history", {"path": SHARED_PATH, "limit": 2}),
                    ("file_history", {"path": "src/unknown.py", "limit": 2}),
                    ("open_items", {"limit": 2}),
                ]:
                    def traced(*values):
                        c = original(*values)
                        c.set_authorizer(trace)
                        return c

                    ctx, output = make_context(path, root)
                    with patch.object(mcp_server, "_open_corpus", side_effect=traced):
                        result = call_tool(ctx, output, tool, args)["envelope"]
                    if args.get("path") != "src/unknown.py":
                        self.assertTrue(result["ok"], result)
                base_reads = {
                    name for name in conn_reads
                    if name and not name.startswith("sqlite_") and "_fts" not in name
                } - {"inventory_epoch", "sync_state", "sync_pending", "fetch_log"}
                triggers = {
                    row[0] for row in conn.execute(
                        "SELECT tbl_name FROM sqlite_master WHERE type='trigger' AND sql LIKE '%UPDATE inventory_epoch%'")
                }
                self.assertEqual(base_reads, triggers)
            conn.close()
