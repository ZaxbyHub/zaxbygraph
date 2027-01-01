"""Review-feedback hardening tests for the issue #6 edge contract (PR #14
swarm-pr-review round), and — since PR #98 — the Stage-B feedback probes
(FB-01 hint-probe caching, FB-07 README bundle wording, FB-15 retry
negation, FB-17 clean-exit mapping) appended below the original classes.
These live in a NEW module because the four
checkpoint-frozen files (test_edges.py, test_migrations.py, test_extract.py,
test_store.py) are byte-locked by the trace manifest — the counterparts these
tests strengthen live there, and the manifest anchors whole-file blobs.

Covers: the edges unique-key discriminator (source alone, not evidence),
NULL-evidence survival through the v4→v5 rebuild, the foreign closing-ref
drop under its repo-qualified spelling, and the title-only revert reverse
pass (both ingest orders converge)."""
from __future__ import annotations

import sqlite3
import unittest

from fixtures import TempDBTest, issue, pull
from test_migrations import V4_SCHEMA_SQL
from zaxbygraph.db import CURRENT_USER_VERSION, connect, init_schema
from zaxbygraph.store import ingest_item

REPO = "zaxbyhub/zaxbygraph"


class UniqueKeyDiscriminatorTests(unittest.TestCase):
    """PRR-025: the frozen C6 test's final insert changes source AND
    evidence, so a UNIQUE(...,evidence) key would pass it. The insert here
    differs ONLY by source."""

    def test_source_alone_permits_the_duplicate(self) -> None:
        db_path = self.dir() / "history.db"
        conn = connect(db_path)
        try:
            # Seed at the genuine v4 shape (no source column yet).
            conn.executescript(V4_SCHEMA_SQL)
            conn.execute("PRAGMA user_version = 4")
            # Seed with the genuine v4 vocabulary: rel 'closes' backfills to
            # ('closes_keyword', 'keyword') through the migration, so the
            # discriminator rows below collide/insert against a REAL
            # backfilled row.
            conn.execute(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id,"
                " confidence, evidence)"
                " VALUES (?, 'item', '3', 'closes', 'item', '1',"
                " 'EXTRACTED', 'body closing keyword')",
                (REPO,),
            )
            conn.commit()
            init_schema(conn)
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0],
                CURRENT_USER_VERSION,
            )
            # Sanity: the backfilled row really is closes_keyword/keyword.
            self.assertEqual(
                tuple(
                    conn.execute(
                        "SELECT rel, source, evidence FROM edges"
                    ).fetchone()
                ),
                ("closes_keyword", "keyword", "body closing keyword"),
            )
            # Same 7-tuple except source: must insert cleanly under the
            # source-in-key contract...
            conn.execute(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id,"
                " confidence, evidence, source)"
                " VALUES (?, 'item', '3', 'closes_keyword', 'item', '1',"
                " 'EXTRACTED', 'body closing keyword', 'timeline')",
                (REPO,),
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0], 2
            )
            # ...and a row with the backfilled source but different evidence
            # must collide, proving source — not evidence — is the
            # discriminator.
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id,"
                    " confidence, evidence, source)"
                    " VALUES (?, 'item', '3', 'closes_keyword', 'item', '1',"
                    " 'EXTRACTED', 'other evidence', 'keyword')",
                    (REPO,),
                )
        finally:
            conn.close()

    def dir(self):
        import tempfile
        from pathlib import Path

        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        return Path(self._td.name)


