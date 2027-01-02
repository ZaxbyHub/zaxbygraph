"""Acceptance check AC1 for issue #229: a resumed full sync must not
re-fetch details the same attempt already completed.

RED at base (the skip memory is per-run, so the resumed run re-fetches
every item: "30 detail requests, 6 needed"), GREEN after the fix (only
items 25-30 are fetched). The later scenarios pin the remaining halves of
the skip predicate and the bulk/occurrence/profile/torn/upgrade paths the
fix must not regress:

* updated_at agreement - an item whose updated_at changed between runs is
  re-fetched;
* attempt agreement - an item completed by a different attempt (a --force
  run rotates the attempt) is re-fetched;
* details_complete agreement - an item whose ingest recorded
  details_complete=0 is re-fetched;
* bulk mixed-page / fully-covered - the bulk children call is narrowed to
  the rows the attempt has not persisted-complete;
* occurrence identity - two observations of one number (same updated_at,
  different children) are judged by their OWN delivery ordinal;
* profile drift - a changed bulk/patch profile re-fetches;
* torn retry - a resolved torn item is skipped at its preserved ordinal;
* skip + deletion - a resumed attempt skips a completed item AND still
  derives another item's deletion;
* upgrade - a v15 store migrates to v16 and the new columns/table exist.

Every scenario is reached from test_skips_completed through a helper, so
the frozen argv (pytest tests/test_full_sync_resume.py::test_skips_completed)
selects all of them.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
from copy import deepcopy
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (_REPO_ROOT / "src", _REPO_ROOT / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import zaxbygraph
from zaxbygraph.db import connect, init_schema
from zaxbygraph.github import GitHubError
from zaxbygraph.sync import sync_repo

from fixtures import REPO, FakeGitHubSource, issue, pull, pr_file, review, comment, ts
from fixtures_bulk import PageShapedBulkSource, add_page_prs
from replay import JsonlReplaySource, _RECORDED_COMPLETENESS_KEYS


class RecordingDetailSource(FakeGitHubSource):
    """FakeGitHubSource that records every per-number detail request once.

    A detail request is one of get_pull / list_issue_comments / list_reviews
    / list_review_comments / list_pr_files. The number is appended exactly
    once per call: a failing call raises before the base class ticks, a
    succeeding call ticks once in super() - never both.
    """

    def __init__(self) -> None:
        super().__init__()
        self.detail_calls: list[int] = []
        self.fail_from: int | None = None
        self.fail_releases: bool = False

    def _detail(self, number: int) -> None:
        number = int(number)
        self.detail_calls.append(number)
        if self.fail_from is not None and number >= self.fail_from:
            raise GitHubError("transient detail failure", status=500)

    def list_releases(self) -> list[dict]:
        if self.fail_releases:
            raise GitHubError("transient releases failure", status=500)
        return super().list_releases()

    def get_issues(self, numbers):
        # The exact-number seam _retry_torn_pending refreshes through.
        out: dict[int, dict] = {}
        for n in numbers:
            if int(n) in self.issues:
                out[int(n)] = deepcopy(self.issues[int(n)])
        return out

    def get_pull(self, number: int) -> dict:
        self._detail(number)
        return super().get_pull(number)

    def list_issue_comments(self, number: int) -> list[dict]:
        self._detail(number)
        return super().list_issue_comments(number)

    def list_reviews(self, number: int) -> list[dict]:
        self._detail(number)
        return super().list_reviews(number)

    def list_review_comments(self, number: int) -> list[dict]:
        self._detail(number)
        return super().list_review_comments(number)

    def list_pr_files(self, number: int) -> list[dict]:
        self._detail(number)
        return super().list_pr_files(number)


class FlaggedSectionSource(RecordingDetailSource):
    """Listing rows where item 2 carries an inline issue_comments section
    flagged incomplete: its ingest records details_complete=0 while its
    per-item fallback still fetches the comments."""

    def list_issues(self, since: str | None):
        items = sorted(
            self.issues.values(), key=lambda rec: (rec["updated_at"], rec["number"])
        )
        for stored in items:
            if since is not None and stored["updated_at"] < since:
                continue
            rec = dict(stored)
            if int(rec["number"]) == 2:
                rec["issue_comments"] = deepcopy(
                    self.issue_comments.get(int(rec["number"]), [])
                )
                rec["issue_comments_incomplete"] = True
            yield deepcopy(rec)


class BulkInterruptSource(PageShapedBulkSource):
    """Page-shaped bulk source that yields pages of 10 and fails the Nth
    fetch_children call, so a full sync commits the items before that page
    and stays pending."""

    def __init__(self, fail_on_call: int | None, fail_releases: bool = False) -> None:
        super().__init__()
        self.fail_on_call = fail_on_call
        self.fail_releases = fail_releases

    def list_releases(self) -> list[dict]:
        if self.fail_releases:
            raise GitHubError("transient releases failure", status=500)
        return super().list_releases()

    def list_issues(self, since: str | None):
        items = sorted(self.issues.values(), key=lambda r: (r["updated_at"], r["number"]))
        page: list[dict] = []
        for rec in items:
            if since is not None and rec["updated_at"] < since:
                continue
            page.append(deepcopy(rec))
            if len(page) >= 10:
                yield page
                page = []
        if page:
            yield page

    def fetch_children(self, items) -> dict[int, dict]:
        if self.fail_on_call is not None and len(self.fetch_children_calls) + 1 == self.fail_on_call:
            raise GitHubError("transient bulk failure", status=500)
        return super().fetch_children(items)


class OccurrenceSource(FakeGitHubSource):
    """Delivers plain per-item rows, then a DUPLICATE observation of number 2
    (same number, later updated_at, a distinct comment set) as the LAST
    listing row. Used to pin delivery-occurrence identity: the duplicate is a
    distinct later observation that must not be skipped just because the
    first observation of number 2 was completed."""

    def __init__(self) -> None:
        super().__init__()
        self.detail_calls: list[int] = []
        self.detail_count = 0
        self.fail_after_calls: int | None = None
        self.duplicate: dict | None = None

    def list_issues(self, since: str | None):
        items = sorted(
            self.issues.values(), key=lambda rec: (rec["updated_at"], rec["number"])
        )
        for stored in items:
            if since is not None and stored["updated_at"] < since:
                continue
            yield deepcopy(stored)
        if self.duplicate is not None:
            yield deepcopy(self.duplicate)

    def _detail(self, number: int) -> None:
        self.detail_calls.append(int(number))
        self.detail_count += 1
        if self.fail_after_calls is not None and self.detail_count >= self.fail_after_calls:
            raise GitHubError("transient detail failure", status=500)

    def list_issue_comments(self, number: int) -> list[dict]:
        self._detail(number)
        return super().list_issue_comments(number)

    def get_pull(self, number: int) -> dict:
        self._detail(number)
        return super().get_pull(number)

    def list_reviews(self, number: int) -> list[dict]:
        self._detail(number)
        return super().list_reviews(number)

    def list_review_comments(self, number: int) -> list[dict]:
        self._detail(number)
        return super().list_review_comments(number)

    def list_pr_files(self, number: int) -> list[dict]:
        self._detail(number)
        return super().list_pr_files(number)


class SC8Source(FakeGitHubSource):
    """Two deliveries of number 2 with the SAME updated_at but DISTINCT,
    disjoint comment sets (issue #229 SC-8). list_issue_comments(2) serves the
    first delivery's comments on its first call and the second delivery's on its
    second call, so the two occurrences carry different children. `raise_on`
    makes the Nth call for number 2 fail, to interrupt a run before the second
    delivery commits."""

    def __init__(self) -> None:
        super().__init__()
        self.detail_calls: list[int] = []
        self.comment_call = 0
        self.raise_on: int | None = None
        self.duplicate: dict | None = None

    def list_issues(self, since: str | None):
        items = sorted(
            self.issues.values(), key=lambda rec: (rec["updated_at"], rec["number"])
        )
        for stored in items:
            if since is not None and stored["updated_at"] < since:
                continue
            yield deepcopy(stored)
        if self.duplicate is not None:
            yield deepcopy(self.duplicate)

    def list_issue_comments(self, number: int) -> list[dict]:
        if number == 2:
            self.comment_call += 1
            if self.raise_on is not None and self.comment_call == self.raise_on:
                raise GitHubError("transient detail failure", status=500)
            if self.comment_call == 1:
                return [comment(900_001, "A-one"), comment(900_002, "A-two")]
            return [comment(900_010, "B-one"), comment(900_011, "B-two")]
        return super().list_issue_comments(number)

    def get_pull(self, number: int) -> dict:
        self.detail_calls.append(int(number))
        return super().get_pull(number)

    def list_reviews(self, number: int) -> list[dict]:
        self.detail_calls.append(int(number))
        return super().list_reviews(number)

    def list_review_comments(self, number: int) -> list[dict]:
        self.detail_calls.append(int(number))
        return super().list_review_comments(number)

    def list_pr_files(self, number: int) -> list[dict]:
        self.detail_calls.append(int(number))
        return super().list_pr_files(number)


class DeletingResumeSource(RecordingDetailSource):
    """Full-listing source with a deletion oracle for the skip+deletion
    scenario."""

    def __init__(self) -> None:
        super().__init__()
        self.deletions: dict[int, str] = {}
        self.check_deleted_calls = 0

    def check_deleted(self, numbers) -> dict[int, str]:
        self.check_deleted_calls += 1
        return {n: self.deletions[n] for n in numbers if n in self.deletions}


class LegacyReplaySource(RecordingDetailSource):
    """A source whose bulk children call returns a LEGACY recorded bundle: a
    children_complete map that is all-False (the pre-#25 fail-closed sentinel,
    completeness UNKNOWN) and NO section payloads. sync marks such an
    observation is_replay, so the skip memory must treat its False as recorded
    provenance, not a successful live REST fetch (issue #229 PC-4)."""

    def fetch_children(self, items) -> dict[int, dict]:
        return {
            int(rec["number"]): {
                "children_complete": {k: False for k in _RECORDED_COMPLETENESS_KEYS},
            }
            for rec in items
        }


def _open_store():
    td = tempfile.TemporaryDirectory()
    conn = connect(Path(td.name) / "history.db")
    init_schema(conn)
    return td, conn


def _seed(src: RecordingDetailSource, count: int) -> None:
    for number in range(1, count + 1):
        src.add_issue(issue(number))
        src.comment_on(number, "c")


def _pending(conn) -> int:
    return int(
        conn.execute(
            "SELECT full_sync_pending FROM sync_state WHERE repo = ?", (REPO,)
        ).fetchone()[0]
    )


def _expect_interrupted(conn, src) -> None:
    try:
        sync_repo(conn, src, REPO)
    except AssertionError:
        raise
    except Exception:
        return
    raise AssertionError("run 1 must fail on the armed detail fetch")


def _scenario_resume_skips_completed() -> None:
    """Interrupt after 24 items; the resumed run fetches only 25-30."""
    td, conn = _open_store()
    try:
        src = RecordingDetailSource()
        _seed(src, 30)
        src.fail_from = 25
        _expect_interrupted(conn, src)
        stored = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        assert stored == 24, (
            f"run 1 must commit exactly items 1-24 before the failure,"
            f" stored {stored}"
        )
        assert _pending(conn) == 1, "the interrupted full sync must stay pending"

        src.fail_from = None
        src.detail_calls = []
        result = sync_repo(conn, src, REPO)
        calls = sorted(src.detail_calls)
        needed = list(range(25, 31))
        if calls != needed:
            raise AssertionError(
                f"{len(calls)} detail requests, {len(needed)} needed:"
                f" fetched={calls} needed={needed}"
            )
        assert result.get("full"), "the resumed run must finish as a full sync"
        assert _pending(conn) == 0, "the resumed run must clear full_sync_pending"
    finally:
        conn.close()
        td.cleanup()


def _scenario_updated_at_agreement() -> None:
    """An item whose updated_at changed between runs is re-fetched."""
    td, conn = _open_store()
    try:
        src = RecordingDetailSource()
        _seed(src, 6)
        src.fail_from = 5
        _expect_interrupted(conn, src)

        src.fail_from = None
        src.issues[2]["updated_at"] = ts(900_000)
        src.detail_calls = []
        sync_repo(conn, src, REPO)
        calls = sorted(src.detail_calls)
        assert 2 in calls, (
            f"an item whose updated_at changed between runs must be"
            f" re-fetched; got detail calls {calls}"
        )
        for number in (1, 3, 4):
            assert number not in calls, (
                f"unchanged completed item {number} must be skipped;"
                f" got detail calls {calls}"
            )
    finally:
        conn.close()
        td.cleanup()


def _scenario_attempt_agreement() -> None:
    """An item completed by a different attempt (--force rotates it) is
    re-fetched."""
    td, conn = _open_store()
    try:
        src = RecordingDetailSource()
        _seed(src, 6)
        sync_repo(conn, src, REPO)  # completes: every item under attempt 1
        src.detail_calls = []
        sync_repo(conn, src, REPO, force=True)  # rotates the attempt to 2
        calls = sorted(src.detail_calls)
        expected = list(range(1, 7))
        assert calls == expected, (
            f"--force rotates the attempt: every completed item must be"
            f" re-fetched; got detail calls {calls}, need {expected}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_details_complete_agreement() -> None:
    """An item completed with details_complete=0 is re-fetched."""
    td, conn = _open_store()
    try:
        src = FlaggedSectionSource()
        _seed(src, 4)
        src.fail_from = 3
        _expect_interrupted(conn, src)

        src.fail_from = None
        src.detail_calls = []
        sync_repo(conn, src, REPO)
        calls = sorted(src.detail_calls)
        assert 2 in calls, (
            f"an item completed with details_complete=0 must be re-fetched;"
            f" got detail calls {calls}"
        )
        assert 1 not in calls, (
            f"an item completed with details_complete=1 must be skipped;"
            f" got detail calls {calls}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_bulk_mixed_page() -> None:
    """PC-1: a resumed full sync narrows the bulk children call to the rows
    the attempt has not persisted-complete. 30 PRs in pages of 10, interrupt
    on the 3rd bulk call (items 1-20 committed), resume: fetch_children is
    called only for the 10 uncovered rows, never for the 20 covered ones."""
    td, conn = _open_store()
    try:
        src = BulkInterruptSource(fail_on_call=3)
        add_page_prs(src, 30)
        _expect_interrupted(conn, src)
        stored = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        assert stored == 20, (
            f"run 1 must commit items 1-20 before the bulk failure, stored {stored}"
        )
        assert _pending(conn) == 1, "the interrupted full sync must stay pending"

        src.fail_on_call = None
        src.fetch_children_calls = []
        sync_repo(conn, src, REPO)
        calls = src.fetch_children_calls
        # The resumed run re-lists all 30 (since=None forced), but the bulk
        # children call must cover only the 10 rows not persisted-complete.
        assert calls == [10], (
            f"resumed bulk children must fetch only the 10 uncovered rows;"
            f" got batch sizes {calls}"
        )
        assert _pending(conn) == 0, "the resumed run must clear full_sync_pending"
    finally:
        conn.close()
        td.cleanup()


def _scenario_bulk_fully_covered() -> None:
    """PC-1: a resumed full sync whose every row is persisted-complete makes
    NO bulk children call at all."""
    td, conn = _open_store()
    try:
        src = BulkInterruptSource(fail_on_call=None, fail_releases=True)
        add_page_prs(src, 12)
        # All 12 items ingest (both pages), then the run fails on the releases
        # fetch BEFORE mark_sync_finished: pending stays 1 and the attempt is
        # NOT cleared, so the next run is a genuine RESUME of this attempt.
        _expect_interrupted(conn, src)
        assert _pending(conn) == 1
        src.fail_releases = False
        src.fetch_children_calls = []
        sync_repo(conn, src, REPO)
        assert src.fetch_children_calls == [], (
            f"a fully-covered resume must make no bulk children call;"
            f" got {src.fetch_children_calls}"
        )
        assert _pending(conn) == 0, "the resumed run must clear full_sync_pending"
    finally:
        conn.close()
        td.cleanup()


def _scenario_occurrence_identity() -> None:
    """PC-5: a distinct later observation of a completed number is still
    fetched. Number 2 is completed in run 1; a duplicate observation of
    number 2 (delivered last) is unobserved in run 1. On resume, the first
    observation of number 2 is skipped but the duplicate must be fetched -
    number 2 is fetched exactly once."""
    td, conn = _open_store()
    try:
        src = OccurrenceSource()
        _seed(src, 3)
        # Duplicate observation of number 2: same number, LATER updated_at so
        # it is delivered last, a distinct comment set.
        dup = deepcopy(src.issues[2])
        dup["updated_at"] = ts(900_000)
        src.issue_comments[2] = src.issue_comments[2] + [
            comment(99_002, "second observation note")
        ]
        dup["comments"] = len(src.issue_comments[2])
        src.duplicate = dup
        # Run 1: interrupt after 4 detail calls (items 1,2,3 ingest; the
        # duplicate, delivered 5th, is unobserved).
        src.fail_after_calls = 4
        _expect_interrupted(conn, src)
        assert _pending(conn) == 1

        src.fail_after_calls = None
        src.detail_calls = []
        src.detail_count = 0
        sync_repo(conn, src, REPO)
        calls = src.detail_calls
        # The first observation of number 2 is persisted complete -> skipped.
        # The duplicate (a distinct later observation) must be fetched.
        assert calls.count(2) == 1, (
            f"number 2 must be fetched exactly once (the duplicate observation);"
            f" got {calls}"
        )
        assert 1 not in calls and 3 not in calls, (
            f"completed items 1 and 3 must be skipped; got {calls}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_occurrence_equal_timestamp() -> None:
    """PC-5 equal-timestamp control: two observations of the SAME number with
    the SAME updated_at but different children. The later-timestamp duplicate
    in _scenario_occurrence_identity cannot kill an occurrence-dropping mutant
    (a number-only lookup sees the updated_at mismatch and re-fetches anyway).
    Here the timestamps are EQUAL, so a number-only lookup finds the completed
    first observation and would wrongly skip the distinct second one. The
    occurrence-specific skip memory must fetch the second observation."""
    td, conn = _open_store()
    try:
        src = OccurrenceSource()
        # Four base items so the armed failure lands on item 4, NOT on the
        # duplicate. The duplicate is delivered last (5th), after item 4, so run
        # 1 never reaches it under either implementation — an occurrence-dropping
        # mutant cannot mask the interrupt in run 1 and is forced to fail at the
        # post-resume oracle below.
        _seed(src, 4)
        # Duplicate observation of number 2: SAME number AND SAME updated_at,
        # a distinct comment set, delivered last (a later delivery ordinal).
        dup = deepcopy(src.issues[2])
        dup["updated_at"] = src.issues[2]["updated_at"]
        src.issue_comments[2] = src.issue_comments[2] + [
            comment(99_002, "equal-timestamp second observation")
        ]
        dup["comments"] = len(src.issue_comments[2])
        src.duplicate = dup
        # Run 1: interrupt after 4 detail calls (items 1,2,3 ingest; item 4's
        # call fails; the duplicate, delivered 5th, is never reached).
        src.fail_after_calls = 4
        _expect_interrupted(conn, src)
        assert _pending(conn) == 1

        src.fail_after_calls = None
        src.detail_calls = []
        src.detail_count = 0
        sync_repo(conn, src, REPO)
        calls = src.detail_calls
        # The first observation of number 2 is persisted complete -> skipped.
        # The equal-timestamp duplicate is a distinct occurrence and must be
        # fetched; a number-only (occurrence-dropping) lookup would skip it.
        assert calls.count(2) == 1, (
            f"number 2 must be fetched exactly once (the equal-timestamp "
            f"second observation); got {calls}"
        )
        assert 1 not in calls and 3 not in calls, (
            f"completed items 1 and 3 must be skipped; got {calls}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_profile_drift() -> None:
    """PC-6: a changed bulk/patch profile re-fetches an item the SAME attempt
    completed under a different profile. Run 1 ingests all items under the
    bulk profile and interrupts BEFORE finish (releases failure), so the
    attempt stays live and its rows persist bulk_children=1. The resume drops
    the bulk path (bulk_children=0): every persisted row's profile differs, so
    none may skip and each item is re-fetched through the per-item REST path."""

    class DriftSource(BulkInterruptSource):
        """Records which numbers the per-item REST fallback actually serves."""

        def __init__(self) -> None:
            super().__init__(fail_on_call=None, fail_releases=True)
            self.fallback_numbers: list[int] = []

        def _fb(self, number: int) -> int:
            self.fallback_numbers.append(int(number))
            return int(number)

        def get_pull(self, number: int) -> dict:
            self._fb(number)
            return super().get_pull(number)

        def list_issue_comments(self, number: int) -> list[dict]:
            self._fb(number)
            return super().list_issue_comments(number)

        def list_reviews(self, number: int) -> list[dict]:
            self._fb(number)
            return super().list_reviews(number)

        def list_review_comments(self, number: int) -> list[dict]:
            self._fb(number)
            return super().list_review_comments(number)

        def list_pr_files(self, number: int) -> list[dict]:
            self._fb(number)
            return super().list_pr_files(number)

    td, conn = _open_store()
    try:
        src = DriftSource()
        add_page_prs(src, 6)
        _expect_interrupted(conn, src)
        assert _pending(conn) == 1, "the interrupted full sync must stay pending"
        rows = conn.execute(
            "SELECT COUNT(*) FROM sync_attempt_items"
            " WHERE repo = ? AND bulk_children = 1",
            (REPO,),
        ).fetchone()[0]
        assert rows == 6, (
            f"run 1 must persist 6 bulk_children=1 attempt rows; got {rows}"
        )
        # Resume WITHOUT the bulk path: the producing profile (bulk_children=1)
        # differs from the resume profile (bulk_children=0), so the attempt's
        # persisted rows must not skip — every item is re-fetched per item.
        src.fail_releases = False
        src.fetch_children = None  # type: ignore[assignment]
        src.fallback_calls = 0
        src.fetch_children_calls = []
        src.fallback_numbers = []
        sync_repo(conn, src, REPO)
        assert sorted(set(src.fallback_numbers)) == [1, 2, 3, 4, 5, 6], (
            f"a profile-drifted resume must re-fetch every item;"
            f" got numbers {sorted(set(src.fallback_numbers))}"
        )
        assert _pending(conn) == 0, "the resumed run must clear full_sync_pending"
    finally:
        conn.close()
        td.cleanup()


def _scenario_torn_retry() -> None:
    """PC-7: a torn item resolved by the retry is skipped at its preserved
    ordinal on the next walk."""
    td, conn = _open_store()
    try:
        src = RecordingDetailSource()
        _seed(src, 4)
        # Tear item 3: make its pull payload newer than its listing row so the
        # torn-refresh path records it pending.
        src.issues[3]["pull_request"] = {"url": "x"}
        src.pulls[3] = pull(3, changed_files=0)
        src.issues[3]["updated_at"] = ts(10)
        src.pulls[3]["updated_at"] = ts(900_000)
        sync_repo(conn, src, REPO)  # item 3 tears -> pending torn
        pending = conn.execute(
            "SELECT number FROM sync_pending WHERE repo = ? AND reason = 'torn'",
            (REPO,),
        ).fetchall()
        assert [int(r[0]) for r in pending] == [3], (
            f"item 3 must be pending torn; got {[int(r[0]) for r in pending]}"
        )
        # The listing row catches up so the retry resolves the tear. Fail the
        # releases fetch so run 2 does NOT finish: pending stays 1 and the
        # attempt is not cleared, keeping the skip memory's identity alive.
        src.issues[3]["updated_at"] = ts(900_001)
        src.fail_releases = True
        src.detail_calls = []
        _expect_interrupted(conn, src)  # retry resolves item 3, then fails
        assert _pending(conn) == 1
        # After resolution, a resume must skip item 3 (its torn ordinal is
        # preserved).
        src.fail_releases = False
        src.detail_calls = []
        sync_repo(conn, src, REPO)
        calls = sorted(src.detail_calls)
        assert 3 not in calls, (
            f"a resolved torn item must be skipped on resume; got {calls}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_torn_partial_refetch() -> None:
    """R1 (torn retry): the torn record point must carry the ACTUAL ingest
    completeness result, not a literal False. A torn item whose ingest reports
    partial=True (a degraded observation) must persist details_complete=0 and
    be re-fetched on resume, never skipped. The torn path resolves through
    plain REST, so ingest_item would naturally return False; this simulates the
    degraded result the carry must preserve. The pre-fix path passed False, so
    the same tear would be recorded complete and skipped."""
    from zaxbygraph import sync as _sync

    td, conn = _open_store()
    real_ingest = _sync.ingest_item

    def partial_ingest(*args, **kwargs):
        real_ingest(*args, **kwargs)
        return True  # simulate a degraded ingest observation

    try:
        src = RecordingDetailSource()
        _seed(src, 3)
        # Item 3 is a PR torn (pull newer than the listing row) so the
        # torn-refresh path records it pending.
        src.issues[3]["pull_request"] = {"url": "x"}
        src.pulls[3] = pull(3, changed_files=0)
        src.issues[3]["updated_at"] = ts(10)
        src.pulls[3]["updated_at"] = ts(900_000)
        _sync.ingest_item = partial_ingest
        sync_repo(conn, src, REPO)  # item 3 tears -> pending torn
        pending = conn.execute(
            "SELECT number FROM sync_pending WHERE repo = ? AND reason = 'torn'",
            (REPO,),
        ).fetchall()
        assert [int(r[0]) for r in pending] == [3], (
            f"item 3 must be pending torn; got {[int(r[0]) for r in pending]}"
        )
        # The listing row catches up so the retry resolves the tear; fail the
        # releases fetch so run 2 does NOT finish (attempt stays live).
        src.issues[3]["updated_at"] = ts(900_001)
        src.fail_releases = True
        src.detail_calls = []
        _expect_interrupted(conn, src)  # retry resolves item 3, then fails
        assert _pending(conn) == 1
        row = conn.execute(
            "SELECT details_complete FROM sync_attempt_items"
            " WHERE repo = ? AND number = 3",
            (REPO,),
        ).fetchone()
        assert row is not None and row[0] == 0, (
            f"a degraded torn retry must persist details_complete=0; got {row}"
        )
        # Resume: the degraded torn row is incomplete, so item 3 must be
        # re-fetched, not skipped.
        src.fail_releases = False
        src.detail_calls = []
        sync_repo(conn, src, REPO)
        assert 3 in src.detail_calls, (
            f"a degraded torn retry must be re-fetched on resume;"
            f" got {sorted(src.detail_calls)}"
        )
    finally:
        _sync.ingest_item = real_ingest
        conn.close()
        td.cleanup()


def _scenario_torn_capped_refetch() -> None:
    """R5 (torn cap guard): a torn item whose resolved inventory hits GitHub's
    3000-file cap must persist details_complete=0 and be re-fetched on resume,
    never skipped. The torn record point sets flags["files_capped"] for a capped
    inventory; this pins that a capped torn observation is never certified
    complete."""
    td, conn = _open_store()
    try:
        src = RecordingDetailSource()
        _seed(src, 3)
        src.issues[3]["pull_request"] = {"url": "x"}
        src.pulls[3] = pull(3, changed_files=3000)
        src.files[3] = [pr_file(f"src/f{i}.py") for i in range(3000)]
        src.issues[3]["updated_at"] = ts(10)
        src.pulls[3]["updated_at"] = ts(900_000)
        sync_repo(conn, src, REPO)  # item 3 tears -> pending torn
        pending = conn.execute(
            "SELECT number FROM sync_pending WHERE repo = ? AND reason = 'torn'",
            (REPO,),
        ).fetchall()
        assert [int(r[0]) for r in pending] == [3], (
            f"item 3 must be pending torn; got {[int(r[0]) for r in pending]}"
        )
        src.issues[3]["updated_at"] = ts(900_001)
        src.fail_releases = True
        src.detail_calls = []
        _expect_interrupted(conn, src)  # retry resolves item 3, then fails
        assert _pending(conn) == 1
        row = conn.execute(
            "SELECT details_complete FROM sync_attempt_items"
            " WHERE repo = ? AND number = 3",
            (REPO,),
        ).fetchone()
        assert row is not None and row[0] == 0, (
            f"a capped torn retry must persist details_complete=0; got {row}"
        )
        src.fail_releases = False
        src.detail_calls = []
        sync_repo(conn, src, REPO)
        assert 3 in src.detail_calls, (
            f"a capped torn retry must be re-fetched on resume;"
            f" got {sorted(src.detail_calls)}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_legacy_replay_refetch() -> None:
    """PC-4: a LEGACY replay bundle (the pre-#25 all-False children_complete
    sentinel, completeness UNKNOWN) must persist details_complete=0, not be
    certified complete, so a resume re-ingests it instead of skipping an
    observation whose completeness is unknown. A live REST observation is the
    only provenance that normalizes a False to complete."""
    from zaxbygraph import sync as _sync

    td, conn = _open_store()
    real_ingest = _sync.ingest_item
    ingested: list[int] = []

    def counting_ingest(*args, **kwargs):
        result = real_ingest(*args, **kwargs)
        row = args[2] if len(args) > 2 else kwargs.get("row")
        if isinstance(row, dict) and row.get("number") is not None:
            ingested.append(int(row["number"]))
        return result

    try:
        src = LegacyReplaySource()
        _seed(src, 2)
        # Run 1: ingest the legacy replay bundle, interrupt BEFORE finish so
        # the attempt stays live and the skip row persists.
        src.fail_releases = True
        _sync.ingest_item = counting_ingest
        _expect_interrupted(conn, src)
        assert _pending(conn) == 1
        row = conn.execute(
            "SELECT details_complete FROM sync_attempt_items"
            " WHERE repo = ? AND number = 1",
            (REPO,),
        ).fetchone()
        assert row is not None and row[0] == 0, (
            f"a legacy replay bundle must persist details_complete=0, not be "
            f"certified complete; got {row}"
        )
        # Resume: the incomplete row must NOT skip the item; it is re-ingested.
        src.fail_releases = False
        ingested.clear()
        sync_repo(conn, src, REPO)
        assert 1 in ingested, (
            f"a legacy replay observation must be re-ingested on resume, not "
            f"skipped; ingested={ingested}"
        )
    finally:
        _sync.ingest_item = real_ingest
        conn.close()
        td.cleanup()


def _scenario_skip_and_deletion() -> None:
    """PC-8: a resumed attempt skips a completed item AND still derives
    another item's deletion in the same run."""
    td, conn = _open_store()
    try:
        src = DeletingResumeSource()
        _seed(src, 6)
        src.deletions[5] = "deleted"
        # Run 1: ingest all 6, then fail on the releases fetch BEFORE
        # mark_sync_finished, so pending stays 1 and the attempt is not
        # cleared — the next run is a genuine RESUME of this attempt.
        src.fail_releases = True
        _expect_interrupted(conn, src)
        assert _pending(conn) == 1
        # Item 5 goes away upstream: remove it from the listing.
        del src.issues[5]
        src.fail_releases = False
        src.detail_calls = []
        sync_repo(conn, src, REPO)
        calls = sorted(src.detail_calls)
        # Every persisted-complete item is skipped on the resume.
        for number in (1, 2, 3, 4, 6):
            assert number not in calls, (
                f"completed item {number} must be skipped; got {calls}"
            )
        # The deletion oracle still saw the complete STORED set and derived
        # item 5's deletion even though the skip path ran for everything else.
        state = conn.execute(
            "SELECT state FROM items WHERE repo = ? AND number = 5", (REPO,)
        ).fetchone()
        assert state is not None and state[0] == "deleted", (
            f"item 5 must be derived deleted; got {state}"
        )
        assert _pending(conn) == 0, "the resumed run must clear full_sync_pending"
    finally:
        conn.close()
        td.cleanup()


def _scenario_upgrade_v15_to_v16() -> None:
    """PC-9: a genuine v15 store upgrades to v16 (table + columns appear,
    existing rows intact), and a pre-v16 store keeps current behavior with a
    safe first resume after upgrade (NULL attempt => fresh attempt =>
    re-fetch once, then skip)."""
    from zaxbygraph.db import SCHEMA_VERSION, CURRENT_USER_VERSION

    assert SCHEMA_VERSION == "16" and CURRENT_USER_VERSION == 16, (
        f"schema must be v16; got SCHEMA_VERSION={SCHEMA_VERSION},"
        f" CURRENT_USER_VERSION={CURRENT_USER_VERSION}"
    )
    td, conn = _open_store()
    try:
        # Build a populated v16 store, then roll it back to a genuine v15
        # shape (drop the three v16 additions, stamp user_version=15) so the
        # migration below is a real v15->v16 upgrade, not a fresh create.
        src = RecordingDetailSource()
        _seed(src, 3)
        sync_repo(conn, src, REPO)
        before = [int(r[0]) for r in conn.execute(
            "SELECT number FROM items WHERE repo = ? ORDER BY number", (REPO,)
        ).fetchall()]
        assert before == [1, 2, 3], before
        conn.execute("DROP TABLE sync_attempt_items")
        # full_sync_attempt is the LAST column of sync_state, and SQLite's
        # DROP COLUMN cannot remove a trailing column here ("incomplete
        # input"), so rebuild the table at its genuine v15 shape (the same
        # 15 columns the base schema carries) and copy the rows across.
        conn.execute("ALTER TABLE sync_state RENAME TO _sync_state_v15")
        conn.execute(
            "CREATE TABLE sync_state ("
            " repo TEXT PRIMARY KEY,"
            " issues_since TEXT, last_full_sync_at TEXT, last_incr_sync_at TEXT,"
            " last_error TEXT, item_count INTEGER NOT NULL DEFAULT 0,"
            " comment_count INTEGER NOT NULL DEFAULT 0,"
            " edge_count INTEGER NOT NULL DEFAULT 0,"
            " include_patches INTEGER NOT NULL DEFAULT 0,"
            " full_sync_pending INTEGER NOT NULL DEFAULT 0,"
            " rate_limit_remaining INTEGER, rate_limit_reset_at TEXT,"
            " fetch_source TEXT, listing_floor TEXT,"
            " listing_floor_active INTEGER NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "INSERT INTO sync_state ("
            " repo, issues_since, last_full_sync_at, last_incr_sync_at,"
            " last_error, item_count, comment_count, edge_count,"
            " include_patches, full_sync_pending, rate_limit_remaining,"
            " rate_limit_reset_at, fetch_source, listing_floor,"
            " listing_floor_active)"
            " SELECT repo, issues_since, last_full_sync_at, last_incr_sync_at,"
            " last_error, item_count, comment_count, edge_count,"
            " include_patches, full_sync_pending, rate_limit_remaining,"
            " rate_limit_reset_at, fetch_source, listing_floor,"
            " listing_floor_active FROM _sync_state_v15"
        )
        conn.execute("DROP TABLE _sync_state_v15")
        conn.execute("ALTER TABLE sync_pending DROP COLUMN torn_occurrence")
        conn.execute("PRAGMA user_version = 15")
        conn.commit()
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "sync_attempt_items" not in tables
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sync_state)")}
        assert "full_sync_attempt" not in cols
        # Re-open: init_schema migrates the genuine v15 store to v16.
        init_schema(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 16
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "sync_attempt_items" in tables, "upgrade must create the table"
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sync_state)")}
        assert "full_sync_attempt" in cols, "upgrade must add the column"
        pend = {r[1] for r in conn.execute("PRAGMA table_info(sync_pending)")}
        assert "torn_occurrence" in pend, "upgrade must add the column"
        # Existing rows are intact across the upgrade.
        after = [int(r[0]) for r in conn.execute(
            "SELECT number FROM items WHERE repo = ? ORDER BY number", (REPO,)
        ).fetchall()]
        assert after == before, f"upgrade lost rows: {before} -> {after}"
        # PC-9: the migrated v16 schema must EQUAL a fresh v16 schema for the
        # three v16 objects (table DDL + ordered column sets), not merely
        # contain them — a migration that drifted from schema.sql would pass a
        # presence-only check.
        td_fresh, conn_fresh = _open_store()
        try:
            def _v16_signature(c):
                return (
                    c.execute(
                        "SELECT sql FROM sqlite_master"
                        " WHERE type = 'table' AND name = 'sync_attempt_items'"
                    ).fetchone()[0],
                    tuple(r[1] for r in c.execute("PRAGMA table_info(sync_state)")),
                    tuple(r[1] for r in c.execute("PRAGMA table_info(sync_pending)")),
                )
            assert _v16_signature(conn) == _v16_signature(conn_fresh), (
                "migrated v16 schema must equal a fresh v16 schema"
            )
        finally:
            conn_fresh.close()
            td_fresh.cleanup()
        # Safe first resume: the upgraded store has a NULL attempt and a
        # pending obligation, so the next FULL sync starts a fresh attempt
        # and re-fetches once (recording attempt rows), then a second resume
        # skips.
        conn.execute(
            "UPDATE sync_state SET full_sync_pending = 1 WHERE repo = ?",
            (REPO,),
        )
        conn.commit()
        # First resume: NULL attempt + pending => fresh attempt => re-fetch all
        # 3, recording attempt rows; interrupt BEFORE finish so the attempt stays
        # live for the second resume.
        src2 = RecordingDetailSource()
        _seed(src2, 3)
        src2.fail_releases = True
        _expect_interrupted(conn, src2)
        rows = conn.execute(
            "SELECT number, attempt FROM sync_attempt_items WHERE repo = ?",
            (REPO,),
        ).fetchall()
        assert len(rows) == 3, f"v16 full sync must record attempt rows; got {rows}"
        assert _pending(conn) == 1, "the interrupted first resume must stay pending"
        # Second resume: the three recorded rows are complete => all 3 skipped,
        # attempt cleared. This is the "then a second resume skips" the comment
        # above promises.
        src3 = RecordingDetailSource()
        _seed(src3, 3)
        sync_repo(conn, src3, REPO)
        assert src3.detail_calls == [], (
            f"a safe subsequent resume must skip all recorded items; got "
            f"{src3.detail_calls}"
        )
        assert _pending(conn) == 0, "the second resume must clear full_sync_pending"
    finally:
        conn.close()
        td.cleanup()


def _scenario_legacy_ordinal() -> None:
    """PC-9 legacy ordinal: a torn pending row whose torn_occurrence is NULL
    (a tear that predated the column) resolves to the RESERVED occurrence 0,
    which no listing delivery consults, so the item is re-fetched rather than
    wrongly skipped at a guessed ordinal."""
    td, conn = _open_store()
    try:
        src = RecordingDetailSource()
        _seed(src, 3)
        # Tear item 3 normally (pull newer than the listing row).
        src.issues[3]["pull_request"] = {"url": "x"}
        src.pulls[3] = pull(3, changed_files=0)
        src.issues[3]["updated_at"] = ts(10)
        src.pulls[3]["updated_at"] = ts(900_000)
        sync_repo(conn, src, REPO)  # item 3 tears -> pending torn
        # NULL its torn_occurrence to simulate a pre-v16 pending row.
        conn.execute(
            "UPDATE sync_pending SET torn_occurrence = NULL"
            " WHERE repo = ? AND number = 3 AND reason = 'torn'",
            (REPO,),
        )
        conn.commit()
        # The listing row catches up so the retry resolves the tear; fail the
        # releases fetch so the attempt stays live for the assertion.
        src.issues[3]["updated_at"] = ts(900_001)
        src.fail_releases = True
        src.detail_calls = []
        _expect_interrupted(conn, src)
        row = conn.execute(
            "SELECT occurrence FROM sync_attempt_items"
            " WHERE repo = ? AND number = 3 AND occurrence = 0",
            (REPO,),
        ).fetchone()
        assert row is not None, (
            "a NULL torn ordinal must record at reserved occurrence 0"
        )
        # Isolate the ORDINAL predicate. Run 2's normal listing walk also
        # recorded item 3 at its real occurrence; drop that row so the ONLY skip
        # row for item 3 is the reserved occurrence-0 one. Reset the watermark so
        # the next walk re-delivers item 3 at the SAME updated_at the retry stored
        # (ts(900_001)): the only thing distinguishing the reserved row from a
        # real delivery is then the occurrence, never the timestamp. A correct
        # implementation re-fetches (no row at the real occurrence); an
        # occurrence-ignoring one would find the reserved row and wrongly skip.
        conn.execute(
            "DELETE FROM sync_attempt_items"
            " WHERE repo = ? AND number = 3 AND occurrence <> 0",
            (REPO,),
        )
        conn.execute(
            "UPDATE sync_state SET issues_since = NULL WHERE repo = ?", (REPO,)
        )
        conn.commit()
        src.fail_releases = False
        src.detail_calls = []
        sync_repo(conn, src, REPO)
        assert 3 in src.detail_calls, (
            f"a NULL-ordinal torn item must be re-fetched on the next walk;"
            f" got {sorted(src.detail_calls)}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_capped_inventory_refetch() -> None:
    """R1: a PR whose file inventory hits GitHub's 3000-file cap is a genuine
    degradation, so the attempt persists it incomplete and a resumed full sync
    re-fetches it instead of skipping. One PR with 3000 files, interrupted
    before finish (the attempt stays live), resumed under the SAME profile: the
    capped row must not skip, so the bulk children call still covers it."""
    td, conn = _open_store()
    try:
        src = BulkInterruptSource(fail_on_call=None, fail_releases=True)
        src.add_pr(
            issue(1, title="big", kind="pr", updated_at=ts(100)),
            pull(1, changed_files=3000),
            files=[pr_file(f"src/f{i}.py") for i in range(3000)],
        )
        _expect_interrupted(conn, src)
        assert _pending(conn) == 1, "the interrupted full sync must stay pending"
        row = conn.execute(
            "SELECT details_complete FROM sync_attempt_items"
            " WHERE repo = ? AND number = 1",
            (REPO,),
        ).fetchone()
        assert row is not None and row[0] == 0, (
            f"a capped inventory must persist details_complete=0; got {row}"
        )
        # Resume under the SAME profile: the capped row is incomplete, so it
        # must not skip — the bulk children call still covers it.
        src.fail_releases = False
        src.fetch_children_calls = []
        sync_repo(conn, src, REPO)
        assert src.fetch_children_calls == [1], (
            f"a capped-inventory resume must re-fetch the item;"
            f" got batch sizes {src.fetch_children_calls}"
        )
        assert _pending(conn) == 0, "the resumed run must clear full_sync_pending"
    finally:
        conn.close()
        td.cleanup()


def _scenario_targeted_refresh_not_skipped() -> None:
    """R8: a targeted refresh (--numbers) during a pending full sync fetches
    the requested item even when the live attempt already persisted it
    complete. The full-attempt skip memory must never suppress a requested
    detail fetch."""
    td, conn = _open_store()
    try:
        src = RecordingDetailSource()
        _seed(src, 6)
        # Interrupt after item 3: items 1-3 get skip rows at the live attempt.
        src.fail_from = 4
        _expect_interrupted(conn, src)
        assert _pending(conn) == 1, "the interrupted full sync must stay pending"
        attempt = conn.execute(
            "SELECT full_sync_attempt FROM sync_state WHERE repo = ?", (REPO,)
        ).fetchone()[0]
        assert attempt is not None, "the live attempt must be present"
        # A targeted refresh of item 1 (already persisted-complete at this
        # attempt) must still fetch it.
        src.fail_from = None
        src.detail_calls = []
        sync_repo(conn, src, REPO, numbers=[1])
        assert 1 in src.detail_calls, (
            f"a targeted refresh must fetch the requested item even when the"
            f" live attempt persisted it complete; got {sorted(src.detail_calls)}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_force_reset_rotates_atomically() -> None:
    """R9: a --force run rotates the attempt in the same transaction as the
    force reset, so an interrupted --force never leaves the old pending
    attempt's skip rows live. After an interrupted --force the attempt is new,
    pending stays set, and the old attempt's completed items are re-fetched
    rather than skipped."""
    td, conn = _open_store()
    try:
        src = RecordingDetailSource()
        _seed(src, 6)
        # A pending full sync with a live attempt and skip rows for items 1-3.
        src.fail_from = 4
        _expect_interrupted(conn, src)
        old_attempt = conn.execute(
            "SELECT full_sync_attempt FROM sync_state WHERE repo = ?", (REPO,)
        ).fetchone()[0]
        assert old_attempt is not None, "a live attempt must exist before --force"
        # --force interrupts during the listing (item 5 fails).
        src.fail_from = 5
        src.detail_calls = []
        try:
            sync_repo(conn, src, REPO, force=True)
        except AssertionError:
            raise
        except Exception:
            pass
        else:
            raise AssertionError("the --force run must fail on the armed fetch")
        new_attempt = conn.execute(
            "SELECT full_sync_attempt FROM sync_state WHERE repo = ?", (REPO,)
        ).fetchone()[0]
        assert new_attempt is not None and new_attempt != old_attempt, (
            f"--force must rotate the attempt; old={old_attempt} new={new_attempt}"
        )
        assert _pending(conn) == 1, "the interrupted --force must stay pending"
        # The old attempt's completed items (1-3) were re-fetched, not skipped.
        assert {1, 2, 3} <= set(src.detail_calls), (
            f"--force must re-fetch the old attempt's completed items; got"
            f" {sorted(src.detail_calls)}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_stale_deleted_refetch() -> None:
    class GoneSource(RecordingDetailSource):
        def get_issues(self, numbers):
            return {int(n): (None, 404) for n in numbers}

        def probe_repository(self) -> bool:
            return True

    td, conn = _open_store()
    try:
        src = RecordingDetailSource()
        _seed(src, 3)
        src.fail_from = 2
        _expect_interrupted(conn, src)
        gone = GoneSource()
        sync_repo(conn, gone, REPO, numbers=[1])
        assert conn.execute(
            "SELECT state FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone()[0] == "deleted"
        src.fail_from = None
        src.detail_calls = []
        sync_repo(conn, src, REPO)
        assert 1 in src.detail_calls, "live listing item must be re-fetched after targeted 404"
        assert conn.execute(
            "SELECT state FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone()[0] != "deleted"
    finally:
        conn.close()
        td.cleanup()


def _scenario_replay_covered_page_cursor() -> None:
    import json

    class FailReleases(PageShapedBulkSource):
        def __init__(self):
            super().__init__()
            self.fail_releases = True

        def list_releases(self):
            if self.fail_releases:
                raise GitHubError("transient releases failure", status=500)
            return super().list_releases()

    td = tempfile.TemporaryDirectory()
    root = Path(td.name)
    conn = connect(root / "history.db")
    init_schema(conn)
    try:
        src = FailReleases()
        src.add_issue(issue(1, title="one-v1", updated_at=ts(10)))
        src.add_issue(issue(2, title="two", updated_at=ts(20)))
        src.issue_comments[1] = [comment(91001, "A1-pageA")]
        src.issue_comments[2] = [comment(92002, "B-pageA")]
        src.issues[1]["comments"] = src.issues[2]["comments"] = 1
        _expect_interrupted(conn, src)

        item1v1 = deepcopy(src.issues[1])
        item2 = deepcopy(src.issues[2])
        item1v2 = deepcopy(item1v1)
        item1v2.update(title="one-v2", updated_at=ts(30))
        def bundle(number, item, comments):
            return {"resource": "item_bundle", "payload": {
                "number": number, "item": item, "pull": None,
                "issue_comments": comments, "review_comments": [], "reviews": [],
                "files": [], "timeline": None, "links": None,
                "links_incomplete": None, "pr_commits": None,
                "children_complete": {k: True for k in _RECORDED_COMPLETENESS_KEYS},
                "gone": False, "gone_status": None}}
        events = root / "events.jsonl"
        events.write_text("".join(json.dumps(rec) + "\n" for rec in (
            bundle(1, item1v1, [comment(91001, "A1-pageA")]),
            bundle(2, item2, [comment(92002, "B-pageA")]),
            bundle(1, item1v2, [comment(91099, "A2-pageB")]),
        )), encoding="utf-8")
        replay = JsonlReplaySource(events)
        served = []
        original_fetch = replay.fetch_children
        def record_fetch(items):
            out = original_fetch(items)
            served.append({n: [c.get("body") for c in data.get("issue_comments", [])]
                           for n, data in out.items()})
            return out
        replay.fetch_children = record_fetch
        sync_repo(conn, replay, REPO)
        assert served and served[0].get(1) == ["A2-pageB"], (
            f"page B must receive its own replay children, got {served}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_bundle_write_failure_recoverable() -> None:
    import json
    from zaxbygraph import sync as sync_mod

    td = tempfile.TemporaryDirectory()
    root = Path(td.name)
    conn = connect(root / "history.db")
    init_schema(conn)
    try:
        src = RecordingDetailSource()
        _seed(src, 3)
        jsonl_dir = root / "jsonl"
        real_writer = sync_mod._write_item_bundle
        def raising_writer(handle, number, *args, **kwargs):
            if int(number) == 1:
                raise RuntimeError("bundle write fails")
            return real_writer(handle, number, *args, **kwargs)
        sync_mod._write_item_bundle = raising_writer
        try:
            try:
                sync_repo(conn, src, REPO, jsonl_path=jsonl_dir)
            except RuntimeError:
                pass
            else:
                raise AssertionError("bundle write failure must stop run")
        finally:
            sync_mod._write_item_bundle = real_writer
        memo = conn.execute(
            "SELECT 1 FROM sync_attempt_items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone()
        assert memo is None, "failed bundle write must roll back its skip memo"
        src.detail_calls = []
        sync_repo(conn, src, REPO, jsonl_path=jsonl_dir)
        assert 1 in src.detail_calls, "item with rolled-back memo must be re-ingested"
        events = jsonl_dir / "events.jsonl"
        bundles = [r["payload"]["number"] for r in map(json.loads, events.read_text(encoding="utf-8").splitlines()) if r.get("resource") == "item_bundle"]
        assert 1 in bundles, f"item bundle missing after recovery: {bundles}"
    finally:
        conn.close()
        td.cleanup()


def _scenario_torn_bundle_failure_recoverable() -> None:
    import json
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    try:
        src = RecordingDetailSource()
        _seed(src, 3)
        src.issues[3]["pull_request"] = {"url": "x"}
        src.pulls[3] = pull(3, changed_files=0)
        src.issues[3]["updated_at"] = ts(10)
        src.pulls[3]["updated_at"] = ts(900_000)
        events_dir = root / "jsonl"
        sync_repo(conn, src, REPO, jsonl_path=events_dir)
        assert conn.execute(
            "SELECT 1 FROM sync_pending WHERE repo = ? AND number = 3 AND reason = 'torn'",
            (REPO,),
        ).fetchone() is not None

        src.issues[3]["updated_at"] = ts(900_001)
        src.fail_releases = True
        real_writer = sync_mod._write_item_bundle
        def raising_writer(handle, number, *args, **kwargs):
            if int(number) == 3:
                raise RuntimeError("torn bundle write fails")
            return real_writer(handle, number, *args, **kwargs)
        sync_mod._write_item_bundle = raising_writer
        try:
            try:
                sync_repo(conn, src, REPO, jsonl_path=events_dir)
            except RuntimeError as exc:
                assert "torn bundle" in str(exc)
            else:
                raise AssertionError("torn bundle failure must stop run")
        finally:
            sync_mod._write_item_bundle = real_writer

        memo = conn.execute(
            "SELECT 1 FROM sync_attempt_items WHERE repo = ? AND number = 3",
            (REPO,),
        ).fetchone()
        assert memo is None, "failed torn bundle must roll back its skip memo"
        events = events_dir / "events.jsonl"
        bundles = [r["payload"]["number"]
                   for r in map(json.loads, events.read_text(encoding="utf-8").splitlines())
                   if r.get("resource") == "item_bundle"]
        assert 3 not in bundles, f"failed torn retry left an orphan bundle: {bundles}"

        src.fail_releases = False
        src.detail_calls = []
        sync_repo(conn, src, REPO, jsonl_path=events_dir)
        assert 3 in src.detail_calls, "rolled-back torn memo must re-fetch item 3"
        bundles = [r["payload"]["number"]
                   for r in map(json.loads, events.read_text(encoding="utf-8").splitlines())
                   if r.get("resource") == "item_bundle"]
        assert 3 in bundles, f"recovered torn item bundle missing: {bundles}"
    finally:
        conn.close()
        td.cleanup()


def _scenario_commit_failure_removes_bundle() -> None:
    import json
    from zaxbygraph import sync as sync_mod

    class FailBundleCommit:
        def __init__(self, wrapped):
            self.wrapped = wrapped
            self.fail_next_commit = False

        def __getattr__(self, name):
            return getattr(self.wrapped, name)

        def commit(self):
            if self.fail_next_commit:
                self.fail_next_commit = False
                raise RuntimeError("database commit fails")
            return self.wrapped.commit()

    td, raw_conn = _open_store()
    root = Path(td.name)
    conn = FailBundleCommit(raw_conn)
    try:
        src = RecordingDetailSource()
        src.add_pr(issue(1, title="one", kind="pr"), pull(1))
        events_dir = root / "jsonl"
        real_writer = sync_mod._write_item_bundle
        def arm_commit(handle, number, *args, **kwargs):
            result = real_writer(handle, number, *args, **kwargs)
            if int(number) == 1:
                conn.fail_next_commit = True
            return result
        sync_mod._write_item_bundle = arm_commit
        try:
            try:
                sync_repo(conn, src, REPO, jsonl_path=events_dir)
            except RuntimeError as exc:
                assert "commit fails" in str(exc)
            else:
                raise AssertionError("armed database commit must fail")
        finally:
            sync_mod._write_item_bundle = real_writer

        events = events_dir / "events.jsonl"
        bundles = [r["payload"]["number"]
                   for r in map(json.loads, events.read_text(encoding="utf-8").splitlines())
                   if r.get("resource") == "item_bundle"]
        assert 1 not in bundles, f"failed commit left an orphan bundle: {bundles}"
        assert raw_conn.execute(
            "SELECT 1 FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone() is None, "failed item transaction must not remain stored"

        src.detail_calls = []
        sync_repo(raw_conn, src, REPO, jsonl_path=events_dir)
        assert 1 in src.detail_calls, "resume must re-fetch the uncommitted item"
        bundles = [r["payload"]["number"]
                   for r in map(json.loads, events.read_text(encoding="utf-8").splitlines())
                   if r.get("resource") == "item_bundle"]
        assert 1 in bundles, f"resume did not write the committed bundle: {bundles}"
    finally:
        raw_conn.close()
        td.cleanup()


def _scenario_replay_fully_covered_cursor() -> None:
    """A multi-pass replay page suppressed by _batch_fully_covered must not
    leave its children cursor queued for the next listing page."""
    import json
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    try:
        def bundle(number, title, updated_at, body):
            return {"resource": "item_bundle", "payload": {
                "number": number,
                "item": issue(number, title=title, updated_at=updated_at),
                "pull": None, "issue_comments": [comment(91000 + number, body)],
                "review_comments": [], "reviews": [], "files": [],
                "timeline": None, "links": None, "links_incomplete": None,
                "pr_commits": None,
                "children_complete": {k: True for k in _RECORDED_COMPLETENESS_KEYS},
                "gone": False, "gone_status": None}}
        events = root / "events.jsonl"
        events.write_text("".join(json.dumps(rec) + "\n" for rec in (
            bundle(1, "one-page-a", ts(10), "A1"),
            bundle(1, "one-page-a-later", ts(20), "A2"),
            bundle(2, "two-page-b", ts(30), "B"),
        )), encoding="utf-8")
        replay = JsonlReplaySource(events)
        covered_calls = []
        real_covered = sync_mod._batch_fully_covered
        def observe_covered(batch, *args):
            result = real_covered(batch, *args)
            if result:
                covered_calls.append([row.get("number") for row in batch])
            return result
        sync_mod._batch_fully_covered = observe_covered
        served = []
        real_fetch = replay.fetch_children
        def record_fetch(items):
            response = real_fetch(items)
            served.append({n: [c.get("body") for c in data.get("issue_comments", [])]
                           for n, data in response.items()})
            return response
        replay.fetch_children = record_fetch
        try:
            sync_repo(conn, replay, REPO)
        finally:
            sync_mod._batch_fully_covered = real_covered
        assert covered_calls, "test must drive the _batch_fully_covered no-fetch branch"
        assert len(served) >= 2 and served[-1].get(2) == ["B"], (
            f"page cursor must stay aligned after the suppressed page; got {served}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_dropped_section_refetch() -> None:
    class DropTimelineSource(PageShapedBulkSource):
        def __init__(self):
            super().__init__()
            self.drop_timeline = True
            self.fail_releases = True
            self.fetch_children_calls = []

        def list_releases(self):
            if self.fail_releases:
                raise GitHubError("transient releases failure", status=500)
            return super().list_releases()

        def fetch_children(self, items):
            out = super().fetch_children(items)
            for raw in items:
                n = int(raw["number"])
                out.setdefault(n, {}).pop("timeline", None)
                self.last_fetch_drops = (
                    {n: [("timelineItems", "FIELD_ERROR", "timeline unavailable")]}
                    if self.drop_timeline else {}
                )
                if not self.drop_timeline:
                    out[n]["timeline"] = [{"type": "reopened", "created_at": ts(500)}]
            return out

    td, conn = _open_store()
    try:
        src = DropTimelineSource()
        src.add_issue(issue(1, title="one", updated_at=ts(10)))
        _expect_interrupted(conn, src)
        row = conn.execute(
            "SELECT details_complete FROM sync_attempt_items WHERE repo = ? AND number = 1",
            (REPO,),
        ).fetchone()
        assert row is not None and row[0] == 0, f"dropped section must remain incomplete: {row}"
        src.drop_timeline = False
        src.fail_releases = False
        src.fetch_children_calls = []
        sync_repo(conn, src, REPO)
        assert src.fetch_children_calls, "healthy resume must fetch dropped section again"
        assert conn.execute(
            "SELECT COUNT(*) FROM item_events WHERE repo = ? AND number = 1 AND type = 'reopened'",
            (REPO,),
        ).fetchone()[0] == 1
    finally:
        conn.close()
        td.cleanup()


def _scenario_sidecar_precommit_orphan_is_refused() -> None:
    """R13/SC-1: a bundle flushed BEFORE its commit, then orphaned by a crash,
    must not be accepted by replay. The commit token was never committed, so
    the tail bundle is unacknowledged and standalone replay refuses it."""
    import os
    import subprocess

    td, conn = _open_store()
    root = Path(td.name)
    conn.close()
    db_path = root / "history.db"
    events_dir = root / "jsonl"
    child = "\n".join((
        "import os, sys",
        "from pathlib import Path",
        "from zaxbygraph.db import connect, init_schema",
        "from zaxbygraph.sync import sync_repo",
        "from fixtures import REPO, FakeGitHubSource, issue",
        "db, events = Path(sys.argv[1]), Path(sys.argv[2])",
        "conn = connect(db)",
        "init_schema(conn)",
        "src = FakeGitHubSource()",
        "src.add_issue(issue(1, title='uncommitted', updated_at='2026-01-01T00:00:00Z'))",
        "import zaxbygraph.sync as sm",
        "real = sm._write_item_bundle",
        "def die_after_flush(*args, **kwargs):",
        "    real(*args, **kwargs)",
        "    os._exit(71)",
        "sm._write_item_bundle = die_after_flush",
        "sync_repo(conn, src, REPO, jsonl_path=events)",
    ))
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(_REPO_ROOT / "src"), str(_REPO_ROOT / "tests")]
    )
    completed = subprocess.run(
        [sys.executable, "-c", child, str(db_path), str(events_dir)],
        cwd=_REPO_ROOT, env=env, capture_output=True, text=True, timeout=30,
    )
    assert completed.returncode == 71, (
        f"child must terminate after bundle flush: {completed.returncode}: {completed.stderr}"
    )
    conn = connect(db_path)
    try:
        assert conn.execute(
            "SELECT 1 FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone() is None, "SQLite must roll back the killed item transaction"
        # The orphaned bundle carries a token that was never committed, so it is
        # unacknowledged: replay must refuse it rather than fabricate an
        # observation the committed store never had.
        try:
            JsonlReplaySource(events_dir / "events.jsonl")
        except ValueError:
            pass
        else:
            raise AssertionError(
                "a pre-commit orphan bundle must not be accepted by replay"
            )
    finally:
        conn.close()
        td.cleanup()


def _scenario_sidecar_postcommit_unacked_is_preserved() -> None:
    """R13/SC-1 recovery half: a bundle whose commit SUCCEEDED but whose
    acknowledgement was lost to a crash must be preserved. Reopen settles the
    tail against the committed meta token, re-appends the ack, and replay keeps
    the observation."""
    import os
    import subprocess

    td, conn = _open_store()
    root = Path(td.name)
    conn.close()
    db_path = root / "history.db"
    events_dir = root / "jsonl"
    child = "\n".join((
        "import os, sys",
        "from pathlib import Path",
        "from zaxbygraph.db import connect, init_schema",
        "from zaxbygraph.sync import sync_repo",
        "from fixtures import REPO, FakeGitHubSource, issue",
        "db, events = Path(sys.argv[1]), Path(sys.argv[2])",
        "conn = connect(db)",
        "init_schema(conn)",
        "src = FakeGitHubSource()",
        "src.add_issue(issue(1, title='committed', updated_at='2026-01-01T00:00:00Z'))",
        "import zaxbygraph.sync as sm",
        "def die_before_ack(*args, **kwargs):",
        "    os._exit(72)",
        "sm._acknowledge_sidecar_bundle = die_before_ack",
        "sync_repo(conn, src, REPO, jsonl_path=events)",
    ))
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(_REPO_ROOT / "src"), str(_REPO_ROOT / "tests")]
    )
    completed = subprocess.run(
        [sys.executable, "-c", child, str(db_path), str(events_dir)],
        cwd=_REPO_ROOT, env=env, capture_output=True, text=True, timeout=30,
    )
    assert completed.returncode == 72, (
        f"child must terminate after commit but before ack: {completed.returncode}: {completed.stderr}"
    )
    conn = connect(db_path)
    try:
        assert conn.execute(
            "SELECT 1 FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone() is not None, "the committed item must survive the crash"
        token = conn.execute(
            "SELECT value FROM meta WHERE key LIKE ?",
            (f"sidecar_commit_token:{REPO}:%",),
        ).fetchone()
        assert token is not None, "the commit token must be durable with the item"
    finally:
        conn.close()
    # Reopen settles the tail: the committed token matches the un-acked tail
    # bundle, so the ack is re-appended and the observation is preserved.
    recover = connect(db_path)
    try:
        src = FakeGitHubSource()
        src.add_issue(issue(1, title="committed", updated_at="2026-01-01T00:00:00Z"))
        sync_repo(recover, src, REPO, jsonl_path=events_dir)
    finally:
        recover.close()
    events = events_dir / "events.jsonl"
    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    try:
        sync_repo(
            replay_db, JsonlReplaySource(events), REPO
        )
        assert replay_db.execute(
            "SELECT 1 FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone() is not None, "a committed bundle must be preserved by replay"
    finally:
        replay_db.close()
    td.cleanup()


def _scenario_sidecar_relocated_after_commit_reacks() -> None:
    """A commit token stays valid when the sidecar directory moves."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    old_dir = root / "old"
    new_dir = root / "new"
    old_dir.mkdir()
    (old_dir / "events.jsonl").write_text("", encoding="utf-8")
    src = FakeGitHubSource()
    src.add_issue(issue(1, title="relocated", updated_at=ts(10)))
    real_ack = sync_mod._acknowledge_sidecar_bundle

    def lose_ack(handle, token):
        return None

    sync_mod._acknowledge_sidecar_bundle = lose_ack
    try:
        sync_repo(conn, src, REPO, jsonl_path=old_dir, numbers=[1])
    finally:
        sync_mod._acknowledge_sidecar_bundle = real_ack
    new_dir.mkdir()
    (new_dir / "events.jsonl").write_bytes((old_dir / "events.jsonl").read_bytes())
    sync_mod._settle_sidecar(conn, new_dir, REPO)
    replay_db = connect(root / "replay-relocated.db")
    init_schema(replay_db)
    try:
        sync_repo(replay_db, JsonlReplaySource(new_dir / "events.jsonl"), REPO)
        assert replay_db.execute(
            "SELECT 1 FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone() is not None
    finally:
        replay_db.close()
        conn.close()
        td.cleanup()


def _scenario_three_force_syncs_prune_attempt_rows() -> None:
    """Fresh forced attempts retain only the active attempt's memo rows."""
    td, conn = _open_store()
    try:
        src = RecordingDetailSource()
        _seed(src, 3)
        sync_repo(conn, src, REPO)
        for _ in range(3):
            sync_repo(conn, src, REPO, force=True)
            distinct = conn.execute(
                "SELECT COUNT(DISTINCT attempt) FROM sync_attempt_items WHERE repo = ?",
                (REPO,),
            ).fetchone()[0]
            assert distinct == 1
    finally:
        conn.close()
        td.cleanup()

def _scenario_sidecar_truncation_failure_is_ineligible() -> None:
    import json
    from zaxbygraph import sync as sync_mod

    class FailBundleCommit:
        def __init__(self, wrapped):
            self.wrapped = wrapped
            self.fail_next_commit = False

        def __getattr__(self, name):
            return getattr(self.wrapped, name)

        def commit(self):
            if self.fail_next_commit:
                self.fail_next_commit = False
                raise RuntimeError("database commit fails")
            return self.wrapped.commit()

    td, raw_conn = _open_store()
    root = Path(td.name)
    conn = FailBundleCommit(raw_conn)
    events_dir = root / "jsonl"
    source = RecordingDetailSource()
    source.add_issue(issue(1, title="one"))
    real_writer = sync_mod._write_item_bundle
    real_truncate = getattr(sync_mod, "_truncate_jsonl_bundle", None)

    def arm_writer(handle, number, *args, **kwargs):
        result = real_writer(handle, number, *args, **kwargs)
        conn.fail_next_commit = True
        return result

    def fail_truncate(*_args):
        raise OSError("forced rollback truncation failure")

    sync_mod._write_item_bundle = arm_writer
    if real_truncate is not None:
        sync_mod._truncate_jsonl_bundle = fail_truncate
    try:
        try:
            sync_repo(conn, source, REPO, jsonl_path=events_dir)
        except RuntimeError as exc:
            assert "commit fails" in str(exc), f"unexpected failure: {exc}"
        else:
            raise AssertionError("armed database commit must fail")
    finally:
        sync_mod._write_item_bundle = real_writer
        if real_truncate is not None:
            sync_mod._truncate_jsonl_bundle = real_truncate

    events = events_dir / "events.jsonl"
    try:
        records = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
        assert any(r.get("recovery") == "sidecar-truncation-failed" for r in records), (
            "failed truncation must leave a durable recovery sentinel"
        )
        try:
            JsonlReplaySource(events)
        except ValueError as exc:
            assert "in-band truncation recovery obligation" in str(exc), (
                f"replay refusal must name the in-band recovery marker, got: {exc}"
            )
        else:
            raise AssertionError("sidecar with recovery obligation must not replay")
    finally:
        raw_conn.close()
        td.cleanup()


def _scenario_targeted_refresh_invalidates_memo() -> None:
    """SC-2: a targeted refresh (--numbers) REPLACES the item's children, so it
    must clear that item's stale skip memos in the same transaction. Otherwise a
    later full resume skips the item on an out-of-date memo (e.g. a patches-off
    refresh invalidating a patches-on memo) and never restores the data."""
    td, conn = _open_store()
    try:
        src = RecordingDetailSource()
        _seed(src, 6)
        src.fail_from = 4
        _expect_interrupted(conn, src)  # items 1-3 memoized at the live attempt
        memo_before = conn.execute(
            "SELECT count(*) FROM sync_attempt_items"
            " WHERE repo = ? AND number = 1 AND occurrence >= 1", (REPO,)
        ).fetchone()[0]
        assert memo_before >= 1, "item 1 must carry a listing skip memo first"
        # A targeted refresh of item 1 must clear its stale memos.
        src.fail_from = None
        sync_repo(conn, src, REPO, numbers=[1])
        memo_after = conn.execute(
            "SELECT count(*) FROM sync_attempt_items"
            " WHERE repo = ? AND number = 1 AND occurrence >= 1", (REPO,)
        ).fetchone()[0]
        assert memo_after == 0, (
            f"a targeted refresh must clear the item's stale memos; got {memo_after}"
        )
        # A full resume re-walks the listing; item 1's memo is gone, so it must
        # be re-fetched rather than skipped on the stale observation.
        src.detail_calls = []
        sync_repo(conn, src, REPO)
        assert 1 in src.detail_calls, (
            f"resume must re-fetch the memo-cleared item; got {sorted(src.detail_calls)}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_torn_ordinal_persisted() -> None:
    """SC-3: the delivery ordinal a tear occurs at is written in the SAME
    transaction as the pending row, so an interrupt can never leave a pending
    tear whose ordinal was lost to a second commit. After a tear,
    sync_pending.torn_occurrence holds the delivery ordinal."""
    td, conn = _open_store()
    try:
        src = RecordingDetailSource()
        _seed(src, 4)
        src.issues[3]["pull_request"] = {"url": "x"}
        src.pulls[3] = pull(3, changed_files=0)
        src.issues[3]["updated_at"] = ts(10)
        src.pulls[3]["updated_at"] = ts(900_000)
        sync_repo(conn, src, REPO)  # item 3 tears -> pending torn
        row = conn.execute(
            "SELECT torn_occurrence FROM sync_pending"
            " WHERE repo = ? AND number = 3 AND reason = 'torn'",
            (REPO,),
        ).fetchone()
        assert row is not None, "item 3 must be pending torn"
        assert row[0] == 1, (
            f"the torn ordinal must persist with the pending row; got {row[0]}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_sidecar_double_failure_marker() -> None:
    """R15: when rollback truncation AND the in-band sentinel write both fail,
    a durable sibling marker must still record the obligation, and replay must
    refuse the sidecar."""
    from zaxbygraph import sync as sync_mod

    class FailBundleCommit:
        def __init__(self, wrapped):
            self.wrapped = wrapped
            self.fail_next_commit = False

        def __getattr__(self, name):
            return getattr(self.wrapped, name)

        def commit(self):
            if self.fail_next_commit:
                self.fail_next_commit = False
                raise RuntimeError("database commit fails")
            return self.wrapped.commit()

    td, raw_conn = _open_store()
    root = Path(td.name)
    conn = FailBundleCommit(raw_conn)
    events_dir = root / "jsonl"
    source = RecordingDetailSource()
    source.add_issue(issue(1, title="one"))
    real_writer = sync_mod._write_item_bundle
    real_truncate = sync_mod._truncate_jsonl_bundle

    def arm_writer(handle, number, *args, **kwargs):
        result = real_writer(handle, number, *args, **kwargs)
        conn.fail_next_commit = True
        # Make the sentinel write fail too, so the marker fallback is exercised.
        def fail_write(*_a, **_k):
            raise OSError("forced sentinel write failure")
        handle.write = fail_write
        return result

    def fail_truncate(*_args):
        raise OSError("forced rollback truncation failure")

    sync_mod._write_item_bundle = arm_writer
    sync_mod._truncate_jsonl_bundle = fail_truncate
    try:
        try:
            sync_repo(conn, source, REPO, jsonl_path=events_dir)
        except RuntimeError as exc:
            assert "commit fails" in str(exc), f"unexpected failure: {exc}"
        else:
            raise AssertionError("armed database commit must fail")
    finally:
        sync_mod._write_item_bundle = real_writer
        sync_mod._truncate_jsonl_bundle = real_truncate

    marker = events_dir / "events.jsonl.recovery"
    assert marker.exists(), "a failed sentinel write must leave a durable marker"
    try:
        try:
            JsonlReplaySource(events_dir / "events.jsonl")
        except ValueError as exc:
            assert "recovery" in str(exc), f"unexpected refusal: {exc}"
        else:
            raise AssertionError("sidecar with a durable recovery marker must not replay")
    finally:
        raw_conn.close()
        td.cleanup()


def _scenario_sidecar_partial_line_tolerated() -> None:
    """R18: a torn final line (a partial JSON record) must not crash replay, and
    the next append must not concatenate onto it."""
    import json
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    events_dir = root / "jsonl"
    events_dir.mkdir(parents=True, exist_ok=True)
    events = events_dir / "events.jsonl"
    valid = json.dumps({"resource": "item_bundle", "payload": {
        "number": 1,
        "item": {"number": 1, "updated_at": "2026-01-01T00:00:00Z",
                 "title": "x", "state": "open", "pull_request": None},
        "children_complete": {}, "gone": False}})
    events.write_text(valid + "\n" + '{"resource": "item_bund', encoding="utf-8")
    # Replay tolerates the partial tail and still serves the valid bundle.
    replay = JsonlReplaySource(events)
    assert 1 in replay._by_number, "the valid bundle must survive a torn tail"
    # The torn tail is recovered before the next append concatenates onto it.
    sync_mod._recover_torn_tail(events)
    assert events.read_text(encoding="utf-8") == valid + "\n", (
        f"torn tail must be truncated; got {events.read_text(encoding='utf-8')!r}"
    )
    conn.close()
    td.cleanup()


def _scenario_ack_failure_preserves_committed_bundle() -> None:
    """R13/SC-1: a post-commit acknowledgement that RAISES must not truncate the
    committed bundle. The bundle and item stay durable; settlement re-acks."""
    import json

    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    events_dir = root / "jsonl"
    src = RecordingDetailSource()
    src.add_issue(issue(1, title="one"))
    real_ack = sync_mod._acknowledge_sidecar_bundle

    def fail_ack(handle, token):
        raise OSError("forced acknowledgement write failure")

    sync_mod._acknowledge_sidecar_bundle = fail_ack
    try:
        try:
            sync_repo(conn, src, REPO, jsonl_path=events_dir)
        except OSError as exc:
            assert "acknowledgement" in str(exc), f"unexpected failure: {exc}"
        else:
            raise AssertionError("armed acknowledgement must raise")
    finally:
        sync_mod._acknowledge_sidecar_bundle = real_ack
    # The item and its bundle are committed; only the ack is missing.
    assert conn.execute(
        "SELECT 1 FROM items WHERE repo = ? AND number = 1", (REPO,)
    ).fetchone() is not None, "the item must survive a failed acknowledgement"
    events = events_dir / "events.jsonl"
    # Reopen settles the tail: the committed token matches, so the ack is
    # re-appended and replay accepts the bundle.
    sync_repo(conn, src, REPO, jsonl_path=events_dir)
    records = [json.loads(l) for l in events.read_text(encoding="utf-8").splitlines()]
    assert any(r.get("resource") == "item_bundle_commit" for r in records), (
        "settlement must re-append the lost acknowledgement"
    )
    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    try:
        sync_repo(replay_db, JsonlReplaySource(events), REPO)
        assert replay_db.execute(
            "SELECT 1 FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone() is not None, "the committed bundle must replay"
    finally:
        replay_db.close()
    conn.close()
    td.cleanup()


def _scenario_unacked_duplicate_is_refused() -> None:
    """R20: an unacknowledged bundle identical to a preceding acknowledged one
    must not be hidden by deduplication — replay refuses the unresolved tail."""
    import json

    td, conn = _open_store()
    conn.close()
    events = Path(td.name) / "events.jsonl"
    bundle = {"resource": "item_bundle", "payload": {
        "number": 1, "token": "T1",
        "item": {"number": 1, "updated_at": "2026-01-01T00:00:00Z",
                 "title": "x", "state": "open", "pull_request": None},
        "children_complete": {}, "gone": False}}
    dup = {"resource": "item_bundle", "payload": {**bundle["payload"], "token": "T2"}}
    events.write_text(
        json.dumps(bundle) + "\n"
        + json.dumps({"resource": "item_bundle_commit",
                      "payload": {"token": "T1"}}) + "\n"
        + json.dumps(dup) + "\n",
        encoding="utf-8",
    )
    try:
        JsonlReplaySource(events)
    except ValueError:
        pass
    else:
        raise AssertionError("an unacknowledged duplicate must be refused")
    td.cleanup()


def _scenario_interior_corruption_rejected() -> None:
    """R18: a malformed INTERIOR line is corruption, not a torn tail — replay
    must fail closed instead of silently dropping the observation."""
    import json

    td, conn = _open_store()
    conn.close()
    events = Path(td.name) / "events.jsonl"
    valid = json.dumps({"resource": "item_bundle", "payload": {
        "number": 1,
        "item": {"number": 1, "updated_at": "2026-01-01T00:00:00Z",
                 "title": "x", "state": "open", "pull_request": None},
        "children_complete": {}, "gone": False}})
    events.write_text(
        valid + "\n" + '{"resource": "item_bund' + "\n" + valid + "\n",
        encoding="utf-8",
    )
    try:
        JsonlReplaySource(events)
    except ValueError:
        pass
    else:
        raise AssertionError("interior corruption must be rejected")
    td.cleanup()


def _scenario_recovery_marker_blocks_sync() -> None:
    """R15: a durable sibling recovery marker must stop a sidecar sync before any
    append, not only in replay."""
    td, conn = _open_store()
    root = Path(td.name)
    events_dir = root / "jsonl"
    events_dir.mkdir(parents=True, exist_ok=True)
    (events_dir / "events.jsonl").write_text("", encoding="utf-8")
    (events_dir / "events.jsonl.recovery").write_text(
        '{"recovery": "sidecar-truncation-failed", "offset": 0}\n', encoding="utf-8"
    )
    src = RecordingDetailSource()
    src.add_issue(issue(1, title="one"))
    try:
        sync_repo(conn, src, REPO, jsonl_path=events_dir)
    except ValueError as exc:
        marker = events_dir / "events.jsonl.recovery"
        assert str(marker) in str(exc) and f"delete {marker} to clear" in str(exc), (
            f"refusal must name the marker and repair, got: {exc}"
        )
    else:
        raise AssertionError("a recovery marker must block a sidecar sync")
    conn.close()
    td.cleanup()


def _scenario_token_overwrite_without_sidecar() -> None:
    """R21/SC-4: a sidecar-less run must not overwrite the commit token an
    outstanding sidecar needs. Kill after commit before ack, run a sidecar-less
    sync, then reopen the original sidecar: the committed bundle is preserved."""
    import os
    import subprocess

    td, conn = _open_store()
    root = Path(td.name)
    conn.close()
    db_path = root / "history.db"
    events_dir = root / "jsonl"
    child = "\n".join((
        "import os, sys",
        "from pathlib import Path",
        "from zaxbygraph.db import connect, init_schema",
        "from zaxbygraph.sync import sync_repo",
        "from fixtures import REPO, FakeGitHubSource, issue",
        "db, events = Path(sys.argv[1]), Path(sys.argv[2])",
        "conn = connect(db)",
        "init_schema(conn)",
        "src = FakeGitHubSource()",
        "src.add_issue(issue(1, title='committed', updated_at='2026-01-01T00:00:00Z'))",
        "import zaxbygraph.sync as sm",
        "def die_before_ack(*args, **kwargs):",
        "    os._exit(72)",
        "sm._acknowledge_sidecar_bundle = die_before_ack",
        "sync_repo(conn, src, REPO, jsonl_path=events)",
    ))
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(_REPO_ROOT / "src"), str(_REPO_ROOT / "tests")]
    )
    completed = subprocess.run(
        [sys.executable, "-c", child, str(db_path), str(events_dir)],
        cwd=_REPO_ROOT, env=env, capture_output=True, text=True, timeout=30,
    )
    assert completed.returncode == 72, (
        f"child must die after commit before ack: {completed.returncode}: {completed.stderr}"
    )
    # A sidecar-less run must not overwrite the outstanding token.
    conn2 = connect(db_path)
    try:
        src2 = FakeGitHubSource()
        src2.add_issue(issue(2, title="other", updated_at="2026-01-02T00:00:00Z"))
        sync_repo(conn2, src2, REPO)
    finally:
        conn2.close()
    # Reopen the original sidecar: settlement preserves the committed bundle.
    conn3 = connect(db_path)
    try:
        src3 = FakeGitHubSource()
        src3.add_issue(issue(1, title="committed", updated_at="2026-01-01T00:00:00Z"))
        sync_repo(conn3, src3, REPO, jsonl_path=events_dir)
    finally:
        conn3.close()
    events = events_dir / "events.jsonl"
    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    try:
        sync_repo(replay_db, JsonlReplaySource(events), REPO)
        assert replay_db.execute(
            "SELECT 1 FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone() is not None, "the committed bundle must be preserved"
    finally:
        replay_db.close()
    td.cleanup()


def _scenario_gone_bundle_orphan_refused() -> None:
    """SC-5: a tokenized gone bundle with no ack (a crash between the bundle
    flush and the DB mark) is refused by replay, so it cannot delete an item the
    store still holds live."""
    import json

    td, conn = _open_store()
    conn.close()
    events = Path(td.name) / "events.jsonl"
    gone = {"resource": "item_bundle", "payload": {
        "number": 1, "token": "G1",
        "item": {"number": 1, "updated_at": "2026-01-01T00:00:00Z",
                 "title": "x", "state": "open", "pull_request": None},
        "children_complete": {}, "gone": True, "gone_verdict": "deleted"}}
    events.write_text(json.dumps(gone) + "\n", encoding="utf-8")
    try:
        JsonlReplaySource(events)
    except ValueError:
        pass
    else:
        raise AssertionError("an orphan gone bundle must be refused")
    td.cleanup()


def _scenario_two_sidecars_preserve_committed_bundle() -> None:
    """R21/SC-4: two sidecars for one repo must not share a token slot. Sidecar
    A commits a bundle and loses its ack; sidecar B commits its own; reopening A
    must still settle A's committed bundle, not truncate it on B's token."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    dir_a = root / "a"
    dir_b = root / "b"
    # Sidecar A: item 1, acknowledgement lost after the commit.
    src_a = FakeGitHubSource()
    src_a.add_issue(issue(1, title="a", updated_at="2026-01-01T00:00:00Z"))
    real_ack = sync_mod._acknowledge_sidecar_bundle

    def lose_ack(handle, token):
        raise OSError("acknowledgement lost")

    sync_mod._acknowledge_sidecar_bundle = lose_ack
    try:
        try:
            sync_repo(conn, src_a, REPO, jsonl_path=dir_a)
        except OSError:
            pass
    finally:
        sync_mod._acknowledge_sidecar_bundle = real_ack
    # Sidecar B: item 2, completes fully under its own token slot.
    src_b = FakeGitHubSource()
    src_b.add_issue(issue(2, title="b", updated_at="2026-01-02T00:00:00Z"))
    sync_repo(conn, src_b, REPO, jsonl_path=dir_b)
    # Reopen A: settlement must preserve A's committed bundle.
    src_a2 = FakeGitHubSource()
    src_a2.add_issue(issue(1, title="a", updated_at="2026-01-01T00:00:00Z"))
    sync_repo(conn, src_a2, REPO, jsonl_path=dir_a)
    events_a = dir_a / "events.jsonl"
    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    try:
        sync_repo(replay_db, JsonlReplaySource(events_a), REPO)
        assert replay_db.execute(
            "SELECT 1 FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone() is not None, "A's committed bundle must survive B's token"
    finally:
        replay_db.close()
    conn.close()
    td.cleanup()


def _scenario_inband_sentinel_blocks_settlement() -> None:
    """R15: an in-band sidecar-truncation-failed sentinel must stop a sidecar
    sync before any append, exactly as the sibling marker does."""
    td, conn = _open_store()
    root = Path(td.name)
    events_dir = root / "jsonl"
    events_dir.mkdir(parents=True, exist_ok=True)
    (events_dir / "events.jsonl").write_text(
        '{"recovery": "sidecar-truncation-failed", "offset": 0}\n', encoding="utf-8"
    )
    src = RecordingDetailSource()
    src.add_issue(issue(1, title="one"))
    try:
        sync_repo(conn, src, REPO, jsonl_path=events_dir)
    except ValueError:
        pass
    else:
        raise AssertionError("an in-band sentinel must block a sidecar sync")
    conn.close()
    td.cleanup()


def _scenario_malformed_interior_blocks_settlement() -> None:
    """R18: a malformed INTERIOR line must stop a sidecar sync before any append,
    not be silently skipped."""
    td, conn = _open_store()
    root = Path(td.name)
    events_dir = root / "jsonl"
    events_dir.mkdir(parents=True, exist_ok=True)
    valid = (
        '{"resource": "item_bundle", "payload": {"number": 1, "item": '
        '{"number": 1, "updated_at": "2026-01-01T00:00:00Z", "title": "x", '
        '"state": "open", "pull_request": null}, "children_complete": {}, '
        '"gone": false}}'
    )
    (events_dir / "events.jsonl").write_text(
        valid + "\n" + '{"resource": "item_bund' + "\n" + valid + "\n",
        encoding="utf-8",
    )
    src = RecordingDetailSource()
    src.add_issue(issue(1, title="one"))
    try:
        sync_repo(conn, src, REPO, jsonl_path=events_dir)
    except ValueError:
        pass
    else:
        raise AssertionError("interior corruption must block a sidecar sync")
    conn.close()
    td.cleanup()


def _scenario_gone_fold_no_live_shell_without_verdict() -> None:
    """SC-5: a 404 first-sighting folds the verdict into the ingest transaction.
    A crash after the bundle flush but before the commit must leave no durable
    live shell/watermark without a verdict, and the orphan gone bundle is
    refused by replay."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    events_dir = root / "jsonl"
    events_dir.mkdir(parents=True, exist_ok=True)
    list_raw = issue(1, title="gone", updated_at="2026-01-01T00:00:00Z")
    real_write = sync_mod._write_gone_bundle

    def write_then_crash(*args, **kwargs):
        real_write(*args, **kwargs)
        raise OSError("crash after bundle flush, before commit")

    sync_mod._write_gone_bundle = write_then_crash
    handle = (events_dir / "events.jsonl").open("a", encoding="utf-8")
    try:
        try:
            sync_mod._ingest_and_mark_gone(
                conn, REPO, list_raw, 1, 404,
                include_patches=False, jsonl_handle=handle,
                advance_watermark=True,
            )
        except OSError:
            pass
    finally:
        sync_mod._write_gone_bundle = real_write
        handle.close()
    # No durable live shell without a verdict: the item must not exist.
    assert conn.execute(
        "SELECT 1 FROM items WHERE repo = ? AND number = 1", (REPO,)
    ).fetchone() is None, "a crashed 404 must not leave a live shell without verdict"
    # The failed mark truncates its appended bundle, so replay sees no orphan.
    events = events_dir / "events.jsonl"
    assert events.read_text(encoding="utf-8") == "", (
        "a failed gone transaction must truncate its sidecar tail"
    )
    conn.close()
    td.cleanup()


def _scenario_u2028_title_round_trips() -> None:
    """SC-7: a title containing U+2028 must survive record and replay unchanged.
    The writer uses ensure_ascii=False, and replay must split on physical
    newlines, not str.splitlines() (which also breaks at U+2028)."""
    td, conn = _open_store()
    root = Path(td.name)
    events_dir = root / "jsonl"
    title = "line\u2028break"
    src = RecordingDetailSource()
    src.add_issue(issue(1, title=title, updated_at="2026-01-01T00:00:00Z"))
    sync_repo(conn, src, REPO, jsonl_path=events_dir)
    events = events_dir / "events.jsonl"
    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    try:
        sync_repo(replay_db, JsonlReplaySource(events), REPO)
        got = replay_db.execute(
            "SELECT title FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone()[0]
        assert got == title, f"U+2028 title must round-trip: {got!r}"
    finally:
        replay_db.close()
    conn.close()
    td.cleanup()


def _scenario_shared_sidecar_other_repo_preserves_committed_bundle() -> None:
    """R22/SC-4: a sidecar shared by two repositories must not let the second
    truncate the first's committed bundle. Repo A commits item 1 and loses its
    acknowledgement; repo B opens the SAME sidecar for a different repository;
    A's committed bundle survives (B only appends) and replays."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    # Repo A commits item 1 and loses its acknowledgement.
    src_a = FakeGitHubSource()
    src_a.add_issue(issue(1, title="a", updated_at="2026-01-01T00:00:00Z"))
    real_ack = sync_mod._acknowledge_sidecar_bundle

    def lose_ack(handle, token):
        raise OSError("acknowledgement lost")

    sync_mod._acknowledge_sidecar_bundle = lose_ack
    try:
        try:
            sync_repo(conn, src_a, REPO, jsonl_path=shared)
        except OSError:
            pass
    finally:
        sync_mod._acknowledge_sidecar_bundle = real_ack
    events = shared / "events.jsonl"
    before = events.read_text(encoding="utf-8")
    assert '"item_bundle"' in before, "A must have committed a bundle"
    # Repo B opens the SAME sidecar for a DIFFERENT repository while A's tail is
    # unresolved: B must be REFUSED, not allowed to append behind it. Appending
    # would bury A's unverified tail so replay could only check B's token.
    src_b = FakeGitHubSource()
    src_b.add_issue(issue(2, title="b", updated_at="2026-01-02T00:00:00Z"))
    refused = False
    try:
        sync_repo(conn, src_b, "other/repo", jsonl_path=shared)
    except ValueError:
        refused = True
    assert refused, "B must be refused while A's tail is unresolved"
    assert events.read_text(encoding="utf-8") == before, (
        "B must not change the recording while A's tail is unresolved"
    )
    # A reopens: settlement re-acks A's committed tail, resolving it.
    sync_repo(conn, src_a, REPO, jsonl_path=shared)
    # Now B may append.
    sync_repo(conn, src_b, "other/repo", jsonl_path=shared)
    after = events.read_text(encoding="utf-8")
    # B must only APPEND: A's committed bundle is not B's orphan to truncate.
    assert after.startswith(before), "B must not truncate A's committed bundle"
    assert '"item_bundle"' in after, "B must have appended its own bundle"
    # The recording now mixes A and B. Replay must REFUSE it rather than import
    # B's evidence into A (issue #229 SC-9).
    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    try:
        rejected = False
        try:
            sync_repo(replay_db, JsonlReplaySource(events), REPO)
        except ValueError:
            rejected = True
        assert rejected, "replay must refuse a mixed-repository recording"
    finally:
        replay_db.close()
    conn.close()
    td.cleanup()


def _scenario_memo_displacement_refetches_later_occurrence() -> None:
    """SC-8: a memo must not outlive the child rows it certifies. Two deliveries
    of one number (same updated_at, disjoint comments) are ingested in run 1;
    run 2 re-ingests the first with patches off and stops before the second;
    run 3 re-ingests the first with patches on and must RE-FETCH the second, so
    the store ends with the second delivery's children, not the first's."""
    from zaxbygraph import sync as sync_mod

    def _ids(conn) -> set[int]:
        return {row[0] for row in conn.execute(
            "SELECT github_id FROM comments WHERE repo = ? AND number = 2", (REPO,)
        )}

    td, conn = _open_store()
    try:
        # Run 1: patches ON, commit both deliveries, fail before finish.
        src = SC8Source()
        _seed(src, 3)
        dup = deepcopy(src.issues[2])
        dup["updated_at"] = src.issues[2]["updated_at"]
        src.duplicate = dup
        real_finish = sync_mod.mark_sync_finished

        def suppress_finish(*args, **kwargs):
            raise RuntimeError("finish suppressed")

        sync_mod.mark_sync_finished = suppress_finish
        try:
            try:
                sync_repo(conn, src, REPO, include_patches=True)
            except RuntimeError:
                pass
        finally:
            sync_mod.mark_sync_finished = real_finish
        assert _pending(conn) == 1, "run 1 must stay pending (finish suppressed)"
        assert _ids(conn) == {900_010, 900_011}, f"run 1 must store B: {_ids(conn)}"

        # Run 2: patches OFF, re-ingest the first delivery, stop before the second.
        src2 = SC8Source()
        _seed(src2, 3)
        dup2 = deepcopy(src2.issues[2])
        dup2["updated_at"] = src2.issues[2]["updated_at"]
        src2.duplicate = dup2
        src2.raise_on = 2  # second call for number 2 fails -> occ 2 not committed
        try:
            sync_repo(conn, src2, REPO, include_patches=False)
        except Exception:
            pass
        assert _pending(conn) == 1, "run 2 must stay pending"
        assert _ids(conn) == {900_001, 900_002}, f"run 2 must store A: {_ids(conn)}"

        # Run 3: patches ON, complete. The first delivery is re-fetched (profile
        # changed); the second must be RE-FETCHED too, not skipped on its stale
        # patches-on memo.
        src3 = SC8Source()
        _seed(src3, 3)
        dup3 = deepcopy(src3.issues[2])
        dup3["updated_at"] = src3.issues[2]["updated_at"]
        src3.duplicate = dup3
        sync_repo(conn, src3, REPO, include_patches=True)
        assert _ids(conn) == {900_010, 900_011}, (
            f"run 3 must end with B's comments, not A's: {_ids(conn)}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_bulk_partition_occurrence_invalidation() -> None:
    """R23: the bulk children payload is keyed by NUMBER, so a second delivery
    of one number in the same page must not reuse the first's payload. One page
    delivers number 2 twice; fetch_children is called once per occurrence and
    serves a DISTINCT bulk payload each time. The store must end with the second
    occurrence's OWN bulk payload — not the first's (a shared payload) and not a
    per-item fallback value."""
    from fixtures_bulk import PageShapedBulkSource

    class R23BulkSource(PageShapedBulkSource):
        def __init__(self) -> None:
            super().__init__()
            self.n2_bulk_calls = 0

        def list_issues(self, since):
            yield [deepcopy(self.issues[2]), deepcopy(self.issues[2])]

        def fetch_children(self, items):
            self.fetch_children_calls.append(len(items))
            if any(int(r["number"]) == 2 for r in items):
                self.n2_bulk_calls += 1
                cid = 800_000 + self.n2_bulk_calls  # 800001, then 800002
                return {2: {"issue_comments": [comment(cid, f"bulk-{cid}")]}}
            return super().fetch_children(items)

        def list_issue_comments(self, number):
            # A per-item fallback value, distinct from both bulk payloads.
            self.fallback_calls += 1
            return [comment(800_003, "peritem")]

    td, conn = _open_store()
    try:
        src = R23BulkSource()
        src.add_issue(issue(2, title="two", updated_at="2026-01-01T00:00:00Z"))
        src.issues[2]["comments"] = 1
        sync_repo(conn, src, REPO)
        ids = {row[0] for row in conn.execute(
            "SELECT github_id FROM comments WHERE repo = ? AND number = 2", (REPO,)
        )}
        assert 800_002 in ids, (
            f"the second occurrence must keep its own bulk payload, got {ids}"
        )
        assert 800_001 not in ids, (
            f"the second occurrence must not reuse the first's bulk payload: {ids}"
        )
        assert 800_003 not in ids, (
            f"the second occurrence must not fall to per-item: {ids}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_bulk_malformed_row_does_not_shift_occurrence() -> None:
    """R23: a malformed same-number row must not consume a bulk occurrence
    ordinal the ingest never uses. One page delivers a malformed number-2 row
    (invalid id, skipped by ingest before its delivery counter increments) and
    a valid number-2 row. The bulk helper must skip the malformed row so the
    valid row keeps occurrence 1 and receives its OWN bulk payload."""
    from fixtures_bulk import PageShapedBulkSource

    class MalformedDupSource(PageShapedBulkSource):
        def list_issues(self, since):
            bad = deepcopy(self.issues[2])
            bad["id"] = None  # malformed: invalid id
            yield [bad, deepcopy(self.issues[2])]

        def fetch_children(self, items):
            self.fetch_children_calls.append([int(r["number"]) for r in items])
            tag = "valid" if any(r.get("id") is not None for r in items) else "malformed"
            cid = 800_020 if tag == "valid" else 800_019
            return {2: {"issue_comments": [comment(cid, tag)]}}

    td, conn = _open_store()
    try:
        src = MalformedDupSource()
        src.add_issue(issue(2, title="two", updated_at="2026-01-01T00:00:00Z"))
        src.issues[2]["comments"] = 1
        sync_repo(conn, src, REPO)
        ids = {row[0] for row in conn.execute(
            "SELECT github_id FROM comments WHERE repo = ? AND number = 2", (REPO,)
        )}
        assert 800_020 in ids, (
            f"the valid row must receive its own bulk payload, got {ids}"
        )
        assert 800_019 not in ids, (
            f"the valid row must not take the malformed row's payload: {ids}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_bulk_drop_snapshot_per_occurrence() -> None:
    """R24/SC-10: every fetch_children call resets source.last_fetch_drops, so a
    drop recorded for an earlier delivery must not be erased by a later
    singleton's fetch. One page delivers number 2 twice and number 1 once; the
    duplicate's fetch drops its timeline and the singleton's succeeds. The
    duplicate's skip memo must stay incomplete, because the helper snapshots the
    drop per fetch call instead of ingest reading the shared map after the fact."""
    from fixtures_bulk import PageShapedBulkSource

    class DropDupSource(PageShapedBulkSource):
        def __init__(self):
            super().__init__()
            self.fail_releases = True
            self.fetch_children_calls = []

        def list_releases(self):
            if self.fail_releases:
                raise GitHubError("transient releases failure", status=500)
            return super().list_releases()

        def list_issues(self, since):
            yield [deepcopy(self.issues[2]), deepcopy(self.issues[2]),
                   deepcopy(self.issues[1])]

        def fetch_children(self, items):
            out = super().fetch_children(items)
            nums = {int(r["number"]) for r in items}
            if 2 in nums:
                for raw in items:
                    n = int(raw["number"])
                    out.setdefault(n, {}).pop("timeline", None)
                self.last_fetch_drops = {2: [("timelineItems", "FIELD_ERROR", "x")]}
            else:
                # The singleton's fetch succeeds and RESETS the shared map.
                self.last_fetch_drops = {}
                for raw in items:
                    n = int(raw["number"])
                    out.setdefault(n, {})["timeline"] = [
                        {"type": "reopened", "created_at": ts(500)}
                    ]
            return out

    td, conn = _open_store()
    try:
        src = DropDupSource()
        src.add_issue(issue(1, title="one", updated_at=ts(10)))
        src.add_issue(issue(2, title="two", updated_at=ts(10)))
        _expect_interrupted(conn, src)
        row = conn.execute(
            "SELECT details_complete FROM sync_attempt_items"
            " WHERE repo = ? AND number = 2",
            (REPO,),
        ).fetchone()
        assert row is not None and row[0] == 0, (
            f"the duplicate's drop must keep its memo incomplete, got {row}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_replay_single_owner_other_repo_refused() -> None:
    """R25: a sidecar owned by one repository must not be imported into a
    different repository. Replay with an expected_repo matching the recorded
    owner accepts it; a different expected_repo refuses it."""
    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    src = FakeGitHubSource()
    src.add_issue(issue(1, title="a", updated_at="2026-01-01T00:00:00Z"))
    sync_repo(conn, src, REPO, jsonl_path=shared)
    events = shared / "events.jsonl"
    # Replay into the SAME repository: accepted.
    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    try:
        sync_repo(replay_db, JsonlReplaySource(events, expected_repo=REPO), REPO)
        assert replay_db.execute(
            "SELECT 1 FROM items WHERE repo = ? AND number = 1", (REPO,)
        ).fetchone() is not None
    finally:
        replay_db.close()
    # Replay into a DIFFERENT repository: refused.
    replay_db2 = connect(root / "replay2.db")
    init_schema(replay_db2)
    try:
        refused = False
        try:
            sync_repo(
                replay_db2,
                JsonlReplaySource(events, expected_repo="other/repo"),
                "other/repo",
            )
        except ValueError:
            refused = True
        assert refused, "a single-owner recording must be refused by a different repo"
    finally:
        replay_db2.close()
    conn.close()
    td.cleanup()


def _scenario_replay_foreign_release_refused() -> None:
    """SC-9: a release carries the owner stamp, so a recording that mixes one
    repository's item with another repository's release is refused rather than
    importing the foreign release as the target's evidence."""
    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    src_a = FakeGitHubSource()
    src_a.add_issue(issue(1, title="a", updated_at="2026-01-01T00:00:00Z"))
    sync_repo(conn, src_a, REPO, jsonl_path=shared)
    events = shared / "events.jsonl"
    # Append a foreign-owner release record, as repo B would write it.
    with events.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"resource": "release", "payload": {
            "id": "REL_foreign", "owner": "other/repo\x1f" + str(root / "b.db"),
        }}) + "\n")
    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    try:
        refused = False
        try:
            sync_repo(replay_db, JsonlReplaySource(events, expected_repo=REPO), REPO)
        except ValueError:
            refused = True
        assert refused, "a foreign release must make replay refuse the recording"
    finally:
        replay_db.close()
    conn.close()
    td.cleanup()


def _scenario_sidecar_write_lock_serializes_writers() -> None:
    """SC-4: the sidecar write lock serializes concurrent writers, so one
    writer's rollback truncate cannot delete another writer's committed bundle.
    While one handle holds the lock, a second handle's lock attempt blocks; after
    release, the second writer acquires it."""
    from zaxbygraph import sync as sync_mod

    td = tempfile.TemporaryDirectory()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")
    ha = events.open("a", encoding="utf-8")
    hb = events.open("a", encoding="utf-8")
    locked = threading.Event()
    released = threading.Event()

    def second_writer():
        with sync_mod._sidecar_write_lock(hb):
            locked.set()
            released.wait(10)

    # Take the lock on the main thread FIRST, then start the second writer, so
    # the second writer is the one that blocks (starting it first races and can
    # let it win, leaving the main thread's LK_LOCK to time out with EDEADLK).
    with sync_mod._sidecar_write_lock(ha):
        t = threading.Thread(target=second_writer)
        t.start()
        assert not locked.wait(0.5), (
            "second writer must block while the lock is held"
        )
    released.set()
    t.join(10)
    ha.close()
    hb.close()
    assert locked.is_set(), "second writer must acquire the lock after release"
    td.cleanup()


def _scenario_sidecar_rollback_keeps_concurrent_writer() -> None:
    """SC-4: writer B appends and acknowledges records on a shared sidecar while
    writer A holds its append handle open from BEFORE B's appends. A's next item
    commit fails and rolls back by truncating to its captured offset. Because A
    captures that offset at the TRUE end of file under the shared write lock, B's
    item bundle, gone bundle, release and acknowledgements all survive; a stale
    tell() cookie would truncate them away."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")

    # Writer A opens its append handle FIRST, before any of B's appends.
    ha = events.open("a", encoding="utf-8")

    # Writer B appends an item bundle + ack, a gone bundle + ack, and a release,
    # through its own handle under the shared lock.
    hb = events.open("a", encoding="utf-8")
    with sync_mod._sidecar_write_lock(hb):
        sync_mod._write_jsonl(hb, "item_bundle",
                              {"number": 50, "token": "tokB", "item": {"number": 50}})
        sync_mod._acknowledge_sidecar_bundle(hb, "tokB")
        sync_mod._write_jsonl(hb, "item_bundle",
                              {"number": 51, "token": "tokG", "gone": True,
                               "item": {"number": 51}})
        sync_mod._acknowledge_sidecar_bundle(hb, "tokG")
        sync_mod._write_jsonl(hb, "release",
                              {"id": 900, "tag_name": "v9", "owner": REPO + "\x1fidB"})
    hb.close()

    # Writer A captures its offset under the lock, writes its own bundle, and
    # rolls back by truncating to that offset.
    with sync_mod._sidecar_write_lock(ha):
        ha.seek(0, os.SEEK_END)
        a_offset = ha.tell()
        sync_mod._write_jsonl(ha, "item_bundle",
                              {"number": 1, "token": "tokA", "item": {"number": 1}})
        sync_mod._truncate_jsonl_bundle(ha, a_offset)
    ha.close()

    text = events.read_text(encoding="utf-8")
    assert '"tokB"' in text, "concurrent writer B's item bundle must survive A's rollback"
    assert '"tokG"' in text, "concurrent writer B's gone bundle must survive A's rollback"
    assert '"v9"' in text, "concurrent writer B's release must survive A's rollback"
    assert '"tokA"' not in text, "A's rolled-back bundle must be removed"
    conn.close()
    td.cleanup()


def _scenario_sidecar_stale_offset_keeps_concurrent_writer() -> None:
    """SC-4 through the real sync_repo item path: writer A runs two items on a
    shared sidecar. After item 1 commits and releases the lock, writer B appends
    an item bundle, its acknowledgement and a release. Item 2 then fails AFTER
    its offset capture, so the rollback truncates to that offset. A captures the
    offset at the TRUE end of file under the lock, so B's records survive; a
    stale tell() cookie (the append handle was opened before B appended) would
    truncate them away."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")

    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))
    src.add_issue(issue(2, title="two", updated_at=ts(20)))

    real_lock = sync_mod._sidecar_write_lock
    real_write = sync_mod._write_item_bundle
    state = {"item1_written": False, "b_appended": False}
    hb = events.open("a", encoding="utf-8")

    class _Wrapped:
        def __init__(self, cm):
            self._cm = cm

        def __enter__(self):
            return self._cm.__enter__()

        def __exit__(self, *exc):
            result = self._cm.__exit__(*exc)
            # Writer B appends behind A's FIRST item, on the first lock release
            # that happens after item 1's bundle was written (the settlement
            # lock releases before item 1, so key off item 1, not the release
            # count).
            if state["item1_written"] and not state["b_appended"]:
                state["b_appended"] = True
                sync_mod._write_jsonl(hb, "item_bundle",
                                      {"number": 99, "token": "tokB99",
                                       "item": {"number": 99}})
                sync_mod._acknowledge_sidecar_bundle(hb, "tokB99")
                sync_mod._write_jsonl(hb, "release",
                                      {"id": 901, "tag_name": "vB99",
                                       "owner": REPO + "\x1fidB"})
                hb.flush()
            return result

    def patched_lock(handle):
        return _Wrapped(real_lock(handle))

    def patched_write(handle, number, *a, **k):
        if number == 2:
            # Fail AFTER the offset capture so the rollback truncates.
            raise RuntimeError("item-2 fault after offset capture")
        result = real_write(handle, number, *a, **k)
        if number == 1:
            state["item1_written"] = True
        return result

    sync_mod._sidecar_write_lock = patched_lock
    sync_mod._write_item_bundle = patched_write
    raised = None
    try:
        try:
            sync_repo(conn, src, REPO, jsonl_path=shared)
        except BaseException as exc:
            raised = exc
    finally:
        sync_mod._sidecar_write_lock = real_lock
        sync_mod._write_item_bundle = real_write
        hb.close()

    assert raised is not None, "the item-2 fault must propagate"
    text = events.read_text(encoding="utf-8")
    assert '"tokB99"' in text, (
        "concurrent writer B's item bundle must survive A's stale-offset rollback"
    )
    assert '"vB99"' in text, (
        "concurrent writer B's release must survive A's stale-offset rollback"
    )
    conn.close()
    td.cleanup()


def _scenario_sidecar_lock_cleanup_preserves_fault() -> None:
    """SC-11/R28: a first-item failure before the sidecar lock is used, and a
    post-commit acknowledgement failure, must each report the ORIGINAL fault (not
    an UnboundLocalError on the lock) and leave the lock acquirable by the next
    writer. Cleanup runs exactly once per acquired lock and never for an
    unacquired lock."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    dir_x = root / "x"
    dir_x.mkdir(parents=True, exist_ok=True)
    events = dir_x / "events.jsonl"

    # (1) first-item fault: ingest_item raises before the lock is touched.
    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))
    real_ingest = sync_mod.ingest_item

    def boom(*a, **k):
        raise RuntimeError("first-item fault")

    sync_mod.ingest_item = boom
    raised = None
    try:
        try:
            sync_repo(conn, src, REPO, jsonl_path=dir_x)
        except BaseException as exc:
            raised = exc
    finally:
        sync_mod.ingest_item = real_ingest
    assert raised is not None, "the first-item fault must propagate"
    assert not isinstance(raised, UnboundLocalError), (
        f"lock cleanup masked the original fault: {raised!r}"
    )
    # The lock must be free for the next writer.
    h = events.open("a", encoding="utf-8")
    with sync_mod._sidecar_write_lock(h):
        pass
    h.close()

    # (2) post-commit acknowledgement fault: the ack raises after the commit.
    src2 = FakeGitHubSource()
    src2.add_issue(issue(2, title="two", updated_at=ts(20)))
    real_ack = sync_mod._acknowledge_sidecar_bundle

    def bad_ack(handle, token):
        raise OSError("ack fault")

    sync_mod._acknowledge_sidecar_bundle = bad_ack
    raised2 = None
    try:
        try:
            sync_repo(conn, src2, REPO, jsonl_path=dir_x)
        except BaseException as exc:
            raised2 = exc
    finally:
        sync_mod._acknowledge_sidecar_bundle = real_ack
    assert raised2 is not None, "the acknowledgement fault must propagate"
    assert not isinstance(raised2, UnboundLocalError), (
        f"ack cleanup masked the original fault: {raised2!r}"
    )
    # The lock must be free even though the ack raised.
    h = events.open("a", encoding="utf-8")
    with sync_mod._sidecar_write_lock(h):
        pass
    h.close()
    conn.close()
    td.cleanup()


def _scenario_replay_release_raw_json_fidelity() -> None:
    """SC-9: a release recorded with its owner stamp and replayed must store the
    ORIGINAL GitHub payload in releases.raw_json. The owner is recording
    metadata, not evidence, so it must not appear in the replayed raw_json."""
    td, conn = _open_store()
    root = Path(td.name)
    dir_r = root / "r"
    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))
    src.releases = [{"id": 900, "tag_name": "v9", "author": {"login": "alice"},
                     "body": "notes", "created_at": ts(1), "published_at": ts(2),
                     "html_url": "https://x/r"}]
    sync_repo(conn, src, REPO, jsonl_path=dir_r)
    original_raw = conn.execute(
        "SELECT raw_json FROM releases WHERE repo = ? AND id = 900", (REPO,)
    ).fetchone()[0]
    events = dir_r / "events.jsonl"
    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    try:
        sync_repo(replay_db, JsonlReplaySource(events), REPO)
        replayed_raw = replay_db.execute(
            "SELECT raw_json FROM releases WHERE repo = ? AND id = 900", (REPO,)
        ).fetchone()[0]
        assert replayed_raw == original_raw, (
            "replayed releases.raw_json must match the original (owner stripped)"
        )
        assert "owner" not in json.loads(replayed_raw), (
            "the owner stamp must not enter the replayed release payload"
        )
    finally:
        replay_db.close()
    conn.close()
    td.cleanup()


def _scenario_replay_wrong_repo_refused_without_expected_repo() -> None:
    """R25/SC-9: a single-owner recording replayed into a DIFFERENT repository is
    refused by sync_repo itself, even when the caller did not pass expected_repo:
    the recording's owning repository is bound to the actual sync target before
    any ingest."""
    td, conn = _open_store()
    root = Path(td.name)
    dir_w = root / "w"
    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))
    sync_repo(conn, src, REPO, jsonl_path=dir_w)
    events = dir_w / "events.jsonl"
    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    try:
        source = JsonlReplaySource(events)  # no expected_repo
        assert source.owner_repo == REPO, "the recording must expose its owner"
        refused = False
        try:
            sync_repo(replay_db, source, "other/repo")
        except ValueError:
            refused = True
        assert refused, "a wrong-repo replay must be refused without expected_repo"
        assert replay_db.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0, (
            "nothing may be ingested before the target check refuses"
        )
    finally:
        replay_db.close()
    conn.close()
    td.cleanup()


def _scenario_sidecar_settles_before_append() -> None:
    """R30/SC-4: an already-open writer must settle (or refuse) an unresolved
    tail UNDER the write lock before appending, so it cannot bury another
    writer's orphan behind its own records. Writer B opens and settles a clean
    sidecar; writer A then appends an orphaned bundle (flushed, never
    committed). B's next item settles that orphan under the lock before B
    appends, so the orphan is truncated rather than buried, and replay stays
    valid."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")

    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))

    # Writer B's open-time settlement records a baseline recording identity (the
    # first _sidecar_recording_identity call). Writer A then appends an orphaned
    # bundle (flushed, never committed), which B's next item-path settlement
    # (the second identity call) observes as a changed recording, forcing it to
    # settle the orphan under the lock before appending.
    real_ident = sync_mod._sidecar_recording_identity
    ident_calls = [0]

    def pident(jp):
        ident_calls[0] += 1
        if ident_calls[0] == 2:
            with events.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "resource": "item_bundle",
                    "payload": {"number": 99, "token": "orphanA",
                                "item": {"number": 99},
                                "owner": sync_mod._sidecar_owner(conn, REPO)},
                }) + "\n")
                fh.flush()
        return real_ident(jp)

    sync_mod._sidecar_recording_identity = pident
    try:
        sync_repo(conn, src, REPO, jsonl_path=shared)
    finally:
        sync_mod._sidecar_recording_identity = real_ident

    text = events.read_text(encoding="utf-8")
    assert '"orphanA"' not in text, (
        "writer B must settle A's orphan under the lock before appending"
    )
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1, (
        "B's own item must still be ingested"
    )
    conn.close()
    td.cleanup()


def _scenario_sidecar_cleanup_fault_preserves_original() -> None:
    """R31/SC-11: a fault raised while rolling back or persisting the recovery
    marker must not mask the original failure nor retain the sidecar lock. The
    original exception propagates and the next writer can acquire the lock."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    dir_x = root / "x"
    dir_x.mkdir(parents=True, exist_ok=True)
    events = dir_x / "events.jsonl"

    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))
    real_write = sync_mod._write_item_bundle
    real_trunc = sync_mod._truncate_jsonl_bundle

    def boom_write(*a, **k):
        # The original fault fires AFTER the offset capture, so the rollback
        # path runs with a real _bundle_offset and reaches the cleanup guard.
        raise RuntimeError("original bundle-write fault")

    def bad_trunc(*a, **k):
        # A non-OSError cleanup fault escapes the inner truncation handlers and
        # reaches the outer cleanup guard, the exact path R31/SC-11 covers.
        raise ValueError("truncate fault during cleanup")

    sync_mod._write_item_bundle = boom_write
    sync_mod._truncate_jsonl_bundle = bad_trunc
    raised = None
    try:
        try:
            sync_repo(conn, src, REPO, jsonl_path=dir_x)
        except BaseException as exc:
            raised = exc
    finally:
        sync_mod._write_item_bundle = real_write
        sync_mod._truncate_jsonl_bundle = real_trunc

    assert raised is not None, "the original fault must propagate"
    assert not isinstance(raised, ValueError), (
        f"cleanup fault masked the original failure: {raised!r}"
    )
    assert isinstance(raised, RuntimeError), (
        f"the original fault must propagate, not a cleanup error: {raised!r}"
    )
    # R31: the cleanup fault must be OBSERVABLE, not silently discarded — it is
    # recorded on the original exception as a note.
    notes = getattr(raised, "__notes__", ())
    assert any("sidecar cleanup fault" in n for n in notes), (
        f"cleanup fault must be observable on the original, notes={notes!r}"
    )
    # The lock must be free despite the cleanup fault.
    h = events.open("a", encoding="utf-8")
    with sync_mod._sidecar_write_lock(h):
        pass
    h.close()
    conn.close()
    td.cleanup()


def _scenario_outer_rollback_fault_preserves_original() -> None:
    """SC-11: the sync_repo-wide cleanup rollback must not replace the original
    error when the database itself keeps faulting on rollback. The original
    propagates and the rollback fault is recorded on it as a note."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    dir_x = root / "x"
    dir_x.mkdir(parents=True, exist_ok=True)

    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))
    real_write = sync_mod._write_item_bundle

    def boom_write(*a, **k):
        raise RuntimeError("original bundle-write fault")

    sync_mod._write_item_bundle = boom_write

    # A connection proxy whose rollback keeps faulting, so the sync_repo-wide
    # cleanup rollback also fails. sqlite3.Connection is immutable, so the
    # fault is injected through a delegating wrapper instead of monkeypatching.
    class FaultRollback:
        def __init__(self, real):
            self._real = real

        def __getattr__(self, name):
            return getattr(self._real, name)

        def rollback(self):
            raise sqlite3.OperationalError("rollback keeps faulting")

    proxy = FaultRollback(conn)
    raised = None
    try:
        try:
            sync_repo(proxy, src, REPO, jsonl_path=dir_x)
        except BaseException as exc:
            raised = exc
    finally:
        sync_mod._write_item_bundle = real_write

    assert raised is not None, "the original fault must propagate"
    assert isinstance(raised, RuntimeError), (
        f"the persistent rollback fault must not replace the original: {raised!r}"
    )
    notes = getattr(raised, "__notes__", ())
    assert any("rollback during cleanup also failed" in n for n in notes), (
        f"the rollback fault must be observable on the original, notes={notes!r}"
    )
    conn.close()
    td.cleanup()


def _scenario_gone_append_settles_orphan() -> None:
    """R30/SC-4: the deletion oracle's gone-bundle append settles another
    writer's unresolved tail UNDER the write lock before appending, so the
    deletion cannot bury (or be buried with) an orphan. Writer A leaves an
    orphaned item bundle after the open settlement; the gone append truncates
    it first, then records the deletion."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")

    src = DeletingResumeSource()
    _seed(src, 3)
    # Run 1 stores items 1-3 but is interrupted before the releases fetch, so
    # the attempt stays pending and run 2 is a genuine full RESUME (an
    # incremental run never derives deletions).
    src.fail_releases = True
    _expect_interrupted(conn, src)
    # Item 3 goes away upstream and the oracle reports it deleted.
    del src.issues[3]
    src.deletions[3] = "deleted"
    src.fail_releases = False
    real_check = src.check_deleted

    def check_with_orphan(numbers):
        # Writer A appends an orphaned bundle after B's open settlement and
        # before the deletion pass appends its gone bundle.
        with events.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "resource": "item_bundle",
                "payload": {"number": 99, "token": "orphanA",
                            "item": {"number": 99},
                            "owner": sync_mod._sidecar_owner(conn, REPO)},
            }) + "\n")
            fh.flush()
        return real_check(numbers)

    src.check_deleted = check_with_orphan
    sync_repo(conn, src, REPO, jsonl_path=shared)  # resume + derive deletion
    text = events.read_text(encoding="utf-8")
    assert '"orphanA"' not in text, (
        "the gone append must settle A's orphan under the lock before appending"
    )
    state = conn.execute(
        "SELECT state FROM items WHERE repo = ? AND number = 3", (REPO,)
    ).fetchone()
    assert state is not None and state[0] == "deleted", (
        f"item 3 must be derived deleted; got {state}"
    )
    conn.close()
    td.cleanup()


def _scenario_sidecar_settles_oversized_orphan() -> None:
    """R30/SC-4: settlement must find an unresolved bundle LARGER than any
    bounded scan window, not just one that fits a tail chunk. Writer A leaves an
    oversized orphaned bundle after B's open settlement; B's next item must
    settle (truncate) it rather than append behind it."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")

    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))

    # Writer B's open settlement records a baseline identity (first identity
    # probe). Writer A then appends an OVERSIZED orphaned bundle (a single JSON
    # line far beyond any 64 KiB window), observed as a changed recording by
    # B's next item-path settlement (the second identity probe).
    real_ident = sync_mod._sidecar_recording_identity
    ident_calls = [0]
    big_body = "x" * 200_000

    def pident(jp):
        ident_calls[0] += 1
        if ident_calls[0] == 2:
            with events.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "resource": "item_bundle",
                    "payload": {"number": 99, "token": "orphanBig",
                                "item": {"number": 99, "body": big_body},
                                "owner": sync_mod._sidecar_owner(conn, REPO)},
                }) + "\n")
                fh.flush()
        return real_ident(jp)

    sync_mod._sidecar_recording_identity = pident
    try:
        sync_repo(conn, src, REPO, jsonl_path=shared)
    finally:
        sync_mod._sidecar_recording_identity = real_ident

    text = events.read_text(encoding="utf-8")
    assert '"orphanBig"' not in text, (
        "settlement must find an oversized unresolved bundle, not just a tail chunk"
    )
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1, (
        "B's own item must still be ingested"
    )
    conn.close()
    td.cleanup()


