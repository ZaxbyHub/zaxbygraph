"""Keep schema additions visible to the change-fingerprint maintainers."""
from __future__ import annotations

import unittest

from change_cursor_support import ChangeCursorSupport
from zaxbygraph.change_edges import _FIELDS as EDGE_FIELDS
from zaxbygraph.change_fingerprint import _TABLES
from zaxbygraph.db import connect, init_schema


# These are the item-scoped evidence tables, not operational tables such as
# sync_state, sync_pending, releases, fetch_log, FTS, or change-feed storage.
ITEM_TABLES = {
    "items", "labels", "assignees", "issue_field_values", "comments",
    "reviews", "pr_files", "item_path_refs", "item_signatures",
    "item_events", "pr_commits", "revisions",
}

# repo/number select the subject and are implicit in every fingerprint.
# comments.pk, revisions.id and edges.id are local surrogate row IDs;
# preserving logical evidence does not depend on their assigned values.
EXCLUSIONS = {
    table: {"repo", "number"} for table in ITEM_TABLES
}
EXCLUSIONS["comments"].add("pk")
EXCLUSIONS["revisions"].add("id")
EXCLUSIONS["edges"] = {"repo", "id"}
EXCLUSIONS["actors"] = set()

# Actor state is currently projected by changes._actor_value and by
# change_bulk.capture_bulk. Keep this contract aligned with both projections.
ACTOR_FIELDS = {"login", "html_url", "is_bot"}


def schema_columns(conn, table):
    # table_xinfo also exposes generated/hidden columns so new evidence cannot
    # silently bypass this guard merely because it is generated.
    return {row[1] for row in conn.execute(f'PRAGMA table_xinfo("{table}")')}


class ChangeSchemaCoverageTests(ChangeCursorSupport, unittest.TestCase):
    def test_evidence_columns_have_explicit_tracking_or_exclusion(self):
        conn = connect(self.db)
        try:
            init_schema(conn)
            tables = {table: set(columns) for _, table, _, columns, _ in _TABLES}
            self.assertEqual(set(tables), ITEM_TABLES)
            tables["edges"] = set(EDGE_FIELDS)
            tables["actors"] = ACTOR_FIELDS
            for table, tracked in tables.items():
                with self.subTest(table=table):
                    excluded = EXCLUSIONS[table]
                    self.assertFalse(tracked & excluded)
                    self.assertEqual(
                        schema_columns(conn, table), tracked | excluded,
                        f"Review change tracking and explicit exclusions for {table}",
                    )
        finally:
            conn.close()

    def test_new_item_column_is_detected(self):
        conn = connect(self.db)
        try:
            init_schema(conn)
            conn.execute("ALTER TABLE items ADD COLUMN new_evidence TEXT")
            tracked = next(set(columns) for _, table, _, columns, _ in _TABLES if table == "items")
            self.assertEqual(schema_columns(conn, "items") - tracked - EXCLUSIONS["items"], {"new_evidence"})
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
