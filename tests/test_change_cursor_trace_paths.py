"""Runtime trace coverage for release and actor sync paths."""
from __future__ import annotations

import unittest

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO
from test_change_cursor_authorizer import install_evidence_trace
from zaxbygraph.db import connect
from zaxbygraph.sync import sync_repo


class ChangeCursorTracePathTests(ChangeCursorSupport, unittest.TestCase):
    def test_release_insert_replacement_and_deletion_are_tracked(self) -> None:
        source = self._seed()
        source.releases = [{"id": 7301, "tag_name": "v1", "author": {"login": "release-author", "type": "User"}}]
        conn = connect(self.db)
        try:
            writes = install_evidence_trace(conn)
            sync_repo(conn, source, REPO, force=True)
            release_writes = [row for row in writes if row[0] == "releases"]
            self.assertTrue(release_writes)
            self.assertTrue(all(tracked for _table, tracked, _sql in release_writes))
            writes.clear()

            source.releases = []
            sync_repo(conn, source, REPO, force=True)
            deletion = [row for row in writes if row[0] == "releases" and "DELETE" in row[2].upper()]
            self.assertTrue(deletion)
            self.assertTrue(all(tracked for _table, tracked, _sql in writes))
        finally:
            conn.close()

    def test_release_actor_update_is_tracked(self) -> None:
        source = self._seed()
        source.releases = [{"id": 7302, "tag_name": "v2", "author": {"login": "release-author", "type": "User"}}]
        conn = connect(self.db)
        try:
            sync_repo(conn, source, REPO, force=True)
            writes = install_evidence_trace(conn)
            source.releases[0]["author"]["type"] = "Bot"
            sync_repo(conn, source, REPO, force=True)
            actor_writes = [row for row in writes if row[0] == "actors"]
            self.assertTrue(actor_writes)
            self.assertTrue(all(tracked for _table, tracked, _sql in actor_writes))
            self.assertTrue(all(tracked for _table, tracked, _sql in writes))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
