from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from fixtures import (
    REPO,
    BulkNestedSource,
    FakeGitHubSource,
    issue,
    pr_file,
    pull,
    ts,
)
from zaxbygraph.db import connect, init_schema
from zaxbygraph.github import GitHubError
from zaxbygraph.query import status
from zaxbygraph.sync import SyncError, sync_repo


POISON_ITEM = 209
LATER_ITEM = 210


class _PoisonFileMixin:
    """Fake the exact HTTP 422 shape without network or REST credentials."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.reject_file_numbers: set[int] = set()

    def list_pr_files(self, number: int) -> list[dict]:
        if number in self.reject_file_numbers:
            raise GitHubError(
                "HTTP 422: this diff is taking too long to generate",
                status=None,
                response_status=422,
            )
        return super().list_pr_files(number)

    def get_issues(self, numbers: list[int]) -> dict[int, tuple[dict, None]]:
        return {
            number: (deepcopy(self.issues[number]), None)
            for number in numbers
            if number in self.issues
        }


class _RestSource(_PoisonFileMixin, FakeGitHubSource):
    pass


class _GraphQLSource(_PoisonFileMixin, BulkNestedSource):
    pass


class _TornRetrySource(_RestSource):
    def __init__(self) -> None:
        super().__init__()
        self.hidden_from_listing: set[int] = set()

    def list_issues(self, since: str | None):
        for row in super().list_issues(since):
            if row["number"] not in self.hidden_from_listing:
                yield row


def _new_store():
    conn = connect(Path(":memory:"))
    init_schema(conn)
    return conn


def _source(mode: str):
    if mode == "rest":
        return _RestSource()
    if mode == "graphql":
        return _GraphQLSource()
    raise AssertionError(f"unknown fixture mode: {mode}")


def _add_pr(source, number: int, updated_at: str, title: str, filename: str) -> None:
    pull_raw = pull(number)
    pull_raw["updated_at"] = updated_at
    source.add_pr(
        issue(number, kind="pr", title=title, updated_at=updated_at),
        pull_raw,
        [pr_file(filename)],
    )


def _sync(conn, source, mode: str) -> dict:
    return sync_repo(
        conn,
        source,
        REPO,
        fetch_source=mode,
        source_name=mode,
    )


def _sync_with_poisoned_item(conn, source, mode: str) -> dict | None:
    try:
        return _sync(conn, source, mode)
    except SyncError as exc:
        assert "HTTP 422" in str(exc)
        return None


def _item_title(conn, number: int) -> str | None:
    row = conn.execute(
        "SELECT title FROM items WHERE repo = ? AND number = ?",
        (REPO, number),
    ).fetchone()
    return None if row is None else row["title"]


def _file_paths(conn, number: int) -> set[str]:
    rows = conn.execute(
        "SELECT path FROM pr_files WHERE repo = ? AND number = ? ORDER BY path",
        (REPO, number),
    ).fetchall()
    return {row["path"] for row in rows}


def _contains_status_number(value, number: int) -> bool:
    if isinstance(value, dict):
        return any(
            _contains_status_number(key, number)
            or _contains_status_number(child, number)
            for key, child in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_status_number(child, number) for child in value)
    if isinstance(value, int):
        return value == number
    if isinstance(value, str):
        return value in (str(number), f"#{number}")
    return False


def _check_later_items(mode: str) -> None:
    conn = _new_store()
    try:
        source = _source(mode)
        _add_pr(source, POISON_ITEM, ts(2090), "old snapshot", "old.py")
        _sync(conn, source, mode)

        _add_pr(source, POISON_ITEM, ts(5000), "new snapshot", "new.py")
        _add_pr(source, LATER_ITEM, ts(6000), "later item", "later.py")
        source.reject_file_numbers.add(POISON_ITEM)
        if mode == "graphql":
            source.incomplete_files.add(POISON_ITEM)

        _sync_with_poisoned_item(conn, source, mode)

        assert _item_title(conn, POISON_ITEM) == "old snapshot"
        assert _file_paths(conn, POISON_ITEM) == {"old.py"}
        assert conn.execute(
            "SELECT 1 FROM items WHERE repo = ? AND number = ?",
            (REPO, LATER_ITEM),
        ).fetchone() is not None, "the items after the failing one are missing"

        source.reject_file_numbers.clear()
        if mode == "graphql":
            source.incomplete_files.clear()
        _sync(conn, source, mode)

        assert _item_title(conn, POISON_ITEM) == "new snapshot"
        assert _file_paths(conn, POISON_ITEM) == {"new.py"}
        assert status(conn, REPO)["repos"][0]["complete"] is True
    finally:
        conn.close()


def test_later_items() -> None:
    """A REST detail 422 must not stop later items; ordinary sync retries it."""
    _check_later_items("rest")


def test_graphql_incomplete_file_continuation() -> None:
    """A GraphQL page's REST continuation failure is isolated the same way."""
    _check_later_items("graphql")


