"""Issue #101 (revisions): a deleted child's history window must never end
before it begins.

The defect (src/zaxbygraph/store.py:328-357, `write_revisions`): the
tombstone for a deleted comment/review takes `valid_to` straight from the
incoming item's `updated_at`. When that payload lags the child's own stamp
(a replayed/lagging listing payload, or a machine whose clock is behind),
the stored window is INVERTED - `valid_to < valid_from` - and the row is
unqueryable by every as-of/history reader. The existing guard only skips
NULL windows.

Expected behaviour pinned here:
  * payload `updated_at` earlier than the child's stamp, observation time
    usable  -> `valid_to` is the ingest observation time;
  * payload AND observation time both earlier than the child's stamp ->
    `valid_to == valid_from` (the window is never inverted);
  * payload at/after the child's stamp -> the payload's `updated_at` is kept
    exactly.

The observation time is the ingest clock, pinned with `unittest.mock.patch`
on `zaxbygraph.store.utcnow` (and on that module's `datetime`, so an
implementation that reads the clock directly instead of through `utcnow()`
still observes the same instant). Every assertion reads the STORED
`revisions` rows, so it holds whatever internal plumbing the fix chooses.
"""

from __future__ import annotations

import sys
from pathlib import Path
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from fixtures import REPO, TempDBTest, comment, issue, review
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


# The child's own stamp: a comment's created_at/updated_at, a review's
# submitted_at. Every payload below LAGS this stamp, which is the trigger.
CHILD_STAMP = "2026-01-01T12:08:21Z"
# The incoming item's `updated_at` in the deleting ingest (lagging payload).
LAGGING_PAYLOAD = "2026-01-01T12:05:00Z"
# The first ingest's item stamp (the item was current when the child existed).
FIRST_ITEM_STAMP = "2026-01-01T12:10:00Z"
# A payload that is at/after the child's stamp - the ordinary deletion.
PAYLOAD_AFTER_CHILD = "2026-01-01T13:00:00Z"
# The ingest observation time, AFTER the child's stamp (usable end).
OBSERVATION_AFTER_CHILD = "2026-01-01T12:30:00Z"
# The ingest observation time, BEFORE the child's stamp (no usable end).
OBSERVATION_BEFORE_CHILD = "2026-01-01T12:07:00Z"

COMMENT_ID = 50_001
REVIEW_ID = 60_001


