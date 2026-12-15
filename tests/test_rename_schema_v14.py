"""Acceptance checks for moving a schema-v14 store to rename-aware files."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from fixtures import REPO, issue, pr_file, pull, ts
from zaxbygraph import store
from zaxbygraph.db import _schema_sql, connect, init_schema


class RenameSchemaV14Tests(unittest.TestCase):
    def _legacy_database(self, path: Path, version: int) -> None:
        """Make a real v13/v14 store from current DDL, then restore its shape."""
        conn = sqlite3.connect(path)
        try:
            conn.executescript(_schema_sql())
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(pr_files)")
            }
            if "previous_path" in columns:
                for name, ddl in conn.execute(
                    "SELECT name, sql FROM sqlite_master "
                    "WHERE type='index' AND tbl_name='pr_files' AND sql IS NOT NULL"
                ):
                    if "previous_path" in ddl:
                        conn.execute(
                            f'DROP INDEX "{name.replace(chr(34), chr(34) * 2)}"'
                        )
                conn.execute("ALTER TABLE pr_files DROP COLUMN previous_path")
            if "previous_path_retained" in columns:
                conn.execute("ALTER TABLE pr_files DROP COLUMN previous_path_retained")
            if "file_observation_retained" in columns:
                conn.execute("ALTER TABLE pr_files DROP COLUMN file_observation_retained")
            if version == 13:
                conn.execute("DROP TABLE inventory_epoch")
            else:
                conn.execute(
                    "INSERT INTO inventory_epoch(id, token) VALUES (1, ?)"
                    " ON CONFLICT(id) DO NOTHING",
                    (b"0123456789abcdef",),
                )
            conn.execute(f"PRAGMA user_version = {version}")
            conn.execute(
                "INSERT INTO items(id, repo, number, kind, title, state, updated_at, raw_json) "
                "VALUES (?, ?, 500, 'pr', 'Legacy PR', 'closed', ?, '{}')",
                (30000 + version, REPO, ts(5)),
            )
            conn.execute(
                "INSERT INTO pr_files(repo, number, path, status) VALUES (?, 500, ?, 'modified')",
                (REPO, "legacy.py"),
            )
            conn.commit()
        finally:
            conn.close()

    def test_v13_and_v14_first_open_migrate_rest_rename_and_unknown_path(self) -> None:
        for version in (13, 14):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                db_path = Path(directory) / "history.db"
                self._legacy_database(db_path, version)

                conn = connect(db_path)
                try:
                    init_schema(conn)
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 15)
                    legacy_file = conn.execute(
                        "SELECT path, previous_path, previous_path_retained FROM pr_files "
                        "WHERE repo=? AND number=500", (REPO,)
                    ).fetchone()
                    self.assertEqual(tuple(legacy_file), ("legacy.py", None, 0))
                    epoch = conn.execute("SELECT token FROM inventory_epoch WHERE id=1").fetchone()
                    self.assertIsNotNone(epoch)
                    if version == 14:
                        self.assertEqual(epoch[0], b"0123456789abcdef")

                    listing = issue(501, kind="pr", updated_at=ts(10))
                    pull_raw = dict(pull(501, merged=True), updated_at=ts(10))
                    files = [
                        dict(pr_file("new.py"), status="renamed", previous_filename="old.py"),
                        dict(pr_file("opaque.py"), status="renamed", previous_filename=None),
                    ]
                    for _ in range(2):
                        store.ingest_item(
                            conn,
                            REPO,
                            listing,
                            pull_raw=pull_raw,
                            issue_comments=[],
                            review_comments=[],
                            reviews=[],
                            files=files,
                            include_patches=False,
                            children_complete={"files": True},
                        )
                        conn.commit()

                    rows = conn.execute(
                        "SELECT path, previous_path, previous_path_retained FROM pr_files "
                        "WHERE repo=? AND number=? ORDER BY path",
                        (REPO, 501),
                    ).fetchall()
                    self.assertEqual(
                        [tuple(row) for row in rows],
                        [("new.py", "old.py", 0), ("opaque.py", None, 0)],
                    )
                    self.assertEqual(
                        conn.execute(
                            "SELECT id, repo, number FROM items WHERE repo=? AND number=?",
                            (REPO, 501),
                        ).fetchone()["id"],
                        listing["id"],
                    )
                    self.assertEqual(
                        conn.execute(
                            "SELECT COUNT(*) FROM pr_files WHERE repo=? AND number=?",
                            (REPO, 501),
                        ).fetchone()[0],
                        2,
                        "re-ingesting the same rename must preserve file identity",
                    )
                finally:
                    conn.close()


if __name__ == "__main__":
    unittest.main()
