"""A timestamp tie must not be used to order conflicting rename witnesses."""

import argparse
from unittest.mock import patch

from fixtures import REPO, TempDBTest
from tests.test_rename_chain_queries import _file, _record_pr
from zaxbygraph import cli, derive, mcp_server, query
from zaxbygraph.db import connect
from zaxbygraph.renames import Renames


class RenameTimeBoundaryTests(TempDBTest):
    def test_boundary_tie_lookup_seeks_by_path(self) -> None:
        _record_pr(self.conn, REPO, 748, 10, [_file("A.py")])
        _record_pr(self.conn, REPO, 749, 20, [_file("B.py", previous="A.py")])
        statements = []
        self.conn.set_trace_callback(statements.append)
        try:
            Renames(self.conn, REPO)
        finally:
            self.conn.set_trace_callback(None)
        boundary_lookup, = [
            sql for sql in statements if sql.startswith("WITH b(path, branch, stamp, number)")
        ]
        plan = [
            row[3] for row in self.conn.execute("EXPLAIN QUERY PLAN " + boundary_lookup)
        ]
        self.assertTrue(
            any("idx_pr_files_path" in detail and "path=?" in detail for detail in plan),
            plan,
        )

    def test_reads_do_not_end_caller_transaction(self) -> None:
        _record_pr(self.conn, REPO, 748, 10, [_file("A.py")])
        self.conn.execute("UPDATE items SET title='pending' WHERE repo=? AND number=748", (REPO,))
        query.file_history(self.conn, "A.py", repo=REPO)
        query.churn(self.conn, repo=REPO)
        derive.coupling(self.conn, REPO, "A.py")
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        title = self.conn.execute("SELECT title FROM items WHERE repo=? AND number=748", (REPO,)).fetchone()[0]
        self.assertNotEqual(title, "pending")

    def test_cli_path_resolution_and_history_share_snapshot(self) -> None:
        _record_pr(self.conn, REPO, 749, 10, [_file("only.py")])
        original_resolve = cli.resolve_file_history_path
        def resolve_then_remove(conn, repo, path):
            normalized = original_resolve(conn, repo, path)
            self.conn.execute("DELETE FROM pr_files WHERE repo=? AND number=749", (REPO,))
            self.conn.commit()
            return normalized

        captured = []
        with patch.object(cli, "_open_for_read", side_effect=lambda *_: (connect(self.db_path), REPO, self.db_path)), \
             patch.object(cli, "resolve_file_history_path", side_effect=resolve_then_remove), \
             patch.object(cli, "_freshness", return_value=None), \
             patch.object(cli, "_identity_line", return_value=None), \
             patch.object(cli, "emit_result", side_effect=lambda _args, data, **_kw: captured.append(data)):
            self.assertEqual(cli.cmd_file_history(argparse.Namespace(path="only.py", limit=30)), 0)
        self.assertEqual([r["number"] for r in captured[0]["entries"]], [749])

    def test_public_reads_use_one_snapshot_across_rename_and_rows(self) -> None:
        self.conn.execute("PRAGMA journal_mode=WAL")
        for index, surface in enumerate(("history", "cli_churn", "mcp_churn", "coupling")):
            with self.subTest(surface=surface):
                repo = f"owner/snapshot-{index}"
                _record_pr(self.conn, repo, 751, 10, [_file("A.py"), _file("other.py")])
                _record_pr(self.conn, repo, 752, 20, [_file("B.py", previous="A.py"), _file("other.py")])
                old_title = self.conn.execute(
                    "SELECT title FROM items WHERE repo=? AND number=752", (repo,),
                ).fetchone()[0]
                writer = self.conn

                class RacingRenames(Renames):
                    def __init__(self, conn, slug):
                        super().__init__(conn, slug)
                        writer.execute("UPDATE items SET title='new title' WHERE repo=? AND number=752", (repo,))
                        writer.execute("UPDATE pr_files SET previous_path_retained=1 WHERE repo=? AND number=752 AND path='B.py'", (repo,))
                        writer.execute("DELETE FROM pr_files WHERE repo=? AND number=751 AND path='A.py'", (repo,))
                        writer.commit()

                def reader():
                    return connect(self.db_path)

                args = argparse.Namespace(path="B.py", limit=30, merged_only=False)
                captured = []
                def capture(_args, data, **_kwargs):
                    captured.append(data)

                with patch.object(query, "Renames", RacingRenames), patch.object(derive, "Renames", RacingRenames):
                    if surface == "mcp_churn":
                        with patch.object(mcp_server, "_resolve_target", return_value=(repo, self.db_path)), \
                             patch.object(mcp_server, "_open_corpus", side_effect=lambda *_: reader()), \
                             patch.object(mcp_server, "_read_envelope", side_effect=lambda _c, _r, _p, data, *_a: data):
                            result = mcp_server._tool_churn({}, None)
                    else:
                        with patch.object(cli, "_open_for_read", side_effect=lambda *_: (reader(), repo, self.db_path)), \
                             patch.object(cli, "_freshness", return_value=None), \
                             patch.object(cli, "_identity_line", return_value=None), \
                             patch.object(cli, "emit_result", side_effect=capture):
                            command = {"history": cli.cmd_file_history, "cli_churn": cli.cmd_churn,
                                       "coupling": cli.cmd_coupling}[surface]
                            self.assertEqual(command(args), 0)
                            result = captured[0]
                if surface == "history":
                    entries = {r["number"]: r for r in result["entries"]}
                    self.assertEqual(set(entries), {751, 752})
                    self.assertEqual(entries[752]["title"], old_title)
                    self.assertFalse(result["rename_lineage"]["retained"])
                elif surface in ("cli_churn", "mcp_churn"):
                    row = next(r for r in result if r["path"] == "B.py")
                    self.assertEqual(row["prs"], 2)
                    self.assertFalse(row["rename_lineage"]["retained"])
                else:
                    row = next(r for r in result["results"] if r["path"] == "other.py")
                    self.assertEqual(row["support"], 2)
                    self.assertFalse(result["rename_lineage"]["retained"])

    def test_touch_tied_with_rename_is_ambiguous_on_both_spellings(self) -> None:
        # Number order is not merge order, and the touch can occur on either
        # side of the witness. Neither case permits the touch into the chain.
        for side, touch_path in enumerate(("A.py", "B.py")):
            for order, (touch_number, rename_number) in enumerate(((742, 743), (743, 742))):
                with self.subTest(touch_path=touch_path, touch_number=touch_number):
                    repo = f"owner/tie-{side}-{order}"
                    _record_pr(self.conn, repo, 741, 10, [_file("A.py")])
                    _record_pr(self.conn, repo, rename_number, 20, [_file("B.py", previous="A.py")])
                    _record_pr(self.conn, repo, touch_number, 20, [_file(touch_path)])
                    for requested in ("A.py", "B.py"):
                        history = query.file_history(self.conn, requested, repo=repo)
                        numbers = {row["number"] for row in history["entries"]}
                        self.assertEqual(numbers, {741, rename_number})
                        self.assertTrue(history["rename_lineage"]["ambiguous"])
                        self.assertEqual(len(history["rename_lineage"]["witnesses"]), 1)

    def test_strictly_earlier_touch_is_in_verified_chain(self) -> None:
        _record_pr(self.conn, REPO, 744, 10, [_file("A.py")])
        _record_pr(self.conn, REPO, 745, 19, [_file("A.py")])
        _record_pr(self.conn, REPO, 746, 20, [_file("B.py", previous="A.py")])
        history = query.file_history(self.conn, "B.py", repo=REPO)
        self.assertEqual({r["number"] for r in history["entries"]}, {744, 745, 746})
        self.assertFalse(history["rename_lineage"]["ambiguous"])

    def test_unmerged_literal_churn_reports_unresolved_rename(self) -> None:
        _record_pr(self.conn, REPO, 747, 20, [_file("draft.py", previous="old.py")])
        self.conn.execute("UPDATE items SET merged_at=NULL WHERE repo=? AND number=747", (REPO,))
        row = next(r for r in query.churn(self.conn, repo=REPO) if r["path"] == "draft.py")
        self.assertEqual(row["prs"], 1)
        self.assertTrue(row["rename_lineage"]["unresolved"])
        self.assertEqual(row["rename_lineage"]["witnesses"], [])

    def test_same_merge_time_does_not_bridge_predecessor_generations(self) -> None:
        changes = (
            (731, 10, _file("A.py")),
            (732, 20, _file("B.py", previous="A.py")),
            (733, 20, _file("C.py", previous="B.py")),
            (734, 30, _file("D.py", previous="C.py")),
            (735, 40, _file("D.py")),
        )
        for number, merged_at, record in changes:
            _record_pr(self.conn, REPO, number, merged_at, [record])

        history = query.file_history(self.conn, "D.py", repo=REPO)
        self.assertEqual(
            [row["number"] for row in history["entries"]],
            [735, 734, 733],
            "ordered C→D is usable, but tied A→B→C cannot establish B's generation",
        )
        self.assertTrue(history["rename_lineage"]["ambiguous"])
        churn = next(row for row in query.churn(self.conn, repo=REPO) if row["path"] == "D.py")
        self.assertTrue(churn["rename_lineage"]["ambiguous"])
        self.assertTrue(derive.coupling(self.conn, REPO, "D.py")["rename_lineage"]["ambiguous"])

    def test_previous_name_of_unmerged_rename_reports_unresolved_lineage(self) -> None:
        _record_pr(self.conn, REPO, 736, 50, [_file("draft.py", previous="old.py")])
        self.conn.execute(
            "UPDATE items SET merged_at=NULL WHERE repo=? AND number=736", (REPO,),
        )
        path = query.resolve_file_history_path(self.conn, REPO, "old.py")
        history = query.file_history(self.conn, path, repo=REPO)
        self.assertEqual(history["entries"], [])
        self.assertTrue(history["rename_lineage"]["unresolved"])