def _scenario_sidecar_size_race_settles_concurrent_orphan() -> None:
    """SC-12/R32: the post-append size baseline must be sampled UNDER the lock,
    so a concurrent writer's orphan appended after this writer's item is not
    absorbed as 'already seen'. Writer A appends an orphan at B's first lock
    release; B's next item must settle it rather than append behind it."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")

    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))
    src.add_issue(issue(2, title="two", updated_at=ts(20)))

    real_lock = sync_mod._sidecar_write_lock
    releases = [0]

    class _Wrapped:
        def __init__(self, cm):
            self._cm = cm

        def __enter__(self):
            return self._cm.__enter__()

        def __exit__(self, *exc):
            result = self._cm.__exit__(*exc)
            releases[0] += 1
            if releases[0] == 2:
                # Writer A appends an orphan at B's first ITEM lock release
                # (after B committed item 1 and sampled its post-append baseline
                # under the lock). B's item 2 must settle it, not append behind it.
                with events.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "resource": "item_bundle",
                        "payload": {"number": 99, "token": "orphanA",
                                    "item": {"number": 99},
                                    "owner": sync_mod._sidecar_owner(conn, REPO)},
                    }) + "\n")
                    fh.flush()
            return result

    def patched_lock(handle):
        return _Wrapped(real_lock(handle))

    sync_mod._sidecar_write_lock = patched_lock
    try:
        sync_repo(conn, src, REPO, jsonl_path=shared)
    finally:
        sync_mod._sidecar_write_lock = real_lock

    text = events.read_text(encoding="utf-8")
    assert '"orphanA"' not in text, (
        "B must settle A's orphan appended at B's lock release, not append behind it"
    )
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 2, (
        "both of B's items must still be ingested"
    )
    conn.close()
    td.cleanup()


def _scenario_sidecar_marker_without_growth_refuses() -> None:
    """R33/SC-4: the unchanged-size fast path must still honor a sibling
    recovery marker. Writer A creates events.jsonl.recovery WITHOUT changing
    events.jsonl size; B's next item must refuse before appending, not skip
    settlement just because the recording size matches its baseline."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")

    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))

    # B's open settlement records the recording identity (the first identity
    # probe). Writer A then creates the sibling recovery marker WITHOUT
    # changing events.jsonl, so the identity shortcut alone would skip
    # settlement; the bounded helper must still honor the marker.
    real_ident = sync_mod._sidecar_recording_identity
    ident_calls = [0]

    def pident(jp):
        ident_calls[0] += 1
        if ident_calls[0] == 1:
            sync_mod._record_sidecar_recovery(jp, 0)
        return real_ident(jp)

    sync_mod._sidecar_recording_identity = pident
    raised = None
    try:
        sync_repo(conn, src, REPO, jsonl_path=shared)
    except BaseException as exc:
        raised = exc
    finally:
        sync_mod._sidecar_recording_identity = real_ident

    assert raised is not None, (
        "B must refuse before appending when a recovery marker exists, even "
        "though events.jsonl size is unchanged"
    )
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0, (
        "the refused item must not be ingested"
    )
    conn.close()
    td.cleanup()