class NullEvidenceMigrationTests(unittest.TestCase):
    """PRR-016: a v4 edges row with NULL evidence must survive the v4→v5
    rebuild with its evidence (NULL) and backfilled source intact."""

    def test_null_evidence_survives_the_rebuild(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "history.db"
            v4 = sqlite3.connect(str(db_path))
            try:
                v4.executescript(V4_SCHEMA_SQL)
                v4.execute("PRAGMA user_version = 4")
                v4.execute(
                    "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id,"
                    " confidence, evidence)"
                    " VALUES (?, 'item', '2', 'mentions', 'item', '1',"
                    " 'EXTRACTED', NULL)",
                    (REPO,),
                )
                v4.commit()
            finally:
                v4.close()
            conn = connect(db_path)
            try:
                init_schema(conn)
                row = conn.execute(
                    "SELECT rel, evidence, source FROM edges"
                ).fetchone()
                self.assertEqual(tuple(row), ("mentions", None, "keyword"))
            finally:
                conn.close()


class ForeignClosingRefDropTests(TempDBTest):
    """PRR-026 counterpart: the frozen C4 assertion counts only the bare
    '77'; the invariant is that a foreign closing reference is dropped under
    ANY id spelling, including the repo-qualified form."""

    def ingest(self, list_raw, *, pull_raw=None) -> None:
        self.conn.execute("BEGIN")
        ingest_item(
            self.conn,
            REPO,
            list_raw,
            pull_raw=pull_raw,
            issue_comments=[],
            review_comments=[],
            reviews=[],
            files=[],
            include_patches=False,
        )
        self.conn.commit()

    def test_foreign_closing_ref_stores_nothing_under_any_spelling(self) -> None:
        pr8 = issue(8, title="pr eight", kind="pr")
        pull8 = dict(
            pull(8),
            closing_issues_references=[
                {"number": 77, "repo": "Other/Repo"},
            ],
        )
        self.ingest(pr8, pull_raw=pull8)
        # No edge may reference 77 bare OR repo-qualified, in either direction.
        self.assertEqual(
            self.count(
                "SELECT COUNT(*) FROM edges WHERE src_id LIKE '%77' OR dst_id LIKE '%77'"
            ),
            0,
        )
        # And no closes edge may exist from this ingest at all: the only
        # closing reference was foreign.
        self.assertEqual(
            self.count("SELECT COUNT(*) FROM edges WHERE rel = 'closes'"), 0
        )


class PreV5ReadDegradeTests(unittest.TestCase):
    """PRR-001 regression pin: a pre-v5 database opened read-only (the way
    every read command opens it — reads NEVER migrate) must return item and
    related results WITHOUT the source column and WITH index_stale, instead
    of raising `no such column: source`. On the pre-fix code these calls
    raise OperationalError, so this test fails without the fix."""

    def build_v4_db(self):
        import tempfile
        from pathlib import Path

        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        db_path = Path(td.name) / "history.db"
        v4 = sqlite3.connect(str(db_path))
        try:
            v4.executescript(V4_SCHEMA_SQL)
            v4.execute("PRAGMA user_version = 4")
            v4.execute(
                "INSERT INTO items(id, repo, number, kind, title, body, state,"
                " author, created_at, updated_at, raw_json)"
                " VALUES (30000, ?, 7, 'issue', 'issue seven', '', 'open',"
                " 'alice', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '{}')",
                (REPO,),
            )
            v4.execute(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id,"
                " confidence, evidence)"
                " VALUES (?, 'item', '7', 'mentions', 'item', '8',"
                " 'EXTRACTED', 'body #N')",
                (REPO,),
            )
            v4.commit()
        finally:
            v4.close()
        return db_path

    def test_item_and_related_degrade_on_a_prev5_database(self) -> None:
        from zaxbygraph import query
        from zaxbygraph.db import open_existing

        conn = open_existing(self.build_v4_db())
        try:
            rec = query.item(conn, 7, repo=REPO)
            self.assertIsNotNone(rec)
            self.assertNotIn("source", rec["edges"][0])
            self.assertIs(rec["index_stale"], True)
            rel = query.related(conn, 7, repo=REPO)
            self.assertNotIn("source", rel["edges"][0])
            self.assertIs(rel["index_stale"], True)
        finally:
            conn.close()

    def test_open_pr_degrades_on_a_genuine_v4_database_without_writes(self) -> None:
        import hashlib
        import tempfile
        from pathlib import Path

        from zaxbygraph import query
        from zaxbygraph.db import open_existing

        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        db_path = Path(td.name) / "history.db"
        v4 = sqlite3.connect(str(db_path))
        try:
            v4.executescript(V4_SCHEMA_SQL)
            v4.execute("PRAGMA user_version = 4")
            v4.executemany(
                "INSERT INTO items(id, repo, number, kind, title, body, state,"
                " author, created_at, updated_at, draft, raw_json)"
                " VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, '{}')",
                [
                    (
                        30010,
                        REPO,
                        10,
                        "issue",
                        "issue ten",
                        "",
                        "alice",
                        "2026-01-01T00:00:00Z",
                        "2026-01-02T00:00:00Z",
                        0,
                    ),
                    (
                        30011,
                        REPO,
                        11,
                        "pr",
                        "open pull request",
                        "",
                        "bob",
                        "2026-01-03T00:00:00Z",
                        "2026-01-04T00:00:00Z",
                        1,
                    ),
                ],
            )
            v4.execute(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id,"
                " confidence, evidence)"
                " VALUES (?, 'item', '11', 'closes', 'item', '10',"
                " 'EXTRACTED', 'Fixes #10')",
                (REPO,),
            )
            v4.execute(
                "INSERT INTO reviews(repo, number, author, state, submitted_at, raw_json)"
                " VALUES (?, 11, 'reviewer', 'APPROVED',"
                " '2026-01-05T00:00:00Z', '{}')",
                (REPO,),
            )
            v4.commit()
        finally:
            v4.close()

        before = hashlib.sha256(db_path.read_bytes()).digest()
        conn = open_existing(db_path)
        try:
            all_rows = query.open_items(conn, kind=None, repo=REPO)
            pr_rows = query.open_items(conn, kind="pr", repo=REPO)
            issue_rows = query.open_items(conn, kind="issue", repo=REPO)

            self.assertEqual({row["number"] for row in all_rows}, {10, 11})
            self.assertEqual([row["number"] for row in pr_rows], [11])
            self.assertEqual([row["number"] for row in issue_rows], [10])

            pr = pr_rows[0]
            self.assertEqual(pr["closes"], [])
            self.assertEqual(pr["closes_keyword"], [])
            self.assertIs(pr["draft"], True)
            self.assertEqual(pr["created_at"], "2026-01-03T00:00:00Z")
            self.assertEqual(len(pr["latest_reviews"]), 1)
            self.assertEqual(pr["latest_reviews"][0]["author"], "reviewer")
        finally:
            conn.close()

        version_conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
        try:
            self.assertEqual(
                version_conn.execute("PRAGMA user_version").fetchone()[0],
                4,
            )
        finally:
            version_conn.close()
        self.assertEqual(hashlib.sha256(db_path.read_bytes()).digest(), before)

    def test_v5_item_and_related_carry_source_without_the_flag(self) -> None:
        import tempfile
        from pathlib import Path

        from zaxbygraph.store import ingest_item

        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        conn = connect(Path(td.name) / "history.db")
        try:
            init_schema(conn)
            conn.execute("BEGIN")
            ingest_item(
                conn,
                REPO,
                issue(7, title="issue seven", body="see #8"),
                pull_raw=None,
                issue_comments=[],
                review_comments=[],
                reviews=[],
                files=[],
                include_patches=False,
            )
            conn.commit()
            from zaxbygraph import query

            rec = query.item(conn, 7, repo=REPO)
            self.assertIs(rec["index_stale"], False)
            self.assertIn("source", rec["edges"][0])
            rel = query.related(conn, 7, repo=REPO)
            self.assertIs(rel["index_stale"], False)
        finally:
            conn.close()


class TitleRevertReversePassTests(TempDBTest):
    """PRR-007: the title-only revert edge is order-independent — the target's
    ingest completes a revert PR that ingested first, mirroring the
    merge-close reverse pass."""

    def ingest(self, list_raw) -> None:
        self.conn.execute("BEGIN")
        ingest_item(
            self.conn,
            REPO,
            list_raw,
            pull_raw=None,
            issue_comments=[],
            review_comments=[],
            reviews=[],
            files=[],
            include_patches=False,
        )
        self.conn.commit()

    def target_title_rows(self) -> list[tuple]:
        return [
            tuple(r)
            for r in self.conn.execute(
                "SELECT src_id, rel, dst_id, source FROM edges WHERE rel = 'reverts'"
            ).fetchall()
        ]

    def test_target_ingested_later_completes_the_edge(self) -> None:
        revert = issue(30, title='Revert "search returns zero hits"', kind="pr")
        self.ingest(revert)
        self.assertEqual(self.target_title_rows(), [])
        self.ingest(issue(4, title="search returns zero hits", kind="pr"))
        self.assertEqual(
            self.target_title_rows(), [("30", "reverts", "4", "keyword")]
        )

    def test_target_ingested_first_uses_the_forward_path(self) -> None:
        self.ingest(issue(4, title="search returns zero hits", kind="pr"))
        self.ingest(issue(30, title='Revert "search returns zero hits"', kind="pr"))
        self.assertEqual(
            self.target_title_rows(), [("30", "reverts", "4", "keyword")]
        )

    def test_reingest_does_not_duplicate(self) -> None:
        self.ingest(issue(4, title="search returns zero hits", kind="pr"))
        self.ingest(issue(30, title='Revert "search returns zero hits"', kind="pr"))
        self.ingest(issue(4, title="search returns zero hits", kind="pr"))
        self.assertEqual(len(self.target_title_rows()), 1)

    def test_unmerged_pr_gets_no_merged_commit_edge(self) -> None:
        """PRR-003: GitHub keeps a speculative test-merge sha on open PRs
        (REST); a merged_commit edge to it would be a false fact."""
        pr = issue(9, title="open pr", kind="pr")
        self.ingest(
            pr,
        )
        self.conn.execute("BEGIN")
        ingest_item(
            self.conn,
            REPO,
            pr,
            pull_raw=dict(
                pull(9),  # merged=False → merged_at None
                merge_commit_sha="ea365a3514ac50dddd923414b95fb1d09fb99c44",
                merged_by="someone",
            ),
            issue_comments=[],
            review_comments=[],
            reviews=[],
            files=[],
            include_patches=False,
        )
        self.conn.commit()
        self.assertEqual(
            self.count("SELECT COUNT(*) FROM edges WHERE rel = 'merged_commit'"), 0
        )
        self.assertEqual(
            self.count("SELECT COUNT(*) FROM edges WHERE rel = 'merged_by'"), 0
        )


# ==== PR #98 Stage-B feedback probes (FB-01/FB-07/FB-15/FB-17) ===============
#
# The discriminating checks the Stage-B engineer graded FAIL (no test of
# their own) at c36a90e. Helpers are imported from the frozen modules
# where they live (never edited). FB-10's wait-then-drain probe lives in
# tests/test_dead_stdout_early_arms.py beside the subprocess machinery.

import sys
import tempfile
from pathlib import Path

import zaxbygraph
from test_output_contract_docs_92_93 import (
    _mcp_server_section,
    _retry_wording_problems,
)
from test_output_contract_92_93_f import run_with_dead_flush, run_with_dead_stdout
from zaxbygraph import cli as cli_mod

_WORKTREE = Path(__file__).resolve().parents[1]


class Fb01HintProbeCachingTests(unittest.TestCase):
    """FB-01: the hint pass issues ONE DISTINCT probe per (table, column)
    however many out-of-vocabulary literals the statement compares on that
    column (an uncached pass probes once per literal)."""

    def test_one_distinct_probe_per_column_not_per_literal(self) -> None:
        from test_output_contract_92_93_e import seed_corpus
        from zaxbygraph import query as query_mod
        from zaxbygraph.db import connect_readonly_query

        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        db = Path(td.name) / "history.db"
        seed_corpus(db)
        conn = connect_readonly_query(db)
        self.addCleanup(conn.close)

        def run_counted(sql: str) -> tuple[int, list]:
            probes = {"n": 0}

            def _trace(statement: str) -> None:
                flat = " ".join(statement.split()).upper()
                if flat.startswith("SELECT DISTINCT") and '"ITEMS"' in flat:
                    probes["n"] += 1

            conn.set_trace_callback(_trace)
            try:
                hints = query_mod.run_sql(conn, sql).get("hints") or []
                return probes["n"], hints
            finally:
                conn.set_trace_callback(None)

        single_n, single_hints = run_counted(
            "SELECT number FROM items WHERE state = 'nope'"
        )
        two_n, two_hints = run_counted(
            "SELECT number FROM items WHERE state = 'nope' OR state = 'huh'"
        )
        self.assertEqual(len(single_hints), 1, "FB-01: fixture sanity — single literal hints")
        self.assertEqual(
            sorted(h["literal"] for h in two_hints),
            ["huh", "nope"],
            f"FB-01: both literals must be answered from the cached probe; got {two_hints!r}",
        )
        self.assertEqual(
            single_n, 2, f"FB-01: HEAD = warnings probe + ONE hint probe; got {single_n}"
        )
        self.assertEqual(
            two_n,
            single_n,
            f"FB-01: the two-literal read must issue the SAME probe count"
            f" ({single_n}) — one probe per (table, column), never per"
            f" literal; got {two_n} (an uncached pass answers 3)",
        )


class Fb07ReadmeBundleWordingTests(unittest.TestCase):
    """FB-07: the MCP-server section states the per-call budget override
    and no longer claims immutable defaults or the bundle boundary."""

    def test_budget_overridable_and_no_false_default_claims(self) -> None:
        readme = (_WORKTREE / "README.md").read_text(encoding="utf-8")
        section = _mcp_server_section(readme)
        self.assertTrue(section, "FB-07: the README must keep an '## MCP server' section")
        flat = " ".join(section.split())
        low = flat.lower()
        self.assertIn("budget_tokens", flat, "FB-07: the per-call budget override must be named")
        self.assertIn("overridable per call", low, "FB-07: the budget must be called overridable per call")
        self.assertNotIn(
            "immutable defaults", low,
            "FB-07: no 'immutable defaults' claim (the budget is overridable)",
        )
        self.assertNotIn(
            "do not cross the bundle boundary", low,
            "FB-07: the stale bundle-boundary claim must be gone",
        )


class Fb15RetryWordingNegationTests(unittest.TestCase):
    """FB-15: the exit-2/3 retry wording needs a REAL negation word —
    'notes on retry behavior' must not count (substring 'not')."""

    def test_notes_is_not_a_negation_word(self) -> None:
        problems = _retry_wording_problems(
            {
                "2": ["2", "no", "notes on retry behavior"],
                "3": ["3", "no", "never fixed by an unchanged retry"],
            }
        )
        self.assertTrue(
            any("exit-2" in p for p in problems),
            f"FB-15: 'notes on retry behavior' must be reported; got {problems!r}",
        )
        self.assertFalse(
            any("exit-3" in p for p in problems),
            f"FB-15: the genuinely negated row 3 must stay clean; got {problems!r}",
        )


class Fb17CleanExitMappingTests(unittest.TestCase):
    """FB-17: a bare SystemExit(None) (`sys.exit()`) is a CLEAN exit — the
    frozen dead-run helpers must map it to 0, never a synthetic 2."""

    def test_bare_system_exit_maps_to_zero(self) -> None:
        saved_main = cli_mod.main
        self.addCleanup(setattr, cli_mod, "main", saved_main)
        cli_mod.main = lambda argv: sys.exit()
        argv = ["status", "--format", "json"]
        code_out, _err, escaped = run_with_dead_stdout(argv)
        self.assertFalse(escaped, f"FB-17: dead-stdout leg escaped: {escaped!r}")
        self.assertEqual(code_out, 0, f"FB-17: dead-stdout runner must map None to 0; got {code_out!r}")
        code_flush, _err2, escaped2 = run_with_dead_flush(argv, BrokenPipeError("dead pipe"))
        self.assertFalse(escaped2, f"FB-17: dead-flush leg escaped: {escaped2!r}")
        self.assertEqual(code_flush, 0, f"FB-17: dead-flush runner must map None to 0; got {code_flush!r}")


if __name__ == "__main__":
    unittest.main()