def test_reported() -> None:
    """Status stays incomplete and identifies the item whose details failed."""
    conn = _new_store()
    try:
        source = _RestSource()
        _add_pr(source, POISON_ITEM, ts(2090), "old snapshot", "old.py")
        _sync(conn, source, "rest")

        _add_pr(source, POISON_ITEM, ts(5000), "new snapshot", "new.py")
        source.reject_file_numbers.add(POISON_ITEM)
        _sync_with_poisoned_item(conn, source, "rest")

        repo_status = status(conn, REPO)["repos"][0]
        assert repo_status["complete"] is False
        assert repo_status["last_error"]
        pending = conn.execute(
            "SELECT number FROM sync_pending WHERE repo = ?",
            (REPO,),
        ).fetchall()
        assert POISON_ITEM in {row["number"] for row in pending}, (
            "status does not name the failing item"
        )
        report_without_error = {
            key: value for key, value in repo_status.items() if key != "last_error"
        }
        assert _contains_status_number(report_without_error, POISON_ITEM), (
            "status does not name the failing item"
        )
    finally:
        conn.close()


def test_torn_retry_422_is_isolated_and_recovers() -> None:
    """A 422 during exact-number retry leaves the torn debt for another run."""
    conn = _new_store()
    try:
        source = _TornRetrySource()
        _add_pr(source, POISON_ITEM, ts(2090), "old snapshot", "old.py")
        _sync(conn, source, "rest")

        pull_raw = pull(POISON_ITEM)
        pull_raw["updated_at"] = ts(5500)
        source.add_pr(
            issue(
                POISON_ITEM,
                kind="pr",
                title="new snapshot",
                updated_at=ts(5000),
            ),
            pull_raw,
            [pr_file("new.py")],
        )
        _add_pr(source, LATER_ITEM, ts(6000), "later item", "later.py")
        _sync(conn, source, "rest")

        assert _item_title(conn, POISON_ITEM) == "old snapshot"
        assert _file_paths(conn, POISON_ITEM) == {"old.py"}

        pull_raw["updated_at"] = ts(5500)
        source.add_pr(
            issue(
                POISON_ITEM,
                kind="pr",
                title="new snapshot",
                updated_at=ts(5500),
            ),
            pull_raw,
            [pr_file("new.py")],
        )
        source.hidden_from_listing.add(POISON_ITEM)
        source.reject_file_numbers.add(POISON_ITEM)
        _sync(conn, source, "rest")

        assert _item_title(conn, POISON_ITEM) == "old snapshot"
        assert _file_paths(conn, POISON_ITEM) == {"old.py"}
        assert status(conn, REPO)["repos"][0]["complete"] is False

        source.reject_file_numbers.clear()
        _sync(conn, source, "rest")

        assert _item_title(conn, POISON_ITEM) == "new snapshot"
        assert _file_paths(conn, POISON_ITEM) == {"new.py"}
        assert status(conn, REPO)["repos"][0]["complete"] is True
    finally:
        conn.close()
