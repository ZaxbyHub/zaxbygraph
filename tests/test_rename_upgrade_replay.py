"""Migration and repeat-ingest acceptance checks for rename evidence."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from fixtures import REPO, issue, pr_file, pull, ts
from zaxbygraph import store
from zaxbygraph.db import _schema_sql, connect, init_schema


class RenameUpgradeReplayTests(unittest.TestCase):
    def _legacy_database(self, path: Path, version: int) -> None:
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
                "VALUES (?, ?, ?, 'pr', ?, 'open', ?, '{}')",
                (20000 + version, REPO, 801, "retained row", ts(10)),
            )
            conn.execute(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, "
                "confidence, evidence, source) VALUES (?, 'item', '802', 'mentions', "
                "'item', '801', 'EXTRACTED', 'body', 'keyword')",
                (REPO,),
            )
            conn.commit()
        finally:
            conn.close()

    def test_v13_and_v14_stores_migrate_and_reingest_without_losing_evidence(self) -> None:
        for version in (13, 14):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                db_path = Path(directory) / "history.db"
                self._legacy_database(db_path, version)

                conn = connect(db_path)
                try:
                    init_schema(conn)
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 15)
                    columns = {
                        row[1] for row in conn.execute("PRAGMA table_info(pr_files)")
                    }
                    self.assertIn("previous_path", columns)
                    self.assertEqual(
                        conn.execute(
                            "SELECT title FROM items WHERE repo=? AND number=801",
                            (REPO,),
                        ).fetchone()[0],
                        "retained row",
                    )
                    self.assertEqual(
                        conn.execute(
                            "SELECT COUNT(*) FROM edges WHERE repo=? AND src_id='802' "
                            "AND dst_id='801' AND rel='mentions'",
                            (REPO,),
                        ).fetchone()[0],
                        1,
                    )

                    if version == 14:
                        self.assertEqual(
                            conn.execute(
                                "SELECT token FROM inventory_epoch WHERE id=1"
                            ).fetchone()[0],
                            b"0123456789abcdef",
                        )

                    listing = issue(801, kind="pr", updated_at=ts(20))
                    pull_raw = dict(pull(801, merged=True), updated_at=ts(20))
                    files = [
                        dict(
                            pr_file("new.py"),
                            status="renamed",
                            previous_filename="old.py",
                        )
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
                        init_schema(conn)

                    self.assertEqual(
                        conn.execute(
                            "SELECT previous_path FROM pr_files WHERE repo=? "
                            "AND number=801 AND path='new.py'",
                            (REPO,),
                        ).fetchone()[0],
                        "old.py",
                    )
                    self.assertEqual(
                        conn.execute(
                            "SELECT COUNT(*) FROM edges WHERE repo=? AND src_id='802' "
                            "AND dst_id='801' AND rel='mentions'",
                            (REPO,),
                        ).fetchone()[0],
                        1,
                    )
                    self.assertEqual(
                        conn.execute(
                            "SELECT COUNT(*) FROM pr_files WHERE repo=? AND number=801",
                            (REPO,),
                        ).fetchone()[0],
                        1,
                    )
                finally:
                    conn.close()


if __name__ == "__main__":
    unittest.main()
