"""Offline exact-multiple terminal-page acceptance (issue #152 AC4)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from test_inventory_membership import (
    SHARED_PATH,
    add_inventory,
    call_tool,
    data_of,
    make_context,
    sync_store,
)
from fixtures import FakeGitHubSource


class InventoryTerminalTests(unittest.TestCase):
    def test_exact_multiple_search_file_and_open_pages_end_without_empty_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "history.db"
            source = FakeGitHubSource()
            add_inventory(source, range(1, 5))
            sync_store(db_path, source)
            ctx, output = make_context(db_path, root)

            cases = (
                ("search", {"query": "needle", "limit": 2}, "items"),
                ("file_history", {"path": SHARED_PATH, "limit": 2}, "entries"),
                ("open_items", {"limit": 2}, "items"),
            )
            expected = [4, 3, 2, 1]
            for tool, base_args, key in cases:
                with self.subTest(tool=tool):
                    cursor = None
                    seen = []
                    calls = 0
                    while True:
                        args = dict(base_args)
                        if cursor is not None:
                            args["cursor"] = cursor
                        response = call_tool(ctx, output, tool, args)
                        self.assertFalse(response["result"].get("isError"), response)
                        calls += 1
                        page = data_of(response)
                        seen.extend(row["number"] for row in page[key])
                        cursor = page.get("next_cursor")
                        if cursor is None:
                            break
                        self.assertLessEqual(calls, 2, f"{tool} continuation failed to progress")

                    self.assertEqual(seen, expected, f"{tool} must match the independent fixture order")
                    self.assertEqual(calls, 2, f"{tool} must not require an empty terminal round trip")


if __name__ == "__main__":
    unittest.main()