def _scenario_deletion_settlement_cost_is_bounded() -> None:
    """R34/SC-12: a deletion-heavy run must not rescan the whole recording for
    every gone verdict. Total settlement bytes stay bounded as the number of
    oracle deletions doubles, because the deletion pass settles once under the
    lock instead of once per verdict."""
    from zaxbygraph import sync as sync_mod

    def run_deletions(n_gone: int) -> int:
        td, conn = _open_store()
        root = Path(td.name)
        shared = root / "s"
        src = DeletingResumeSource()
        _seed(src, n_gone + 2)
        # Interrupt before the releases fetch so the next run is a full RESUME
        # (an incremental run never derives deletions).
        src.fail_releases = True
        _expect_interrupted(conn, src)
        # The last n_gone items go away upstream and the oracle reports them.
        for i in range(2, n_gone + 2):
            del src.issues[i]
            src.deletions[i] = "deleted"
        src.fail_releases = False
        scanned = [0]
        real_full = sync_mod._settle_sidecar

        def wrap_full(c, jp, r):
            try:
                scanned[0] += (jp / "events.jsonl").stat().st_size
            except OSError:
                pass
            return real_full(c, jp, r)

        sync_mod._settle_sidecar = wrap_full
        try:
            sync_repo(conn, src, REPO, jsonl_path=shared)
        finally:
            sync_mod._settle_sidecar = real_full
        deleted = conn.execute(
            "SELECT COUNT(*) FROM items WHERE state='deleted'"
        ).fetchone()[0]
        conn.close()
        td.cleanup()
        assert deleted == n_gone, f"expected {n_gone} deletions, got {deleted}"
        return scanned[0]

    small = run_deletions(40)
    large = run_deletions(80)
    # One settlement per run (open + the deletion pass), independent of the
    # number of deletions. Quadratic per-verdict settlement would ~quadruple it.
    assert large <= 3 * small + 4096, (
        f"deletion settlement grew super-linearly: 40={small}, 80={large}"
    )


