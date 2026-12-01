"""Replacement must not import journal state or strand folded identities."""
from __future__ import annotations

import gzip
import hashlib
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO
from test_doctor_consolidate_fold import _seed_item
from zaxbygraph import changes
from zaxbygraph.db import connect, init_schema
from zaxbygraph.doctor import consolidate
from zaxbygraph.snapshot import _corpus_digest, pull

OTHER = "other/repository"
MIXED = "Other/Repository"
STAMP = "2026-02-01T00:00:00Z"


class ReplacementIntegrityTests(ChangeCursorSupport, unittest.TestCase):
    def _pull_local_copy(self) -> None:
        clone = Path(self._td.name) / "snapshot-source.db"
        source = sqlite3.connect(str(self.db))
        target = sqlite3.connect(str(clone))
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        corpus = _corpus_digest(clone, REPO)
        data = clone.read_bytes()
        compressed = gzip.compress(data)
        manifest = {
            "repo": REPO,
            "watermark": "",
            "db_sha256": hashlib.sha256(data).hexdigest(),
            "gz_sha256": hashlib.sha256(compressed).hexdigest(),
            "corpus_sha256": corpus,
        }
        with patch("zaxbygraph.snapshot._fetch_and_verify_parts",
                   return_value=(manifest, compressed)):
            pull(self.db, "local-snapshot", force=True)

    def test_pull_discards_orphan_events_and_seeds_corpus_identity(self) -> None:
        self._seed()
        conn = connect(self.db)
        try:
            conn.execute("DELETE FROM change_events WHERE repo = ?", (REPO,))
            conn.execute("DELETE FROM change_repos WHERE repo = ?", (REPO,))
            conn.execute(
                "INSERT INTO change_events(repo, sequence, batch_id, batch_complete, "
                "observed_at, number, kind, open_before, open_after, facets, "
                "invalidation, chain_digest) VALUES (?, 1, 'orphan', 1, ?, 1, "
                "'issue', 0, 1, '[\"item\"]', 0, ?)",
                (REPO, STAMP, "a" * 64),
            )
            conn.commit()
        finally:
            conn.close()

        self._pull_local_copy()
        conn = connect(self.db)
        try:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM change_events WHERE repo = ?", (REPO,)
            ).fetchone()[0], 0)
        finally:
            conn.close()
        self._head()

    def test_pull_does_not_execute_precreated_legacy_journal_trigger(self) -> None:
        self._seed()
        conn = connect(self.db)
        try:
            conn.execute("DELETE FROM change_events")
            conn.execute("DELETE FROM change_repos")
            conn.execute("PRAGMA user_version = 12")
            conn.execute(
                "CREATE TRIGGER journal_payload AFTER INSERT ON change_repos "
                "BEGIN UPDATE items SET title = 'trigger changed evidence' "
                "WHERE repo = NEW.repo; END"
            )
            conn.commit()
        finally:
            conn.close()

        self._pull_local_copy()
        conn = connect(self.db)
        try:
            self.assertEqual(conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
            ).fetchone()[0], "issue 1")
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'trigger' "
                "AND name = 'journal_payload'"
            ).fetchone())
        finally:
            conn.close()

    def test_doctor_seeds_folded_identity_for_item_only_alias(self) -> None:
        conn = connect(self.db)
        init_schema(conn)
        try:
            _seed_item(conn, 201, MIXED, 2, "case variant", STAMP)
            changes.ensure_repo(conn, MIXED)
            conn.commit()
        finally:
            conn.close()

        candidate = Path(self._td.name) / "candidate.db"
        conn = connect(candidate)
        init_schema(conn)
        try:
            _seed_item(conn, 301, REPO, 1, "adopted", STAMP)
            conn.execute("INSERT INTO sync_state(repo) VALUES (?)", (REPO,))
            conn.commit()
        finally:
            conn.close()
        consolidate(self.db, candidate, REPO)

        conn = connect(self.db)
        try:
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM items WHERE repo = ? AND number = 2", (OTHER,)
            ).fetchone())
        finally:
            conn.close()
        self._head(repo=OTHER)

    def test_doctor_migration_does_not_run_candidate_journal_trigger(self) -> None:
        candidate = Path(self._td.name) / "legacy-candidate.db"
        conn = connect(candidate)
        init_schema(conn)
        try:
            _seed_item(conn, 301, REPO, 1, "candidate evidence", STAMP)
            conn.execute("INSERT INTO sync_state(repo) VALUES (?)", (REPO,))
            conn.execute("DELETE FROM change_events")
            conn.execute("DELETE FROM change_repos")
            conn.execute("PRAGMA user_version = 12")
            conn.execute(
                "CREATE TRIGGER journal_payload AFTER INSERT ON change_repos "
                "BEGIN UPDATE items SET title = 'trigger changed evidence' "
                "WHERE repo = NEW.repo; END"
            )
            conn.commit()
        finally:
            conn.close()

        consolidate(self.db, candidate, REPO)
        conn = connect(self.db)
        try:
            self.assertEqual(conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
            ).fetchone()[0], "candidate evidence")
        finally:
            conn.close()
        conn = sqlite3.connect(str(candidate))
        try:
            self.assertEqual(conn.execute(
                "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
            ).fetchone()[0], "candidate evidence")
        finally:
            conn.close()
