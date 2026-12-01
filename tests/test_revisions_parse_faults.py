"""Fail-closed stamp handling for the revision-window guard.

`zaxbygraph.store.write_revisions` turns GitHub-time stamps into the
`(valid_from, valid_to)` pair of a `revisions` row. A stamp that cannot
establish an instant -- unparseable text, or a naive (offset-less) local
time -- cannot anchor a window, so the guard must fail CLOSED: the row is
not written at all, rather than written with a window nobody can compare.
The window columns are the only record of when a displaced text was
current, so a stored-but-unusable window is a false claim, not a soft
failure.

The observation clock (`zaxbygraph.store.utcnow`) is the only other source
of an instant. When the payload's own end lags behind the start, the
guard may fall back to the observation; when the OBSERVATION itself is
untrustworthy (unparseable or naive), the window collapses to
`valid_from` -- a zero-length window -- instead of storing an unusable or
inverted end.

Every case below is DISCRIMINATING: at the base revision the row is
written (or the wrong end is stored); under the fixed guard it is not
written (or the end is collapsed). Each assertion message carries its own
check name so a failure names the criterion it broke.
"""

from __future__ import annotations

import sys
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from fixtures import REPO, TempDBTest, comment, issue
import zaxbygraph.store  # noqa: E402
from zaxbygraph.store import ingest_item  # noqa: E402


def setUpModule() -> None:
    """Fail closed if the imported package is not the tree under test
    (the swarm-pr-review round-5 hermeticity findings TI-1/2/3: this box's
    pip editable install resolves `import zaxbygraph` to the main checkout
    when PYTHONPATH is not pinned)."""
    imported = Path(sys.modules["zaxbygraph"].__file__).resolve()
    expected = (Path(__file__).resolve().parents[1] / "src" / "zaxbygraph"
                / "__init__.py").resolve()
    if imported != expected:
        raise AssertionError(
            "imported zaxbygraph is %s, not the tree under test %s"
            % (imported, expected))


def rev_rows(conn, number=1):
    """Every revision row of one item, in write order."""
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT entity, entity_id, kind, origin, content, valid_from,"
            " valid_to FROM revisions WHERE number = ? ORDER BY id",
            (number,),
        )
    ]