def _scenario_targeted_gone_settlement_cost_is_bounded() -> None:
    """R34/SC-12: a targeted batch of exact-number 404s must not rescan the
    whole recording per item. Settlement bytes stay bounded as the batch
    doubles, because each gone append settles only when the recording grew."""
    from zaxbygraph import sync as sync_mod

    class GoneSource(RecordingDetailSource):
        def get_issues(self, numbers):
            return {int(n): (None, 404) for n in numbers}

        def probe_repository(self) -> bool:
            return True

    def run_batch(n: int) -> int:
        td, conn = _open_store()
        root = Path(td.name)
        shared = root / "s"
        src = RecordingDetailSource()
        _seed(src, n)
        sync_repo(conn, src, REPO, jsonl_path=shared)  # store n items
        # A fresh writer has not settled this sidecar yet: clear the per-directory
        # cache so the first gone append does a full settle, then the rest skip.
        sync_mod._SIDECAR_SETTLED.clear()
        gone = GoneSource()
        scanned = [0]
        real_full = sync_mod._settle_sidecar

        def wrap_full(c, jp, r):
            try:
                scanned[0] += (jp / "events.jsonl").stat().st_size
            except OSError:
                pass
            return real_full(c, jp, r)

        sync_mod._settle_sidecar = wrap_full
        try:
            sync_repo(conn, gone, REPO, numbers=list(range(1, n + 1)),
                      jsonl_path=shared)
        finally:
            sync_mod._settle_sidecar = real_full
        deleted = conn.execute(
            "SELECT COUNT(*) FROM items WHERE state='deleted'"
        ).fetchone()[0]
        conn.close()
        td.cleanup()
        assert deleted == n, f"expected {n} deletions, got {deleted}"
        return scanned[0]

    small = run_batch(40)
    large = run_batch(80)
    # One full settle for the batch (the first gone append), independent of the
    # batch size. Per-item full scans would ~quadruple it.
    assert large <= 3 * small + 4096, (
        f"targeted-gone settlement grew super-linearly: 40={small}, 80={large}"
    )


