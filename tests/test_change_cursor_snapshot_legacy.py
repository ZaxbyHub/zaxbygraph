"""Snapshot identity regression for a migrated item-only repository."""
from __future__ import annotations

import gzip
import hashlib
import os
import sqlite3
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO
from zaxbygraph.db import CURRENT_USER_VERSION, connect, init_schema
from zaxbygraph.snapshot import _corpus_digest, publish, pull


def _init_bare(path: Path) -> None:
    subprocess.run(
        ["git", "init", "--bare", str(path)],
        cwd=str(path.parent),
        check=True,
        capture_output=True,
        timeout=120,
        env=dict(os.environ),
    )


class LegacySnapshotIdentityTests(ChangeCursorSupport, unittest.TestCase):
    def test_v12_snapshot_pull_migrates_corpus_and_reseeds_identity(self) -> None:
        self._seed()
        old_cursor = self._head()

        source_db = Path(self._td.name) / "v12-snapshot.db"
        source = sqlite3.connect(str(self.db))
        target = sqlite3.connect(str(source_db))
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()

        legacy = sqlite3.connect(str(source_db))
        try:
            legacy.execute("DROP TABLE change_events")
            legacy.execute("DROP TABLE change_repos")
            legacy.execute("PRAGMA user_version = 12")
            legacy.commit()
        finally:
            legacy.close()

        source_digest = _corpus_digest(source_db, REPO)
        bare = Path(self._td.name) / "v12-snapshot.git"
        bare.mkdir()
        _init_bare(bare)
        published = publish(source_db, str(bare), publisher="v12-test")
        self.assertEqual(published["manifest"]["user_version"], 12)

        # Exercise real local-Git fetch, snapshot verification, migration,
        # installation, and post-install digest validation.
        pull(self.db, str(bare), force=True)

        conn = connect(self.db)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], CURRENT_USER_VERSION)
            identity = conn.execute(
                "SELECT epoch, head_seq, horizon_seq FROM change_repos WHERE repo = ?",
                (REPO,),
            ).fetchone()
            self.assertIsNotNone(identity)
            self.assertEqual(tuple(identity[1:]), (0, 0))
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM change_events WHERE repo = ?", (REPO,)
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()

        self.assertEqual(_corpus_digest(self.db, REPO), source_digest)
        code, result, err = self._changes(old_cursor)
        self.assertNotEqual(code, 0, err)
        self.assertEqual(result.get("error", {}).get("code"), "reset_required")
        self.assertEqual(
            result.get("error", {}).get("reason"),
            "foreign",
        )
        self.assertEqual(self._data(self._changes()[1])["events"], [])

    def test_pull_invalidates_cursor_for_migrated_item_only_repo(self) -> None:
        self._seed()
        conn = connect(self.db)
        try:
            # Simulate a legacy v12 store with items but no listing state;
            # migration v13 must establish a usable identity for it.
            conn.execute("DELETE FROM sync_state WHERE repo = ?", (REPO,))
            conn.execute("DROP TABLE change_events")
            conn.execute("DROP TABLE change_repos")
            conn.execute("PRAGMA user_version = 12")
            conn.commit()
            init_schema(conn)
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM sync_state WHERE repo = ?", (REPO,)
            ).fetchone())
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM change_repos WHERE repo = ?", (REPO,)
            ).fetchone())
        finally:
            conn.close()

        cursor = self._head()
        clone = Path(self._td.name) / "snapshot.db"
        source = sqlite3.connect(str(self.db))
        target = sqlite3.connect(str(clone))
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        corpus_digest = _corpus_digest(clone, REPO)
        database = clone.read_bytes()
        compressed = gzip.compress(database)
        manifest = {
            "repo": REPO,
            "watermark": "",
            "db_sha256": hashlib.sha256(database).hexdigest(),
            "gz_sha256": hashlib.sha256(compressed).hexdigest(),
            "corpus_sha256": corpus_digest,
        }
        # Exercise the real verification, staging and installation path;
        # only transport is replaced by this local snapshot fixture.
        with patch("zaxbygraph.snapshot._fetch_and_verify_parts",
                   return_value=(manifest, compressed)):
            pull(self.db, "local-test-snapshot", force=True)

        code, result, err = self._changes(cursor)
        self.assertNotEqual(code, 0, err)
        self.assertEqual(result.get("error", {}).get("code"), "reset_required")
        self.assertEqual(self._data(self._changes()[1])["events"], [])
