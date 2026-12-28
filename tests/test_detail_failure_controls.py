from __future__ import annotations

import pytest

from fixtures import REPO, ts
from test_poison_item_isolation import (
    _GraphQLSource, _RestSource, _TornRetrySource, _add_pr, _new_store, _sync,
)
from zaxbygraph.query import status
from zaxbygraph.store import write_pending
from zaxbygraph.github import GitHubError, GitHubTransportError
from zaxbygraph.sync import SyncError, _permanent_detail_error, sync_repo


def test_detail_failure_is_durable_and_status_is_repo_scoped():
    conn = _new_store()
    try:
        source = _RestSource()
        _add_pr(source, 209, ts(2090), "old", "old.py")
        _sync(conn, source, "rest")
        _add_pr(source, 209, ts(5000), "new", "new.py")
        source.reject_file_numbers.add(209)
        _sync(conn, source, "rest")
        assert conn.execute("SELECT reason FROM sync_pending WHERE repo=? AND number=209", (REPO,)).fetchone()[0] == "detail"
        assert conn.execute("SELECT http_status FROM fetch_log WHERE repo=? AND resource_id='209' ORDER BY id DESC", (REPO,)).fetchone()[0] == 422
        conn.execute("UPDATE sync_state SET last_error=NULL WHERE repo=?", (REPO,))
        conn.commit()
        row = status(conn, REPO)["repos"][0]
        assert row["detail_pending"] == [209]
        assert row["complete"] is False
        conn.execute("INSERT INTO sync_state(repo, full_sync_pending) VALUES ('other/repo', 0)")
        conn.commit()
        other = status(conn, "other/repo")["repos"][0]
        assert other["detail_pending"] == []
        assert other["complete"] is True
    finally:
        conn.close()


def test_fifth_distinct_failure_is_recorded_before_abort():
    conn = _new_store()
    try:
        source = _RestSource()
        for n in range(201, 206):
            _add_pr(source, n, ts(n), str(n), f"{n}.py")
            source.reject_file_numbers.add(n)
        with pytest.raises(SyncError, match="five distinct item detail failures"):
            _sync(conn, source, "rest")
        assert [r[0] for r in conn.execute("SELECT number FROM sync_pending WHERE repo=? AND reason='detail' ORDER BY number", (REPO,))] == list(range(201, 206))
    finally:
        conn.close()


def test_repeated_failure_spends_one_budget_slot():
    class RepeatingSource(_RestSource):
        def __init__(self):
            super().__init__()
            self.poison_deliveries = 0

        def list_issues(self, since):
            for row in super().list_issues(since):
                for _ in range(6):
                    if row["number"] == 209:
                        self.poison_deliveries += 1
                    yield row

    conn = _new_store()
    try:
        source = RepeatingSource()
        _add_pr(source, 209, ts(2090), "poison", "poison.py")
        _add_pr(source, 210, ts(2100), "healthy", "healthy.py")
        source.reject_file_numbers.add(209)
        _sync(conn, source, "rest")
        # Recovery may walk the listing again. The invariant is that at
        # least six deliveries of one number spend a single budget slot.
        assert source.poison_deliveries >= 6
        assert conn.execute("SELECT 1 FROM items WHERE repo=? AND number=210", (REPO,)).fetchone()
        assert conn.execute("SELECT COUNT(*) FROM sync_pending WHERE repo=? AND reason='detail'", (REPO,)).fetchone()[0] == 1
    finally:
        conn.close()


def test_torn_retry_converts_to_detail_with_actual_status():
    conn = _new_store()
    try:
        source = _TornRetrySource()
        _add_pr(source, 209, ts(2090), "old", "old.py")
        _sync(conn, source, "rest")
        write_pending(conn, REPO, [209], "torn")
        source.reject_file_numbers.add(209)
        source.hidden_from_listing.add(209)
        _sync(conn, source, "rest")
        reasons = {r[0] for r in conn.execute("SELECT reason FROM sync_pending WHERE repo=? AND number=209", (REPO,))}
        assert reasons == {"torn", "detail"}
        assert conn.execute("SELECT http_status FROM fetch_log WHERE repo=? AND resource_id='209' ORDER BY id DESC", (REPO,)).fetchone()[0] == 422
    finally:
        conn.close()