def _scenario_sidecar_same_size_rewrite_settles_orphan() -> None:
    """R35: the settled cache must be bound to recording IDENTITY (size, mtime,
    inode), not just byte length. A same-size rewrite that swaps in an
    unresolved orphan bundle must not be skipped as 'already settled'; the next
    item must settle it rather than append behind it."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")

    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))
    src.add_issue(issue(2, title="two", updated_at=ts(20)))

    # Run 1 stores item 1 and populates the settled cache for this directory.
    sync_repo(conn, src, REPO, jsonl_path=shared, numbers=[1])
    size_after_1 = events.stat().st_size

    # Writer A swaps events.jsonl for a SAME-SIZE file holding an unresolved
    # orphan bundle (no commit ack). No handle is open now, so the replace
    # changes inode AND mtime while the byte length is unchanged. Equal size
    # alone must not authorize skipping settlement.
    owner = sync_mod._sidecar_owner(conn, REPO)
    orphan = json.dumps({
        "resource": "item_bundle",
        "payload": {"number": 99, "token": "orphanR35",
                    "item": {"number": 99}, "owner": owner},
    })
    pad = size_after_1 - len(orphan) - 1
    assert pad >= 0, "fixture must leave room for the orphan line"
    staged = shared / "events.jsonl.staged"
    # Binary write: no newline translation, so the byte length is exact.
    staged.write_bytes((orphan + " " * pad + "\n").encode("utf-8"))
    os.replace(staged, events)
    assert events.stat().st_size == size_after_1, "rewrite must be same-size"

    # The next bounded settlement — the exact cache-check path — must see the
    # changed recording identity and settle the orphan, not skip it.
    sync_mod._settle_sidecar_bounded(conn, shared, REPO)

    text = events.read_text(encoding="utf-8")
    assert '"orphanR35"' not in text, (
        "a same-size rewrite must not be skipped as already settled"
    )
    conn.close()
    td.cleanup()


def _scenario_sidecar_replaced_under_open_handle_refused() -> None:
    """R36/SC-4/R37: the file verified under the lock must be the file that
    receives the bundle and acknowledgement. If events.jsonl is replaced or
    unlinked while a writer holds its append handle, the path-based settlement
    and the handle can point at different recordings; every settle-by-path
    writer must refuse before commit rather than commit to a recording no longer
    at the path. The replacement here is CLEAN (a valid owner-tagged bundle
    settlement would accept), so settlement cannot reject it independently —
    only the handle/path check can catch the divergence (SC-14)."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")
    other = shared / "other.jsonl"
    other.write_text("", encoding="utf-8")

    # Unit: the identity check must distinguish a handle over one recording from
    # a path naming another, agree when they are the same recording, and refuse
    # a REAL handle whose path has no stat-able events.jsonl (R37 fail-closed).
    h_other = other.open("a", encoding="utf-8")
    h_events = events.open("a", encoding="utf-8")
    empty_dir = root / "empty"
    empty_dir.mkdir()  # a sidecar directory with NO events.jsonl
    try:
        assert not sync_mod._sidecar_handle_matches_path(h_other, shared), (
            "a handle over other.jsonl must not match a path naming events.jsonl"
        )
        assert sync_mod._sidecar_handle_matches_path(h_events, shared), (
            "a handle over events.jsonl must match a path naming events.jsonl"
        )
        assert not sync_mod._sidecar_handle_matches_path(h_events, empty_dir), (
            "a real handle whose path cannot be stat'd must not match (R37)"
        )
    finally:
        h_other.close()
        h_events.close()

    # Direct: the bounded helper must refuse a divergent append handle even when
    # called outside sync_repo. This proves the guard is load-bearing on EVERY
    # path that routes through it (item, torn retry, gone helper, deletion pass)
    # on every platform, independent of whether the filesystem lets us replace an
    # open file (SC-14).
    h_div = other.open("a", encoding="utf-8")
    try:
        raised_direct = None
        try:
            sync_mod._settle_sidecar_bounded(conn, shared, REPO, handle=h_div)
        except ValueError as exc:
            raised_direct = exc
        assert raised_direct is not None, (
            "the bounded helper must refuse a divergent append handle"
        )
    finally:
        h_div.close()

    # End-to-end: replace events.jsonl while the append handle is open, then let
    # the next item commit. The item must be refused, OR committed AND its bundle
    # present in the sidecar the path names. A clean replacement means settlement
    # would accept it, so a pass-without-refusal without the bundle visible proves
    # the handle check never ran (SC-14).
    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))
    owner = sync_mod._sidecar_owner(conn, REPO)
    clean = json.dumps({
        "resource": "item_bundle",
        "payload": {"number": 99, "token": "cleanR36",
                    "item": {"number": 99}, "owner": owner},
    }).encode("utf-8") + b"\n"
    real_bounded = sync_mod._settle_sidecar_bounded
    swapped = [False]

    def pbounded(c, jp, r, handle=None):
        if not swapped[0]:
            swapped[0] = True
            staged = jp / "events.jsonl.staged"
            staged.write_bytes(clean)
            try:
                os.replace(staged, jp / "events.jsonl")
            except OSError:
                # Windows blocks replacing an open file; move the open file aside
                # and create a fresh recording at the path so the handle and the
                # path still diverge. If even that fails, the unit checks above
                # still prove the identity divergence is detected.
                try:
                    os.rename(jp / "events.jsonl", jp / "events.jsonl.old")
                    (jp / "events.jsonl").write_bytes(clean)
                except OSError:
                    pass
        return real_bounded(c, jp, r, handle=handle)

    sync_mod._settle_sidecar_bounded = pbounded
    raised = None
    try:
        sync_repo(conn, src, REPO, jsonl_path=shared)
    except BaseException as exc:
        raised = exc
    finally:
        sync_mod._settle_sidecar_bounded = real_bounded

    text = events.read_text(encoding="utf-8")
    item1_committed = conn.execute(
        "SELECT COUNT(*) FROM items WHERE repo = ? AND number = 1", (REPO,)
    ).fetchone()[0] == 1
    if raised is not None:
        # Refusal branch: the item AND its watermark must NOT have committed
        # (SC-14 — a commit followed by a late error is not a refusal).
        assert not item1_committed, "a refused item must not be committed"
        wm_row = conn.execute(
            "SELECT issues_since FROM sync_state WHERE repo = ?", (REPO,)
        ).fetchone()
        assert wm_row is None or wm_row[0] is None, (
            "a refused item must not bump the watermark"
        )
    else:
        # Success branch: the item's bundle AND its acknowledgement must be in
        # the active recording the path names (SC-14).
        assert item1_committed, "the item must be committed"
        assert '"number": 1' in text, (
            "the item bundle must be visible in the sidecar the path names"
        )
        assert '"resource": "item_bundle_commit"' in text, (
            "the item acknowledgement must be visible in the sidecar the path "
            "names"
        )
    conn.close()
    td.cleanup()


