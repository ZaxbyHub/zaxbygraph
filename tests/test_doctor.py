"""Issue #2 acceptance (AC7): `doctor --consolidate` adopts the freshest
COMPLETE legacy corpus into the user-level store, leaving every original
untouched, and reports per-DB item and garbled-row counts.

Materialize verbatim as tests/test_doctor.py.

Pinned report payload (under the issue-#3 envelope's `data`; `ok` lives on
the envelope root):
    {"adopted": "<path of adopted DB or null>",
     "scanned": [{"path": str, "items": int, "garbled": int,
                  "complete": bool, "adopted": bool}, ...]}
Pinned semantics:
  * complete  = sync_state shows a finished full sync
                (full_sync_pending = 0 AND last_full_sync_at IS NOT NULL).
  * freshest  = greatest sync_state.issues_since among complete candidates.
  * --scan DIR is repeatable and contributes every file named history.db
    found under DIR (recursively), in addition to the repo-local candidates
    <repo-root>/.zaxbygraph/history.db and <repo-root>/.swarm/zaxbygraph/history.db.
  * garbled rows = rows whose text columns contain mojibake signatures
    (e.g. 'Ã' or 'â€') outside matched inline-code spans (quoted detector
    examples are not damage; unmatched backtick runs stay literal and
    their text still counts).
  * v1 candidates (no full_sync_pending column, user_version 0, pre-PR-1
    mixed-case repos) are adopted under the case-folded slug: the candidate
    file is copied and migrated on the copy; the original is never modified
    (plan-critic round 1 blocker 4).
  * re-consolidation replaces the slug's rows in the store (round 2
    blocker 2): no stale rows or watermark survive from a prior adoption.

Hermetic: temp dirs only, env restored, cwd restored, no network.
"""
from __future__ import annotations

import ast
import io
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from fixtures import FakeGitHubSource, issue
from test_migrations import V1_SCHEMA_SQL
from zaxbygraph.cli import main
from zaxbygraph.db import CURRENT_USER_VERSION, connect, init_schema
from zaxbygraph.doctor import (
    _UnreadableCandidate,
    _strip_inline_code,
    doctor,
    inspect,
    sqlite_recovery_diagnostics,
)
from zaxbygraph.github import GhApiSource, GitHubError
from zaxbygraph.sync import sync_repo

SLUG = "acme/widget"
ORIGIN_URL = "https://github.com/acme/widget.git"
MOJIBAKE_TITLE = "Broken title: rÃ©sumÃ© garbled"


def run_cmd(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


def git(*argv: str, cwd: Path) -> None:
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *argv],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, f"git {argv} failed:\n{proc.stderr}"