def test_missing_exact_retry_retains_debt_without_tombstone():
    class MissingSource(_RestSource):
        def __init__(self):
            super().__init__()
            self.deletion_candidates = []

        def probe_repository(self):
            # A fabricated 404 must reach the state assertion, even when
            # the repository is readable but the item is absent.
            return True

        def check_deleted(self, numbers):
            self.deletion_candidates.extend(numbers)
            return {n: "deleted" for n in numbers}

    conn = _new_store()
    try:
        source = MissingSource()
        _add_pr(source, 209, ts(2090), "old", "old.py")
        _add_pr(source, 210, ts(2100), "other", "other.py")
        _sync(conn, source, "rest")
        write_pending(conn, REPO, [209], "detail")
        del source.issues[209]
        del source.issues[210]
        sync_repo(conn, source, REPO, force=True, fetch_source="rest")
        state = conn.execute(
            "SELECT state FROM items WHERE repo=? AND number=209", (REPO,)
        ).fetchone()
        assert state and state[0] == "open", "an omitted retry must not mark the item gone"
        assert conn.execute(
            "SELECT 1 FROM sync_pending WHERE repo=? AND number=209 AND reason='detail'",
            (REPO,),
        ).fetchone(), "an omitted retry must retain detail debt"
        assert source.deletion_candidates == [210]
        assert conn.execute("SELECT state FROM items WHERE repo=? AND number=210", (REPO,)).fetchone()[0] == "deleted"
    finally:
        conn.close()


@pytest.mark.parametrize("reply,live", [
    (None, None), (404, None), (410, 211), (None, 211),
])
def test_retry_without_a_listed_row_is_not_a_deletion_witness(reply, live):
    class Source(_GraphQLSource):
        def __init__(self):
            super().__init__()
            self.probes = []

        def get_issues(self, numbers):
            if numbers == [209]:
                return {} if reply is None else {209: (None, reply)}
            return super().get_issues(numbers)

        def probe_repository(self):
            return True

        def check_deleted(self, numbers, corroborator):
            self.probes.append((list(numbers), corroborator()))
            return {n: "deleted" for n in numbers}

    conn = _new_store()
    try:
        source = Source()
        for n in (209, 210):
            _add_pr(source, n, ts(n), str(n), f"{n}.py")
        _sync(conn, source, "graphql")
        write_pending(conn, REPO, [209], "detail")
        del source.issues[209]
        del source.issues[210]
        if live is not None:
            _add_pr(source, live, ts(live), "listed", "listed.py")
        sync_repo(conn, source, REPO, force=True, fetch_source="graphql")
        assert source.probes == [([210], live)], "an unlisted retry cannot vouch for deletion"
        states = dict(conn.execute("SELECT number, state FROM items WHERE repo=?", (REPO,)))
        assert states[209] == {None: "open", 404: "deleted", 410: "transferred"}[reply]
        assert states[210] == "deleted"
    finally:
        conn.close()


def test_detail_and_torn_retry_propagates_run_wide_error():
    class ForbiddenSource(_RestSource):
        def __init__(self):
            super().__init__()
            self.file_calls = []

        def list_issues(self, since):
            return iter(())

        def list_pr_files(self, number):
            self.file_calls.append(number)
            raise GitHubError("forbidden", status=403)

    conn = _new_store()
    try:
        source = ForbiddenSource()
        _add_pr(source, 209, ts(2090), "old", "old.py")
        write_pending(conn, REPO, [209], "torn")
        write_pending(conn, REPO, [209], "detail")
        with pytest.raises(SyncError, match="forbidden"):
            _sync(conn, source, "rest")
        assert source.file_calls == [209]
        assert {r[0] for r in conn.execute("SELECT reason FROM sync_pending WHERE repo=? AND number=209", (REPO,))} == {"torn", "detail"}
    finally:
        conn.close()


def test_detail_record_rolls_back_on_log_storage_fault():
    conn = _new_store()
    try:
        source = _RestSource()
        _add_pr(source, 209, ts(2090), "old", "old.py")
        _sync(conn, source, "rest")
        _add_pr(source, 209, ts(5000), "new", "new.py")
        source.reject_file_numbers.add(209)
        conn.execute("CREATE TRIGGER reject_detail_log BEFORE INSERT ON fetch_log WHEN NEW.http_status=422 BEGIN SELECT RAISE(ABORT, 'injected'); END")
        conn.commit()
        with pytest.raises(SyncError):
            _sync(conn, source, "rest")
        assert not conn.execute("SELECT 1 FROM sync_pending WHERE repo=? AND number=209 AND reason='detail'", (REPO,)).fetchone()
        assert conn.execute("SELECT title FROM items WHERE repo=? AND number=209", (REPO,)).fetchone()[0] == "old"
    finally:
        conn.close()


def _target(conn, source, *numbers):
    return sync_repo(conn, source, REPO, numbers=list(numbers), fetch_source="rest")


