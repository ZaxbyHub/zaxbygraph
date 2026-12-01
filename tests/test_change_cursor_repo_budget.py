"""Change-feed cursors and events must remain bounded for repository keys."""
import json
import unittest

from change_cursor_support import ChangeCursorSupport
from fixtures import REPO
from zaxbygraph.changes import ChangeError, append_events, read_changes
from zaxbygraph.db import connect


class ChangeCursorRepoBudgetTests(ChangeCursorSupport, unittest.TestCase):
    def test_json_escaped_repository_key_is_rejected_within_raw_length(self):
        self._seed()
        conn = connect(self.db)
        try:
            # Unicode is short in Python but expands to a surrogate pair per
            # character under the ASCII-safe cursor JSON encoding.  This
            # exercises the encoded bound independently of the raw 1024 limit.
            repo = "o/" + "😀" * 400
            self.assertLessEqual(len(repo), 1024)
            self.assertGreater(len(json.dumps(repo, ensure_ascii=True)), 2048)
            with self.assertRaises(ChangeError) as raised:
                read_changes(conn, repo)
            self.assertEqual(raised.exception.code, "bad_request")
        finally:
            conn.close()

    def test_long_repository_key_is_rejected_before_emitting_unusable_cursor(self):
        self._seed()
        conn = connect(self.db)
        try:
            repo = 'owner/' + 'r' * 5000
            conn.execute('UPDATE change_repos SET repo = ? WHERE repo = ?', (repo, REPO))
            conn.execute('UPDATE change_events SET repo = ? WHERE repo = ?', (repo, REPO))
            conn.commit()
            with self.assertRaises(ChangeError) as raised:
                read_changes(conn, repo)
            self.assertEqual(raised.exception.code, 'bad_request')
        finally:
            conn.close()

    def test_maximum_repository_key_can_resume_and_advance(self):
        self._seed()
        conn = connect(self.db)
        try:
            repo = 'o/' + 'r' * 1022
            conn.execute('UPDATE change_repos SET repo = ? WHERE repo = ?', (repo, REPO))
            conn.execute('UPDATE change_events SET repo = ? WHERE repo = ?', (repo, REPO))
            conn.commit()
            cursor = read_changes(conn, repo)['next_cursor']
            conn.execute('BEGIN')
            append_events(conn, repo, [{'number': 1, 'facets': ['item']}])
            conn.commit()
            page = read_changes(conn, repo, since=cursor, max_bytes=16384)
            self.assertEqual(len(page['events']), 1)
            self.assertNotEqual(page['next_cursor'], cursor)
            self.assertFalse(page['has_more'])
        finally:
            conn.close()