class RevisionStampFaultTests(TempDBTest):
    """The window guard must not trust an unusable GitHub-time stamp."""

    def ingest(self, list_raw, **kwargs):
        self.conn.execute("BEGIN")
        ingest_item(
            self.conn,
            REPO,
            list_raw,
            pull_raw=kwargs.get("pull_raw"),
            issue_comments=kwargs.get("issue_comments", []),
            review_comments=kwargs.get("review_comments", []),
            reviews=kwargs.get("reviews", []),
            files=kwargs.get("files", []),
            include_patches=kwargs.get("include_patches", False),
            children_complete=kwargs.get("children_complete"),
        )
        self.conn.commit()

    def seed_then_delete(self, number, comment_id, stored_stamp, payload_end):
        """Store one comment whose stamp is `stored_stamp`, then re-ingest the
        item with that comment gone -- the tombstone candidate.

        `stored_stamp` becomes the tombstone's `valid_from` (the stored
        comment's `updated_at`, else its `created_at`); `payload_end`
        (the incoming item's `updated_at`) becomes its `valid_to`. The
        item's title and body are identical in both ingests, so the only
        revision candidate in the second ingest is the tombstone."""
        seed = issue(number, title="t", body="b", updated_at="2026-01-01T00:00:00Z")
        self.ingest(
            seed,
            issue_comments=[comment(comment_id, "c1", created_at=stored_stamp)],
            children_complete={"issue_comments": True},
        )
        gone = issue(number, title="t", body="b", updated_at=payload_end)
        self.ingest(gone, issue_comments=[], children_complete={"issue_comments": True})

    def test_unparseable_start_writes_no_revision(self) -> None:
        """An unparseable stored stamp cannot establish the start of the
        window: the tombstone is not recorded at all (fail closed)."""
        self.seed_then_delete(
            number=1,
            comment_id=501,
            stored_stamp="not-a-timestamp",
            payload_end="2026-06-01T00:00:00Z",
        )
        rows = rev_rows(self.conn, number=1)
        self.assertEqual(
            rows,
            [],
            "test_unparseable_start_writes_no_revision: an unparseable valid_from"
            " must skip the revision row (fail closed); stored rows: %r" % (rows,),
        )

    def test_unparseable_end_writes_no_revision(self) -> None:
        """An unparseable payload end cannot establish the end of the window:
        the tombstone is not recorded at all (fail closed)."""
        self.seed_then_delete(
            number=2,
            comment_id=502,
            stored_stamp="2026-02-01T00:00:00Z",
            payload_end="not-a-timestamp",
        )
        rows = rev_rows(self.conn, number=2)
        self.assertEqual(
            rows,
            [],
            "test_unparseable_end_writes_no_revision: an unparseable valid_to"
            " must skip the revision row (fail closed); stored rows: %r" % (rows,),
        )

    def test_naive_start_writes_no_revision(self) -> None:
        """A timezone-naive stored stamp names no instant: the tombstone is
        not recorded at all (fail closed)."""
        self.seed_then_delete(
            number=3,
            comment_id=503,
            stored_stamp="2026-01-01T12:00:00",
            payload_end="2026-06-01T00:00:00Z",
        )
        rows = rev_rows(self.conn, number=3)
        self.assertEqual(
            rows,
            [],
            "test_naive_start_writes_no_revision: a timezone-naive valid_from"
            " must skip the revision row (fail closed); stored rows: %r" % (rows,),
        )

    def test_naive_end_writes_no_revision(self) -> None:
        """A timezone-naive payload end names no instant: the tombstone is
        not recorded at all (fail closed)."""
        self.seed_then_delete(
            number=4,
            comment_id=504,
            stored_stamp="2026-02-01T00:00:00Z",
            payload_end="2026-01-01T12:00:00",
        )
        rows = rev_rows(self.conn, number=4)
        self.assertEqual(
            rows,
            [],
            "test_naive_end_writes_no_revision: a timezone-naive valid_to"
            " must skip the revision row (fail closed); stored rows: %r" % (rows,),
        )

    def test_naive_observation_collapses_to_start(self) -> None:
        """A lagging payload end falls back to the observation clock; when
        that observation is itself naive, the window collapses to
        `valid_from` -- the row is still written, but its end is neither the
        unusable observation nor the lagging payload end."""
        with patch("zaxbygraph.store.utcnow", return_value="2026-03-01T00:00:00"):
            self.seed_then_delete(
                number=5,
                comment_id=505,
                stored_stamp="2026-02-01T00:00:00Z",
                payload_end="2026-01-15T00:00:00Z",
            )
        rows = rev_rows(self.conn, number=5)
        self.assertEqual(
            len(rows),
            1,
            "test_naive_observation_collapses_to_start: a naive observation must"
            " still write the row (collapsed window), not skip it; stored rows:"
            " %r" % (rows,),
        )
        row = rows[0]
        self.assertEqual(
            row[5],
            "2026-02-01T00:00:00Z",
            "test_naive_observation_collapses_to_start: valid_from must stay the"
            " stored stamp; got %r" % (row[5],),
        )
        self.assertEqual(
            row[6],
            row[5],
            "test_naive_observation_collapses_to_start: a naive observation must"
            " collapse valid_to onto valid_from (%r); got %r" % (row[5], row[6]),
        )
        self.assertNotEqual(
            row[6],
            "2026-01-15T00:00:00Z",
            "test_naive_observation_collapses_to_start: valid_to must not stay the"
            " lagging payload end; got %r" % (row[6],),
        )
        self.assertNotEqual(
            row[6],
            "2026-03-01T00:00:00",
            "test_naive_observation_collapses_to_start: valid_to must not be the"
            " naive observation string; got %r" % (row[6],),
        )


if __name__ == "__main__":  # pragma: no cover - convenience for direct runs
    unittest.main()