def instant(stamp: str) -> datetime:
    """An aware datetime for an ISO-8601 stamp (`Z` or numeric offset).

    Compared as an instant, not as a string, so the check pins the WINDOW's
    position in time rather than one particular rendering of it.
    """
    text = stamp.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:  # pragma: no cover - a broken stamp is a failure
        raise AssertionError(f"not an ISO-8601 timestamp: {stamp!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class InvertedWindowTests(TempDBTest):
    """AC1-AC4 of issue #101 (the tombstone window of a deleted child)."""

    def ingest(
        self,
        list_raw: dict,
        *,
        issue_comments: list[dict] | None = None,
        reviews: list[dict] | None = None,
    ) -> None:
        """One item ingest inside the caller-owned transaction (issue #25)."""
        self.conn.execute("BEGIN")
        ingest_item(
            self.conn,
            REPO,
            list_raw,
            pull_raw=None,
            issue_comments=issue_comments or [],
            review_comments=[],
            reviews=reviews or [],
            files=[],
            include_patches=False,
            children_complete={"issue_comments": True, "reviews": True},
        )
        self.conn.commit()

    def frozen_clock(self, stamp: str):
        """Pin the ingest clock to `stamp`.

        `store.utcnow` is the clock the ingest path reads; the module's
        `datetime` is pinned too so an implementation that reads the clock
        directly (`datetime.now(timezone.utc)`) observes the same instant.
        """
        fixed = instant(stamp)

        class _FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                if tz is None:
                    return fixed.replace(tzinfo=None)
                return fixed.astimezone(tz)

        return patch.multiple(
            "zaxbygraph.store",
            utcnow=lambda: stamp,
            datetime=_FrozenDatetime,
        )

    def revision_rows(self) -> list[tuple]:
        return [
            tuple(row)
            for row in self.conn.execute(
                "SELECT entity, entity_id, kind, origin, content, valid_from,"
                " valid_to FROM revisions WHERE repo = ? AND number = ? ORDER BY id",
                (REPO, 1),
            )
        ]

    def test_deleted_comment_with_a_lagging_payload_ends_at_the_observation_time(self) -> None:
        """AC1: the deleted comment's window ends at the ingest observation
        time - not at the lagging payload, and never before it begins."""
        with self.frozen_clock(OBSERVATION_AFTER_CHILD):
            self.ingest(
                issue(1, title="t", body="b", updated_at=FIRST_ITEM_STAMP),
                issue_comments=[comment(COMMENT_ID, "hello", created_at=CHILD_STAMP)],
            )
            # The child is gone from a complete section, and the item's
            # updated_at LAGS the child's own stamp.
            self.ingest(
                issue(1, title="t", body="b", updated_at=LAGGING_PAYLOAD),
                issue_comments=[],
            )
        rows = self.revision_rows()
        self.assertEqual(len(rows), 1, f"expected one tombstone row, got {rows!r}")
        entity, entity_id, kind, origin, content, valid_from, valid_to = rows[0]
        self.assertEqual(
            (entity, entity_id, kind, origin),
            ("comment", COMMENT_ID, "issue_comment", "deleted"),
        )
        self.assertEqual(content, "hello")
        self.assertEqual(valid_from, CHILD_STAMP)
        self.assertEqual(
            instant(valid_to),
            instant(OBSERVATION_AFTER_CHILD),
            f"valid_to must be the ingest observation time, got {valid_to!r}",
        )
        self.assertNotEqual(valid_to, LAGGING_PAYLOAD)
        self.assertGreaterEqual(instant(valid_to), instant(valid_from))

    def test_deleted_review_with_a_lagging_payload_ends_at_the_observation_time(self) -> None:
        """AC2: the deleted review's window ends at the ingest observation
        time - not at the lagging payload, and never before it begins."""
        stored = review(REVIEW_ID, "APPROVED", body="looks good")
        stored["submitted_at"] = CHILD_STAMP
        with self.frozen_clock(OBSERVATION_AFTER_CHILD):
            self.ingest(
                issue(1, title="t", body="b", updated_at=FIRST_ITEM_STAMP),
                reviews=[stored],
            )
            self.ingest(
                issue(1, title="t", body="b", updated_at=LAGGING_PAYLOAD),
                reviews=[],
            )
        rows = self.revision_rows()
        self.assertEqual(len(rows), 1, f"expected one tombstone row, got {rows!r}")
        entity, entity_id, kind, origin, content, valid_from, valid_to = rows[0]
        self.assertEqual(
            (entity, entity_id, kind, origin),
            ("review", REVIEW_ID, None, "deleted"),
        )
        self.assertEqual(content, "looks good")
        self.assertEqual(valid_from, CHILD_STAMP)
        self.assertEqual(
            instant(valid_to),
            instant(OBSERVATION_AFTER_CHILD),
            f"valid_to must be the ingest observation time, got {valid_to!r}",
        )
        self.assertNotEqual(valid_to, LAGGING_PAYLOAD)
        self.assertGreaterEqual(instant(valid_to), instant(valid_from))

    def test_deleted_child_with_a_lagging_payload_and_a_behind_clock_is_never_inverted(self) -> None:
        """AC3: when the payload AND the observation time both precede the
        child's stamp, the window collapses to `valid_from == valid_to`."""
        with self.frozen_clock(OBSERVATION_BEFORE_CHILD):
            self.ingest(
                issue(1, title="t", body="b", updated_at=FIRST_ITEM_STAMP),
                issue_comments=[comment(COMMENT_ID, "hello", created_at=CHILD_STAMP)],
            )
            self.ingest(
                issue(1, title="t", body="b", updated_at=LAGGING_PAYLOAD),
                issue_comments=[],
            )
        rows = self.revision_rows()
        self.assertEqual(len(rows), 1, f"expected one tombstone row, got {rows!r}")
        _entity, _entity_id, _kind, origin, _content, valid_from, valid_to = rows[0]
        self.assertEqual(origin, "deleted")
        self.assertEqual(valid_from, CHILD_STAMP)
        self.assertEqual(
            valid_to,
            valid_from,
            f"window must never end before it begins: {valid_from!r} -> {valid_to!r}",
        )
        self.assertGreaterEqual(instant(valid_to), instant(valid_from))

    def test_ordinary_deletion_keeps_the_payload_window(self) -> None:
        """AC4 (regression floor): a deletion whose payload is at/after the
        child's stamp keeps the payload's `updated_at` exactly."""
        with self.frozen_clock(OBSERVATION_AFTER_CHILD):
            self.ingest(
                issue(1, title="t", body="b", updated_at=FIRST_ITEM_STAMP),
                issue_comments=[comment(COMMENT_ID, "hello", created_at=CHILD_STAMP)],
            )
            self.ingest(
                issue(1, title="t", body="b", updated_at=PAYLOAD_AFTER_CHILD),
                issue_comments=[],
            )
        rows = self.revision_rows()
        self.assertEqual(len(rows), 1, f"expected one tombstone row, got {rows!r}")
        _entity, _entity_id, _kind, origin, _content, valid_from, valid_to = rows[0]
        self.assertEqual(origin, "deleted")
        self.assertEqual(valid_from, CHILD_STAMP)
        self.assertEqual(valid_to, PAYLOAD_AFTER_CHILD)


if __name__ == "__main__":  # pragma: no cover - convenience entry point
    unittest.main()
