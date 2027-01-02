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

# These tables intentionally carry the same ``repo, number`` subject key but
# are not item evidence.  They are operational obligations or the append-only
# change-feed itself, and therefore do not belong in an item fingerprint.
# Keep this manifest explicit: a newly added table with this shape must be
# classified here (if operational) or added to ITEM_TABLES and the production
# fingerprint table list.
OPERATIONAL_REPO_NUMBER_TABLES = {
    "change_events",
    "sync_pending",
    "sync_attempt_items",
}

# Every schema table must be accounted for.  FTS5 creates version-dependent
# shadow tables, so their fixed prefixes are classified explicitly as
# operational storage rather than being mistaken for evidence.
NON_ITEM_EVIDENCE_TABLES = {"actors", "edges", "releases"}
OPERATIONAL_TABLES = {
    "meta", "fetch_log", "sync_state", "change_repos", "change_events",
    "sync_pending", "sync_attempt_items", "items_fts", "comments_fts",
    "reviews_fts", "sqlite_sequence", "inventory_epoch",
}
OPERATIONAL_TABLE_PREFIXES = (
    "items_fts_",
    "comments_fts_",
    "reviews_fts_",
)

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
    quoted = '"' + table.replace('"', '""') + '"'
    return {row[1] for row in conn.execute(f"PRAGMA table_xinfo({quoted})")}


def repo_number_tables(conn):
    """Discover subject-keyed tables, including schema additions."""
    names = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    return {
        table
        for table in names
        if {"repo", "number"}.issubset(schema_columns(conn, table))
    }


def schema_tables(conn):
    return {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }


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

    def test_subject_keyed_schema_is_classified_without_false_positives(self):
        conn = connect(self.db)
        try:
            init_schema(conn)
            observed = repo_number_tables(conn)
            self.assertEqual(
                observed & OPERATIONAL_REPO_NUMBER_TABLES,
                OPERATIONAL_REPO_NUMBER_TABLES,
            )
            self.assertEqual(
                observed - OPERATIONAL_REPO_NUMBER_TABLES,
                ITEM_TABLES,
                "a new repo/number table needs an evidence or operational classification",
            )
            self.assertTrue(
                OPERATIONAL_REPO_NUMBER_TABLES.isdisjoint(ITEM_TABLES),
                "operational feed tables must not be fingerprinted as item evidence",
            )
        finally:
            conn.close()

    def test_every_schema_table_has_an_explicit_tracking_classification(self):
        conn = connect(self.db)
        try:
            init_schema(conn)
            operational = {
                table
                for table in schema_tables(conn)
                if table in OPERATIONAL_TABLES
                or any(table.startswith(prefix) for prefix in OPERATIONAL_TABLE_PREFIXES)
            }
            self.assertEqual(
                schema_tables(conn) - ITEM_TABLES - NON_ITEM_EVIDENCE_TABLES - operational,
                set(),
                "a new schema table needs an explicit tracking or operational classification",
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
