"""Test-only guard proving evidence writes stay inside tracked callbacks."""
from __future__ import annotations

import re
import sqlite3
import unittest

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO
from zaxbygraph.db import connect


EVIDENCE_TABLES = frozenset(
    {
        "items", "labels", "comments", "reviews", "pr_files", "pr_commits",
        "item_events", "item_path_refs", "item_signatures", "assignees",
        "releases", "release_assets", "issue_field_values", "revisions", "actors", "edges",
    }
)


def install_evidence_trace(conn: sqlite3.Connection) -> list[tuple[str, bool, str]]:
    """Trace executed writes; this intentionally observes rather than blocks."""
    state = {"tracking": False}
    writes: list[tuple[str, bool, str]] = []
    table_re = re.compile(
        r"^(?:(?:INSERT(?:\s+OR\s+(?:IGNORE|REPLACE))?\s+INTO)|REPLACE\s+INTO|UPDATE|DELETE\s+FROM)\s+"
        r"(?:(?:main|temp)\.)?(?:\"([^\"]+)\"|`([^`]+)`|\[([^\]]+)\]|([A-Za-z_][A-Za-z0-9_]*))",
        re.I,
    )

    def trace(sql: str) -> None:
        normalized = " ".join(sql.strip().split())
        upper = normalized.upper()
        if "ROLLBACK" in upper or upper in {"COMMIT", "END"}:
            state["tracking"] = False
        m = table_re.match(normalized)
        table = next((group for group in m.groups() if group is not None), "").lower() if m else ""
        if table == "zc_tracking":
            state["tracking"] = upper.startswith("INSERT") or upper.startswith("REPLACE")
        elif table in EVIDENCE_TABLES:
            writes.append((table, state["tracking"], normalized))

    conn.set_trace_callback(trace)
    # The list is the receipt consumed by tests; keep state private to callback.
    return writes


class ChangeCursorAuthorizerTests(ChangeCursorSupport, unittest.TestCase):
    def test_direct_evidence_write_is_detected_outside_tracking(self) -> None:
        self._seed()
        conn = connect(self.db)
        try:
            writes = install_evidence_trace(conn)
            conn.execute("UPDATE items SET title = ? WHERE repo = ? AND number = 1", ("outside", REPO))
            conn.execute("DELETE FROM comments WHERE repo = ? AND number = 1", (REPO,))
            conn.execute("INSERT INTO actors(login, html_url, is_bot) VALUES (?, ?, ?)", ("outside", None, 0))
            conn.execute("INSERT INTO releases(id, repo, tag_name, raw_json) VALUES (?, ?, ?, ?)", (991, REPO, "outside", "{}"))
            conn.execute("DELETE FROM releases WHERE repo = ? AND id = 991", (REPO,))
            conn.execute("INSERT INTO issue_field_values(repo, number, field_name, value) VALUES (?, ?, ?, ?)", (REPO, 1, "outside", "1"))
            conn.execute("INSERT INTO revisions(id, repo, number, entity, origin, content, valid_from, valid_to) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (991, REPO, 1, "item_title", "edit", "outside", "2025-01-01T00:00:00Z", "2025-01-01T00:01:00Z"))
            self.assertTrue(writes)
            self.assertTrue(all(not tracked for _table, tracked, _sql in writes))
            conn.execute("INSERT OR IGNORE INTO actors(login, html_url, is_bot) VALUES (?, ?, ?)", ("outside-ignore", None, 0))
            conn.execute("REPLACE INTO actors(login, html_url, is_bot) VALUES (?, ?, ?)", ("outside-replace", None, 0))
            conn.execute("UPDATE main.items SET title = title WHERE repo = ? AND number = 1", (REPO,))
            self.assertGreaterEqual(sum(1 for table, tracked, _sql in writes if table in {"actors", "items"} and not tracked), 6)
        finally:
            conn.close()

    def test_targeted_number_refresh_runs_inside_tracking_boundary(self) -> None:
        source = self._seed()
        source.issues[1]["title"] = "targeted update"
        source.issues[1]["updated_at"] = "2025-01-01T00:02:00Z"
        conn = connect(self.db)
        try:
            writes = install_evidence_trace(conn)
            from zaxbygraph.sync import sync_repo
            sync_repo(conn, source, REPO, numbers=[1])
            self.assertEqual(conn.execute("SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)).fetchone()[0], "targeted update")
            self.assertTrue(any(table == "items" and tracked for table, tracked, _sql in writes))
        finally:
            conn.close()

    def test_supported_item_sync_runs_inside_tracking_boundary(self) -> None:
        source = self._seed()
        source.issues[1]["title"] = "tracked update"
        source.issues[1]["updated_at"] = "2025-01-01T00:01:00Z"
        conn = connect(self.db)
        try:
            writes = install_evidence_trace(conn)
            from zaxbygraph.sync import sync_repo
            sync_repo(conn, source, REPO, force=True)
            self.assertEqual(conn.execute("SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)).fetchone()[0], "tracked update")
            self.assertTrue(any(table == "items" and tracked for table, tracked, _sql in writes))
            self.assertEqual([(table, sql) for table, tracked, sql in writes if not tracked], [])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