def _scenario_release_replaced_under_open_handle_refused() -> None:
    """R36/SC-4: the release path must verify the recording BEFORE committing
    the release and finish state. If events.jsonl is replaced during the release
    fetch, the run must either refuse before changing releases/finish stamps, or
    commit with the release records present in the active recording — never
    commit release state that the visible sidecar lacks (SC-14)."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")
    other = shared / "other.jsonl"
    other.write_text("", encoding="utf-8")

    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))
    src.releases = [{"id": 900, "tag_name": "v9", "author": {"login": "alice"},
                     "body": "notes", "created_at": ts(1), "published_at": ts(2),
                     "html_url": "https://x/r"}]

    # Platform-independent: the shared release-binding guard must refuse a
    # divergent append handle even outside sync_repo, proving the guard is
    # load-bearing on every platform (SC-14), independent of whether the
    # filesystem lets us replace an open file.
    h_div = other.open("a", encoding="utf-8")
    try:
        raised_req = None
        try:
            sync_mod._require_sidecar_handle_matches(h_div, shared)
        except ValueError as exc:
            raised_req = exc
        assert raised_req is not None, (
            "the release binding guard must refuse a divergent append handle"
        )
    finally:
        h_div.close()

    # Replace the recording with a CLEAN file (settlement would accept) during
    # the release fetch, so only the handle/path check can catch the divergence.
    owner = sync_mod._sidecar_owner(conn, REPO)
    clean = json.dumps({
        "resource": "item_bundle",
        "payload": {"number": 99, "token": "cleanRel",
                    "item": {"number": 99}, "owner": owner},
    }).encode("utf-8") + b"\n"
    real_list = src.list_releases
    swapped = [False]

    def list_with_swap():
        if not swapped[0]:
            swapped[0] = True
            staged = shared / "events.jsonl.staged"
            staged.write_bytes(clean)
            try:
                os.replace(staged, events)
            except OSError:
                # Windows blocks replacing an open file; move the open file aside
                # and create a fresh recording at the path so the handle and the
                # path still diverge. If even that fails, the helper unit checks
                # in the item scenario still prove the divergence is detected.
                try:
                    os.rename(events, shared / "events.jsonl.old")
                    events.write_bytes(clean)
                except OSError:
                    pass
        return real_list()

    src.list_releases = list_with_swap
    raised = None
    try:
        sync_repo(conn, src, REPO, jsonl_path=shared)
    except BaseException as exc:
        raised = exc

    text = events.read_text(encoding="utf-8")
    rel_committed = conn.execute(
        "SELECT COUNT(*) FROM releases WHERE repo = ? AND id = 900", (REPO,)
    ).fetchone()[0] == 1
    if raised is not None:
        # Refusal branch: release and finish state must NOT have committed.
        assert not rel_committed, (
            "a refused release run must not commit releases"
        )
        fin = conn.execute(
            "SELECT last_full_sync_at FROM sync_state WHERE repo = ?", (REPO,)
        ).fetchone()
        assert fin is None or fin[0] is None, (
            "a refused release run must not stamp the finish"
        )
    else:
        # Success branch: the release records must be in the active recording
        # the path names (SC-14).
        assert rel_committed, "the release must be committed"
        assert '"resource": "release_bundle"' in text, (
            "the release snapshot must be visible in the sidecar the path names"
        )
        assert '"resource": "release_bundle_commit"' in text, (
            "the release acknowledgement must be visible in the sidecar the "
            "path names"
        )
    conn.close()
    td.cleanup()


def _scenario_release_settlement_refusal_leaves_state_uncommitted() -> None:
    """R36/SC-4: another writer leaves an unresolved FOREIGN bundle in the
    recording (same file identity, no replacement) after this run's last item.
    The release run's handle check passes, but settlement refuses before
    recording any release, so the release and finish transaction must NOT commit
    — publication is gated on settlement, not just on the handle binding."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")

    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))
    src.releases = [{"id": 900, "tag_name": "v9", "author": {"login": "alice"},
                     "body": "notes", "created_at": ts(1), "published_at": ts(2),
                     "html_url": "https://x/r"}]

    # Another writer flushes a FOREIGN-owned bundle (no commit ack) during the
    # release fetch, leaving the file identity unchanged. Settlement must refuse
    # it before any release is recorded.
    real_list = src.list_releases
    injected = [False]

    def list_with_foreign():
        if not injected[0]:
            injected[0] = True
            with events.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "resource": "item_bundle",
                    "payload": {"number": 98, "token": "foreignX",
                                "item": {"number": 98},
                                "owner": "foreignrepo\x1fdeadbeef"},
                }) + "\n")
                fh.flush()
        return real_list()

    src.list_releases = list_with_foreign
    raised = None
    try:
        sync_repo(conn, src, REPO, jsonl_path=shared)
    except BaseException as exc:
        raised = exc

    assert raised is not None, (
        "an unresolved foreign tail must refuse the release run"
    )
    rel_committed = conn.execute(
        "SELECT COUNT(*) FROM releases WHERE repo = ? AND id = 900", (REPO,)
    ).fetchone()[0]
    assert rel_committed == 0, "a refused release run must not commit releases"
    fin = conn.execute(
        "SELECT last_full_sync_at FROM sync_state WHERE repo = ?", (REPO,)
    ).fetchone()
    assert fin is None or fin[0] is None, (
        "a refused release run must not stamp the finish"
    )
    conn.close()
    td.cleanup()


