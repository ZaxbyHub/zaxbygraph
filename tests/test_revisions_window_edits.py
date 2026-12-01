"""Issue #101 (revisions, EDIT rows): a revision window must never end
before it begins.

The defect (src/zaxbygraph/store.py, `write_revisions`): the pre-image of an
EDIT row takes `valid_to` straight from the payload stamp - the incoming
item's `updated_at` for item and review edits, the comment's own incoming
`updated_at` for comment edits - and never compares it with the window's
start. A payload that lags the stored stamp (a replayed listing payload, a
machine whose clock is behind GitHub's) therefore writes an INVERTED window
(`valid_to < valid_from`), which every as-of/history reader cannot use. The
only guard today skips NULL windows.

The contract pinned here:
  * the payload end is kept VERBATIM only when its PARSED AWARE instant is
    at or after the parsed start;
  * otherwise the end is the ingest observation time (`store.utcnow()`,
    patchable) when that instant is at or after the start;
  * otherwise the end is the start itself - the window collapses, it never
    inverts;
  * stamps are compared as INSTANTS, so a numerically-later `Z` string cannot
    mask an earlier `-05:00` instant;
  * a NULL payload end still writes NO revision (issue #25 PRR-003 floor).

Every assertion reads the STORED `revisions` rows, so the checks hold
whatever internal plumbing the fix chooses. The observation time is pinned
with `unittest.mock.patch` on `zaxbygraph.store.utcnow` (and on that
module's `datetime`, so an implementation that reads the clock directly
instead of through `utcnow()` observes the same instant).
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


# --- check tags: every assertion message carries the check's name ---------

ITEM_EDIT_CHECK = "test_lagging_item_edit_writes_a_monotonic_window"
CHILD_EDITS_CHECK = "test_lagging_child_edits_write_monotonic_windows"
MIXED_OFFSET_CHECK = "test_mixed_offset_payload_timestamps_compare_as_instants"
NULL_END_CHECK = "test_null_payload_end_writes_no_revision"

# --- scenario stamps ------------------------------------------------------

# Item edit: the stored item's stamp, the lagging payload, and an observation
# time that is usable (after the start).
ITEM_STORED_STAMP = "2026-01-01T12:10:00Z"
ITEM_LAGGING_PAYLOAD = "2026-01-01T12:05:00Z"
ITEM_OBSERVATION = "2026-01-01T12:30:00Z"

# Child edits: the first ingest's item stamp, the second ingest's lagging
# item payload, two comments (one whose own incoming updated_at is usable,
# one whose own incoming updated_at lags its stored stamp), one review, and
# an observation time that is usable and DISTINCT from the usable comment
# stamp (so "kept the comment's own stamp" is distinguishable from "fell
# back to the observation").
CHILD_ITEM_STAMP = "2026-01-01T12:00:00Z"
CHILD_LAGGING_ITEM = "2026-01-01T12:04:00Z"
CHILD_PREFER_STORED = "2026-01-01T12:02:00Z"
CHILD_PREFER_OWN = "2026-01-01T12:30:00Z"
CHILD_LAG_STORED = "2026-01-01T12:09:00Z"
CHILD_LAG_OWN = "2026-01-01T12:07:00Z"
CHILD_REVIEW_STORED = "2026-01-01T12:05:00Z"
CHILD_OBSERVATION = "2026-01-01T12:40:00Z"

# Mixed offsets: the stored stamp carries -05:00 (17:00Z), the payload end
# is a numerically-later `Z` string that is five hours EARLIER as an instant
# (12:00Z). One observation time after the start, one behind it.
MIXED_VALID_FROM = "2026-01-01T12:00:00-05:00"
MIXED_PAYLOAD_END = "2026-01-01T12:00:00Z"
MIXED_OBSERVATION = "2026-01-01T18:00:00Z"
MIXED_BEHIND_OBSERVATION = "2026-01-01T16:00:00Z"

# NULL payload end: the stored stamp of the first ingest.
NULL_STORED_STAMP = "2026-01-01T12:10:00Z"
NULL_OBSERVATION = "2026-01-01T12:30:00Z"

COMMENT_PREFER_ID = 50_101
COMMENT_LAG_ID = 50_102
REVIEW_ID = 60_101


def instant(stamp: str, tag: str = "", label: str = "timestamp") -> datetime:
    """An aware datetime for an ISO-8601 stamp (`Z` or numeric offset).

    Compared as an instant, not as a string, so a check pins the WINDOW's
    position in time rather than one particular rendering of it. Every
    failure path carries the check's tag.
    """
    text = stamp.strip() if isinstance(stamp, str) else ""
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise AssertionError(
            f"{tag}: {label} is not an ISO-8601 timestamp: {stamp!r}"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class RevisionEditWindowTests(TempDBTest):
    """AC20-AC23 of issue #101 (the window of an EDIT pre-image)."""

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

        return patch.multiple("zaxbygraph.store", utcnow=lambda: stamp, datetime=_FrozenDatetime)

    def revision_rows(self, number: int = 1) -> list[tuple]:
        return [
            tuple(row)
            for row in self.conn.execute(
                "SELECT entity, entity_id, kind, origin, content, valid_from,"
                " valid_to FROM revisions WHERE repo = ? AND number = ? ORDER BY id",
                (REPO, number),
            )
        ]

    def assert_instant(self, value, expected, tag: str, label: str) -> None:
        """`value` (a stored stamp) is the same instant as `expected`."""
        self.assertIsInstance(
            value, str, f"{tag}: {label} must be a stored timestamp string, got {value!r}"
        )
        self.assertEqual(
            instant(value, tag, label),
            instant(expected, tag, label),
            f"{tag}: {label} must be the instant of {expected!r}, got {value!r}",
        )

    def assert_not_before(self, valid_to, valid_from, tag: str, label: str) -> None:
        """The stored window never ends before it begins."""
        self.assertGreaterEqual(
            instant(valid_to, tag, "valid_to"),
            instant(valid_from, tag, "valid_from"),
            f"{tag}: the {label} window must never end before it begins "
            f"({valid_from!r} -> {valid_to!r})",
        )

    def test_lagging_item_edit_writes_a_monotonic_window(self) -> None:
        """AC20: an item title/body edit whose incoming `updated_at` LAGS
        the stored item's stamp writes a monotonic window - it ends at the
        ingest observation time and never before it begins."""
        tag = ITEM_EDIT_CHECK
        with self.frozen_clock(ITEM_OBSERVATION):
            self.ingest(
                issue(1, title="old title", body="stable body", updated_at=ITEM_STORED_STAMP)
            )
            # The title changed, but the payload's updated_at is EARLIER than
            # the stamp the item already carries.
            self.ingest(
                issue(1, title="new title", body="stable body", updated_at=ITEM_LAGGING_PAYLOAD)
            )
        rows = self.revision_rows()
        self.assertEqual(len(rows), 1, f"{tag}: expected one item-edit pre-image row, got {rows!r}")
        entity, entity_id, kind, origin, content, valid_from, valid_to = rows[0]
        self.assertEqual(
            (entity, entity_id, kind, origin),
            ("item_title", None, None, "edit"),
            f"{tag}: the pre-image must be the displaced item title",
        )
        self.assertEqual(content, "old title", f"{tag}: the pre-image must hold the DISPLACED title")
        self.assertEqual(
            valid_from, ITEM_STORED_STAMP,
            f"{tag}: valid_from must be the stored item's stamp, got {valid_from!r}",
        )
        self.assert_instant(valid_to, ITEM_OBSERVATION, tag, "valid_to (the window end)")
        self.assertNotEqual(
            valid_to, ITEM_LAGGING_PAYLOAD,
            f"{tag}: the lagging payload stamp must not be stored as the window end",
        )
        self.assert_not_before(valid_to, valid_from, tag, "item edit")

    def test_lagging_child_edits_write_monotonic_windows(self) -> None:
        """AC21: a comment edit and a review edit whose payload times lag
        their stored stamps write monotonic windows; a comment edit whose own
        incoming `updated_at` is usable still keeps that stamp."""
        tag = CHILD_EDITS_CHECK
        stored_prefer = comment(COMMENT_PREFER_ID, "first", created_at=CHILD_PREFER_STORED)
        stored_lag = comment(COMMENT_LAG_ID, "second", created_at=CHILD_LAG_STORED)
        stored_review = review(REVIEW_ID, "APPROVED", body="ship it")
        stored_review["submitted_at"] = CHILD_REVIEW_STORED
        with self.frozen_clock(CHILD_OBSERVATION):
            self.ingest(
                issue(1, title="t", body="b", updated_at=CHILD_ITEM_STAMP),
                issue_comments=[stored_prefer, stored_lag],
                reviews=[stored_review],
            )
            # The comment whose own incoming updated_at is usable ...
            prefer = comment(COMMENT_PREFER_ID, "first edited", created_at=CHILD_PREFER_STORED)
            prefer["updated_at"] = CHILD_PREFER_OWN
            # ... and the comment whose own incoming updated_at lags.
            lag = comment(COMMENT_LAG_ID, "second edited", created_at=CHILD_LAG_STORED)
            lag["updated_at"] = CHILD_LAG_OWN
            # The review's edit takes the ITEM's incoming updated_at as its
            # payload end, and that payload lags too.
            edited_review = review(REVIEW_ID, "APPROVED", body="ship it now")
            edited_review["submitted_at"] = CHILD_REVIEW_STORED
            self.ingest(
                issue(1, title="t", body="b", updated_at=CHILD_LAGGING_ITEM),
                issue_comments=[prefer, lag],
                reviews=[edited_review],
            )
        rows = self.revision_rows()
        by_key = {(row[0], row[1]): row for row in rows}
        self.assertEqual(
            sorted(by_key),
            [("comment", COMMENT_PREFER_ID), ("comment", COMMENT_LAG_ID), ("review", REVIEW_ID)],
            f"{tag}: expected exactly one pre-image per edited child, got {rows!r}",
        )

        # The comment edit with a USABLE own stamp keeps that stamp.
        _e, _i, _k, _o, content, valid_from, valid_to = by_key[("comment", COMMENT_PREFER_ID)]
        self.assertEqual(content, "first", f"{tag}: the comment pre-image must hold the DISPLACED body")
        self.assertEqual(
            valid_from, CHILD_PREFER_STORED,
            f"{tag}: the comment's valid_from must be its stored stamp, got {valid_from!r}",
        )
        self.assert_instant(valid_to, CHILD_PREFER_OWN, tag, "the usable comment edit's valid_to")
        self.assertNotEqual(
            instant(valid_to, tag, "valid_to"), instant(CHILD_OBSERVATION, tag, "observation"),
            f"{tag}: a comment edit whose own updated_at is usable must keep the "
            f"comment's stamp, not fall back to the observation time",
        )

        # The comment edit whose own stamp lags falls back to the observation.
        _e, _i, _k, _o, content, valid_from, valid_to = by_key[("comment", COMMENT_LAG_ID)]
        self.assertEqual(content, "second", f"{tag}: the comment pre-image must hold the DISPLACED body")
        self.assertEqual(
            valid_from, CHILD_LAG_STORED,
            f"{tag}: the comment's valid_from must be its stored stamp, got {valid_from!r}",
        )
        self.assert_instant(valid_to, CHILD_OBSERVATION, tag, "the lagging comment edit's valid_to")
        self.assertNotEqual(
            valid_to, CHILD_LAG_OWN,
            f"{tag}: the lagging comment stamp must not be stored as the window end",
        )
        self.assert_not_before(valid_to, valid_from, tag, "comment edit")

        # The review edit's payload end is the ITEM's lagging updated_at.
        _e, _i, _k, _o, content, valid_from, valid_to = by_key[("review", REVIEW_ID)]
        self.assertEqual(content, "ship it", f"{tag}: the review pre-image must hold the DISPLACED body")
        self.assertEqual(
            valid_from, CHILD_REVIEW_STORED,
            f"{tag}: the review's valid_from must be its stored submitted_at, got {valid_from!r}",
        )
        self.assert_instant(valid_to, CHILD_OBSERVATION, tag, "the lagging review edit's valid_to")
        self.assertNotEqual(
            valid_to, CHILD_LAGGING_ITEM,
            f"{tag}: the lagging item payload stamp must not be stored as the window end",
        )
        self.assert_not_before(valid_to, valid_from, tag, "review edit")

    def test_mixed_offset_payload_timestamps_compare_as_instants(self) -> None:
        """AC22: a `-05:00` start and a numerically-later `Z` payload end
        compare as INSTANTS - the `Z` string is five hours EARLIER, so the
        inverted pair must not be stored."""
        tag = MIXED_OFFSET_CHECK
        with self.frozen_clock(MIXED_OBSERVATION):
            self.ingest(issue(1, title="old", body="b", updated_at=MIXED_VALID_FROM))
            # "2026-01-01T12:00:00Z" sorts AFTER "2026-01-01T12:00:00-05:00"
            # as a string, but is five hours EARLIER as an instant.
            self.ingest(issue(1, title="new", body="b", updated_at=MIXED_PAYLOAD_END))
        rows = self.revision_rows()
        self.assertEqual(len(rows), 1, f"{tag}: expected one item-edit pre-image row, got {rows!r}")
        entity, entity_id, kind, origin, _content, valid_from, valid_to = rows[0]
        self.assertEqual(
            (entity, entity_id, kind, origin), ("item_title", None, None, "edit"),
            f"{tag}: the pre-image must be the displaced item title",
        )
        self.assertEqual(
            valid_from, MIXED_VALID_FROM,
            f"{tag}: valid_from must keep the payload's original spelling, got {valid_from!r}",
        )
        self.assertNotEqual(
            valid_to, MIXED_PAYLOAD_END,
            f"{tag}: the numerically-later Z string must not be stored as the window "
            f"end - it is an earlier INSTANT",
        )
        self.assert_not_before(valid_to, valid_from, tag, "mixed-offset item edit")
        self.assertIn(
            instant(valid_to, tag, "valid_to"),
            (instant(MIXED_OBSERVATION, tag, "observation"), instant(MIXED_VALID_FROM, tag, "start")),
            f"{tag}: the window end must be the observation time or the start, got {valid_to!r}",
        )

        # The same mixed offsets with an observation time that is itself
        # behind the start: the window then collapses onto the start.
        with self.frozen_clock(MIXED_BEHIND_OBSERVATION):
            self.ingest(issue(2, title="old", body="b", updated_at=MIXED_VALID_FROM))
            self.ingest(issue(2, title="new", body="b", updated_at=MIXED_PAYLOAD_END))
        behind_rows = self.revision_rows(2)
        self.assertEqual(len(behind_rows), 1, f"{tag}: expected one item-edit pre-image row, got {behind_rows!r}")
        _e, _i, _k, _o, _c, valid_from, valid_to = behind_rows[0]
        self.assertEqual(
            valid_from, MIXED_VALID_FROM,
            f"{tag}: valid_from must keep the payload's original spelling, got {valid_from!r}",
        )
        self.assertNotEqual(
            valid_to, MIXED_PAYLOAD_END,
            f"{tag}: the numerically-later Z string must not be stored as the window "
            f"end - it is an earlier INSTANT",
        )
        self.assert_instant(valid_to, MIXED_VALID_FROM, tag, "the collapsed window's valid_to")
        self.assert_not_before(valid_to, valid_from, tag, "collapsed item edit")

    def test_null_payload_end_writes_no_revision(self) -> None:
        """AC23 (regression floor): a NULL payload end with a non-NULL start
        still writes NO revision - the PRR-003 floor, unchanged."""
        tag = NULL_END_CHECK
        with self.frozen_clock(NULL_OBSERVATION):
            self.ingest(issue(1, title="old title", body="b", updated_at=NULL_STORED_STAMP))
            second = issue(1, title="new title", body="b")
            second["updated_at"] = None
            self.ingest(second)
        # The edit really landed, so the empty revision table is a decision
        # and not a missed ingest.
        stored = self.conn.execute(
            "SELECT title, updated_at FROM items WHERE repo = ? AND number = ?", (REPO, 1)
        ).fetchone()
        self.assertEqual(stored["title"], "new title", f"{tag}: the ingest must have applied the edit")
        self.assertIsNone(
            stored["updated_at"], f"{tag}: the payload's NULL updated_at must be stored as NULL"
        )
        rows = self.revision_rows()
        self.assertEqual(
            len(rows), 0,
            f"{tag}: a NULL payload end with a non-NULL start must write no revision, got {rows!r}",
        )


if __name__ == "__main__":  # pragma: no cover - convenience entry point
    unittest.main()