def read_only_rows(path: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [tuple(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


class DoctorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.home = self.root / "zaxbygraph-home"
        self.home.mkdir()
        self.scan_a = self.root / "scan-a"
        self.scan_b = self.root / "scan-b"
        (self.scan_a / "fresh").mkdir(parents=True)
        (self.scan_b / "stale").mkdir(parents=True)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        git("init", "-b", "main", cwd=self.checkout)
        git("config", "user.email", "t@example.com", cwd=self.checkout)
        git("config", "user.name", "Tester", cwd=self.checkout)
        (self.checkout / "README.md").write_text("probe\n", encoding="utf-8")
        git("add", "-A", cwd=self.checkout)
        git("commit", "-m", "init", cwd=self.checkout)
        git("remote", "add", "origin", ORIGIN_URL, cwd=self.checkout)
        self._saved_cwd = os.getcwd()
        self.addCleanup(os.chdir, self._saved_cwd)
        self._set_env("ZAXBYGRAPH_HOME", str(self.home))
        self._unset_env("ZAXBYGRAPH_DB")

    def _set_env(self, key: str, value: str) -> None:
        old = os.environ.get(key)

        def restore() -> None:
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

        os.environ[key] = value
        self.addCleanup(restore)

    def _unset_env(self, key: str) -> None:
        if key not in os.environ:
            return
        old = os.environ[key]
        del os.environ[key]
        self.addCleanup(lambda: os.environ.__setitem__(key, old))

    def _seed_complete(self, path: Path, items: list[tuple[int, str, str]]) -> None:
        """A legacy DB whose sync_state shows a finished full sync."""
        conn = connect(path)
        init_schema(conn)
        src = FakeGitHubSource()
        for number, title, updated in items:
            src.add_issue(issue(number, title=title, body="corpus", updated_at=updated))
        sync_repo(conn, src, SLUG)
        conn.close()

    def _seed_incomplete(self, path: Path) -> None:
        """A legacy DB that never finished a full sync (must never be adopted),
        carrying the newest watermark of all candidates on purpose."""
        conn = connect(path)
        init_schema(conn)
        conn.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, raw_json) "
            "VALUES (9105, ?, 5, 'issue', ?, 'open', '{}')",
            (SLUG, "incomplete corpus item"),
        )
        conn.execute(
            "INSERT INTO sync_state(repo, issues_since, item_count, full_sync_pending) "
            "VALUES (?, '2026-08-01T00:00:00Z', 1, 1)",
            (SLUG,),
        )
        conn.commit()
        conn.close()

    def test_reports_sqlite_recovery_diagnostics_and_candidate_journal_modes(self) -> None:
        """Version metadata guides recovery; it never alleges corruption.

        A database image does not carry the SQLite library that last wrote it,
        so doctor reports the current runtime once and each scanned image's
        inspection-copy journal-mode observation separately. Connection-local
        modes such as MEMORY are not reported as source-session facts. The
        supported backport releases and a vendor-formatted version exercise
        both sides of the advisory.
        """
        wal = self.scan_a / "fresh" / "history.db"
        delete = self.scan_b / "stale" / "history.db"
        memory = self.scan_b / "session-local" / "history.db"
        self._seed_complete(wal, [(501, "wal corpus", "2026-01-01T00:00:00Z")])
        self._seed_complete(delete, [(502, "delete corpus", "2026-01-02T00:00:00Z")])
        self._seed_complete(memory, [(503, "memory corpus", "2026-01-03T00:00:00Z")])
        for path, mode in ((wal, "WAL"), (delete, "DELETE"), (memory, "MEMORY")):
            conn = sqlite3.connect(str(path))
            try:
                got = conn.execute(f"PRAGMA journal_mode={mode}").fetchone()[0]
                self.assertEqual(got.lower(), mode.lower())
            finally:
                conn.close()

        store = self.home / "github.com" / "acme" / "widget" / "history.db"
        with mock.patch("zaxbygraph.doctor.sqlite3.sqlite_version", "3.49.1"):
            code, out, err = run_cmd([
                "doctor", "--repo", SLUG, "--db", str(store),
                "--scan", str(self.scan_a), "--scan", str(self.scan_b),
            ])
        self.assertEqual(code, 0, err)
        data = json.loads(out)["data"]
        diag = data["sqlite"]
        self.assertEqual(diag["library_version"], "3.49.1")
        advisory = diag["wal_reset_advisory"]
        self.assertEqual(advisory["status"], "potentially_affected")
        self.assertIn("sqlite.org/wal.html#the_wal_reset_bug", advisory["source"])
        self.assertIn("do not establish database damage", advisory["note"])
        journal_modes = {entry["path"]: entry["journal_mode"]
                         for entry in data["scanned"]}
        journal_scopes = {entry["path"]: entry["journal_mode_scope"]
                          for entry in data["scanned"]}
        self.assertEqual(journal_modes[str(wal)], "wal")
        self.assertEqual(journal_modes[str(delete)], "delete")
        self.assertEqual(
            journal_scopes,
            {path: "inspection_copy_connection" for path in journal_modes},
        )

        with mock.patch("zaxbygraph.doctor.sqlite3.sqlite_version", "3.44.6"):
            fixed = sqlite_recovery_diagnostics()["wal_reset_advisory"]
        self.assertEqual(fixed["status"], "upstream_fixed")
        with mock.patch("zaxbygraph.doctor.sqlite3.sqlite_version", "vendor-backport"):
            unknown = sqlite_recovery_diagnostics()["wal_reset_advisory"]
        self.assertEqual(unknown["status"], "unknown")

    def test_uninspected_candidate_has_null_journal_diagnostic_scope(self) -> None:
        """Candidates with no completed inspection report null observations."""
        unreadable = self.scan_a / "unreadable" / "history.db"
        unreadable.parent.mkdir(parents=True)
        unreadable.write_bytes(b"not a SQLite database")

        os.chdir(self.checkout)
        code, out, err = run_cmd([
            "doctor", "--repo", SLUG, "--scan", str(self.scan_a),
        ])

        self.assertEqual(code, 0, err)
        entries = {entry["path"]: entry for entry in json.loads(out)["data"]["scanned"]}
        entry = entries[str(unreadable)]
        self.assertTrue(entry["unreadable"])
        self.assertIsNone(entry["journal_mode"])
        self.assertIsNone(entry["journal_mode_scope"])

    def test_identity_check_failures_have_null_journal_observations(self) -> None:
        """Identity-check exits are uninspected, regardless of failure form."""
        candidate = self.scan_a / "identity" / "history.db"
        store = self.home / "store" / "history.db"
        self._seed_complete(candidate, [(504, "candidate", "2026-01-04T00:00:00Z")])
        self._seed_complete(store, [(505, "store", "2026-01-05T00:00:00Z")])

        for failure, reason in (
            (FileNotFoundError("gone"), "candidate disappeared during identity check"),
            (OSError("blocked"), "candidate identity check failed"),
        ):
            with self.subTest(failure=type(failure).__name__), mock.patch(
                "zaxbygraph.doctor.Path.samefile", side_effect=failure
            ):
                report = doctor(self.checkout, SLUG, store, [self.scan_a])
            entry = next(item for item in report["scanned"] if item["path"] == str(candidate))
            self.assertTrue(entry["unreadable"])
            self.assertIn(reason, entry["unreadable_reason"])
            self.assertIsNone(entry["journal_mode"])
            self.assertIsNone(entry["journal_mode_scope"])

    def test_late_unreadable_winner_keeps_completed_inspection_observations(self) -> None:
        """A later adoption failure does not erase a completed inspection."""
        candidate = self.scan_a / "late" / "history.db"
        store = self.home / "store" / "history.db"
        self._seed_complete(candidate, [(506, "candidate", "2026-01-06T00:00:00Z")])

        with mock.patch(
            "zaxbygraph.doctor.consolidate",
            side_effect=_UnreadableCandidate(
                candidate, "schema rejected after inspection"
            ),
        ):
            report = doctor(self.checkout, SLUG, store, [self.scan_a], consolidate_flag=True)

        entry = next(item for item in report["scanned"] if item["path"] == str(candidate))
        self.assertTrue(entry["unreadable"])
        self.assertIn("schema rejected after inspection", entry["unreadable_reason"])
        self.assertIsNotNone(entry["journal_mode"])
        self.assertEqual(entry["journal_mode_scope"], "inspection_copy_connection")

    def test_consolidate_adopts_freshest_complete_and_counts_garbled_rows(self) -> None:
        older = self.checkout / ".zaxbygraph" / "history.db"  # repo-local candidate
        fresh = self.scan_a / "fresh" / "history.db"  # found via --scan
        incomplete = self.scan_b / "stale" / "history.db"  # found via --scan
        self._seed_complete(older, [(1, "older widget item", "2026-02-01T00:00:00Z")])
        self._seed_complete(
            fresh,
            [
                (1, "first widget item", "2026-06-02T00:00:00Z"),
                (2, MOJIBAKE_TITLE, "2026-06-01T00:00:00Z"),
            ],
        )
        self._seed_incomplete(incomplete)

        os.chdir(self.checkout)
        code, out, err = run_cmd(
            [
                "doctor",
                "--consolidate",
                "--repo",
                SLUG,
                "--scan",
                str(self.scan_a),
                "--scan",
                str(self.scan_b),
                "--format",
                "json",
            ]
        )
        self.assertEqual(code, 0, err)
        report = json.loads(out)["data"]
        self.assertIs(json.loads(out)["ok"], True)
        # Resolved-form keys: see the WhereTests note on Windows 8.3 short
        # temp paths vs cwd-derived long paths.
        scanned = {str(Path(e["path"]).resolve()): e for e in report["scanned"]}
        self.assertEqual(len(scanned), 3, scanned)
        for path in (older, fresh, incomplete):
            self.assertIn(str(path.resolve()), scanned)
        # Older complete DB: reported, not adopted, no garbled rows.
        self.assertEqual(scanned[str(older.resolve())]["items"], 1)
        self.assertIs(scanned[str(older.resolve())]["complete"], True)
        self.assertIs(scanned[str(older.resolve())]["adopted"], False)
        self.assertEqual(scanned[str(older.resolve())]["garbled"], 0)
        # Fresher complete DB: adopted, and its mojibake row is counted.
        self.assertEqual(scanned[str(fresh.resolve())]["items"], 2)
        self.assertIs(scanned[str(fresh.resolve())]["complete"], True)
        self.assertIs(scanned[str(fresh.resolve())]["adopted"], True)
        self.assertGreaterEqual(scanned[str(fresh.resolve())]["garbled"], 1)
        # Incomplete DB: reported but never adopted, newest watermark or not.
        self.assertIs(scanned[str(incomplete.resolve())]["complete"], False)
        self.assertIs(scanned[str(incomplete.resolve())]["adopted"], False)
        self.assertEqual(str(Path(report["adopted"]).resolve()), str(fresh.resolve()))

        # The user-level store now holds the freshest corpus, mojibake intact.
        store = self.home / "github.com" / "acme" / "widget" / "history.db"
        self.assertTrue(store.exists(), f"store DB not created at {store}")
        titles = [r[0] for r in read_only_rows(store, "SELECT title FROM items ORDER BY number")]
        self.assertEqual(titles, ["first widget item", MOJIBAKE_TITLE])

        # Every original is untouched: copy, never move or delete.
        self.assertTrue(older.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(incomplete.exists())
        self.assertEqual(len(read_only_rows(older, "SELECT id FROM items")), 1)
        self.assertEqual(len(read_only_rows(fresh, "SELECT id FROM items")), 2)
        self.assertEqual(len(read_only_rows(incomplete, "SELECT id FROM items")), 1)

    def _seed_v1_mixed_case(self, path: Path) -> None:
        """A pre-PR-1 legacy DB built from the GENUINE v1 DDL (the same
        V1_SCHEMA_SQL tests/test_migrations.py froze from base e2ef892 -
        plan-critic round-3 blocker 2: a phantom reduced schema would break
        connect+init_schema's own index/fold SQL). user_version 0, no
        full_sync_pending column, mixed-case repo value: exactly what
        adoption must canonicalize (plan-critic round 1 blocker 4)."""
        conn = sqlite3.connect(str(path))
        try:
            conn.executescript(V1_SCHEMA_SQL)
            conn.execute(
                "INSERT INTO sync_state(repo, issues_since, last_full_sync_at, item_count) "
                "VALUES ('Acme/Widget', '2026-07-05T00:00:00Z', '2026-07-05T00:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO items(id, repo, number, kind, title, body, labels_text, "
                "state, author, created_at, updated_at, raw_json) "
                "VALUES (300, 'Acme/Widget', 1, 'issue', 'mixed case v1 item', "
                "'corpus', '', 'open', 'alice', '2026-07-01T00:00:00Z', "
                "'2026-07-05T00:00:00Z', '{}')"
            )
            conn.execute("PRAGMA user_version = 0")
            conn.commit()
        finally:
            conn.close()

    def test_consolidate_adopts_v1_mixed_case_corpus(self) -> None:
        """A v1, mixed-case candidate adopts under the folded slug and the
        folded rows serve reads; the original file is untouched."""
        legacy = self.scan_a / "v1" / "history.db"
        legacy.parent.mkdir(parents=True)
        self._seed_v1_mixed_case(legacy)

        os.chdir(self.checkout)
        code, out, err = run_cmd(
            ["doctor", "--consolidate", "--repo", SLUG, "--scan", str(self.scan_a),
             "--format", "json"]
        )
        self.assertEqual(code, 0, err)
        report = json.loads(out)["data"]
        self.assertIs(json.loads(out)["ok"], True)
        self.assertEqual(str(Path(report["adopted"])), str(legacy))

        store = self.home / "github.com" / "acme" / "widget" / "history.db"
        self.assertTrue(store.exists())
        rows = read_only_rows(store, "SELECT repo, title FROM items")
        self.assertEqual(rows, [("acme/widget", "mixed case v1 item")])

        # The folded corpus serves a default read from the checkout.
        code, out, err = run_cmd(["item", "1", "--format", "json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["data"]["title"], "mixed case v1 item")

        # Original untouched: still v1, still mixed case, still one item.
        self.assertEqual(int(read_only_rows(legacy, "PRAGMA user_version")[0][0]), 0)
        self.assertEqual(
            read_only_rows(legacy, "SELECT repo, number FROM items"),
            [("Acme/Widget", 1)],
        )

    def test_reconsolidation_replaces_slug_rows(self) -> None:
        """Round-2 critic blocker 2: re-consolidation must replace the
        slug's rows - no stale items or watermark survive from the first
        adoption."""
        first = self.scan_a / "first" / "history.db"
        second = self.scan_a / "second" / "history.db"
        first.parent.mkdir(parents=True)
        second.parent.mkdir(parents=True)
        self._seed_complete(
            first,
            [
                (1, "first widget item", "2026-06-02T00:00:00Z"),
                (2, "second widget item", "2026-06-01T00:00:00Z"),
            ],
        )

        os.chdir(self.checkout)
        argv = ["doctor", "--consolidate", "--repo", SLUG, "--scan", str(self.scan_a),
                "--format", "json"]
        code, out, err = run_cmd(argv)
        self.assertEqual(code, 0, err)
        store = self.home / "github.com" / "acme" / "widget" / "history.db"
        self.assertEqual(
            len(read_only_rows(store, "SELECT id FROM items")), 2, "first adoption"
        )

        # A NEWER corpus arrives afterwards: re-consolidation adopts it and
        # the store must hold exactly its corpus (stale rows gone, watermark
        # new). Round-3 blocker 1: the second candidate must be seeded
        # BETWEEN the two identical invocations, or the test would demand
        # different results from identical inputs.
        self._seed_complete(second, [(1, "newer widget item", "2026-08-09T00:00:00Z")])
        code, out, err = run_cmd(argv)
        self.assertEqual(code, 0, err)
        # Select on (number, title), not items.id: the fixtures assign
        # GitHub id 10_000 + number and adoption keeps GitHub ids
        # (plan-critic round-4 blocker B1').
        rows = read_only_rows(store, "SELECT number, title FROM items ORDER BY number")
        self.assertEqual(rows, [(1, "newer widget item")])
        wm = read_only_rows(store, "SELECT issues_since FROM sync_state WHERE repo = 'acme/widget'")
        self.assertEqual(wm, [("2026-08-09T00:00:00Z",)])


        """Issue #19 healing trigger end-to-end: a v5 candidate holding the
        duplicate closes pair adopts through doctor --consolidate, and the
        adopted store comes out collapsed (one row, both provenances) at
        user_version 6 with the partial index installed. The candidate is
        built at the true v5 shape (current tables, index dropped, version
        stamped back to 5) so _MigratedCopy exercises the real v5->v6 path."""
    def test_consolidate_collapses_v5_duplicate_closes_pairs(self) -> None:
        """Issue #19 healing trigger end-to-end: a v5 candidate holding the
        duplicate closes pair adopts through doctor --consolidate, and the
        adopted store comes out collapsed (one row, both provenances) at
        user_version 6 with the partial index installed. The candidate is
        built at the true v5 shape (current tables, index dropped, version
        stamped back to 5) so _MigratedCopy exercises the real v5->v6 path."""
        legacy = self.scan_a / "v5dup" / "history.db"
        legacy.parent.mkdir(parents=True)
        self._seed_complete(legacy, [(6, "closed issue", "2026-10-05T00:00:00Z")])
        conn = sqlite3.connect(str(legacy))
        try:
            conn.execute("DROP INDEX IF EXISTS ux_edges_closes_pair")
            conn.execute(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id,"
                " confidence, evidence, source)"
                " VALUES (?, 'item', '14', 'closes', 'item', '6',"
                " 'EXTRACTED', 'closingIssuesReferences', 'closing_ref')",
                (SLUG,),
            )
            conn.execute(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id,"
                " confidence, evidence, source)"
                " VALUES (?, 'item', '14', 'closes', 'item', '6',"
                " 'EXTRACTED', 'timeline closed event 2026-10-05T07:18:55Z', 'timeline')",
                (SLUG,),
            )
            conn.execute("PRAGMA user_version = 5")
            conn.commit()
        finally:
            conn.close()

        os.chdir(self.checkout)
        code, out, err = run_cmd(
            ["doctor", "--consolidate", "--repo", SLUG, "--scan", str(self.scan_a),
             "--format", "json"]
        )
        self.assertEqual(code, 0, err)
        report = json.loads(out)["data"]
        self.assertIs(json.loads(out)["ok"], True)
        self.assertEqual(str(Path(report["adopted"])), str(legacy))

        store = self.home / "github.com" / "acme" / "widget" / "history.db"
        self.assertTrue(store.exists())
        self.assertEqual(
            int(read_only_rows(store, "PRAGMA user_version")[0][0]),
            CURRENT_USER_VERSION,
        )
        rows = read_only_rows(
            store,
            "SELECT source, evidence FROM edges"
            " WHERE rel = 'closes' AND src_id = '14' AND dst_id = '6'",
        )
        self.assertEqual(len(rows), 1, "exactly one closes row adopts for the pair")
        self.assertEqual(rows[0][0], "closing_ref")
        self.assertIn("closingIssuesReferences", rows[0][1])
        self.assertIn("timeline closed event", rows[0][1])
        index_names = [
            r[0]
            for r in read_only_rows(
                store,
                "SELECT name FROM sqlite_master WHERE type = 'index'"
                " AND tbl_name = 'edges'",
            )
        ]
        self.assertTrue(
            any(str(n).startswith("ux_edges_closes_pair") for n in index_names),
            index_names,
        )

        # The ORIGINAL v5 candidate is untouched: adoption migrates its temp
        # copy, never the user's file (the module's own documented rule) —
        # with v6 now collapsing rows on the copy, an in-place regression
        # would destroy the only pre-v6 backup this file holds.
        self.assertEqual(
            int(read_only_rows(legacy, "PRAGMA user_version")[0][0]),
            5,
            "original candidate must still be at user_version 5",
        )
        self.assertEqual(
            len(read_only_rows(
                legacy,
                "SELECT * FROM edges WHERE rel = 'closes'"
                " AND src_id = '14' AND dst_id = '6'",
            )),
            2,
            "original candidate must still hold both duplicate rows",
        )


class GarbledQuotedPatternTests(unittest.TestCase):
    """Epic #8 gate: quoted detector byte patterns stop counting as garbled;
    real mojibake keeps counting. Drives the PRODUCTION scan leg
    (doctor.inspect) so the count under test is the number the doctor
    report publishes."""

    def _inspect_store(self, rows: list[tuple[int, str, str]]) -> dict:
        """Seed a complete store with (number, title, body) rows and run the
        real doctor.inspect on it."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            db = Path(td) / "history.db"
            conn = connect(db)
            init_schema(conn)
            src = FakeGitHubSource()
            for number, title, body in rows:
                src.add_issue(issue(number, title=title, body=body))
            sync_repo(conn, src, SLUG)
            conn.close()
            report = inspect(db, SLUG)
            self.assertIsNotNone(report)
            return report

    def test_quoted_patterns_only_are_not_garbled(self) -> None:
        # The #1/#2 shape: the only pattern hits are inside inline code.
        report = self._inspect_store(
            [
                (1, "detector notes", "an em dash stored as `â€”` (quoted)"),
                (2, "ac rows", "garbled-row counts (rows matching `Ã` / `â€`)"),
            ]
        )
        self.assertEqual(report["garbled"], 0)

    def test_real_mojibake_without_backticks_still_counted(self) -> None:
        report = self._inspect_store([(1, MOJIBAKE_TITLE, "corpus")])
        self.assertEqual(report["garbled"], 1)

    def test_real_mojibake_after_unmatched_backtick_still_counted(self) -> None:
        # GFM example 358: an unmatched backtick string is literal content.
        report = self._inspect_store(
            [(1, "title", "unmatched ` then rÃ©sumÃ© garbled")]
        )
        self.assertEqual(report["garbled"], 1)

    def test_mojibake_inside_matched_span_is_excluded(self) -> None:
        # The deliberate trade-off: a MATCHED span's contents are detector
        # vocabulary, not damage.
        report = self._inspect_store([(1, "title", "see `rÃ©sumÃ©` here")])
        self.assertEqual(report["garbled"], 0)

    def test_gfm_359_unmatched_then_matched_double_span(self) -> None:
        # GFM example 359: the leading single backtick is literal; the
        # double-backtick run pair still forms a span and is suppressed.
        report = self._inspect_store([(1, "title", "lead ` here ``Ã`` tail")])
        self.assertEqual(report["garbled"], 0)

    def test_mixed_quoted_and_real_mojibake_counts_once(self) -> None:
        report = self._inspect_store(
            [(1, MOJIBAKE_TITLE, "quoted `Ã` plus real rÃ©sumÃ© outside")]
        )
        self.assertEqual(report["garbled"], 1)

    def _inspect_raw_store(self, rows: list[tuple[int, str, object, object]]) -> dict:
        """Seed a store with (number, title, body, labels_text) values written
        RAW (any SQLite storage class) and run the real doctor.inspect."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            db = Path(td) / "history.db"
            conn = connect(db)
            init_schema(conn)
            src = FakeGitHubSource()
            for number, title, body, _labels in rows:
                src.add_issue(issue(number, title=title, body="seed"))
            sync_repo(conn, src, SLUG)
            for number, _title, body, labels in rows:
                conn.execute(
                    "UPDATE items SET body = ?, labels_text = ? WHERE number = ?"
                    " AND repo = ?",
                    (body, labels, number, SLUG),
                )
            conn.commit()
            conn.close()
            report = inspect(db, SLUG)
            self.assertIsNotNone(report)
            return report

    def test_null_body_and_labels_in_candidate_row_no_traceback(self) -> None:
        # A row can become a candidate via one field while another is NULL
        # (body and labels_text are nullable; the strip path must treat
        # NULL as empty, never raise). title is NOT NULL and ingest
        # coerces a falsey title to "" (store.py), so a NULL title cannot
        # exist in any store this census reads — the conversion contract
        # for None is pinned at the unit level
        # (StripInlineCodeUnitTests.test_field_text_storage_classes).
        # The NULL body is examined BEFORE the matching labels_text (field
        # order title, body, labels_text), so this row exercises the NULL
        # conversion in the production count path.
        report = self._inspect_raw_store(
            [(1, "clean title", None, MOJIBAKE_TITLE)]
        )
        self.assertEqual(report["garbled"], 1)

    def test_null_title_in_divergent_candidate_counts_via_body(self) -> None:
        # doctor.inspect reads PARTIAL/FOREIGN candidates too — a store
        # whose items.title is nullable can hold a genuine NULL title
        # (the current schema's NOT NULL and ingest's "" coercion do not
        # reach it). Hand-build such a candidate: only the columns the
        # census and inspect need, title NULL, the signature carried by
        # body (a LATER field in the census probe order), sync_state.repo
        # present so inspect reads it. Assert the storage class before
        # inspection and the count after.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            db = Path(td) / "history.db"
            conn = sqlite3.connect(db)
            conn.executescript(
                """
                CREATE TABLE items (
                    pk INTEGER PRIMARY KEY AUTOINCREMENT,
                    github_id INTEGER NOT NULL,
                    repo TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    state TEXT NOT NULL,
                    title TEXT,
                    body TEXT,
                    labels_text TEXT
                );
                CREATE TABLE sync_state (
                    repo TEXT PRIMARY KEY,
                    issues_since TEXT,
                    last_full_sync_at TEXT,
                    last_error TEXT
                );
                INSERT INTO items (github_id, repo, number, kind, state,
                                   title, body, labels_text)
                VALUES (1, 'acme/widget', 7, 'issue', 'open',
                        NULL, 'real rÃ©sumÃ© damage', NULL);
                INSERT INTO sync_state (repo, issues_since,
                                        last_full_sync_at, last_error)
                VALUES ('acme/widget', '2026-11-20T00:00:00Z',
                        '2026-11-20T00:00:00Z', NULL);
                """
            )
            conn.commit()
            storage = conn.execute(
                "SELECT typeof(title) FROM items WHERE number = 7"
            ).fetchone()[0]
            conn.close()
            self.assertEqual(storage, "null")
            report = inspect(db, "acme/widget")
            self.assertIsNotNone(report)
            self.assertEqual(report["items"], 1)
            self.assertEqual(report["garbled"], 1)

    def test_signature_cannot_synthesize_across_removed_span(self) -> None:
        # Review round 5: removing a span must never let the text BEFORE
        # it and AFTER it become adjacent, or the census could synthesize
        # a signature that never existed outside the span. Here "â" sits
        # DIRECTLY before a matched span and "€" DIRECTLY after it (the
        # mojibake half of the â€ signature), while the quoted `Ã` made
        # the row a prefilter candidate; with the pieces joined WITHOUT a
        # boundary the span removal would manufacture "â€" out of
        # never-adjacent characters, so this test discriminates exactly
        # that implementation: the NUL boundary keeps "â€" out of every
        # contiguous region and the row counts 0.
        report = self._inspect_raw_store(
            [(1, "clean title", "â`quoted Ã example`€ tail", None)]
        )
        self.assertEqual(report["garbled"], 0)

    def test_signature_outside_removed_span_still_counts(self) -> None:
        # The discriminating companion: the same shape with a REAL â€
        # outside the span counts 1 — proving the NUL boundary does not
        # over-suppress and that the quoted-Ã row in the twin test is 0
        # because of the boundary, not because BLOB/quoted inputs are
        # skipped.
        report = self._inspect_raw_store(
            [(1, "clean title", "â€ `quoted Ã example` tail", None)]
        )
        self.assertEqual(report["garbled"], 1)

    def test_escaped_first_backtick_then_delimiter_run(self) -> None:
        # Review round 4's exact counterexample through the production
        # census: backslash + TWO backticks + Ã + one backtick. The
        # backslash escapes only the FIRST backtick (a bare literal); the
        # remainder opens a one-backtick span that the final backtick
        # closes, so the Ã is INSIDE a matched span and must NOT count.
        # The prior whole-run-escape implementation left the Ã outside
        # and counted the row — this regression discriminates it.
        report = self._inspect_raw_store(
            [(1, "clean title", "\\``Ã` tail", None)]
        )
        self.assertEqual(report["garbled"], 0)

    def test_escaped_first_backtick_then_unmatched_run_counts(self) -> None:
        # The discriminating companion: the same escaped-first-backtick
        # shape with NO closer — the remainder opens nothing, the Ã is
        # outside any span, and the row MUST count (a whole-run-escape
        # implementation also answers 0 here, so the twin pair pins the
        # split behavior both ways).
        report = self._inspect_raw_store(
            [(1, "clean title", "\\``Ã tail", None)]
        )
        self.assertEqual(report["garbled"], 1)

    def test_fenced_block_mojibake_still_counted(self) -> None:
        # Cubic thread 4649312969 / review F-001: fenced-code blocks are
        # BLOCK-level constructs, not inline spans — their contents keep
        # counting (the base raw-LIKE census counted fenced text, and the
        # pinned semantics strip only matched inline-code spans). RED
        # first under the fence-unaware scanner (the fence pair stripped
        # to a NUL boundary and the census missed the row).
        report = self._inspect_store(
            [(1, "clean title", "prose\n```\nreal rÃ©sumÃ© damage\n```\ntail")]
        )
        self.assertEqual(report["garbled"], 1)

    def test_inline_span_after_fenced_block_still_excluded(self) -> None:
        # The discriminating companion: a quoted example AFTER a fenced
        # block is still an inline span and must not count — the fence
        # handling must not over-widen the exclusion.
        report = self._inspect_store(
            [(1, "clean title", "```\ncode\n```\nsee `Ã` here")]
        )
        self.assertEqual(report["garbled"], 0)

    def test_unclosed_fence_keeps_counting(self) -> None:
        # An unclosed fence is literal content (the unmatched-run rule):
        # its text keeps counting.
        report = self._inspect_store(
            [(1, "clean title", "prose ```\nreal rÃ©sumÃ© damage")]
        )
        self.assertEqual(report["garbled"], 1)

    def test_blob_field_with_pattern_bytes_is_counted(self) -> None:
        # A BLOB body whose UTF-8 bytes carry a signature matches the LIKE
        # prefilter (executed probe at plan time) and must keep counting
        # after the strip pass (decode errors="replace"). The clean TEXT
        # title pins that the count comes from the BLOB: the row is a
        # candidate ONLY via the BLOB body, and the count is 1 exactly
        # when the BLOB's decoded text still carries the signature.
        blob = "rÃ©sumÃ© damaged".encode("utf-8")
        report = self._inspect_raw_store(
            [(1, "clean title", blob, None)]
        )
        self.assertEqual(report["garbled"], 1)

    def test_blob_quoted_pattern_is_not_counted(self) -> None:
        # Same storage class, quoted shape: a BLOB whose bytes quote the
        # pattern inside backticks is detector vocabulary, not damage. The
        # DISCRIMINATING half: the same row with the BLOB bytes OUTSIDE
        # backticks counts 1 (the next test), so a 0 here proves the BLOB
        # was selected, decoded, and stripped — never skipped.
        blob = "rows matching `Ã` in a blob".encode("utf-8")
        report = self._inspect_raw_store(
            [(1, "clean title", blob, None)]
        )
        self.assertEqual(report["garbled"], 0)

    def test_blob_pattern_outside_backticks_counts_one(self) -> None:
        # The discriminating companion to the quoted-BLOB test: identical
        # seeding except the signature sits OUTSIDE the backticks. If the
        # BLOB were never selected or decoded, BOTH tests would answer 0;
        # this one answering 1 (with the quoted twin answering 0) proves
        # the BLOB reaches _field_text and the strip pass.
        blob = "rows matching Ã outside a blob".encode("utf-8")
        report = self._inspect_raw_store(
            [(1, "clean title", blob, None)]
        )
        self.assertEqual(report["garbled"], 1)


class StripInlineCodeUnitTests(unittest.TestCase):
    """Unit pins for _strip_inline_code's GFM code-span semantics."""

    def test_field_text_storage_classes(self) -> None:
        # The production end-to-end tests cannot discriminate a benign
        # str(None) mutant (the rendered 'None' carries no signature), so
        # the conversion contract is pinned at the unit level: every
        # storage class maps to the text the census should see.
        from zaxbygraph.doctor import _field_text

        self.assertEqual(_field_text(None), "")
        self.assertEqual(_field_text("rÃ©sumÃ©"), "rÃ©sumÃ©")
        self.assertEqual(
            _field_text("rÃ©sumÃ©".encode("utf-8")), "rÃ©sumÃ©"
        )
        self.assertEqual(_field_text(5), "5")

    def test_matched_single_span(self) -> None:
        self.assertEqual(_strip_inline_code("a `Ã` b"), "a \x00 b")

    def test_unmatched_run_and_tail_kept(self) -> None:
        self.assertEqual(_strip_inline_code("a ` bÃc"), "a ` bÃc")

    def test_gfm_359(self) -> None:
        self.assertEqual(_strip_inline_code("`foo``bar``"), "`foo")

    def test_unequal_runs_never_pair(self) -> None:
        self.assertEqual(_strip_inline_code("`Ã``tail"), "`Ã``tail")

    def test_span_crossing_newline(self) -> None:
        self.assertEqual(_strip_inline_code("`a\nÃ`tail"), "\x00tail")

    def test_unmatched_then_later_match(self) -> None:
        self.assertEqual(_strip_inline_code("`x ``yÃ``z"), "`x \x00z")

    def test_no_backticks_passthrough(self) -> None:
        self.assertEqual(_strip_inline_code("rÃ©sumÃ©"), "rÃ©sumÃ©")

    def test_escaped_backticks_are_literal_not_delimiters(self) -> None:
        # GFM example 361: a backslash-escaped backtick is ordinary text.
        # The mojibake between escaped backticks must keep counting (the
        # round-1 reviewer finding; a delimiter-pairing scanner would
        # suppress it as a fake span). Both escapes render as literal
        # backticks.
        self.assertEqual(
            _strip_inline_code("\\`rÃ©sumÃ©\\`"), "`rÃ©sumÃ©`"
        )

    def test_escaped_backtick_then_matched_span(self) -> None:
        # The escape is literal; the later single-run pair still forms a
        # span and is dropped.
        self.assertEqual(_strip_inline_code("\\`a`b`"), "`a")

    def test_backslash_inside_span_is_literal_so_span_closes(self) -> None:
        # GFM example 310 class: escapes do not operate inside a code
        # span, so the first equal-length run closes it (review round 2):
        # the span `a\` drops entirely (leaving a NUL region boundary,
        # round 5) and the trailing b + unmatched backtick stay literal.
        self.assertEqual(_strip_inline_code("`a\\`b`"), "\x00b`")

    def test_backslash_parity_before_delimiter(self) -> None:
        # Two backslashes render as ONE literal slash (they escape each
        # other), so the following backtick IS a real delimiter.
        self.assertEqual(_strip_inline_code("\\\\`x"), "\\`x")
        # One backslash escapes the backtick: no delimiter, bare backtick.
        self.assertEqual(_strip_inline_code("\\`x"), "`x")
        # Two slashes render as one, then a matched span is dropped.
        self.assertEqual(_strip_inline_code("\\\\`Ã`"), "\\")

    def test_trailing_backslash_is_literal(self) -> None:
        self.assertEqual(_strip_inline_code("end\\"), "end\\")

    def _linear_guard_findings(self, fn: ast.FunctionDef) -> list[str]:
        """The SHARED structural guard predicate (review round 8: the
        negative control must call the same code as the production check,
        or it cannot prove the guard rejects anything). Returns the list
        of violations for ONE function: a raw-text suffix scan for a
        closer. The caller aggregates across the scanner's functions and
        additionally requires the precomputed-index closer assignment to
        exist somewhere in the pair (the emit walk may live in either
        after a refactor)."""
        findings: list[str] = []
        for node in ast.walk(fn):
            if (isinstance(node, ast.Assign)
                    and isinstance(node.value, ast.IfExp)
                    and "next_shorter" in ast.unparse(node.value)
                    and "next_equal" in ast.unparse(node.value)):
                closer_via_index = True
            if isinstance(node, ast.While):
                unparsed = ast.unparse(node)
                if "text[k]" in unparsed and "k += 1" in unparsed:
                    findings.append(
                        "a raw-text suffix scan for the closer "
                        "(the round-3 defect)"
                    )
        return findings

    def test_many_unmatched_runs_stay_linear(self) -> None:
        # The review round 3 complexity guard: many DISTINCT-length
        # unmatched runs followed by a long tail must NOT re-scan the tail
        # per opener (the O(1) next_equal pairing bounds each run to one
        # visit). Guard shape (review rounds 7-8): a STRUCTURAL AST guard
        # with a SHARED predicate — the executed measurements showed the
        # faithful round-3 tail-search mutant is timing-indistinguishable
        # from the linear scanner at suite-tolerable sizes (~0.09 s vs
        # ~0.06 s CPU at 1200 runs x 20k tail), so NO wall-clock or CPU
        # ceiling can bite without a multi-gigabyte input; the
        # sibling-guardrail pattern (tests/test_db_uri_open.py
        # SiblingGuardrailTest) instead pins the mechanism: the emit walk
        # must find its closer through the precomputed
        # next_equal/next_shorter index (an O(1) subscript), never through
        # a raw-text scan loop. Positive control: the shipped scanner
        # passes. Negative control: the planted round-3 suffix scan is
        # flagged BY THE SAME PREDICATE (shared _linear_guard_findings).
        import ast

        src = (Path(__file__).resolve().parents[1] / "src" / "zaxbygraph"
               / "doctor.py").read_text(encoding="utf-8")
        fns = [
            node for node in ast.walk(ast.parse(src))
            if isinstance(node, ast.FunctionDef)
            and node.name in ("_strip_inline_code", "_strip_spans")
        ]
        self.assertEqual(len(fns), 2, "scanner functions must both exist")
        findings: list[str] = []
        closer_via_index = False
        for fn in fns:
            findings.extend(self._linear_guard_findings(fn))
            for node in ast.walk(fn):
                if (isinstance(node, ast.Assign)
                        and isinstance(node.value, ast.IfExp)
                        and "next_shorter" in ast.unparse(node.value)
                        and "next_equal" in ast.unparse(node.value)):
                    closer_via_index = True
        if not closer_via_index:
            findings.append(
                "the emit walk must pair via the precomputed index "
                "(j = next_shorter[idx] if odd else next_equal[idx])"
            )
        self.assertEqual(findings, [])

    def test_the_linear_guard_rejects_the_tail_search_plant(self) -> None:
        # Negative control for the structural guard above: planting the
        # round-3 suffix-scan closer search must be flagged BY THE SAME
        # SHARED PREDICATE the production check runs — if the detector
        # were removed or broken, this test fails too.
        import ast

        planted = (
            "def _strip_inline_code(text):\n"
            "    runs = []\n"
            "    j = next_shorter[idx] if odd else next_equal[idx]\n"
            "    k = eff_start\n"
            "    while k < n:\n"
            "        if text[k] == '`':\n"
            "            m = k\n"
            "            while m < n and text[m] == '`':\n"
            "                m += 1\n"
            "            if m - k == target:\n"
            "                break\n"
            "            k = m\n"
            "            continue\n"
            "        k += 1\n"
            "    return runs\n"
        )
        fn = next(n for n in ast.walk(ast.parse(planted))
                  if isinstance(n, ast.FunctionDef))
        findings = self._linear_guard_findings(fn)
        self.assertTrue(
            any("suffix scan" in f for f in findings),
            f"the planted defect must be flagged: {findings}",
        )


class RateBudgetProbeGuardTests(unittest.TestCase):
    """FB-004 (PR #83 review F-M2a): the rate-budget probe parse must be
    guarded shape-by-shape; a wrong-typed `resources` value keeps the
    original 429 instead of escaping as AttributeError."""

    def _source_with_probe(self, probe_body: object) -> GhApiSource:
        src = GhApiSource.__new__(GhApiSource)
        src._api = lambda path, paginate=False, _enrich_rate=True: probe_body  # noqa: E731
        return src

    def _original(self) -> GitHubError:
        return GitHubError("gh: API rate limit exceeded", status=429)

    def test_string_resources_keeps_original_429(self) -> None:
        src = self._source_with_probe({"resources": "not-a-map"})
        original = self._original()
        self.assertIs(src._with_rate_budget(original), original)

    def test_wellformed_probe_still_enriches(self) -> None:
        src = self._source_with_probe(
            {"resources": {"core": {"remaining": 0, "reset": 1700000000}}}
        )
        original = self._original()
        enriched = src._with_rate_budget(original)
        self.assertIs(enriched, original)
        self.assertEqual(original.rate_limit_remaining, 0)
        self.assertTrue(original.rate_limit_reset.endswith("Z"))

    def test_missing_resources_unchanged(self) -> None:
        src = self._source_with_probe({"unexpected": True})
        original = self._original()
        self.assertIs(src._with_rate_budget(original), original)

    def test_non_dict_data_unchanged(self) -> None:
        src = self._source_with_probe(["list", "shape"])
        original = self._original()
        self.assertIs(src._with_rate_budget(original), original)


if __name__ == "__main__":
    unittest.main()