def _scenario_release_transaction_failure_excludes_uncommitted_snapshot() -> None:
    """R38: a release snapshot is commit-bound. If the release transaction fails
    AFTER the snapshot was flushed, the snapshot must NOT be replayable — replay
    excludes it because its commit token was never acknowledged, and the source
    database keeps its old state."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")

    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))
    src.releases = [{"id": 900, "tag_name": "v9", "author": {"login": "alice"},
                     "body": "notes", "created_at": ts(1), "published_at": ts(2),
                     "html_url": "https://x/r"}]

    # Fail the release transaction AFTER the snapshot was flushed: patch
    # replace_releases so the transaction rolls back while the sidecar keeps the
    # unacknowledged release_bundle.
    real_replace = sync_mod.replace_releases

    def boom_replace(*a, **k):
        raise RuntimeError("release transaction fault")

    sync_mod.replace_releases = boom_replace
    raised = None
    try:
        sync_repo(conn, src, REPO, jsonl_path=shared)
    except BaseException as exc:
        raised = exc
    finally:
        sync_mod.replace_releases = real_replace

    assert raised is not None, "the release transaction fault must propagate"
    text = events.read_text(encoding="utf-8")
    assert '"resource": "release_bundle"' not in text, (
        "a failed release transaction must truncate its orphaned bundle"
    )
    assert '"resource": "release_bundle_commit"' not in text, (
        "a rolled-back snapshot must not be acknowledged"
    )
    rel = conn.execute(
        "SELECT COUNT(*) FROM releases WHERE repo = ? AND id = 900", (REPO,)
    ).fetchone()[0]
    assert rel == 0, "a rolled-back release transaction must not commit releases"
    fin = conn.execute(
        "SELECT last_full_sync_at FROM sync_state WHERE repo = ?", (REPO,)
    ).fetchone()
    assert fin is None or fin[0] is None, (
        "a rolled-back release transaction must not stamp the finish"
    )
    conn.close()

    # Replay accepts the file after rollback removed the uncommitted snapshot.
    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    raised = None
    try:
        try:
            sync_repo(replay_db, JsonlReplaySource(events), REPO)
        except ValueError as exc:
            raised = exc
        assert raised is None, f"replay should accept the cleaned sidecar: {raised!r}"
    finally:
        replay_db.close()
    td.cleanup()


def _scenario_two_writer_release_ordering_matches_commit_order() -> None:
    """R39: release publication and commit are serialized by the sidecar write
    lock, so two writers sharing one recording cannot publish in one order and
    commit in another. Writer A is held inside its release transaction while
    writer B runs; the lock makes B wait, so A's snapshot is acknowledged before
    B settles and B never sees A's tail as an unresolved foreign bundle. Replay's
    release snapshot matches the final committed database snapshot."""
    from zaxbygraph import sync as sync_mod

    td, conn_a = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")

    def rel(rid, tag):
        return {"id": rid, "tag_name": tag, "author": {"login": "alice"},
                "body": "n", "created_at": ts(1), "published_at": ts(2),
                "html_url": "https://x/r"}

    src_a = FakeGitHubSource()
    src_a.add_issue(issue(1, title="a", updated_at=ts(10)))
    src_a.releases = [rel(900, "v9")]
    src_b = FakeGitHubSource()
    src_b.add_issue(issue(2, title="b", updated_at=ts(11)))
    src_b.releases = [rel(901, "v10")]

    # Force the interleaving deterministically. Writer A's release transaction
    # is held open while writer B runs. In the serialized design A holds the
    # sidecar lock across its commit, so B is blocked until A commits and
    # acknowledges; A's wait for B times out and A commits first, then B. In an
    # unsynchronized design A releases the lock after publishing, so B publishes
    # AND commits while A is held, then A commits last — the database ends with
    # A's snapshot while the sidecar's last snapshot is B's, and replay
    # disagrees with the database.
    b_committed = threading.Event()
    real_replace = sync_mod.replace_releases
    b_exc: list[BaseException] = []
    conn_b_holder: list = []
    tb_holder: list = []

    def run_b():
        # Create the connection INSIDE this thread: sqlite3 connections are
        # thread-affine by default.
        cb = connect(root / "b.db")
        init_schema(cb)
        conn_b_holder.append(cb)
        try:
            sync_repo(cb, src_b, REPO, jsonl_path=shared)
            b_committed.set()
        except BaseException as exc:  # noqa: BLE001 - captured for the assert
            b_exc.append(exc)
        finally:
            cb.close()

    def hold_replace(conn_arg, *rest, **kw):
        if conn_arg is conn_a:
            # Writer A is held inside its release transaction. Start writer B so
            # it runs against the shared recording, then wait for B to commit (or
            # time out): in the serialized design B is blocked on the lock A
            # holds, so the wait times out and A commits first.
            tb = threading.Thread(target=run_b)
            tb_holder.append(tb)
            tb.start()
            b_committed.wait(3)
        return real_replace(conn_arg, *rest, **kw)

    sync_mod.replace_releases = hold_replace
    # Writer A runs in the MAIN thread (conn_a is main-thread affine); its
    # transaction hook starts writer B.
    sync_repo(conn_a, src_a, REPO, jsonl_path=shared)
    sync_mod.replace_releases = real_replace
    tb = tb_holder[0]
    tb.join(20)

    assert not tb.is_alive(), "writer B must finish"
    assert not b_exc, f"writer B must not see A's tail as foreign: {b_exc!r}"
    # Re-open B's database in the MAIN thread for the assertions: B's connection
    # is thread-affine to writer B's thread and is closed there.
    conn_b = connect(root / "b.db")

    # The sidecar carries both snapshots, acknowledged, in commit order (A then
    # B); the final database is B's, and replay reproduces exactly that.
    text = events.read_text(encoding="utf-8")
    assert text.index('"id": 900') < text.index('"id": 901'), (
        "snapshots must appear in commit order"
    )
    assert text.count('"resource": "release_bundle_commit"') == 2, (
        "both snapshots must be acknowledged"
    )
    b_rels = {r[0] for r in conn_b.execute(
        "SELECT id FROM releases WHERE repo = ?", (REPO,))}
    assert b_rels == {901}, "the last writer's database holds its own snapshot"

    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    try:
        sync_repo(replay_db, JsonlReplaySource(events), REPO)
        replayed = {r[0] for r in replay_db.execute(
            "SELECT id FROM releases WHERE repo = ?", (REPO,))}
        assert replayed == b_rels, (
            "replay's release snapshot must match the final committed database"
        )
    finally:
        replay_db.close()
    conn_a.close()
    conn_b.close()
    td.cleanup()


def _scenario_empty_release_snapshot_replays_empty() -> None:
    """R40/SC-15: an empty committed release snapshot is a deletion, not a
    no-op. After a nonempty snapshot followed by a committed empty snapshot, the
    database and replay must both have zero releases."""
    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")

    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))
    src.releases = [{"id": 900, "tag_name": "v9", "author": {"login": "alice"},
                     "body": "notes", "created_at": ts(1), "published_at": ts(2),
                     "html_url": "https://x/r"}]
    sync_repo(conn, src, REPO, jsonl_path=shared)
    assert conn.execute(
        "SELECT COUNT(*) FROM releases WHERE repo = ? AND id = 900", (REPO,)
    ).fetchone()[0] == 1, "the nonempty snapshot must commit"

    # An ordinary sync whose source now returns NO releases commits an empty
    # replacement: the database must drop release 900.
    src.releases = []
    sync_repo(conn, src, REPO, jsonl_path=shared)
    assert conn.execute(
        "SELECT COUNT(*) FROM releases WHERE repo = ?", (REPO,)
    ).fetchone()[0] == 0, "a committed empty snapshot must clear releases"

    # Replay must reproduce the empty set, not resurrect release 900.
    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    try:
        sync_repo(replay_db, JsonlReplaySource(events), REPO)
        replayed = replay_db.execute(
            "SELECT COUNT(*) FROM releases WHERE repo = ?", (REPO,)
        ).fetchone()[0]
        assert replayed == 0, (
            "replay must reproduce a committed empty release snapshot"
        )
    finally:
        replay_db.close()
    conn.close()
    td.cleanup()


def _scenario_empty_snapshot_lost_ack_refuses_until_settled() -> None:
    """SC-15: a committed empty release snapshot whose acknowledgement is lost
    must not be replayed as a stale set. The writer commits before it emits the
    release_bundle_commit; a stop in that window leaves the source at zero
    releases with an unacknowledged snapshot. Replay cannot tell that from a
    rollback, so it must REFUSE the unresolved recording before settlement, and
    return zero releases after settlement re-acknowledges the committed tail."""
    from zaxbygraph import sync as sync_mod

    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    events.write_text("", encoding="utf-8")

    src = FakeGitHubSource()
    src.add_issue(issue(1, title="one", updated_at=ts(10)))
    src.releases = [{"id": 900, "tag_name": "v9", "author": {"login": "alice"},
                     "body": "notes", "created_at": ts(1), "published_at": ts(2),
                     "html_url": "https://x/r"}]
    sync_repo(conn, src, REPO, jsonl_path=shared)
    assert conn.execute(
        "SELECT COUNT(*) FROM releases WHERE repo = ? AND id = 900", (REPO,)
    ).fetchone()[0] == 1, "the nonempty snapshot must commit"

    # Commit an EMPTY replacement but LOSE its acknowledgement: drop the
    # release_bundle_commit append so the writer stops between conn.commit()
    # and the acknowledgement.
    src.releases = []
    real_write = sync_mod._write_jsonl

    def drop_ack(handle, resource, payload):
        if resource == "release_bundle_commit":
            return
        return real_write(handle, resource, payload)

    sync_mod._write_jsonl = drop_ack
    try:
        sync_repo(conn, src, REPO, jsonl_path=shared)
    finally:
        sync_mod._write_jsonl = real_write

    assert conn.execute(
        "SELECT COUNT(*) FROM releases WHERE repo = ?", (REPO,)
    ).fetchone()[0] == 0, "the committed empty snapshot must clear releases"
    text = events.read_text(encoding="utf-8")
    assert text.count('"resource": "release_bundle_commit"') == 1, (
        "only the FIRST snapshot is acknowledged; the empty one lost its ack"
    )

    # Before settlement, replay must REFUSE the unresolved recording.
    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    raised = None
    try:
        try:
            sync_repo(replay_db, JsonlReplaySource(events), REPO)
        except ValueError as exc:
            raised = exc
        assert raised is not None, (
            "replay must refuse a recording whose empty snapshot committed but "
            "was never acknowledged"
        )
        assert "unacknowledged release_bundle" in str(raised), (
            f"the refusal must name the unresolved snapshot: {raised!r}"
        )
    finally:
        replay_db.close()

    # Settlement re-acknowledges the committed tail.
    sync_mod._settle_sidecar(conn, shared, REPO)
    text = events.read_text(encoding="utf-8")
    assert text.count('"resource": "release_bundle_commit"') == 2, (
        "settlement must re-acknowledge the committed empty snapshot"
    )

    # After settlement, replay reproduces the empty set.
    replay_db = connect(root / "replay.db2")
    init_schema(replay_db)
    try:
        sync_repo(replay_db, JsonlReplaySource(events), REPO)
        replayed = replay_db.execute(
            "SELECT COUNT(*) FROM releases WHERE repo = ?", (REPO,)
        ).fetchone()[0]
        assert replayed == 0, (
            "after settlement replay must reproduce the committed empty set"
        )
    finally:
        replay_db.close()
    conn.close()
    td.cleanup()


def _scenario_mixed_legacy_new_release_order_preserved() -> None:
    """R41: legacy release records and new-format snapshots share one file order.
    A legacy record that follows an acknowledged snapshot must not be silently
    discarded; replay applies events chronologically."""
    td, conn = _open_store()
    root = Path(td.name)
    shared = root / "shared"
    shared.mkdir()
    events = shared / "events.jsonl"
    owner = f"{REPO}\x1fdeadbeef"

    def rel(rid, tag):
        return {"id": rid, "tag_name": tag, "author": {"login": "alice"},
                "body": "n", "created_at": ts(1), "published_at": ts(2),
                "html_url": "https://x/r"}

    # An acknowledged new-format snapshot (release 900) FOLLOWED by a legacy
    # release record (release 901).
    lines = [
        json.dumps({"resource": "release_bundle",
                    "payload": {"token": "tR41", "owner": owner,
                                "releases": [rel(900, "v9")]}}),
        json.dumps({"resource": "release_bundle_commit",
                    "payload": {"token": "tR41"}}),
        json.dumps({"resource": "release", "payload": {**rel(901, "v10"),
                                                        "owner": owner}}),
    ]
    events.write_text("\n".join(lines) + "\n", encoding="utf-8")
    conn.close()

    replay_db = connect(root / "replay.db")
    init_schema(replay_db)
    try:
        sync_repo(replay_db, JsonlReplaySource(events), REPO)
        replayed = {r[0] for r in replay_db.execute(
            "SELECT id FROM releases WHERE repo = ?", (REPO,))}
        assert replayed == {900, 901}, (
            "a legacy record after a snapshot must be applied in file order, "
            f"not discarded: got {replayed}"
        )
    finally:
        replay_db.close()
    td.cleanup()


def _scenario_mixed_live_gone_settlement_cost_is_bounded() -> None:
    """SC-12: a mixed live/gone targeted run must not rescan the recording per
    item. The gone path's acknowledgement updates the SAME validated state the
    next live append reads, so settlement bytes stay bounded as the batch
    doubles instead of ~quadrupling."""
    from zaxbygraph import sync as sync_mod

    class MixedSource(RecordingDetailSource):
        def __init__(self, seed_src):
            super().__init__()
            self._seed_src = seed_src

        def get_issues(self, numbers):
            out = {}
            for n in numbers:
                n = int(n)
                if n % 2 == 0:
                    out[n] = (None, 404)  # gone: marked deleted
                else:
                    out[n] = (self._seed_src.issues[n], 200)  # live: re-ingest
            return out

        def probe_repository(self) -> bool:
            return True

    def run_batch(n: int) -> int:
        td, conn = _open_store()
        root = Path(td.name)
        shared = root / "s"
        src = RecordingDetailSource()
        _seed(src, n)
        sync_repo(conn, src, REPO, jsonl_path=shared)  # store n items
        # A fresh writer has not settled this sidecar yet: clear the per-directory
        # cache so the first append does a full settle, then the rest skip.
        sync_mod._SIDECAR_SETTLED.clear()
        mixed = MixedSource(src)
        scanned = [0]
        real_full = sync_mod._settle_sidecar

        def wrap_full(c, jp, r):
            try:
                scanned[0] += (jp / "events.jsonl").stat().st_size
            except OSError:
                pass
            return real_full(c, jp, r)

        sync_mod._settle_sidecar = wrap_full
        try:
            sync_repo(conn, mixed, REPO, numbers=list(range(1, n + 1)),
                      jsonl_path=shared)
        finally:
            sync_mod._settle_sidecar = real_full
        conn.close()
        td.cleanup()
        return scanned[0]

    small = run_batch(40)
    large = run_batch(80)
    # Bounded: one settle per phase, independent of batch size. Per-item scans
    # (or a gone ack that the next live item does not see) would ~quadruple it.
    assert large <= 3 * small + 4096, (
        f"mixed live/gone settlement grew super-linearly: 40={small}, 80={large}"
    )


def _scenario_settlement_cost_is_linear() -> None:
    """SC-12: per-item sidecar settlement must not rescan the whole recording
    for every item. Total settlement work over a recorded full sync grows
    roughly in proportion to the items written, not quadratically."""
    from zaxbygraph import sync as sync_mod

    def run_sync(n_items: int) -> int:
        td, conn = _open_store()
        root = Path(td.name)
        shared = root / "s"
        src = FakeGitHubSource()
        for i in range(1, n_items + 1):
            src.add_issue(issue(i, title=f"t{i}", updated_at=ts(1000 + i)))
        scanned = [0]
        real_full = sync_mod._settle_sidecar

        def wrap_full(c, jp, r):
            try:
                scanned[0] += (jp / "events.jsonl").stat().st_size
            except OSError:
                pass
            return real_full(c, jp, r)

        sync_mod._settle_sidecar = wrap_full
        try:
            sync_repo(conn, src, REPO, jsonl_path=shared)
        finally:
            sync_mod._settle_sidecar = real_full
        stored = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        conn.close()
        td.cleanup()
        assert stored == n_items, f"sync must store all {n_items} items, got {stored}"
        return scanned[0]

    small = run_sync(40)
    large = run_sync(80)
    # Linear growth: doubling the items at most ~doubles the settlement work
    # (allow a small constant for the open-time scan). Quadratic growth would
    # ~quadruple it.
    assert large <= 3 * small + 4096, (
        f"settlement cost grew super-linearly: 40 items={small}, 80 items={large}"
    )


def _scenario_bulk_omitted_payload_drop_consumed() -> None:
    """R24: a bulk fetch can report a dropped section while OMITTING the payload
    entirely. The per-occurrence drop snapshot must still be consumed (and the
    memo kept incomplete) even though the bulk payload is absent, instead of
    falling through to the shared map that a later fetch has reset."""
    from fixtures_bulk import PageShapedBulkSource

    class OmitDupSource(PageShapedBulkSource):
        def __init__(self):
            super().__init__()
            self.fail_releases = True

        def list_releases(self):
            if self.fail_releases:
                raise GitHubError("transient releases failure", status=500)
            return super().list_releases()

        def list_issues(self, since):
            yield [deepcopy(self.issues[2]), deepcopy(self.issues[2]),
                   deepcopy(self.issues[1])]

        def fetch_children(self, items):
            out = super().fetch_children(items)
            nums = {int(r["number"]) for r in items}
            if 2 in nums:
                # Report a drop but OMIT the payload entirely.
                for raw in items:
                    out.pop(int(raw["number"]), None)
                self.last_fetch_drops = {2: [("timelineItems", "FIELD_ERROR", "x")]}
            else:
                # The singleton's fetch succeeds and RESETS the shared map.
                self.last_fetch_drops = {}
            return out

    td, conn = _open_store()
    try:
        src = OmitDupSource()
        src.add_issue(issue(1, title="one", updated_at=ts(10)))
        src.add_issue(issue(2, title="two", updated_at=ts(10)))
        _expect_interrupted(conn, src)
        row = conn.execute(
            "SELECT details_complete FROM sync_attempt_items"
            " WHERE repo = ? AND number = 2",
            (REPO,),
        ).fetchone()
        assert row is not None and row[0] == 0, (
            f"an omitted-payload drop must keep its memo incomplete, got {row}"
        )
    finally:
        conn.close()
        td.cleanup()


def _scenario_sidecar_meta_never_exports() -> None:
    """FB-009: sidecar_* meta rows never leave the store.

    A committed sidecar token is recorded in meta under a sidecar_ key that
    embeds the local sidecar directory path. Corpus exports (write_corpus
    manifest) and published snapshot backups (_staged_backup) must omit
    them, so neither a published corpus nor a snapshot carries local paths.
    """
    import io

    from zaxbygraph import export as export_mod
    from zaxbygraph import snapshot as snapshot_mod

    td, conn = _open_store()
    root = Path(td.name)
    events = root / "events"
    events.mkdir()
    try:
        src = FakeGitHubSource()
        src.add_issue(issue(1, title="exported", updated_at=ts(10)))
        sync_repo(conn, src, REPO, jsonl_path=events)
        rows = conn.execute(
            "SELECT key FROM meta WHERE key LIKE 'sidecar_%'"
        ).fetchall()
        assert rows, "the sidecar commit token must be recorded in meta"
        # Corpus export: the manifest meta must omit every sidecar_ key.
        buf = io.BytesIO()
        manifest = export_mod.write_corpus(
            conn, REPO, buf, None, frozenset(), False,
            str(root / "history.db"),
        )
        exported_meta = manifest.get("meta") or {}
        assert not any(
            key.startswith("sidecar_") for key in exported_meta
        ), f"corpus export leaked sidecar meta: {sorted(exported_meta)}"
        # Snapshot backup: the staged copy must carry no sidecar_ rows.
        staged = root / "staged.db"
        snapshot_mod._staged_backup(conn, staged)
        staged_conn = connect(staged)
        try:
            leaked = staged_conn.execute(
                "SELECT key FROM meta WHERE key LIKE 'sidecar_%'"
            ).fetchall()
            assert not leaked, f"snapshot backup leaked sidecar meta: {leaked}"
        finally:
            staged_conn.close()
    finally:
        conn.close()
        # _staged_backup's `with sqlite3.connect(...)` commits but never
        # closes its destination handle; drop the last reference so Windows
        # can delete staged.db during cleanup.
        import gc
        gc.collect()
        td.cleanup()


def test_skips_completed() -> None:
    """AC1: a full sync restart after an interruption must not fetch the
    details of items that the same attempt completed. RED at base, GREEN
    after the fix."""
    origin = Path(zaxbygraph.__file__).resolve()
    tree_src = (_REPO_ROOT / "src").resolve()
    assert origin.is_relative_to(tree_src), (
        f"zaxbygraph imported from {origin}, not the tree under test {tree_src}"
    )
    _scenario_resume_skips_completed()
    _scenario_updated_at_agreement()
    _scenario_attempt_agreement()
    _scenario_details_complete_agreement()
    _scenario_bulk_mixed_page()
    _scenario_bulk_fully_covered()
    _scenario_occurrence_identity()
    _scenario_occurrence_equal_timestamp()
    _scenario_profile_drift()
    _scenario_torn_retry()
    _scenario_skip_and_deletion()
    _scenario_upgrade_v15_to_v16()
    _scenario_legacy_ordinal()
    _scenario_capped_inventory_refetch()
    _scenario_torn_partial_refetch()
    _scenario_torn_capped_refetch()
    _scenario_legacy_replay_refetch()
    _scenario_targeted_refresh_not_skipped()
    _scenario_force_reset_rotates_atomically()
    _scenario_three_force_syncs_prune_attempt_rows()
    _scenario_stale_deleted_refetch()
    _scenario_replay_covered_page_cursor()
    _scenario_bundle_write_failure_recoverable()
    _scenario_torn_bundle_failure_recoverable()
    _scenario_commit_failure_removes_bundle()
    _scenario_sidecar_precommit_orphan_is_refused()
    _scenario_sidecar_postcommit_unacked_is_preserved()
    _scenario_sidecar_relocated_after_commit_reacks()
    _scenario_sidecar_truncation_failure_is_ineligible()
    _scenario_sidecar_double_failure_marker()
    _scenario_sidecar_partial_line_tolerated()
    _scenario_ack_failure_preserves_committed_bundle()
    _scenario_unacked_duplicate_is_refused()
    _scenario_interior_corruption_rejected()
    _scenario_recovery_marker_blocks_sync()
    _scenario_token_overwrite_without_sidecar()
    _scenario_gone_bundle_orphan_refused()
    _scenario_two_sidecars_preserve_committed_bundle()
    _scenario_shared_sidecar_other_repo_preserves_committed_bundle()
    _scenario_inband_sentinel_blocks_settlement()
    _scenario_malformed_interior_blocks_settlement()
    _scenario_gone_fold_no_live_shell_without_verdict()
    _scenario_u2028_title_round_trips()
    _scenario_memo_displacement_refetches_later_occurrence()
    _scenario_bulk_partition_occurrence_invalidation()
    _scenario_targeted_refresh_invalidates_memo()
    _scenario_torn_ordinal_persisted()
    _scenario_replay_fully_covered_cursor()
    _scenario_dropped_section_refetch()
    _scenario_bulk_malformed_row_does_not_shift_occurrence()
    _scenario_sidecar_meta_never_exports()
    _scenario_bulk_drop_snapshot_per_occurrence()
    _scenario_replay_single_owner_other_repo_refused()
    _scenario_replay_foreign_release_refused()
    _scenario_sidecar_write_lock_serializes_writers()
    _scenario_sidecar_rollback_keeps_concurrent_writer()
    _scenario_sidecar_stale_offset_keeps_concurrent_writer()
    _scenario_sidecar_lock_cleanup_preserves_fault()
    _scenario_replay_release_raw_json_fidelity()
    _scenario_replay_wrong_repo_refused_without_expected_repo()
    _scenario_sidecar_settles_before_append()
    _scenario_sidecar_cleanup_fault_preserves_original()
    _scenario_outer_rollback_fault_preserves_original()
    _scenario_gone_append_settles_orphan()
    _scenario_settlement_cost_is_linear()
    _scenario_sidecar_settles_oversized_orphan()
    _scenario_sidecar_size_race_settles_concurrent_orphan()
    _scenario_sidecar_marker_without_growth_refuses()
    _scenario_deletion_settlement_cost_is_bounded()
    _scenario_targeted_gone_settlement_cost_is_bounded()
    _scenario_sidecar_same_size_rewrite_settles_orphan()
    _scenario_sidecar_replaced_under_open_handle_refused()
    _scenario_release_replaced_under_open_handle_refused()
    _scenario_release_settlement_refusal_leaves_state_uncommitted()
    _scenario_release_transaction_failure_excludes_uncommitted_snapshot()
    _scenario_two_writer_release_ordering_matches_commit_order()
    _scenario_empty_release_snapshot_replays_empty()
    _scenario_empty_snapshot_lost_ack_refuses_until_settled()
    _scenario_mixed_legacy_new_release_order_preserved()
    _scenario_mixed_live_gone_settlement_cost_is_bounded()
    _scenario_bulk_omitted_payload_drop_consumed()