def test_targeted_refresh_is_scoped_and_does_not_move_the_watermark():
    conn = _new_store()
    try:
        source = _RestSource()
        _add_pr(source, 209, ts(1000), "old", "old.py")
        since = _sync(conn, source, "rest")["issues_since"]
        _add_pr(source, 209, ts(5000), "new", "new.py")
        _add_pr(source, 210, ts(6000), "healthy", "healthy.py")
        write_pending(conn, REPO, [211], "detail")
        write_pending(conn, REPO, [209], "deletion")
        source.reject_file_numbers.add(209)
        failed = _target(conn, source, 209, 210)
        assert failed["issues_since"] == since
        assert failed["target_refresh"]["unresolved"] == [209]
        assert failed["target_refresh"]["observed"] == [210]
        assert failed["last_error"] and "#209" in failed["last_error"]
        assert status(conn, REPO)["repos"][0]["detail_pending"] == [209, 211]
        source.reject_file_numbers.clear()
        recovered = _target(conn, source, 209)
        assert recovered["issues_since"] == since
        assert recovered["target_refresh"]["observed"] == [209]
        assert status(conn, REPO)["repos"][0]["detail_pending"] == [211]
        assert conn.execute(
            "SELECT 1 FROM sync_pending WHERE repo=? AND number=209 AND reason='deletion'",
            (REPO,),
        ).fetchone()
    finally:
        conn.close()


def test_without_getter_only_successful_relisting_clears_detail_debt():
    class ListingOnly(_RestSource):
        get_issues = None

        def list_issues(self, since):
            for row in super().list_issues(since):
                if row["number"] not in self.hidden:
                    yield row

    conn = _new_store()
    try:
        source = ListingOnly()
        source.hidden = set()
        _add_pr(source, 209, ts(1000), "old", "old.py")
        _sync(conn, source, "rest")
        _add_pr(source, 209, ts(5000), "new", "new.py")
        source.reject_file_numbers.add(209)
        _sync(conn, source, "rest")
        source.reject_file_numbers.clear()
        source.hidden.add(209)
        sync_repo(conn, source, REPO, force=True, fetch_source="rest")
        assert status(conn, REPO)["repos"][0]["detail_pending"] == [209]
        assert conn.execute(
            "SELECT state, title FROM items WHERE repo=? AND number=209", (REPO,)
        ).fetchone()[:] == ("open", "old")
        source.hidden.clear()
        _sync(conn, source, "rest")
        assert status(conn, REPO)["repos"][0]["detail_pending"] == []
        assert conn.execute(
            "SELECT title FROM items WHERE repo=? AND number=209", (REPO,)
        ).fetchone()[0] == "new"
    finally:
        conn.close()


def test_review_failure_is_isolated_but_listing_failure_still_raises():
    class RejectedReview(_RestSource):
        reject_listing = False

        def list_reviews(self, number):
            if number == 209:
                raise GitHubError("review failure", status=400)
            return super().list_reviews(number)

        def list_issues(self, since):
            if self.reject_listing:
                raise GitHubError("listing failure", response_status=422)
            yield from super().list_issues(since)

    conn = _new_store()
    try:
        source = RejectedReview()
        _add_pr(source, 209, ts(1000), "poison", "rejected.py")
        _add_pr(source, 210, ts(2000), "healthy", "healthy.py")
        result = _sync(conn, source, "rest")
        assert result["ingested"] == 1
        assert status(conn, REPO)["repos"][0]["detail_pending"] == [209]
        assert conn.execute(
            "SELECT title FROM items WHERE repo=? AND number=210", (REPO,)
        ).fetchone()[0] == "healthy"
        source.reject_listing = True
        with pytest.raises(SyncError, match="listing failure"):
            _sync(conn, source, "rest")
    finally:
        conn.close()


@pytest.mark.parametrize("code", [401, 403, 404, 410, 429, 500, 503, True, "422"])
def test_nonisolated_status_takes_precedence_over_response(code):
    assert not _permanent_detail_error(GitHubError("test", status=code, response_status=422))


def test_transport_and_rate_signals_override_permanent_client_status():
    assert not _permanent_detail_error(GitHubTransportError("wire", status=422))
    for field, value in (("rate_limit_remaining", 0), ("rate_limit_reset", ts(20))):
        err = GitHubError("limit", response_status=422)
        setattr(err, field, value)
        assert not _permanent_detail_error(err)


def test_legacy_store_without_pending_table_can_refresh_a_healthy_item():
    conn = _new_store()
    try:
        source = _RestSource()
        _add_pr(source, 209, ts(1000), "old", "old.py")
        _sync(conn, source, "rest")
        conn.execute("DROP TABLE sync_pending")
        conn.commit()
        assert status(conn, REPO)["repos"][0]["detail_pending"] == []
        _add_pr(source, 209, ts(5000), "updated", "updated.py")
        assert _target(conn, source, 209)["target_refresh"]["observed"] == [209]
    finally:
        conn.close()
