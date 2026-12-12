"""Test-only guard proving evidence writes stay inside tracked callbacks."""
from __future__ import annotations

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


def _token_text(token: str) -> str:
    # Quoted identifiers can legally be named like DML keywords.  Keep their
    # quotedness in the receipt token so they cannot become false operations.
    return token[1:] if token.startswith("\x00") else token


def _sql_tokens(sql: str):
    """Yield top-level SQL identifiers while ignoring literals and comments.

    This is deliberately a small trace-receipt parser, not a SQL grammar.  It
    only needs the first top-level DML verb and its target table, but it must
    not mistake a word in a CTE body, string literal, or comment for a write.
    """
    tokens = []
    depth = 0
    index = 0
    while index < len(sql):
        char = sql[index]
        if char.isspace():
            index += 1
            continue
        if sql.startswith("--", index):
            newline = sql.find("\n", index + 2)
            index = len(sql) if newline < 0 else newline + 1
            continue
        if sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            index = len(sql) if end < 0 else end + 2
            continue
        if char == "'":
            index += 1
            while index < len(sql):
                if sql[index] == "'":
                    if index + 1 < len(sql) and sql[index + 1] == "'":
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if char in ('"', "`"):
            quote = char
            index += 1
            value = []
            while index < len(sql):
                if sql[index] == quote:
                    if index + 1 < len(sql) and sql[index + 1] == quote:
                        value.append(quote)
                        index += 2
                        continue
                    index += 1
                    break
                value.append(sql[index])
                index += 1
            tokens.append(("\x00" + "".join(value), depth))
            continue
        if char == "[":
            end = sql.find("]", index + 1)
            if end < 0:
                return tokens
            tokens.append(("\x00" + sql[index + 1:end], depth))
            index = end + 1
            continue
        if char == "(":
            depth += 1
            index += 1
            continue
        if char == ")":
            depth = max(0, depth - 1)
            index += 1
            continue
        if char == ".":
            tokens.append((char, depth))
            index += 1
            continue
        if char.isalpha() or char in "_$":
            end = index + 1
            while end < len(sql) and (sql[end].isalnum() or sql[end] in "_$"):
                end += 1
            tokens.append((sql[index:end], depth))
            index = end
            continue
        index += 1
    return tokens


def _trace_write_table(sql: str) -> tuple[str, str]:
    """Return the operation and target of a traced top-level DML statement."""
    tokens = _sql_tokens(sql)
    first = next(
        (_token_text(token).upper() for token, depth in tokens if depth == 0),
        "",
    )
    if first not in {"WITH", "INSERT", "REPLACE", "UPDATE", "DELETE"}:
        return "", ""
    for index, (word, depth) in enumerate(tokens):
        text = _token_text(word)
        if depth != 0 or word.startswith("\x00") or text.upper() not in {"INSERT", "REPLACE", "UPDATE", "DELETE"}:
            continue
        operation = text.upper()
        next_index = index + 1
        if operation in {"INSERT", "UPDATE"} and next_index < len(tokens):
            if tokens[next_index][1] == 0 and _token_text(tokens[next_index][0]).upper() == "OR":
                next_index += 2  # conflict policy, e.g. OR ABORT/REPLACE
        keyword = "FROM" if operation == "DELETE" else "INTO" if operation in {"INSERT", "REPLACE"} else None
        if keyword is not None:
            if next_index >= len(tokens) or tokens[next_index][1] != 0:
                return "", ""
            if _token_text(tokens[next_index][0]).upper() != keyword:
                return "", ""
            next_index += 1
        if next_index >= len(tokens) or tokens[next_index][1] != 0:
            return "", ""
        table = _token_text(tokens[next_index][0])
        if next_index + 2 < len(tokens) and tokens[next_index + 1][0] == ".":
            table = _token_text(tokens[next_index + 2][0])
        return operation, table.lower()
    return "", ""


def install_evidence_trace(conn: sqlite3.Connection) -> list[tuple[str, bool, str]]:
    """Trace executed writes; this intentionally observes rather than blocks."""
    state = {"tracking": False}
    writes: list[tuple[str, bool, str]] = []

    def trace(sql: str) -> None:
        normalized = " ".join(sql.strip().split())
        tokens = _sql_tokens(sql)
        first = next((_token_text(token).upper() for token, depth in tokens if depth == 0), "")
        if first in {"ROLLBACK", "COMMIT", "END"}:
            state["tracking"] = False
        operation, table = _trace_write_table(sql)
        if table == "zc_tracking":
            state["tracking"] = operation in {"INSERT", "REPLACE"}
        elif table in EVIDENCE_TABLES:
            writes.append((table, state["tracking"], normalized))

    conn.set_trace_callback(trace)
    # The list is the receipt consumed by tests; keep state private to callback.
    return writes


class ChangeCursorAuthorizerTests(ChangeCursorSupport, unittest.TestCase):
    def test_malformed_dml_trace_receipts_keep_tuple_shape(self) -> None:
        """Malformed trace inputs do not break the observer's tuple contract."""
        for sql in ("INSERT", "DELETE FROM", "INSERT OR REPLACE"):
            self.assertEqual(_trace_write_table(sql), ("", ""))

    def test_cte_prefixed_tracking_activation_marks_evidence_writes_tracked(self) -> None:
        """The test trace recognizes a CTE-prefixed tracker activation."""
        self._seed()
        conn = connect(self.db)
        try:
            conn.execute("CREATE TEMP TABLE zc_tracking (active INTEGER NOT NULL)")
            writes = install_evidence_trace(conn)
            conn.execute(
                "WITH activation(active) AS (VALUES (1)) "
                "INSERT INTO zc_tracking SELECT active FROM activation"
            )
            conn.execute(
                "INSERT INTO actors(login, html_url, is_bot) VALUES ('cte-trace', NULL, 0)"
            )
            # SQLite repeats the outer statement in the trace when epoch
            # triggers execute. Every observation must still be tracked.
            self.assertEqual({(table, tracked) for table, tracked, _ in writes}, {("actors", True)})
        finally:
            conn.close()

    def test_conflict_and_cte_write_forms_are_detected_without_literal_false_positives(self) -> None:
        self._seed()
        conn = connect(self.db)
        try:
            writes = install_evidence_trace(conn)
            conn.execute(
                "INSERT OR ABORT INTO actors(login, html_url, is_bot) VALUES (?, ?, ?)",
                ("conflict-abort", None, 0),
            )
            conn.execute(
                "UPDATE OR REPLACE main.items SET title = title "
                "WHERE repo = ? AND number = 1",
                (REPO,),
            )
            conn.execute(
                "WITH doomed AS (SELECT pk FROM comments WHERE repo = ?) "
                "DELETE FROM comments WHERE pk IN (SELECT pk FROM doomed)",
                (REPO,),
            )
            conn.execute(
                "WITH literal(value) AS (VALUES ('DELETE FROM items')) "
                "SELECT value FROM literal"
            ).fetchone()
            evidence = [row for row in writes if row[0] in EVIDENCE_TABLES]
            self.assertEqual({table for table, _tracked, _sql in evidence}, {"actors", "items", "comments"})
            self.assertTrue(all(not tracked for _table, tracked, _sql in evidence))
            self.assertTrue(any("INSERT OR ABORT" in sql for _table, _tracked, sql in evidence))
            self.assertTrue(any("UPDATE OR REPLACE" in sql for _table, _tracked, sql in evidence))
            self.assertTrue(any(sql.startswith("WITH doomed") for _table, _tracked, sql in evidence))
        finally:
            conn.close()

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
