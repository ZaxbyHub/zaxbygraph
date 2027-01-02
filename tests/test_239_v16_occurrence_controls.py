"""PR239 R2 identity regressions over the v16 torn-retry state."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import call, patch

from fixtures import FakeGitHubSource, REPO, issue
from zaxbygraph.db import connect, init_schema
from zaxbygraph.store import write_pending
from zaxbygraph.sync import SyncError, _retry_torn_pending, sync_repo


NUMBER = 239
FOREIGN_REPO = "otherorg/other-repo"
ATTEMPT = "r2-occurrence-attempt"
FLOOR = "2026-01-01T00:00:00Z"
TORN_OCCURRENCE = 7


def _foreign_item(number: int | None) -> dict:
    owner, name = FOREIGN_REPO.split("/", 1)
    record_number = number if number is not None else NUMBER
    row = issue(
        record_number,
        repo=FOREIGN_REPO,
        title="foreign destination",
        updated_at="2026-01-02T00:00:00Z",
    )
    row.update(
        id=90_000 + record_number,
        repository_url=f"https://api.github.com/repos/{FOREIGN_REPO}",
        repository={
            "full_name": FOREIGN_REPO,
            "name": name,
            "owner": {"login": owner},
        },
    )
    if number is None:
        # The repository identity is present, but R2 is not a numbered item
        # observation and cannot confirm a transfer.
        row.pop("number")
        row.pop("html_url")
        row.pop("url")
    return row


def _seed_target() -> tuple[tempfile.TemporaryDirectory, object, FakeGitHubSource]:
    temp_dir = tempfile.TemporaryDirectory()
    conn = connect(Path(temp_dir.name) / "history.db")
    init_schema(conn)
    source = FakeGitHubSource()
    source.add_issue(
        issue(
            NUMBER,
            title="stored local issue",
            updated_at="2026-01-01T00:00:00Z",
        )
    )
    sync_repo(conn, source, REPO)
    return temp_dir, conn, source


def _targeted_r2_state(r2_number: int | None) -> tuple[tuple, list, int]:
    temp_dir, conn, source = _seed_target()
    try:
        original = conn.execute(
            "SELECT id, title, state FROM items WHERE repo = ? AND number = ?",
            (REPO, NUMBER),
        ).fetchone()
        watermark = conn.execute(
            "SELECT issues_since FROM sync_state WHERE repo = ?", (REPO,)
        ).fetchone()["issues_since"]
        getter = patch.object(
            source,
            "get_issues",
            create=True,
            side_effect=[
                {NUMBER: (_foreign_item(NUMBER), 200)},
                {NUMBER: (_foreign_item(r2_number), 200)},
            ],
        )
        with patch.object(
            source, "canonical_repository", return_value=REPO, create=True
        ) as canonical, getter as get_issues:
            try:
                sync_repo(conn, source, REPO, numbers=[NUMBER])
            except SyncError:
                # An unusable R2 may be reported as a sync error. The local
                # item and its listing watermark must still remain intact.
                pass
        row = conn.execute(
            "SELECT id, title, state FROM items WHERE repo = ? AND number = ?",
            (REPO, NUMBER),
        ).fetchone()
        after_watermark = conn.execute(
            "SELECT issues_since FROM sync_state WHERE repo = ?", (REPO,)
        ).fetchone()["issues_since"]
        assert get_issues.call_args_list == [call([NUMBER]), call([NUMBER])]
        assert canonical.call_count == 1
        assert after_watermark == watermark
        return tuple(row), tuple(original), canonical.call_count
    finally:
        conn.close()
        temp_dir.cleanup()


def test_targeted_r2_zero_and_missing_number_preserve_local_item() -> None:
    for label, r2_number in (("zero", 0), ("missing", None)):
        row, original, rereads = _targeted_r2_state(r2_number)
        assert rereads == 1, f"{label} R2 must follow one canonical lookup"
        assert row == (original[0], original[1], "open"), (
            f"{label} R2 was accepted as a transfer: {row!r}"
        )


def test_targeted_r2_positive_foreign_renumber_is_a_transfer_control() -> None:
    row, original, rereads = _targeted_r2_state(NUMBER + 700)
    assert rereads == 1
    assert row == (original[0], original[1], "transferred")


def _torn_state_after_r2(r2_number: int | None) -> tuple:
    temp_dir, conn, source = _seed_target()
    try:
        local = conn.execute(
            "SELECT id, title, updated_at FROM items WHERE repo = ? AND number = ?",
            (REPO, NUMBER),
        ).fetchone()
        conn.execute(
            "UPDATE sync_state SET full_sync_pending = 1, full_sync_attempt = ?,"
            " listing_floor = ?, listing_floor_active = 1 WHERE repo = ?",
            (ATTEMPT, FLOOR, REPO),
        )
        conn.execute(
            """
            INSERT INTO sync_attempt_items
                (repo, number, attempt, occurrence, updated_at, details_complete,
                 bulk_children, include_patches, fetched_at)
            VALUES (?, ?, ?, 2, ?, 1, 0, 0, ?)
            """,
            (REPO, NUMBER, ATTEMPT, local["updated_at"], FLOOR),
        )
        conn.commit()
        write_pending(
            conn, REPO, [NUMBER], "torn", torn_occurrence=TORN_OCCURRENCE
        )

        before_state = tuple(conn.execute(
            "SELECT issues_since, listing_floor, listing_floor_active,"
            " full_sync_pending, full_sync_attempt, last_error"
            " FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone())
        before_pending = tuple(conn.execute(
            "SELECT number, reason, torn_occurrence FROM sync_pending"
            " WHERE repo = ? AND number = ? AND reason = 'torn'",
            (REPO, NUMBER),
        ).fetchone())
        before_memo = tuple(tuple(row) for row in conn.execute(
            "SELECT number, attempt, occurrence, updated_at, details_complete,"
            " bulk_children, include_patches FROM sync_attempt_items"
            " WHERE repo = ? AND number = ? ORDER BY occurrence",
            (REPO, NUMBER),
        ).fetchall())
        getter = patch.object(
            source,
            "get_issues",
            create=True,
            side_effect=[
                {NUMBER: (_foreign_item(NUMBER), 200)},
                {NUMBER: (_foreign_item(r2_number), 200)},
            ],
        )
        with patch.object(
            source, "canonical_repository", return_value=REPO, create=True
        ) as canonical, getter as get_issues:
            try:
                _retry_torn_pending(
                    conn, source, REPO, [NUMBER], False, set(), None, FLOOR
                )
            except SyncError:
                # An unusable R2 may abort the retry. It must not discharge its
                # durable obligation or change the active attempt state.
                pass
        after_state = tuple(conn.execute(
            "SELECT issues_since, listing_floor, listing_floor_active,"
            " full_sync_pending, full_sync_attempt, last_error"
            " FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone())
        after_pending_row = conn.execute(
            "SELECT number, reason, torn_occurrence FROM sync_pending"
            " WHERE repo = ? AND number = ? AND reason = 'torn'",
            (REPO, NUMBER),
        ).fetchone()
        after_pending = None if after_pending_row is None else tuple(after_pending_row)
        after_memo = tuple(tuple(row) for row in conn.execute(
            "SELECT number, attempt, occurrence, updated_at, details_complete,"
            " bulk_children, include_patches FROM sync_attempt_items"
            " WHERE repo = ? AND number = ? ORDER BY occurrence",
            (REPO, NUMBER),
        ).fetchall())
        item = conn.execute(
            "SELECT id, title, state FROM items WHERE repo = ? AND number = ?",
            (REPO, NUMBER),
        ).fetchone()
        assert get_issues.call_args_list == [call([NUMBER]), call([NUMBER])]
        assert canonical.call_count == 1
        return (
            before_state,
            after_state,
            before_pending,
            after_pending,
            before_memo,
            after_memo,
            (item["id"], item["title"], item["state"]),
            (local["id"], local["title"], "open"),
        )
    finally:
        conn.close()
        temp_dir.cleanup()


def _assert_torn_obligation_and_attempt_are_unchanged(r2_number: int | None) -> None:
    (
        before_state,
        after_state,
        before_pending,
        after_pending,
        before_memo,
        after_memo,
        item,
        local,
    ) = _torn_state_after_r2(r2_number)
    assert after_state == before_state
    assert after_pending == before_pending == (NUMBER, "torn", TORN_OCCURRENCE)
    assert after_memo == before_memo
    assert item == local
    assert all(row[2] != TORN_OCCURRENCE for row in after_memo)


def test_zero_number_torn_retry_preserves_attempt_and_occurrence() -> None:
    _assert_torn_obligation_and_attempt_are_unchanged(0)


def test_missing_number_torn_retry_preserves_attempt_and_occurrence() -> None:
    _assert_torn_obligation_and_attempt_are_unchanged(None)
