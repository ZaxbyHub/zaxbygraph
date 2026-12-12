"""Offline MCP continuation identity acceptance (issue #152 AC3).

Cursor values use the legacy 0.8 tools/call arguments. A cursor from a prior
store, partial sync, filter, repository, or tool identity must get a typed
restart before it can return rows from the new inventory.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from test_inventory_membership import (
    OTHER_REPO,
    add_inventory,
    assert_restart,
    call_tool,
    data_of,
    make_context,
    sync_store,
)
from fixtures import FakeGitHubSource, issue, pr_file, pull, ts


class InventoryIdentityTests(unittest.TestCase):
    def _first_search_cursor(self, root: Path, db_path: Path, source: FakeGitHubSource):
        add_inventory(source)
        sync_store(db_path, source)
        ctx, output = make_context(db_path, root)
        first = call_tool(ctx, output, "search", {"query": "needle", "limit": 2})
        self.assertFalse(first["result"].get("isError"), first)
        cursor = data_of(first).get("next_cursor")
        self.assertIsNotNone(cursor)
        return ctx, output, cursor

    def test_cursor_is_bound_to_store_after_restore_or_partial_sync(self):
        for changed_store in ("restored-replacement", "partial-sync"):
            with self.subTest(changed_store=changed_store), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                db_path = root / "history.db"
                source = FakeGitHubSource()
                ctx, output, cursor = self._first_search_cursor(root, db_path, source)

                if changed_store == "restored-replacement":
                    replacement = FakeGitHubSource()
                    replacement.add_pr(
                        issue(80, title="replacement inventory", updated_at=ts(800), kind="pr"),
                        pull(80), [pr_file("src/replacement.py")],
                    )
                    replacement_path = root / "restored.db"
                    sync_store(replacement_path, replacement)
                    ctx.default_db = str(replacement_path)
                else:
                    source.add_pr(
                        issue(6, title="no longer matches", updated_at=ts(700), kind="pr"),
                        pull(6), [pr_file("src/other.py")],
                    )
                    sync_store(db_path, source)

                response = call_tool(
                    ctx, output, "search", {"query": "needle", "limit": 2, "cursor": cursor}
                )
                assert_restart(self, response)

    def test_cursor_is_bound_to_filters_repository_and_tool_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "history.db"
            source = FakeGitHubSource()
            ctx, output, cursor = self._first_search_cursor(root, db_path, source)

            cases = (
                ("changed-filter", "search", {"query": "widget 1", "limit": 2, "cursor": cursor}),
                ("changed-repository", "search", {"repo": OTHER_REPO, "query": "needle", "limit": 2, "cursor": cursor}),
                ("different-tool-and-order", "file_history", {"path": "src/shared_inventory.py", "limit": 2, "cursor": cursor}),
            )
            for label, tool, args in cases:
                with self.subTest(identity=label):
                    response = call_tool(ctx, output, tool, args)
                    assert_restart(self, response)


if __name__ == "__main__":
    unittest.main()
