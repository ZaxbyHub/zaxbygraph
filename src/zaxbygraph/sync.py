from __future__ import annotations

import contextlib
import errno
import inspect
import json
import math
import os
import socket
import sqlite3
import subprocess
import time
import uuid
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Callable, TextIO

from zaxbygraph import change_tracking, changes
from zaxbygraph.extract import item_kind
from zaxbygraph.github import (
    GitHubError,
    GitHubSource,
    GitHubTransportError,
    ListingShiftedError,
    _ReadRetryBudget,
    _retry_required_read,
    strict_int,
)
from zaxbygraph.graphql import GH_TIMEOUT_S
from zaxbygraph.repo import RepoError, item_repository, validate_slug
from zaxbygraph.db import get_meta, set_meta
from zaxbygraph.store import (
    ISO_Z,
    bump_watermark,
    clear_pending,
    ingest_item,
    log_fetch,
    mark_sync_finished,
    observed_rename_origin,
    pending_numbers,
    reconcile_file_duplicates,
    recount,
    record_unavailable_connections,
    replace_releases,
    set_last_error,
    utcnow,
    write_pending,
)


class SyncError(RuntimeError):
    pass


def _degradable_error(exc: BaseException) -> bool:
    """True when a GraphQL failure means the ENDPOINT is unavailable rather
    than the request being wrong (issue #65 AC3): a typed transport failure
    (the gh subprocess could not run or answer), or a non-rate-limit
    401/403/404. A statusless GraphQL validation or schema-drift error keeps
    the plain GitHubError shape and is deliberately NOT degradable — it must
    stay fatal so a schema drift can never be mistaken for an unavailable
    endpoint."""
    if isinstance(exc, GitHubTransportError):
        return True
    status = getattr(exc, "status", None)
    return status in (401, 403, 404)


def _log_graphql_unavailable(
    conn: sqlite3.Connection, repo: str, exc: BaseException
) -> None:
    """The ONE fetch_log row recording a GraphQL-to-REST degradation."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        log_fetch(
            conn, repo, "graphql", None,
            note=f"graphql unavailable; degraded to REST: {exc}",
            # The row records a FAILURE: carry the HTTP status the failure
            # reported (NULL when the failure had none) instead of the
            # log_fetch default of 200, which would file it as a success
            # (PR #76 review PRR-030).
            status=getattr(exc, "status", None),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _fail_not_quiescent(
    conn: sqlite3.Connection, repo: str, since: str | None, passes: int
) -> SyncError:
    """Persist the recovery floor and build the honest-failure error for a
    listing that never quiesced within the pass cap (issue #65 AC1): the run
    is incomplete, the next run re-drains this window from the floor, and a
    clean finish is suppressed so the sync never claims coverage the union of
    these passes did not achieve.

    The floor columns arrive with migration v12; the read and clear paths
    guard on them, so this write does too — on a pre-v12 connection the run
    still fails honestly, it just cannot promise a persisted floor (and the
    error says so rather than claiming one)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        floor_cols = "listing_floor_active" in {
            r[1] for r in conn.execute("PRAGMA table_info(sync_state)")
        }
        if floor_cols:
            conn.execute(
                "UPDATE sync_state SET listing_floor = ?, listing_floor_active = 1"
                " WHERE repo = ?",
                (since, repo),
            )
        set_last_error(
            conn,
            repo,
            "listing_not_quiescent: the listing order kept shifting across"
            f" {passes} passes; the run is incomplete and will retry from the"
            + (" persisted recovery floor"
               if floor_cols else " window it re-drains (no floor column on"
                                  " this pre-v12 store)"),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return SyncError(
        f"listing_not_quiescent after {passes} passes; the run is incomplete"
        + (" (recovery floor persisted)" if floor_cols else
           " (recovery floor not persisted: pre-v12 store)")
    )


#: Prefix of the last_error a malformed listing row records (issue #88).
_MALFORMED_ROW_PREFIX = "malformed_listing_row"


def _bounded_text(value: object, limit: int = 100) -> str:
    """A length-bounded rendering that is TOTAL for hostile values.

    ``repr()``/``str()`` of an oversized integer raises in CPython (the
    int-to-decimal digit limit), which would abort the very path that exists
    to record malformed rows (Stage B review finding). The fallback names
    the type instead of the value."""
    try:
        text = repr(value)
    except Exception:
        text = f"<unprintable {type(value).__name__}>"
    return text[:limit]


def _malformed_listing(list_raw: object) -> tuple[str | None, int | None]:
    """(reason, parsed number) for a listing row issue #88 must skip.

    A well-formed row returns ``(None, its number)``. The four malformed
    shapes: a non-dict element, a missing ``number``, a ``number`` that is
    not a GENUINE integer, and a missing/invalid ``id``. The strict check
    matters: ``int()`` accepts ``True`` and truncates ``12.5``, and either
    coercion would let a malformed row overwrite or move a real item while
    the run certified completeness (review finding G1). Every embedded repr
    is bounded to 100 characters (the pre-fix bound) so a hostile token
    cannot bloat ``fetch_log``/``last_error`` on every pass. The reason
    order matches the pre-fix branches (number before id), so a row
    carrying both faults reports the number fault first.
    """
    if not isinstance(list_raw, dict):
        return f"non-dict listing element ({type(list_raw).__name__})", None
    if "number" not in list_raw:
        return "missing number", None
    number = strict_int(list_raw["number"])
    if number is None:
        return f"non-integer number {_bounded_text(list_raw['number'])}"[:160], None
    if "id" not in list_raw:
        return "missing id", number
    if strict_int(list_raw["id"]) is None:
        return f"invalid id {_bounded_text(list_raw['id'])}"[:160], number
    return None, number


def _pin_listing_floor(
    conn: sqlite3.Connection, repo: str, candidate: str | None
) -> bool:
    """Persist the earliest recovery floor for incomplete listing coverage.

    ``None`` is the from-beginning sentinel and dominates every timestamp. An
    active floor therefore remains when it is earlier than a later failed
    candidate, except that a run which must re-drain from the beginning keeps
    that broader boundary. The caller owns the transaction so the pin can
    commit with its failure observation.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sync_state)")}
    if "listing_floor_active" not in cols:
        return False
    row = conn.execute(
        "SELECT listing_floor, listing_floor_active FROM sync_state WHERE repo = ?",
        (repo,),
    ).fetchone()
    if row is not None and row["listing_floor_active"]:
        current = row["listing_floor"]
        if current is None or candidate is None:
            candidate = None
        else:
            candidate = min(current, candidate)
    conn.execute(
        "UPDATE sync_state SET listing_floor = ?, listing_floor_active = 1"
        " WHERE repo = ?",
        (candidate, repo),
    )
    return True


def _persist_listing_floor(
    conn: sqlite3.Connection, repo: str, candidate: str | None
) -> None:
    """Commit a floor pin before a retry item can advance the watermark."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        _pin_listing_floor(conn, repo, candidate)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _pin_malformed_floor(
    conn: sqlite3.Connection,
    repo: str,
    list_raw: object,
    run_floor: str | None,
) -> bool:
    """Persist the recovery floor for a malformed listing row (issue #88).

    The candidate is the row's own non-empty string ``updated_at`` (the next
    run's inclusive since-walk re-serves it), else the STABLE run-start floor
    ``run_floor`` (a rate-window restart may have advanced the mutable walk
    floor past an earlier malformed row, so that one is not safe), else
    ``None`` (from the beginning, which subsumes any timestamp). An
    already-active floor is kept when it is earlier: ``None`` subsumes any
    value and a smaller timestamp is never replaced by a larger one. Returns
    False on a pre-v12 store (no floor columns); the caller still records and
    keeps the error.
    """
    stamp = list_raw.get("updated_at") if isinstance(list_raw, dict) else None
    candidate = stamp if isinstance(stamp, str) and stamp else run_floor
    return _pin_listing_floor(conn, repo, candidate)


def _record_listing_interruption(
    conn: sqlite3.Connection,
    repo: str,
    run_floor: str | None,
    exc: BaseException,
) -> None:
    """Atomically retain an interrupted listing's coverage obligation.

    Earlier rows may already have committed when a streaming listing fails.
    Its ordinary error marker prevents an immediate false-complete verdict,
    but a later ``sync --numbers`` can ingest an unrelated row and would
    otherwise clear it. The recovery floor proves that only a successful
    non-targeted re-drain can restore completeness.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        _pin_listing_floor(conn, repo, run_floor)
        set_last_error(conn, repo, _error_text(exc))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _record_malformed_row(
    conn: sqlite3.Connection,
    repo: str,
    reason: str,
    list_raw: object,
    run_floor: str | None,
    *,
    unobserved_number: int | None = None,
) -> None:
    """Record a malformed listing row and pin the #65 recovery floor.

    ONE transaction, so a crash between the record, the pin and the error can
    never leave a recorded skip with no obligation (issue #88). On a pre-v12
    store the floor cannot be persisted: the record and the error commit and
    the run then ABORTS before a later row's watermark bump can seal the skip
    — the issue's "fail loudly rather than finish clean".
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        log_fetch(
            conn, repo, "item", None,
            note=f"skipped malformed listing row: {reason}",
            status=None,
        )
        if unobserved_number is not None:
            record_unavailable_connections(conn, repo, unobserved_number)
        pinned = _pin_malformed_floor(conn, repo, list_raw, run_floor)
        set_last_error(
            conn,
            repo,
            f"{_MALFORMED_ROW_PREFIX}: skipped a listing row that cannot be"
            f" parsed ({reason}); the run is incomplete and"
            + (" re-drains from the recovery floor"
               if pinned else
               " the next run re-lists the window (recovery floor not"
               " persisted: pre-v12 store)"),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    if not pinned:
        raise SyncError(
            f"{_MALFORMED_ROW_PREFIX}: a listing row cannot be parsed"
            f" ({reason}) and this pre-v12 store cannot persist a recovery"
            " floor; the run stopped before the advancing watermark could"
            " seal the row — run any ordinary sync command once to migrate"
            " the store, then re-run"
        )


def _batch_fully_covered(
    batch: list,
    ingested_versions: dict[int, str],
    ingested_numbers: set[int],
    prev_pass_counts: dict[int, int],
) -> bool:
    """True when EVERY row of this listing page is one this run already
    covered, so the page's bulk children call can be skipped entirely.

    Conservative in the safe direction: a row that is malformed, or whose
    `updated_at` is absent, or that this run skipped makes the whole page
    uncovered — the fetch then happens and the per-item loop decides each
    row on its own (a row it finds covered is skipped there). The per-number
    count within the page plays the same role it plays per row: a source
    that serves several versions of one number in a single walk is never
    treated as a re-delivery. When a page DOES carry the same number twice,
    the binding stamp is the NEWEST of them — the batch is covered only
    when the version this run stored is at least as new as every duplicate,
    and a non-comparable stamp keeps the batch uncovered rather than being
    folded away."""
    counts: dict[int, int] = {}
    stamps: dict[int, object] = {}
    for raw in batch:
        if not isinstance(raw, dict) or "number" not in raw:
            return False
        number = strict_int(raw["number"])
        if number is None:
            return False
        counts[number] = counts.get(number, 0) + 1
        stamp = raw.get("updated_at")
        if number not in stamps:
            stamps[number] = stamp
            continue
        prior = stamps[number]
        if not isinstance(prior, str) or not isinstance(stamp, str):
            stamps[number] = prior  # a non-comparable stamp stays uncovered
        elif stamp > prior:
            stamps[number] = stamp
    if not counts:
        return False
    return all(
        _already_covered(
            number, ingested_versions.get(number), stamps.get(number),
            ingested_numbers, count, prev_pass_counts,
        )
        for number, count in counts.items()
    )


def _committed_watermark(
    conn: sqlite3.Connection, repo: str
) -> str | None:
    """The watermark the items committed so far have already advanced to.

    Read AFTER a rate window is slept out, so an interrupted walk resumes
    from it rather than from the run-start binding (issue #65 AC2): the
    run-start binding would re-list everything the pass already delivered,
    which is exactly the re-work the per-item watermark bumps exist to
    avoid. None (no state row, or a NULL watermark) means the walk keeps
    its current floor."""
    row = conn.execute(
        "SELECT issues_since FROM sync_state WHERE repo = ?", (repo,)
    ).fetchone()
    return None if row is None else row["issues_since"]


def _already_covered(
    number: int,
    prior_ts: object,
    row_ts: object,
    ingested_numbers: set[int],
    seen_this_pass: int,
    prev_pass_counts: dict[int, int],
) -> bool:
    """True when this run has ALREADY covered the row the listing just
    delivered, so a verification pass can move on without re-fetching its
    children or recording a second observation (issue #65 AC1).

    Two conditions must both hold:

    * the number was ingested this run and the version stored for it is at
      least as new as the row just served (a newer row is a real
      observation and is always ingested), and
    * the previous pass served at least as many rows for that number.

    The second condition is what keeps a source that legitimately delivers
    several versions of ONE number in a single walk correct: within one
    pass every delivery is its own observation — a recorded replay serves
    the same item bytes with different children on successive pages, and
    each of those must ingest and leave its own tombstones. Across passes,
    the k-th re-delivery of a number the previous pass already served k or
    more times is the verification walk proving coverage, not a new
    observation.

    A row whose `updated_at` cannot be compared (absent, or not a string)
    is never treated as covered: the run cannot prove it is the same
    observation, so it re-ingests. A number this run SKIPPED (a torn row,
    say) is never in `ingested_numbers`, so it is retried rather than
    assumed covered."""
    if number not in ingested_numbers:
        return False
    if not isinstance(prior_ts, str) or not isinstance(row_ts, str):
        return False
    if prior_ts < row_ts:
        return False
    return seen_this_pass <= prev_pass_counts.get(number, 0)


#: The sections _resolve_children can serve through a per-item REST call when
#: the listing/bulk payload does not carry them inline. A False completeness
#: key for one of these is PROVENANCE (a successful direct per-item fetch),
#: not a failure, so the skip memory counts it complete (issue #229 PC-4).
_PER_ITEM_REST_SECTIONS = frozenset(
    {"issue_comments", "review_comments", "reviews", "files", "pull"}
)


def _attempt_items_available(conn: sqlite3.Connection) -> bool:
    """True when the v16 per-item skip memory (table + state column) exists.
    A pre-v16 store keeps current behavior: no skip, no record."""
    tables = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if "sync_attempt_items" not in tables:
        return False
    return "full_sync_attempt" in {
        r[1] for r in conn.execute("PRAGMA table_info(sync_state)")
    }


def _current_attempt(conn: sqlite3.Connection, repo: str) -> str | None:
    """The attempt id whose skip memory this run reads/writes, or None on a
    pre-v16 store or before the first full sync."""
    if not _attempt_items_available(conn):
        return None
    row = conn.execute(
        "SELECT full_sync_attempt FROM sync_state WHERE repo = ?", (repo,)
    ).fetchone()
    return row["full_sync_attempt"] if row is not None else None


def _details_complete(
    list_raw: dict,
    children_complete: dict | None,
    flags: dict | None,
    partial_observation: bool,
    recorded: bool = False,
) -> int:
    """Normalize the skip memory's completeness flag (issue #229 PC-4).

    A plain-REST item carries children_complete[section]=False by PROVENANCE
    (sync.py marks a successful per-item REST fetch), not by failure, so it
    counts complete. Only a genuine source-flagged truncation / incomplete
    marker, a partial observation, or a non-REST degradation keeps the item
    incomplete (0), never skipped.

    `recorded` marks an observation whose children came from a recorded bundle
    (a replay sidecar carrying a children_complete map). A recorded False is
    the bundle's recorded completeness — for a pre-#25 legacy bundle that map
    is the fail-closed all-False sentinel, i.e. completeness is UNKNOWN, not a
    successful live fetch. So a recorded unflagged False stays incomplete and
    is re-fetched on resume; only a proven successful direct-REST observation
    normalizes to complete."""
    if partial_observation:
        return 0
    flags = flags or {}
    children_complete = children_complete or {}
    # Only the per-item-REST-served sections decide completeness. The
    # GraphQL-only sections (timeline, links_*, pr_commits) are False when
    # they were never carried, which is NOT a degradation (a plain REST source
    # simply answers nothing for them); a carried-but-truncated one is caught
    # by its own flag below.
    for section in _PER_ITEM_REST_SECTIONS:
        if children_complete.get(section):
            continue
        if list_raw.get(section + "_incomplete") or flags.get(section + "_incomplete"):
            return 0
        if recorded:
            # A recorded bundle's False is recorded completeness (unknown for a
            # legacy all-False sentinel), not a successful live fetch: fail
            # closed so the observation is re-fetched, never wrongly skipped.
            return 0
        # False without a flag is provenance: a successful per-item fetch.
    # A short, unproven, union-only, or capped file inventory cannot establish
    # removal, so it is a genuine degradation and must be re-fetched on resume
    # (issue #229 R1). The resolver writes files_union_only into the
    # completeness map (not flags); the 3000-file cap is flagged at the record
    # point. Either marker keeps the item incomplete.
    if children_complete.get("files_union_only"):
        return 0
    if flags.get("files_capped"):
        return 0
    for flag in ("timeline_incomplete", "pr_commits_incomplete",
                 "closing_refs_incomplete"):
        if flags.get(flag):
            return 0
    for key in flags:
        if key.startswith("links_overflow_"):
            return 0
    return 1


def _persisted_covered(
    conn: sqlite3.Connection,
    repo: str,
    attempt: str,
    number: int,
    occurrence: int,
    row_ts: object,
    bulk_children: bool,
    include_patches: bool,
) -> bool:
    """True when the attempt already completed this observation: the row at
    (repo, number, attempt, occurrence) matches the listed updated_at, is
    details-complete, and was produced under the current profile."""
    row = conn.execute(
        "SELECT updated_at, details_complete, bulk_children, include_patches"
        " FROM sync_attempt_items"
        " WHERE repo = ? AND number = ? AND attempt = ? AND occurrence = ?",
        (repo, number, attempt, occurrence),
    ).fetchone()
    if row is None or row["details_complete"] != 1:
        return False
    if row["updated_at"] is None or row_ts is None:
        return False
    if row["updated_at"] != row_ts:
        return False
    if bool(row["bulk_children"]) != bulk_children:
        return False
    if bool(row["include_patches"]) != include_patches:
        return False
    return True


def _record_attempt_item(
    conn: sqlite3.Connection,
    repo: str,
    attempt: str | None,
    number: int,
    occurrence: int,
    list_raw: dict,
    children_complete: dict | None,
    flags: dict | None,
    partial_observation: bool,
    bulk_children: bool,
    include_patches: bool,
    recorded: bool = False,
) -> None:
    """Upsert the skip memory for one observation (issue #229). A NULL attempt
    writes nothing (PC-2): the row never satisfies an attempt match, so it
    never causes a skip. `recorded` marks a replay-bundle observation whose
    children_complete map is recorded provenance, not a live REST fetch (PC-4)."""
    if attempt is None:
        return
    # Issue #229 SC-8: child rows are item-scoped (store.replace_item_children
    # deletes by (repo, number), not occurrence), so re-ingesting one occurrence
    # displaces the children another occurrence's memo certifies. Invalidate the
    # competing POSITIVE occurrences of this number in the SAME transaction, so
    # a displaced occurrence is re-fetched instead of skipped on a stale memo.
    # Reserved occurrence 0 (targeted refresh / torn retry) is preserved: the
    # listing gate never consults it.
    conn.execute(
        "DELETE FROM sync_attempt_items"
        " WHERE repo = ? AND number = ? AND attempt = ?"
        " AND occurrence > 0 AND occurrence <> ?",
        (repo, number, attempt, occurrence),
    )
    conn.execute(
        """
        INSERT INTO sync_attempt_items
            (repo, number, attempt, occurrence, updated_at, details_complete,
             bulk_children, include_patches, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(repo, number, attempt, occurrence) DO UPDATE SET
            updated_at = excluded.updated_at,
            details_complete = excluded.details_complete,
            bulk_children = excluded.bulk_children,
            include_patches = excluded.include_patches,
            fetched_at = excluded.fetched_at
        """,
        (
            repo, number, attempt, occurrence,
            list_raw.get("updated_at"),
            _details_complete(
                list_raw, children_complete, flags, partial_observation, recorded
            ),
            1 if bulk_children else 0,
            1 if include_patches else 0,
            utcnow(),
        ),
    )


#: Rate-limit windows slept through before giving up (issue #5). The
#: constant is TWO budgets (PR #76 review PRR-012 / N9): each
#: fetch-layer call's ladder in `_call_with_rate_retry` may sleep up to
#: five windows before re-raising, AND the listing walk keeps its own
#: five-window restart budget that the pass loop resets at every pass
#: boundary and detected shift. A single pass therefore sleeps far more
#: than five windows in total (per-call ladders inside each walk), a run
#: that keeps quiescing into new passes multiplies that by
#: _MAX_LISTING_PASSES, and the whole-run lock is held the entire time.
#: Each sleep is additionally clamped so a hostile or far-future reset
#: can never park the sync indefinitely.
_MAX_RATE_WINDOWS = 5

#: Listing-completeness passes (issue #65 AC1): the window is walked at least
#: twice and again whenever a pass delivers a set different from its
#: predecessor's. The cap bounds a churning repository: reaching it with
#: unequal sets FAILS the run incomplete (listing_not_quiescent) and persists
#: the recovery floor, so a clean sync never claims coverage it did not get.
_MAX_LISTING_PASSES = 4
#: Listing-row refresh attempts for one torn row (issue #65 AC6): the pull
#: payload postdates the listing snapshot, so the row is re-fetched until
#: the listing catches up — bounded, because a persistently skewed listing
#: must skip the item rather than store the mixture.
_MAX_ITEM_REFRESHES = 2

#: Upper bound on a single sleep-until-reset, in seconds: one hour, the
#: longest real GitHub window. A hostile or far-future reset can therefore
#: park the sync (and its whole-run lock) for at most one hour per window
#: instead of indefinitely; a legitimate window always sleeps in full.
_MAX_WINDOW_SLEEP_S = 60 * 60

#: Nested child sections a bulk item payload may carry inline, mapped to the
#: per-item REST fallback that completes them (issue #5 AC3).
_CHILD_FALLBACK = {
    "issue_comments": "list_issue_comments",
    "review_comments": "list_review_comments",
    "reviews": "list_reviews",
    "files": "list_pr_files",
}


def _batch(payload: object) -> list:
    """Normalize one yielded listing payload: an item dict is a one-item
    batch, a page list is itself AS DELIVERED (a non-dict element is kept so
    the caller can record it — issue #88), anything else is skipped."""
    if isinstance(payload, dict):
        return [payload]
    if isinstance(payload, list):
        return payload
    return []


def _rate_attrs(exc: BaseException) -> tuple[int, str] | None:
    remaining = getattr(exc, "rate_limit_remaining", None)
    reset = getattr(exc, "rate_limit_reset", None)
    if remaining is None or reset is None:
        return None
    return (remaining, reset)


def _rate_reset_epoch(reset) -> float:
    """Parse an ISO-Z (or ISO) reset instant; an offset-less value is UTC.
    Anything unparseable raises so the caller can fall back to the original
    error."""
    if not isinstance(reset, str):
        raise ValueError(f"rate_limit_reset is not a string: {reset!r}")
    try:
        return datetime.strptime(reset, ISO_Z).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        parsed = datetime.fromisoformat(reset.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()


def _rate_sleep(exc: BaseException) -> None:
    """Sleep until the reported reset on the sync module's `time` (the
    injectable clock tests patch), clamped to `_MAX_WINDOW_SLEEP_S`. The
    reset string is consumed verbatim; an unparseable one re-raises the
    original rate-limit error rather than a parse failure."""
    reset = getattr(exc, "rate_limit_reset")
    try:
        reset_epoch = _rate_reset_epoch(reset)
    except (ValueError, TypeError, OSError, OverflowError):
        raise exc
    delay = min(_MAX_WINDOW_SLEEP_S, max(0.0, reset_epoch - time.time()))
    time.sleep(delay)


def _call_with_rate_retry(fn, *args, retry_transient: bool = False):
    """Keep rate-window and transient budgets at the same read boundary."""
    windows = 0
    budget = _ReadRetryBudget() if retry_transient else None
    while True:
        try:
            return fn(*args)
        except GitHubError as exc:
            if _rate_attrs(exc) is not None:
                if windows >= _MAX_RATE_WINDOWS:
                    raise
                windows += 1
                _rate_sleep(exc)
            elif budget is None or not budget.wait(exc):
                raise


class _BudgetWindow:
    """Carrier for a source-observed budget floor so `_rate_sleep` can
    consume it exactly like an enriched error."""

    def __init__(self, remaining: int, reset: str) -> None:
        self.rate_limit_remaining = remaining
        self.rate_limit_reset = reset


def _source_budget_floor(source) -> tuple[int, str] | None:
    """(remaining, reset_at) when the source tracks a live budget
    (GraphQLSource, from each page query's rateLimit selection) and that
    budget has reached the floor; None otherwise."""
    remaining = getattr(source, "rate_limit_remaining", None)
    reset_at = getattr(source, "rate_limit_reset_at", None)
    if isinstance(remaining, int) and isinstance(reset_at, str) and remaining <= 0:
        return (remaining, reset_at)
    return None


def _connection_complete(
    links: dict | None, connection: str, links_incomplete: object
) -> bool:
    """True iff the links section was carried AND the connection key is
    present in it AND that connection did not overflow (issue #27: a
    capability-dropped or absent field is never complete, so its stored link
    edges can never be retracted)."""
    if not isinstance(links, dict) or connection not in links:
        return False
    if isinstance(links_incomplete, (list, tuple, set, frozenset)):
        return connection not in links_incomplete
    if links_incomplete:
        return False
    return True


def _valid_file_inventory(files: list[dict]) -> bool:
    """Whether the carried records can establish an exact path inventory."""
    paths = set()
    for rec in files:
        if not isinstance(rec, dict):
            return False
        path = rec.get("filename")
        if not isinstance(path, str) or not path.strip() or "\x00" in path or path in paths:
            return False
        if rec.get("status") is not None and not isinstance(rec["status"], str):
            return False
        if rec.get("_change_type_unknown"):
            return False
        paths.add(path)
    return True


def _file_revision(pull: object) -> tuple | None:
    if not isinstance(pull, dict):
        return None
    base, head = pull.get("base"), pull.get("head")
    if not isinstance(base, dict) or not isinstance(head, dict):
        return None
    identity = (base.get("ref"), base.get("sha"), head.get("sha"))
    if not all(isinstance(part, str) and part for part in identity):
        return None
    return (*identity, pull.get("merged_at"))


def _resolve_children(
    source: GitHubSource,
    list_raw: dict,
    kind: str,
    include_patches: bool,
    provided: dict | None = None,
) -> tuple[
    dict | None,
    list[dict],
    list[dict],
    list[dict],
    list[dict],
    list[dict] | None,
    dict,
    dict[str, bool],
    dict | None,
    object,
    list[dict] | None,
]:
    """Children for one item: inline or bulk-provided payload where present
    and complete, per-item REST fallback where flagged incomplete or absent
    (issue #5). `provided` is what the source's fetch_children bulk call
    returned for this item; inline payload keys take precedence. Returns an
    11-tuple: the five legacy sections, the GraphQL-only timeline event list
    (None = section never carried), a flags dict, the per-section
    `children_complete` map (issue #23, extended per connection in v10), and
    the v10 `links` dict / `links_incomplete` marker / `pr_commits` list —
    all three None when the section was never carried (issue #27).

    The absent-everywhere path keeps the legacy rules (comments only when the
    count is nonzero, pull details only for PRs, files via changed_files),
    which is what plain REST sources hit. `include_patches` forces the REST
    files fetch even when a payload carried files: GraphQL cannot serve
    patches.
    """
    number = int(list_raw["number"])
    pull_raw = list_raw.get("pull")
    rest_pull_read = False
    if pull_raw is None and provided is not None:
        pull_raw = provided.get("pull")
    if pull_raw is None and kind == "pr" and "pull" not in list_raw and not (
        provided is not None and "pull" in provided
    ):
        pull_raw = _retry_required_read(source.get_pull, number)
        rest_pull_read = True

    rest_files_bound = None
    fetched_rest_inventory = False

    def fetch_files() -> list[dict]:
        nonlocal rest_files_bound, fetched_rest_inventory
        # A mandatory REST fetch still supplies file and patch data if the
        # independent GraphQL revision cannot be proven. Its file facts cannot
        # establish lineage or removals for the selected GraphQL revision.
        graph_pull = (
            provided is not None and "pull" in provided
            and list_raw.get("pull") is None and provided.get("pull") is not None
        )
        revision = _file_revision(pull_raw)
        before = None
        if graph_pull and revision is not None:
            try:
                before = _file_revision(source.get_pull(number))
            except GitHubError:
                pass
        elif rest_pull_read:
            before = revision
        try:
            files = list(_retry_required_read(source.list_pr_files, number))
        except GitHubError as exc:
            status = exc.status if exc.status is not None else exc.response_status
            if graph_pull and status in (404, 410):
                raise SyncError(f"PR #{number} file continuation failed: {exc}") from exc
            raise
        fetched_rest_inventory = True
        needs_binding = graph_pull or (rest_pull_read and any(
            isinstance(rec, dict) and observed_rename_origin(rec) is not None
            for rec in files
        ))
        if not needs_binding:
            return files
        after = None
        if revision is not None and before == revision:
            try:
                after = _file_revision(source.get_pull(number))
            except GitHubError:
                pass
        rest_files_bound = revision is not None and before == revision == after
        if not rest_files_bound:
            files = [
                {**{key: value for key, value in rec.items() if key != "previous_filename"},
                 "_file_observation_retained": True}
                if isinstance(rec, dict) else rec
                for rec in files
            ]
        return files

    sections: dict[str, list[dict]] = {}
    complete: dict[str, bool] = {}
    ordinary_rest_inventory = False
    # Issue #25: a recorded `children_complete` map rides replay bundles (the
    # reader injects all-False for legacy recordings). Its presence — not its
    # values — disables the REST fallbacks below: a recording reproduces what
    # the original ingest saw, so a section it marks False is served as the
    # recorded (possibly partial/empty) list, never re-fetched.
    recorded_complete = (
        provided.get("children_complete") if provided is not None else None
    )
    has_recording = isinstance(recorded_complete, dict)
    for name, fallback_name in _CHILD_FALLBACK.items():
        provided_section = provided.get(name) if provided is not None else None
        provided_flagged = bool(provided.get(f"{name}_incomplete")) if provided is not None else False
        if name == "files" and has_recording:
            # Replay reproduces the recorded file inventory without fetching.
            recorded_files = list_raw[name] if name in list_raw else provided_section
            sections[name] = list(recorded_files or [])
            complete[name] = bool(recorded_complete.get(name, False))
            complete["files_inventory"] = bool(
                recorded_complete.get("files_inventory", complete[name])
            )
            if recorded_complete.get("files_union_only") is True:
                complete["files_union_only"] = True
        elif (
            name == "files"
            and name not in list_raw
            and not include_patches
            and isinstance(provided_section, list)
            and any(
                isinstance(rec, dict)
                and rec.get("status") == "renamed"
                and observed_rename_origin(rec) is None
                for rec in provided_section
            )
        ):
            # GraphQL identifies the destination and status but does not
            # supply the source path. Bracket the paginated REST lookup with
            # exact revision reads before combining the independent responses.
            carried = list(provided_section)
            carried_valid = _valid_file_inventory(carried)
            revision = _file_revision(pull_raw)
            rest_only = provided_flagged and revision is None
            rest_files = []
            read_pull = source.get_pull
            read_files = source.list_pr_files
            if provided_flagged:
                read_pull = partial(_retry_required_read, read_pull)
                read_files = partial(_retry_required_read, read_files)
            rest_pull = None
            try:
                revision_matches = False
                if revision is not None or rest_only:
                    rest_pull = read_pull(number)
                    rest_revision = _file_revision(rest_pull)
                    if rest_revision is not None and (rest_only or rest_revision == revision):
                        rest_files = list(read_files(number))
                        revision_matches = _file_revision(read_pull(number)) == rest_revision
                if not revision_matches:
                    if provided_flagged:
                        raise SyncError(f"PR #{number} file continuation: revision could not be verified")
                    rest_files = []
            except GitHubError as exc:
                if provided_flagged:
                    if exc.status in (404, 410):
                        # The listing carried this PR. A files endpoint
                        # failure does not establish that the PR disappeared.
                        raise SyncError(
                            f"PR #{number} file continuation failed: {exc}"
                        ) from exc
                    raise
                status = exc.status if exc.status is not None else exc.response_status
                if not isinstance(exc, GitHubTransportError) and status not in (
                    404, 410, 500, 502, 503, 504
                ):
                    raise
                rest_files = []
            rest_valid = _valid_file_inventory(rest_files)
            if rest_only:
                # A capability-masked GraphQL prefix cannot be joined to
                # REST. Use one verified REST pull and its complete inventory.
                changed = rest_pull.get("changed_files")
                if (
                    not rest_valid or len(rest_files) >= 3000
                    or type(changed) is not int or changed != len(rest_files)
                ):
                    raise SyncError(f"PR #{number} REST file continuation is incomplete")
                # Closing references are observed separately from the diff.
                # Keep that observation in both ingest and replay.
                if isinstance(pull_raw, dict) and "closing_issues_references" in pull_raw:
                    rest_pull = {
                        **rest_pull,
                        "closing_issues_references": pull_raw["closing_issues_references"],
                    }
                pull_raw = rest_pull
                carried = []
                carried_valid = True
            rest_by_path = {
                rec["filename"]: {key: value for key, value in rec.items() if key != "patch"}
                for rec in reconcile_file_duplicates([
                    rec for rec in rest_files
                    if isinstance(rec, dict) and isinstance(rec.get("filename"), str)
                    and rec["filename"].strip() and "\x00" not in rec["filename"]
                ])
            }
            files = []
            for rec in carried:
                if not isinstance(rec, dict) or not isinstance(rec.get("filename"), str):
                    continue
                merged_file = dict(rec)
                match = rest_by_path.get(rec.get("filename"))
                if match is not None and match.get("status") == rec.get("status"):
                    merged_file.update(match)
                files.append(merged_file)
            if provided_flagged:
                known = {
                    rec.get("filename") for rec in carried
                    if isinstance(rec, dict) and isinstance(rec.get("filename"), str)
                }
                files.extend(rec for path, rec in rest_by_path.items() if path not in known)
            changed = pull_raw.get("changed_files") if isinstance(pull_raw, dict) else None
            complete_rest = (
                carried_valid and rest_valid and len(rest_files) < 3000
                and isinstance(changed, int) and not isinstance(changed, bool)
                and changed >= 0 and len(rest_files) == changed
                and all(
                    isinstance(rec, dict) and rec.get("filename") in rest_by_path
                    for rec in carried
                )
            )
            sections[name] = files
            complete["files_inventory"] = (
                (carried_valid and not provided_flagged) or complete_rest
            )
            if provided_flagged and not rest_only and not complete_rest:
                # Same-revision evidence is useful but cannot prove removal.
                complete["files_union_only"] = True
            complete[name] = complete["files_inventory"] and all(
                rec.get("status") != "renamed" or (
                    observed_rename_origin(rec) is not None
                    and rec.get("_rename_origin_retained") is not True
                )
                for rec in files
            )
        elif name in list_raw:
            if include_patches and name == "files":
                sections[name] = fetch_files()
                complete[name] = False
            elif list_raw.get(f"{name}_incomplete"):
                sections[name] = (
                    fetch_files() if name == "files"
                    else list(_retry_required_read(getattr(source, fallback_name), number))
                )
                complete[name] = False
            else:
                sections[name] = list(list_raw[name] or [])
                complete[name] = True
        elif provided_section is not None or provided_flagged:
            if include_patches and name == "files":
                sections[name] = fetch_files()
                complete[name] = False
            elif provided_flagged:
                sections[name] = (
                    fetch_files() if name == "files"
                    else list(_retry_required_read(getattr(source, fallback_name), number))
                )
                complete[name] = False
            else:
                sections[name] = list(provided_section or [])
                complete[name] = True
        elif has_recording:
            # Recorded bundle: serve exactly what was recorded (absent
            # section = empty list), flag it per the recording, never
            # re-fetch.
            sections[name] = list(provided_section or [])
            complete[name] = bool(recorded_complete.get(name, False))
        elif kind == "pr" or name == "issue_comments":
            if name == "issue_comments":
                if list_raw.get("comments"):
                    sections[name] = list(_retry_required_read(source.list_issue_comments, number))
                else:
                    sections[name] = []
            elif name == "files":
                ordinary_rest_inventory = True
                changed = (pull_raw or {}).get("changed_files")
                if include_patches or changed or changed is None:
                    sections[name] = fetch_files()
                else:
                    sections[name] = []
            else:
                sections[name] = list(_retry_required_read(getattr(source, fallback_name), number))
            complete[name] = False
        else:
            sections[name] = []
            # Not applicable for this item kind (e.g. an issue's PR sections):
            # nothing was requested and nothing is missing, so the section is
            # complete — marking it False logged a permanent per-item note for
            # structurally-N/A sections and drowned the real degradation
            # signals (PR #37 review).
            complete[name] = True
    if "files_inventory" not in complete:
        files = sections["files"]
        changed = pull_raw.get("changed_files") if isinstance(pull_raw, dict) else None
        complete["files_inventory"] = _valid_file_inventory(files) and (
            complete["files"] or (
                isinstance(changed, int) and not isinstance(changed, bool)
                and changed >= 0 and changed == len(files) and len(files) < 3000
            )
        )
    if rest_files_bound is False:
        complete["files"] = False
        complete["files_inventory"] = False
    if (
        (ordinary_rest_inventory or fetched_rest_inventory or rest_files_bound is not None)
        and not complete["files_inventory"]
    ):
        # A short or otherwise unproven REST inventory cannot establish removal.
        complete["files_union_only"] = True
    # Timeline events ride only the GraphQL bulk payload (issue #6): there is
    # deliberately NO per-item REST fallback, so a plain REST source yields
    # none and previously stored timeline edges survive via the delete-owned
    # exemption in store.delete_owned_edges. The same is true of closing
    # references, which ride the pull section of the GraphQL payload only.
    # GraphQL-only sections (issue #27): presence is carried SEPARATELY from
    # completeness. None = the section was never carried (plain REST source,
    # the 404 path, a capability-dropped field) — stored link edges,
    # item_events and pr_commits rows must survive untouched. A carried
    # section replaces stored state only when its completeness key is True.
    # Plain REST is NOT a degradation for these sections: None simply means
    # "nothing was answered".
    timeline: list[dict] | None = None
    links: dict | None = None
    links_incomplete: object = None
    pr_commits: list[dict] | None = None
    flags: dict[str, bool] = {}
    # A source with no bulk context (plain REST) answers none of the
    # GraphQL-only sections by design — that is not a degradation, so the
    # completeness map reads complete (no per-item fetch_log noise, the PR
    # #37 review rule) while the None PRESENCE signals keep every stored
    # link edge / event / commit row untouched.
    rest_source = provided is None
    timeline_complete = rest_source
    if provided is not None:
        provided_timeline = provided.get("timeline")
        if isinstance(provided_timeline, list):
            timeline = list(provided_timeline)
            timeline_complete = not provided.get("timeline_incomplete")
        # A carried NULL timeline (no production mapper emits one) stays
        # ABSENT: presence None keeps stored item_events untouched, the
        # conservative direction (final-critic note).
        provided_links = provided.get("links")
        if isinstance(provided_links, dict):
            links = provided_links
            # The overflow marker arrives as a LIST of connection names from
            # the production mapper; the legacy BOOLEAN form (recorded
            # bundles, fixtures) means every connection overflowed.
            links_incomplete = provided.get("links_incomplete")
        provided_commits = provided.get("pr_commits")
        if isinstance(provided_commits, list):
            pr_commits = list(provided_commits)
        if provided.get("timeline_incomplete"):
            flags["timeline_incomplete"] = True
        if provided.get("closing_refs_incomplete"):
            flags["closing_refs_incomplete"] = True
        if provided.get("pr_commits_incomplete"):
            flags["pr_commits_incomplete"] = True
        overflowed = provided.get("links_incomplete")
        if overflowed:
            names = (
                overflowed
                if isinstance(overflowed, list)
                else sorted(
                    {
                        name
                        for name in (
                            "blocked_by",
                            "parent",
                            "duplicate_of",
                            "open_prs",
                        )
                        if name in (links or {})
                    }
                )
                or ["links"]
            )
            for name in names:
                flags[f"links_overflow_{name}"] = True
    complete["timeline"] = timeline_complete
    if rest_source:
        complete["links_blocked_by"] = True
        complete["links_parent"] = True
        complete["links_duplicate_of"] = True
        complete["links_open_prs"] = True
        complete["pr_commits"] = True
    else:
        complete["links_blocked_by"] = _connection_complete(links, "blocked_by", links_incomplete)
        complete["links_parent"] = _connection_complete(links, "parent", links_incomplete)
        complete["links_duplicate_of"] = _connection_complete(links, "duplicate_of", links_incomplete)
        complete["links_open_prs"] = _connection_complete(links, "open_prs", links_incomplete)
        complete["pr_commits"] = pr_commits is not None and not provided.get(
            "pr_commits_incomplete"
        )
    complete["pull"] = (pull_raw is not None) or kind != "pr"
    if has_recording:
        # The recording's completeness, verbatim, for every key it names
        # (issue #25) — a recorded False overrides the computed True for a
        # provided section, exactly as a recorded True overrides a computed
        # False. Content always comes from the recording; only the map is
        # overridden here.
        for name in (
            *_CHILD_FALLBACK,
            "files_inventory",
            "pull",
            "timeline",
            "links_blocked_by",
            "links_parent",
            "links_duplicate_of",
            "links_open_prs",
            "pr_commits",
        ):
            if name in recorded_complete:
                complete[name] = bool(recorded_complete[name])
    # A malformed recorded payload cannot prove a complete inventory, even
    # when its accompanying replay metadata claims completeness.
    complete["files_inventory"] = (
        complete["files_inventory"] and _valid_file_inventory(sections["files"])
    )
    return (
        pull_raw,
        sections["issue_comments"],
        sections["review_comments"],
        sections["reviews"],
        sections["files"],
        timeline,
        flags,
        complete,
        links,
        links_incomplete,
        pr_commits,
    )


def _mark_gone_stmts(
    conn: sqlite3.Connection, repo: str, number: int, verdict: str, note: str
) -> None:
    """The deletion-verdict statements, with NO transaction of their own, so a
    caller can fold them into an ingest transaction (issue #229 SC-5)."""
    def mark() -> None:
        if change_tracking.active(conn):
            change_tracking.track_item(conn, repo, number)
        conn.execute(
            "UPDATE items SET state = ?, state_reason = ? "
            "WHERE repo = ? AND number = ?",
            (verdict, f"marked {verdict}: {note}", repo, number),
        )
    change_tracking.run_tracked(conn, mark)
    if _attempt_items_available(conn):
        conn.execute(
            "DELETE FROM sync_attempt_items WHERE repo = ? AND number = ?",
            (repo, number),
        )
    record_unavailable_connections(conn, repo, number)
    log_fetch(conn, repo, "item", str(number), note=f"marked {verdict}: {note}", status=None)


def _mark_gone(
    conn: sqlite3.Connection, repo: str, number: int, verdict: str, note: str,
    *, sidecar_token: str | None = None, sidecar_dir: Path | None = None,
    sidecar_handle: TextIO | None = None, sidecar_offset: int | None = None,
) -> None:
    """Record a deletion verdict in place (issue #5 AC5): items.state changes,
    the row stays (edges pointing at it survive), and a fetch_log trail names
    the verdict with a null http_status (no fetch happened on this row).
    `sidecar_token` binds a flushed gone bundle to this commit (issue #229
    SC-5): the token is stored in the SAME transaction under the sidecar's own
    key, so a crash before the commit leaves the bundle unacknowledged and
    replay refuses it, and a second sidecar cannot invalidate it (R21)."""
    try:
        conn.execute("BEGIN IMMEDIATE")
        _mark_gone_stmts(conn, repo, number, verdict, note)
        if sidecar_token is not None and sidecar_dir is not None:
            set_meta(conn, _sidecar_token_key(repo, sidecar_dir), sidecar_token)
        conn.commit()
    except BaseException:
        # Cleanup must not mask the transaction fault; an untruncated tail is
        # still fail-closed (settlement re-checks it on the next open).
        try:
            conn.rollback()
            if sidecar_handle is not None and sidecar_offset is not None:
                _truncate_jsonl_bundle(sidecar_handle, sidecar_offset)
        except BaseException:
            pass
        raise


#: children_complete keys whose False state means a per-item fetch fallback
#: happened (the per-item "children incomplete" fetch_log note). The v10
#: connection gates are deliberately absent: an absent connection is not a
#: per-item fallback.
_LOGGABLE_SECTIONS = frozenset({*_CHILD_FALLBACK, "pull", "timeline"})


def _gone_children_complete() -> dict[str, bool]:
    """The all-False completeness map for a gone item (issue #23): no section
    was answered — there is nothing behind a 404/410."""
    return {
        **{name: False for name in _CHILD_FALLBACK},
        "pull": False,
        "timeline": False,
        "links_blocked_by": False,
        "links_parent": False,
        "links_duplicate_of": False,
        "links_open_prs": False,
        "pr_commits": False,
    }


def _stored_list_raw(conn: sqlite3.Connection, repo: str, number: int) -> dict | None:
    """The stored item's original issues-list payload, for recording a
    deletion of an item whose fetch payload is not at hand (deletion oracle,
    targeted refresh of a vanished number — PR #37 review)."""
    row = conn.execute(
        "SELECT raw_json FROM items WHERE repo = ? AND number = ?", (repo, number)
    ).fetchone()
    if row is None or not row["raw_json"]:
        return None
    try:
        payload = json.loads(row["raw_json"])
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _write_gone_bundle(
    jsonl_handle: TextIO | None,
    number: int,
    list_raw: dict | None,
    gone_note: str,
    verdict: str = "deleted",
    token: str | None = None,
    owner: str | None = None,
) -> None:
    """Record a deletion in the sidecar so replay reproduces the final state
    (PR #37 review: every real deletion shape must reach the replay). A
    deletion with no recoverable payload (item never stored) has nothing to
    resurrect and gets no record. `token` binds the bundle to the mark's commit
    (issue #229 SC-5) so a crash before the mark cannot leave replay deleting an
    item the store still holds live. `owner` binds the bundle to its
    repository+database (issue #229 SC-4/R22) so settlement never truncates it
    as another owner's orphan."""
    if list_raw is None:
        return
    _write_jsonl(
        jsonl_handle,
        "item_bundle",
        {
            "number": number,
            "token": token,
            "item": list_raw,
            "pull": None,
            "issue_comments": [],
            "review_comments": [],
            "reviews": [],
            "files": [],
            "timeline": [],
            # Nothing was answered behind the 404/410 (issue #23/#25): the
            # recorded map makes that explicit so replay never tombstones a
            # gone item's children.
            "children_complete": _gone_children_complete(),
            "gone": True,
            "gone_status": None,
            "gone_note": gone_note,
            "gone_verdict": verdict,
            "owner": owner,
        },
    )


def _ingest_and_mark_gone(
    conn: sqlite3.Connection,
    repo: str,
    list_raw: dict,
    number: int,
    exc_status: int,
    *,
    include_patches: bool,
    jsonl_handle: TextIO | None,
    advance_watermark: bool,
    note: str | None = None,
    verdict: str = "deleted",
) -> int:
    """The first-sighting 404/410 path, shared by live per-item errors and
    replayed gone bundles (issue #23) so both produce byte-identical
    `state_reason` values.

    A first-sighting 404 stores the listing payload so the marking is
    truthful and the watermark advances past it. An item that was ALREADY
    stored keeps its children and edges: ingest_item replaces child rows and
    rebuilt edges from scratch, so re-ingesting with empty children would
    destroy the last local copy of a deleted item's discussion. This matches
    the oracle path, which marks without touching children. Returns 1 when a
    first-sighting ingest happened, 0 otherwise."""
    exists = conn.execute(
        "SELECT 1 FROM items WHERE repo = ? AND number = ?",
        (repo, number),
    ).fetchone() is not None
    gone_note = note or f"GitHub returned HTTP {exc_status} while fetching item data"
    # Bind the gone bundle to the mark's commit by a token (issue #229 SC-5).
    # The verdict, the token and the flushed bundle must agree at EVERY commit:
    # a crash between them must not leave replay deleting an item the store
    # still holds live (or a live shell/watermark with no verdict). So the
    # bundle is written and the token bound INSIDE the same transaction as the
    # ingest / watermark bump, and the acknowledgement follows the commit.
    _gone_token = uuid.uuid4().hex if jsonl_handle is not None else None
    _sidecar_dir = _sidecar_dir_of(jsonl_handle)
    _gone_owner = _sidecar_owner(conn, repo)
    _gone_offset = None
    # Every sidecar writer shares one serialization boundary (issue #229 SC-4):
    # the gone bundle's append, commit and acknowledgement run under the same
    # write lock the item and torn paths hold, so a concurrent writer's rollback
    # truncate can never delete this bundle. The lock is released exactly once
    # by the context manager, even if the ingest or the ack raises.
    with _sidecar_write_lock(jsonl_handle):
        # Settle any unresolved tail from another writer UNDER the lock before
        # appending the gone bundle, so it cannot bury (or be buried with) an
        # orphan (R30/SC-4). Cheap tail-only settlement.
        _settle_sidecar_for_handle(conn, jsonl_handle, repo)
        if jsonl_handle is not None:
            jsonl_handle.seek(0, os.SEEK_END)
            _gone_offset = jsonl_handle.tell()
        if not exists:
            conn.execute("BEGIN IMMEDIATE")
            try:
                change_tracking.run_tracked(conn, lambda: ingest_item(
                    conn, repo, list_raw,
                    pull_raw=None,
                    issue_comments=[], review_comments=[],
                    reviews=[], files=[],
                    include_patches=include_patches,
                    children_complete=_gone_children_complete(),
                    advance_watermark=advance_watermark,
                ))
                _mark_gone_stmts(conn, repo, number, verdict, gone_note)
                if _gone_token is not None and _sidecar_dir is not None:
                    set_meta(conn, _sidecar_token_key(repo, _sidecar_dir), _gone_token)
                _write_gone_bundle(jsonl_handle, number, list_raw, gone_note,
                                   token=_gone_token, owner=_gone_owner)
                conn.commit()
            except BaseException:
                try:
                    conn.rollback()
                    if jsonl_handle is not None and _gone_offset is not None:
                        _truncate_jsonl_bundle(jsonl_handle, _gone_offset)
                except BaseException:
                    pass
                raise
            ingested_here = 1
        else:
            ingested_here = 0
            conn.execute("BEGIN IMMEDIATE")
            try:
                if advance_watermark:
                    # Advance the watermark past the marked item without
                    # re-ingesting: otherwise every later run re-lists it until
                    # its updated_at ages past the watermark. Targeted runs never
                    # advance it.
                    bump_watermark(conn, repo, list_raw.get("updated_at"))
                _mark_gone_stmts(conn, repo, number, verdict, gone_note)
                if _gone_token is not None and _sidecar_dir is not None:
                    set_meta(conn, _sidecar_token_key(repo, _sidecar_dir), _gone_token)
                # An already-stored deletion must reach the sidecar too, or replay
                # resurrects the deleted item (PR #37 review): the listing payload
                # in hand IS the item's last recorded list payload.
                _write_gone_bundle(jsonl_handle, number, list_raw, gone_note,
                                   token=_gone_token, owner=_gone_owner)
                conn.commit()
            except BaseException:
                try:
                    conn.rollback()
                    if jsonl_handle is not None and _gone_offset is not None:
                        _truncate_jsonl_bundle(jsonl_handle, _gone_offset)
                except BaseException:
                    pass
                raise
        if jsonl_handle is not None:
            _acknowledge_sidecar_bundle(jsonl_handle, _gone_token)
        return ingested_here


def _assert_repository_readable(source: GitHubSource, repo: str) -> None:
    """Refuse per-item 404 verdicts when the REPOSITORY cannot be read.

    Every requested number answering 404/410 is ambiguous: the repository
    itself is unreachable (private, renamed, deleted) or every requested
    item is genuinely gone. Per-item verdicts built from an access failure
    would fabricate deletions, so ONE repository-level read decides it when
    the source can answer (issue #66 AC5). A source with no such read is
    treated as unreachable — fail-safe: change nothing and name the
    repository-access failure. A probe error that is not a plain 404/410 is
    neither verdict and is reported as its own failure."""
    probe = getattr(source, "probe_repository", None)
    readable: bool | None = None
    if callable(probe):
        try:
            readable = bool(_call_with_rate_retry(probe))
        except GitHubError as exc:
            raise SyncError(
                f"repository {repo} could not be read: {exc}"
            ) from exc
    if readable is not True:
        raise SyncError(
            f"repository {repo} is not readable: every requested item"
            " answered HTTP 404/410 (the repository may be private,"
            " renamed, or unreachable)"
        )


def _number_of(raw: object) -> int | None:
    if isinstance(raw, dict) and "number" in raw:
        return strict_int(raw["number"])
    return None


def _is_transfer_candidate(number: int, payload: object) -> bool:
    """Admit only typed numbered rows to repository-transfer identity checks."""
    payload_number = _number_of(payload)
    return (
        isinstance(payload, dict)
        and payload_number is not None
        and (payload_number != 0 or number == 0)
    )


def _transfer_check(conn: sqlite3.Connection, source: GitHubSource, repo: str):
    """Cache identity for the main listing walk, where a mismatch only skips a row."""
    canonical: str | None = None

    def transferred(number: int, row: dict) -> bool:
        nonlocal canonical
        try:
            # Legacy imports may explicitly request item zero. Only that
            # exact row may carry /0, and its owner must still be checked.
            reported = item_repository(row, legacy_zero=number == 0 and _number_of(row) == 0)
        except RepoError as exc:
            raise SyncError(f"ambiguous repository for #{number}: {exc}") from exc
        if reported is None or reported == repo.lower():
            return False
        # A redirected item can keep BOTH its number and its database ID.
        # Resolve the repository independently, not through the issue URL.
        lookup = getattr(source, "canonical_repository", None)
        if callable(lookup):
            if canonical is None:
                try:
                    full = _call_with_rate_retry(lookup)
                    if not isinstance(full, str):
                        raise RepoError("missing repository full_name")
                    canonical = validate_slug(full)
                except (GitHubError, RepoError) as exc:
                    raise SyncError(f"repository {repo} could not be identified: {exc}") from exc
            return reported != canonical
        # Offline sources may have no repository read. Only an unchanged
        # number AND an existing matching issues-list ID can support a rename.
        prior = conn.execute(
            "SELECT id FROM items WHERE repo = ? AND number = ?", (repo, number)
        ).fetchone()
        return not (
            _number_of(row) == number and prior is not None and prior[0] is not None
            and strict_int(row.get("id")) == prior[0]
        )

    return transferred


def _confirm_transfer_candidates(
    conn: sqlite3.Connection,
    source: GitHubSource,
    repo: str,
    candidates: list[tuple[int, dict]],
    reread: Callable[[list[int]], dict],
) -> tuple[set[int], dict[int, dict]]:
    """Confirm ambiguous exact-number redirects between two item reads.

    The caller supplies only the first item reads (R1). One current-repository
    lookup is made for this batch, followed by a batched R2 read of candidates
    whose R1 identity still disagrees with that lookup. Torn retries call this
    helper with one candidate at a time, so every check gets a fresh lookup.
    """
    moved: set[int] = set()
    pending: list[tuple[int, dict, str]] = []
    lookup = getattr(source, "canonical_repository", None)

    if not callable(lookup):
        transferred = _transfer_check(conn, source, repo)
        for number, row in candidates:
            if transferred(number, row):
                moved.add(number)
        return moved, {}

    for number, row in candidates:
        try:
            reported = item_repository(
                row,
                legacy_zero=number == 0 and _number_of(row) == 0,
            )
        except RepoError as exc:
            raise SyncError(f"ambiguous repository for #{number}: {exc}") from exc
        if reported is None or reported == repo.lower():
            continue
        pending.append((number, row, reported))

    if not pending:
        return moved, {}

    try:
        full = _call_with_rate_retry(lookup)
        if not isinstance(full, str):
            raise RepoError("missing repository full_name")
        canonical = validate_slug(full)
    except Exception as exc:
        raise SyncError(f"repository {repo} could not be identified: {exc}") from exc

    needs_reread = [candidate for candidate in pending if candidate[2] != canonical]
    if not needs_reread:
        return moved, {}

    numbers = sorted({number for number, _row, _reported in needs_reread})
    try:
        results = reread(numbers)
    except Exception as exc:
        first_number = numbers[0]
        raise SyncError(
            f"repository identity for #{first_number} could not be confirmed: {exc}"
        ) from exc
    if not isinstance(results, dict):
        raise SyncError(
            f"repository identity for #{numbers[0]} could not be confirmed: "
            "the item reread was not a response map"
        )

    refreshed: dict[int, dict] = {}
    for number, _row, reported in needs_reread:
        entry = results.get(number)
        row = entry[0] if isinstance(entry, tuple) and len(entry) > 1 else (
            entry if isinstance(entry, dict) else None
        )
        status = entry[1] if isinstance(entry, tuple) and len(entry) > 1 else None
        if status is not None and (
            not isinstance(status, int) or status < 200 or status >= 300
        ):
            raise SyncError(
                f"repository identity for #{number} could not be confirmed: "
                f"HTTP {status}"
            )
        if not isinstance(row, dict):
            detail = f"HTTP {status}" if status is not None else "no item row"
            raise SyncError(
                f"repository identity for #{number} could not be confirmed: {detail}"
            )
        if not _is_transfer_candidate(number, row):
            raise SyncError(
                f"repository identity for #{number} could not be confirmed: "
                "the item reread did not provide a valid number"
            )
        try:
            reread_repo = item_repository(
                row,
                legacy_zero=number == 0 and _number_of(row) == 0,
            )
        except RepoError as exc:
            raise SyncError(f"ambiguous repository for #{number}: {exc}") from exc
        if reread_repo == canonical:
            if _number_of(row) != number:
                raise SyncError(
                    f"repository identity for #{number} could not be confirmed: "
                    "the current-repository item reread returned another number"
                )
            refreshed[number] = row
        elif reread_repo == reported:
            moved.add(number)
        else:
            detail = reread_repo if reread_repo is not None else "missing repository identity"
            raise SyncError(
                f"repository identity for #{number} changed during confirmation: "
                f"R1={reported}, lookup={canonical}, R2={detail}"
            )

    return moved, refreshed


def _mark_transfer(
    conn: sqlite3.Connection, repo: str, number: int, jsonl_handle: TextIO | None,
) -> None:
    """Keep the last local evidence, never the redirected item or its children."""
    note = "exact-number response belongs to a different repository"
    stored = conn.execute(
        "SELECT 1 FROM items WHERE repo = ? AND number = ?", (repo, number)
    ).fetchone()
    if stored is not None:
        # Transfer verdicts share the v16 gone-record commit boundary: an
        # uncommitted new bundle must not masquerade as a legacy replay record.
        _gone_token = uuid.uuid4().hex if jsonl_handle is not None else None
        with _sidecar_write_lock(jsonl_handle):
            _settle_sidecar_for_handle(conn, jsonl_handle, repo)
            _gone_offset = None
            if jsonl_handle is not None:
                jsonl_handle.seek(0, os.SEEK_END)
                _gone_offset = jsonl_handle.tell()
            _write_gone_bundle(
                jsonl_handle, number, _stored_list_raw(conn, repo, number), note, "transferred",
                token=_gone_token, owner=_sidecar_owner(conn, repo),
            )
            _mark_gone(
                conn, repo, number, "transferred", note,
                sidecar_token=_gone_token, sidecar_dir=_sidecar_dir_of(jsonl_handle),
                sidecar_handle=jsonl_handle, sidecar_offset=_gone_offset,
            )
            if jsonl_handle is not None:
                _acknowledge_sidecar_bundle(jsonl_handle, _gone_token)
    else:
        conn.execute("BEGIN IMMEDIATE")
        try:
            log_fetch(conn, repo, "item", str(number),
                      note=f"skipped transferred item: {note}, never stored")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def _targeted_listing(source: GitHubSource):
    """Restart a fallback listing without changing the targeted run's floor."""
    budget = _ReadRetryBudget()
    while True:
        try:
            yield from source.list_issues(None)
            return
        except GitHubError as exc:
            if not budget.wait(exc):
                raise


def _numbered_payloads(
    conn: sqlite3.Connection,
    source: GitHubSource,
    repo: str,
    wanted: set[int],
    include_patches: bool,
    jsonl_handle: TextIO | None,
    *,
    state: dict,
):
    """Listing payloads for a targeted refresh (issue #23).

    A source with `get_issues` fetches exactly those items (same endpoint
    family as the listing, so payload identity is preserved); a number that
    404s goes through the same ingest-and-mark path as a live per-item 404 -
    or, when never stored, only leaves a fetch_log note. A source WITHOUT
    `get_issues` (test fakes, replay) falls back to an UNFILTERED listing -
    the stored watermark is ignored, so explicitly requested items older than
    it are still found - filtered per page to the requested numbers.

    When an item reports another repository, the current repository lookup
    follows its first read. Any remaining mismatch is reread in one batch
    before the shell is yielded; unresolved identity aborts before ingest."""
    getter = getattr(source, "get_issues", None)
    if callable(getter):
        results = _call_with_rate_retry(getter, sorted(wanted), retry_transient=True) or {}
        # Repository reachability (issue #66 AC5): when EVERY requested
        # number answers 404/410, either the repository itself is
        # unreadable (private, renamed, deleted) or every requested item is
        # genuinely gone — the two are indistinguishable from the item
        # paths alone, and per-item verdicts built from an access failure
        # would fabricate deletions. ONE repository-level read decides it
        # when the source can answer; a source that cannot is treated as
        # unreachable, which changes nothing and fails loudly.
        if results and all(
            isinstance(entry, tuple)
            and len(entry) > 1
            and entry[1] in (404, 410)
            for entry in results.values()
        ):
            _assert_repository_readable(source, repo)
        candidates: list[tuple[int, dict]] = []
        for n in sorted(wanted):
            entry = results.get(n)
            payload = entry[0] if isinstance(entry, tuple) and len(entry) > 1 else (
                entry if isinstance(entry, dict) else None
            )
            if _is_transfer_candidate(n, payload):
                candidates.append((n, payload))

        def reread(numbers: list[int]) -> dict:
            return _call_with_rate_retry(
                getter, numbers, retry_transient=True
            ) or {}

        moved, refreshed = _confirm_transfer_candidates(
            conn, source, repo, candidates, reread,
        )
        for n, payload in refreshed.items():
            results[n] = (payload, 200)

        shells: list[dict] = []
        for n in sorted(wanted):
            entry = results.get(n)
            payload = entry[0] if isinstance(entry, tuple) and len(entry) > 1 else (
                entry if isinstance(entry, dict) else None
            )
            if isinstance(payload, dict):
                if n not in moved and _number_of(payload) == n:
                    shells.append(payload)
        if shells:
            yield shells
        for n in sorted(wanted):
            if n in moved:
                _mark_transfer(conn, repo, n, jsonl_handle)
                state["target_unavailable"].add(n)
                continue
            entry = results.get(n)
            payload = entry[0] if isinstance(entry, tuple) and len(entry) > 1 else (
                entry if isinstance(entry, dict) else None
            )
            status = entry[1] if isinstance(entry, tuple) and len(entry) > 1 else None
            if isinstance(payload, dict):
                if _number_of(payload) != n:
                    _record_malformed_row(
                        conn, repo, f"exact-number response did not identify #{n}",
                        None, None, unobserved_number=n,
                    )
                    state["malformed_seen"] = True
                continue
            if status in (404, 410):
                state["target_unavailable"].add(n)
            if status is None and entry is not None:
                # Issue #88: a response for a REQUESTED number that is not a
                # listing row (get_issues maps a non-dict 200 payload to
                # exactly this (None, None) shape). It is a malformed
                # observation: record it, pin the recovery floor from the
                # beginning (a targeted run's watermark may be newer than
                # the row, so it is not a safe candidate) and keep the run
                # incomplete. An entry the source did not return at all
                # (entry is None) keeps the legacy missing-number notes.
                _record_malformed_row(
                    conn, repo,
                    f"exact-number response was not a listing row ({n})",
                    None, None, unobserved_number=n,
                )
                state["malformed_seen"] = True
                continue
            exists = conn.execute(
                "SELECT 1 FROM items WHERE repo = ? AND number = ?", (repo, n)
            ).fetchone() is not None
            if exists and status in (404, 410):
                # The recorded reason carries the REAL status the source
                # reported — never a hardcoded one (issue #23 review).
                gone_note = f"GitHub returned HTTP {status} while fetching item data"
                _gone_token = uuid.uuid4().hex if jsonl_handle is not None else None
                # Share the sidecar write lock with every other writer (SC-4).
                with _sidecar_write_lock(jsonl_handle):
                    # Settle any unresolved tail from another writer UNDER the
                    # lock before appending (R30/SC-4). Cheap tail-only settle.
                    _settle_sidecar_for_handle(conn, jsonl_handle, repo)
                    _gone_offset = None
                    if jsonl_handle is not None:
                        jsonl_handle.seek(0, os.SEEK_END)
                        _gone_offset = jsonl_handle.tell()
                    _write_gone_bundle(
                        jsonl_handle, n, _stored_list_raw(conn, repo, n), gone_note,
                        token=_gone_token, owner=_sidecar_owner(conn, repo),
                    )
                    _mark_gone(conn, repo, n, "deleted", gone_note, sidecar_token=_gone_token,
                               sidecar_dir=_sidecar_dir_of(jsonl_handle),
                               sidecar_handle=jsonl_handle, sidecar_offset=_gone_offset)
                    if jsonl_handle is not None:
                        _acknowledge_sidecar_bundle(jsonl_handle, _gone_token)
            elif exists:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    log_fetch(conn, repo, "item", str(n),
                              note="skipped missing number: stored, but the source "
                                   "returned no usable payload this run")
                    record_unavailable_connections(conn, repo, n)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            else:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    log_fetch(conn, repo, "item", str(n),
                              note="skipped missing number: not found and never stored")
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
        return
    found: set[int] = set()
    malformed_seen = False
    for page in _targeted_listing(source):
        batch = []
        for raw in _batch(page):
            number = _number_of(raw)
            if number is None:
                # Issue #88: a listing element without a genuine integer
                # number is malformed on EVERY source, not only the
                # exact-number seam. Record it (one transaction), pin the
                # recovery floor and route the flag into the run state so
                # the finalizer cannot certify completeness; the local flag
                # still suppresses deletion verdicts for this run — a shell
                # that cannot be matched may BE a requested number, so
                # absence evidence is incomplete (PR #37 review).
                #
                # The run_floor argument is None — never this targeted
                # run's start: the fallback lists from the beginning, so a
                # row with no usable timestamp may be OLDER than the stored
                # watermark, and a run-start pin would let the next ordinary
                # walk skip it. A dict row's own non-empty updated_at stays
                # the precise candidate inside _pin_malformed_floor (the
                # established #88 rule); None is the unattributable case.
                reason, _row_number = _malformed_listing(raw)
                _record_malformed_row(
                    conn, repo, reason or "unmatchable listing row", raw,
                    None,
                )
                malformed_seen = True
                state["malformed_seen"] = True
                continue
            if number in wanted:
                batch.append(raw)
        found.update(n for n in (_number_of(raw) for raw in batch) if n is not None)
        if batch:
            yield batch
    for n in sorted(wanted - found):
        exists = conn.execute(
            "SELECT 1 FROM items WHERE repo = ? AND number = ?", (repo, n)
        ).fetchone() is not None
        if exists and not malformed_seen:
            gone_note = "absent from the full listing during a requested refresh"
            _gone_token = uuid.uuid4().hex if jsonl_handle is not None else None
            # Share the sidecar write lock with every other writer (SC-4).
            with _sidecar_write_lock(jsonl_handle):
                # Settle any unresolved tail from another writer UNDER the
                # lock before appending (R30/SC-4). Cheap tail-only settle.
                _settle_sidecar_for_handle(conn, jsonl_handle, repo)
                _gone_offset = None
                if jsonl_handle is not None:
                    jsonl_handle.seek(0, os.SEEK_END)
                    _gone_offset = jsonl_handle.tell()
                _write_gone_bundle(
                    jsonl_handle, n, _stored_list_raw(conn, repo, n), gone_note,
                    token=_gone_token, owner=_sidecar_owner(conn, repo),
                )
                _mark_gone(conn, repo, n, "deleted", gone_note, sidecar_token=_gone_token,
                           sidecar_dir=_sidecar_dir_of(jsonl_handle),
                           sidecar_handle=jsonl_handle, sidecar_offset=_gone_offset)
                if jsonl_handle is not None:
                    _acknowledge_sidecar_bundle(jsonl_handle, _gone_token)
            state["target_unavailable"].add(n)
        elif exists:
            conn.execute("BEGIN IMMEDIATE")
            try:
                log_fetch(conn, repo, "item", str(n),
                          note="skipped missing number: listing contained entries "
                               "this refresh could not match")
                record_unavailable_connections(conn, repo, n)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        else:
            conn.execute("BEGIN IMMEDIATE")
            try:
                log_fetch(conn, repo, "item", str(n),
                          note="skipped missing number: not found and never stored")
                conn.commit()
            except Exception:
                conn.rollback()
                raise


def _resolve_torn_row(source: GitHubSource, list_raw: dict, pull_ts: str) -> dict | None:
    """Re-fetch the listing row until it is at least as new as the pull
    payload's facts (issue #65 AC6): a stored row must never mix an older
    listing snapshot with a newer pull payload. Bounded at
    _MAX_ITEM_REFRESHES attempts; None means the listing stayed stale — or
    the refresh itself degraded mid-loop — and the caller skips the item
    (recording it in the durable pending set) rather than storing the
    forbidden mixture.

    Every return of a row is a row PROVEN at least as new as `pull_ts`.
    Nothing else may come back: the original row is stale by the caller's
    own trigger, a row from an earlier attempt is stale by construction
    (the loop continued past it), and a non-dict answer (a mid-refresh
    404/410, a degraded payload) is not evidence of anything — so all three
    resolve to None, and `_retry_torn_pending` discharges the number later
    (a 404 there becomes a proper deletion)."""
    number = int(list_raw["number"])
    getter = getattr(source, "get_issues", None)
    if not callable(getter):
        # No refresh seam: the tear cannot be resolved, so it must not be
        # stored (the original row is the stale half of the mixture).
        return None
    current: dict | None = None
    for _ in range(_MAX_ITEM_REFRESHES):
        results = _call_with_rate_retry(getter, [number], retry_transient=True) or {}
        entry = results.get(number)
        row = entry[0] if isinstance(entry, tuple) and len(entry) > 1 else (
            entry if isinstance(entry, dict) else None
        )
        if not isinstance(row, dict) or _number_of(row) != number:
            # A degraded or wrong-identity answer is not an observation: returning `current` here would
            # hand the caller a provably stale row to pair with the newer
            # pull payload — the exact mixture AC6 forbids. Skip instead.
            return None
        row_ts = row.get("updated_at")
        if isinstance(row_ts, str) and row_ts >= pull_ts:
            return row
        current = row
    return None


def _retry_torn_pending(
    conn: sqlite3.Connection,
    source: GitHubSource,
    repo: str,
    numbers: list[int],
    include_patches: bool,
    seen_numbers: set[int],
    jsonl_handle: TextIO | None,
    run_floor: str | None,
    *,
    jsonl_path: Path | None = None,
) -> tuple[int, bool]:
    """Refresh the torn-pending numbers through the exact-number seam
    (issue #66 AC5): a listing row that has caught up ingests normally and
    leaves the pending set; one still skewed against its pull payload
    stays pending for the next run. A later healthy item's watermark
    advance can therefore never seal a skipped item.

    A mismatched owner is checked against a fresh repository lookup after its
    item read. If the item still disagrees, one reread must establish either
    the rename or a stable transfer before the retry obligation can clear.

    A number the source now answers 404/410 is NOT still torn — the item
    is gone, and the plan's rule is that a 404 during the refresh follows
    the existing per-item error path (the item is not lost): the
    repository-read gate first (an unreadable repository must never
    fabricate a deletion), then the same ingest-and-mark + sidecar bundle
    every other deletion shape writes, then the pending row clears so the
    number stops costing an exact-number fetch on every future run.

    Returns ``(ingested, malformed_seen)``: a refreshed row that cannot be
    parsed (issue #88) is recorded and pinned, its pending row SURVIVES, and
    the malformed flag reaches the caller's finalization so the run cannot
    certify completeness. A pre-v12 store aborts loudly inside the recorder
    rather than finishing clean."""
    getter = getattr(source, "get_issues", None)
    if not callable(getter):
        return 0, False
    ingested = 0
    malformed_seen = False
    floor_pinned = False
    for n in numbers:
        results = _call_with_rate_retry(getter, [n], retry_transient=True) or {}
        entry = results.get(n)
        row = entry[0] if isinstance(entry, tuple) and len(entry) > 1 else (
            entry if isinstance(entry, dict) else None
        )
        status = entry[1] if isinstance(entry, tuple) and len(entry) > 1 else None
        if isinstance(row, dict):
            moved, refreshed = _confirm_transfer_candidates(
                conn,
                source,
                repo,
                [(n, row)] if _is_transfer_candidate(n, row) else [],
                lambda candidates: _call_with_rate_retry(
                    getter, candidates, retry_transient=True
                ) or {},
            )
            if n in moved:
                _mark_transfer(conn, repo, n, jsonl_handle)
                clear_pending(conn, repo, [n], "torn")
                continue
            if n in refreshed:
                row = refreshed[n]
            reason, row_number = _malformed_listing(row)
            if reason is None and row_number != n:
                reason = f"torn retry response did not identify #{n}"
            if reason is not None:
                # Issue #88: validate immediately before ingest on the torn
                # retry path too. The pending row keeps the durable debt; the
                # floor + error keep the run from certifying completeness.
                _record_malformed_row(
                    conn, repo, reason, row, run_floor, unobserved_number=n,
                )
                malformed_seen = True
                continue
        if not isinstance(row, dict):
            if status is None and entry is not None:
                # PRR-004: a torn-retry failure is never silent. A response
                # for an owed number that is not a listing row (a non-dict
                # 200 payload maps to exactly this (None, None) shape) leaves
                # the pending row standing — it already holds the durable
                # debt, so no floor pin is needed — but the fault gets a log
                # row and last_error so the readiness verdict cannot read
                # clean while every retry of the owed number is failing.
                conn.execute("BEGIN IMMEDIATE")
                try:
                    log_fetch(
                        conn, repo, "item", str(n),
                        note="torn retry: exact-number response was not a"
                             " listing row",
                        status=None,
                    )
                    record_unavailable_connections(conn, repo, n)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                set_last_error(
                    conn, repo,
                    "torn retry: the source returned no usable listing row"
                    f" for #{n}; the pending obligation survives",
                )
                # set_last_error's upsert opens an implicit transaction;
                # commit it before the next write_pending (BEGIN IMMEDIATE).
                conn.commit()
            if status in (404, 410):
                _assert_repository_readable(source, repo)
                gone_note = (
                    f"GitHub returned HTTP {status} while fetching item data"
                )
                stored = _stored_list_raw(conn, repo, n)
                if stored is not None:
                    _gone_token = (
                        uuid.uuid4().hex if jsonl_handle is not None else None
                    )
                    # Share the sidecar write lock with every other writer (SC-4).
                    with _sidecar_write_lock(jsonl_handle):
                        # Settle any unresolved tail from another writer UNDER
                        # the lock before appending (R30/SC-4). Cheap tail-only.
                        _settle_sidecar_for_handle(conn, jsonl_handle, repo)
                        _gone_offset = None
                        if jsonl_handle is not None:
                            jsonl_handle.seek(0, os.SEEK_END)
                            _gone_offset = jsonl_handle.tell()
                        _write_gone_bundle(
                            jsonl_handle, n, stored, gone_note,
                            "deleted" if status == 404 else "transferred",
                            token=_gone_token, owner=_sidecar_owner(conn, repo),
                        )
                        _mark_gone(conn, repo, n,
                                   "deleted" if status == 404 else "transferred",
                                   gone_note, sidecar_token=_gone_token,
                                   sidecar_dir=_sidecar_dir_of(jsonl_handle),
                                   sidecar_handle=jsonl_handle, sidecar_offset=_gone_offset)
                        if jsonl_handle is not None:
                            _acknowledge_sidecar_bundle(jsonl_handle, _gone_token)
                else:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        log_fetch(
                            conn, repo, "item", str(n),
                            note=(
                                f"skipped pending number: HTTP {status} and"
                                " the item was never stored"
                            ),
                            status=status,
                        )
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
                clear_pending(conn, repo, [n], "torn")
            continue  # unresolved (or gone, now resolved): nothing else to do
        try:
            (pull_raw, issue_comments, review_comments, reviews,
             files, timeline, flags, children_complete,
             links, links_incomplete, pr_commits) = _resolve_children(
                source, row, item_kind(row), include_patches,
            )
        except GitHubError as exc:
            # The debt stays pending for the next run, but the failure is
            # never silent (PR #76 review PRR-004): one fetch_log row with
            # the real status names the fault, and last_error keeps the
            # readiness verdict from reading clean while every retry of the
            # owed number is failing (transport, permission, rate-limit and
            # schema faults alike — a credential loss must not look like a
            # healthy sync).
            conn.execute("BEGIN IMMEDIATE")
            try:
                log_fetch(
                    conn, repo, "item", str(n),
                    note=f"torn retry failed: {exc}",
                    status=getattr(exc, "status", None),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            set_last_error(conn, repo, _error_text(exc))
            # set_last_error's upsert opens an implicit transaction; commit
            # it here or the next write_pending (BEGIN IMMEDIATE) fails
            # with "cannot start a transaction within a transaction".
            conn.commit()
            continue
        pull_ts = (
            pull_raw.get("updated_at") if isinstance(pull_raw, dict) else None
        )
        list_ts = row.get("updated_at")
        if (
            isinstance(pull_ts, str) and isinstance(list_ts, str)
            and pull_ts > list_ts
        ):
            continue  # still torn: stays pending
        if not floor_pinned:
            # This is the first operation in the retry that can advance the
            # watermark. Pin the original listing floor before its transaction;
            # an earlier identity failure therefore leaves no new floor behind.
            _persist_listing_floor(conn, repo, run_floor)
            floor_pinned = True
        # Sidecar lock before the SQLite transaction (R26 order); held across
        # offset capture, bundle append, commit and the rollback truncate/ack,
        # released exactly once in the except/finally paths below (SC-11).
        _sidecar_lock = _sidecar_write_lock(jsonl_handle)
        _sidecar_lock.__enter__()
        _bundle_offset = None
        try:
            # Settle any unresolved tail from another writer UNDER the lock
            # before appending, so an already-open writer cannot bury an
            # unacknowledged bundle (R30/SC-4). Full settlement finds an
            # unresolved bundle of any size. A sidecar-less run has nothing to
            # settle. The bounded helper verifies the open append handle against
            # the path here too, so a torn retry that settles by path while
            # writing through a handle refuses a replaced recording (R36/SC-4).
            if jsonl_path is not None:
                _settle_sidecar_bounded(
                    conn, jsonl_path, repo, handle=jsonl_handle
                )
            conn.execute("BEGIN IMMEDIATE")
            ingest_partial = change_tracking.run_tracked(conn, lambda: ingest_item(
                conn, repo, row,
                pull_raw=pull_raw,
                issue_comments=issue_comments,
                review_comments=review_comments,
                reviews=reviews,
                files=files,
                include_patches=include_patches,
                timeline=timeline,
                children_complete=children_complete,
                links=links,
                links_incomplete=links_incomplete,
                pr_commits=pr_commits,
                advance_watermark=True,
                legacy_zero=n == 0 and _number_of(row) == 0,
            ))
            # Issue #229 R1: a capped inventory is truncated, so it must persist
            # as incomplete and be re-fetched on resume, never skipped — the
            # same invariant the ordinary listing record point applies.
            if len(files) >= 3000:
                flags["files_capped"] = True
            # Issue #229: record the resolved torn item's skip row at its
            # PRESERVED torn ordinal, so the next walk's matching delivery
            # skips it and a later tear never overwrites an earlier
            # observation's row. NULL (a pre-v16 pending row or a tear that
            # predated the column) means "ordinal unknown": record at the
            # reserved occurrence 0, which no listing delivery consults, so the
            # item is re-fetched rather than wrongly skipped. The completeness
            # flag carries the ACTUAL ingest result (ingest_item returns
            # partial=True for a malformed or incomplete observation), not a
            # literal False, so a degraded torn retry is never skipped.
            torn_ord = None
            if "torn_occurrence" in {
                r[1] for r in conn.execute("PRAGMA table_info(sync_pending)")
            }:
                torn_row = conn.execute(
                    "SELECT torn_occurrence FROM sync_pending"
                    " WHERE repo = ? AND number = ? AND reason = 'torn'",
                    (repo, n),
                ).fetchone()
                if torn_row is not None:
                    torn_ord = torn_row["torn_occurrence"]
            _record_attempt_item(
                conn, repo, _current_attempt(conn, repo), n,
                torn_ord if torn_ord is not None else 0,
                row, children_complete, flags, bool(ingest_partial),
                # A torn retry fetches per item, so it records
                # bulk_children=False. The resume skip contract still skips a
                # resolved torn item on its completeness profile (the frozen
                # scenario asserts the skip), so this is not a re-fetch path.
                False, include_patches,
            )
            # The sidecar lock is already held (acquired before BEGIN IMMEDIATE).
            # Seek to the true end of file under the lock before capturing the
            # offset: the append handle is opened once per run, so its tell()
            # cookie can be stale if another writer appended between items
            # (issue #229 SC-4).
            if jsonl_handle is not None:
                jsonl_handle.seek(0, os.SEEK_END)
            _bundle_offset = jsonl_handle.tell() if jsonl_handle is not None else None
            _sidecar_token = uuid.uuid4().hex if jsonl_handle is not None else None
            if jsonl_handle is not None:
                _write_item_bundle(
                    jsonl_handle, n, row, pull_raw,
                    issue_comments, review_comments, reviews, files, timeline,
                    links, links_incomplete, pr_commits, children_complete,
                    include_patches=include_patches,
                    token=_sidecar_token,
                    owner=_sidecar_owner(conn, repo),
                )
                # Bind the commit token in the SAME transaction as the ingest, so
                # it commits (or rolls back) with the item (issue #229). Only a
                # sidecar run writes a token, so a sidecar-less run never
                # overwrites the evidence an outstanding sidecar needs (R21).
                set_meta(conn, _sidecar_token_key(repo, jsonl_path), _sidecar_token)
            # Issue #229 SC-3: clear the torn debt in the SAME transaction as
            # the resolved item, so an interrupt cannot leave a committed item
            # whose pending row still forces a redundant re-fetch next run.
            conn.execute(
                "DELETE FROM sync_pending WHERE repo = ? AND number = ?"
                " AND reason = 'torn'",
                (repo, n),
            )
            conn.commit()
        except BaseException as orig:
            # Cleanup runs under its own guard so a rollback or recovery-marker
            # fault can neither mask the original failure nor skip the lock
            # release: the finally releases the lock unconditionally and the bare
            # `raise` re-raises the ORIGINAL exception (R31/SC-11). A cleanup
            # fault is still OBSERVABLE: it is recorded on the original as a
            # note rather than silently discarded (R31).
            cleanup_fault: BaseException | None = None
            try:
                conn.rollback()
                if jsonl_handle is not None and _bundle_offset is not None:
                    try:
                        _truncate_jsonl_bundle(jsonl_handle, _bundle_offset)
                    except OSError:
                        try:
                            jsonl_handle.write(json.dumps({
                                "recovery": "sidecar-truncation-failed",
                                "offset": _bundle_offset,
                            }) + "\n")
                            jsonl_handle.flush()
                        except OSError:
                            # In-band sentinel failed too: persist the obligation
                            # in a sibling file so a later process still sees it.
                            if jsonl_path is not None:
                                _record_sidecar_recovery(jsonl_path, _bundle_offset)
            except BaseException as cf:
                cleanup_fault = cf
            finally:
                _sidecar_lock.__exit__(None, None, None)
            if cleanup_fault is not None:
                orig.add_note(
                    f"sidecar cleanup fault during rollback: {cleanup_fault!r}"
                )
            raise
        # Post-commit acknowledgement: OUTSIDE the rollback path, so a failed ack
        # never truncates an already-committed bundle (R13). Settlement re-acks.
        # The finally releases the sidecar lock even if the ack raises, so the
        # lock is never retained and the original fault is not masked
        # (issue #229 R27/SC-11).
        try:
            if jsonl_handle is not None:
                _acknowledge_sidecar_bundle(jsonl_handle, _sidecar_token)
        finally:
            _sidecar_lock.__exit__(None, None, None)
        # A resolved torn item is as stored as any listing-ingested item,
        # so it records the same replayable bundle (PR #76 review PRR-011:
        # without it events.jsonl omits a row the store contains and replay
        # cannot reproduce the corpus).
        clear_pending(conn, repo, [n], "torn")
        seen_numbers.add(n)
        ingested += 1
    return ingested, malformed_seen


def _deletion_corroborator(seen_numbers: set[int], candidates: list[int]):
    """The known-live witness factory for the deletion probe (issue #66
    AC3/AC12): a number this run's listing delivered that is not itself a
    candidate, or None when every listed item is a candidate (the all-gone
    window — the probe then falls back to repository reachability)."""

    def corroborator() -> int | None:
        live = sorted(set(seen_numbers) - set(candidates))
        return live[0] if live else None

    return corroborator


def _call_deletion_checker(checker, candidates, corroborator):
    """Invoke the source's deletion oracle, passing the witness ONLY to
    oracles whose signature accepts one (issue #66 AC3): a legacy
    one-argument oracle keeps its exact contract — being handed a second
    argument it never declared would raise TypeError and lose the verdicts.
    Runs under the bounded rate-limit retry so a window cannot fail an
    otherwise-complete run."""
    try:
        takes_witness = (
            len(inspect.signature(checker).parameters) >= 2
        )
    except (TypeError, ValueError):
        takes_witness = False
    if takes_witness:
        return _call_with_rate_retry(checker, candidates, corroborator, retry_transient=True)
    return _call_with_rate_retry(checker, candidates, retry_transient=True)


def _deletion_pass(
    conn: sqlite3.Connection,
    source: GitHubSource,
    repo: str,
    seen_numbers: set[int],
    jsonl_handle: TextIO | None = None,
    *,
    derive_new: bool = True,
) -> None:
    """Consult the source's deletion oracle after a drained full listing.

    Only a run that started at since=None may derive NEW candidates: absence
    from an incremental listing means "not updated", never "gone". The
    candidate set is stored, unmarked items minus everything seen across the
    whole run (including rate-limit restarts), unioned with any numbers a
    previous run left pending (issue #66 AC4: a pass that did not complete
    retries from the durable set, never from a laundered clean state).

    `derive_new=False` is the RETRY shape the plan promises for a later run:
    a failed pass leaves its candidate set in `sync_pending(reason=
    'deletion')`, and a later non-full run re-runs the oracle over exactly
    those numbers — never re-deriving absence from an incremental window —
    then clears the rows, the pending marker and the error on success. A
    plain re-run therefore recovers this failure class without `--force`.

    Atomicity (issue #66 AC3): the pending set is written BEFORE the probe,
    the verdicts are buffered, and items are marked ONLY after every chunk
    succeeded. A raise from the probe marks NOTHING — no item is fabricated
    deleted and no corroborated verdict is half-applied — and the pending
    set guarantees every candidate is retried on the next run."""
    checker = getattr(source, "check_deleted", None)
    if not callable(checker):
        return
    pending = set(pending_numbers(conn, repo, "deletion")["deletion"])
    if derive_new:
        rows = conn.execute(
            "SELECT number FROM items WHERE repo = ? AND state NOT IN ('deleted','transferred')",
            (repo,),
        ).fetchall()
        candidates = sorted(
            ({int(r["number"]) for r in rows} - set(seen_numbers)) | pending
        )
    else:
        # Retry shape: only the durable set, so an incremental window's
        # silence can never fabricate a deletion.
        candidates = sorted(pending)
    if not candidates:
        clear_pending(conn, repo, reason="deletion")
        return
    # The durable retry set comes first: any raise below leaves every
    # candidate pending for the next run.
    write_pending(conn, repo, candidates, "deletion")
    verdicts = _call_deletion_checker(
        checker, candidates, _deletion_corroborator(seen_numbers, candidates)
    )
    if not isinstance(verdicts, dict):
        # A non-dict answer is a FAILED probe, not a pass (PR #76 review
        # PRR-015): the durable candidates written above stay pending for
        # the next run, and the run records the failure exactly like any
        # other probe fault instead of finishing exit-0 with no verdict
        # while last_full_sync_at keeps moving on a later incremental run.
        raise SyncError(
            f"deletion oracle for {repo} returned a non-dict answer"
            f" ({len(candidates)} candidates remain pending)"
        )
    allowed = set(candidates)
    clean: dict[int, str] = {}
    for n, v in verdicts.items():
        # Source-supplied keys/values are untrusted: malformed rows are
        # skipped (never crash a completed run), unknown verdicts are
        # dropped silently by design.
        try:
            number = int(n)
            text = str(v)
        except (TypeError, ValueError):
            continue
        if number in allowed and text in ("deleted", "transferred"):
            clean[number] = text
    # Every chunk succeeded: apply the buffered verdicts and clear the set.
    # Hold the sidecar write lock for the WHOLE deletion pass and settle ONCE,
    # so a deletion-heavy run does one full settlement instead of one per verdict
    # (R34/SC-12). The lock also keeps another writer from interleaving, so the
    # single settle-before-append satisfies "append only after verifying the tail
    # under the lock" for every bundle in the pass.
    _gone_sidecar_dir = _sidecar_dir_of(jsonl_handle)
    with _sidecar_write_lock(jsonl_handle):
        if jsonl_handle is not None and _gone_sidecar_dir is not None:
            # Pass the handle so the bounded helper verifies it against the path
            # before settling: the deletion pass settles by path while writing
            # gone bundles through a handle, so it must refuse a replaced
            # recording rather than commit deletions to a file no longer at the
            # path (R36/SC-4).
            _settle_sidecar_bounded(
                conn, _gone_sidecar_dir, repo, handle=jsonl_handle
            )
        for number, verdict in sorted(clean.items()):
            gone_note = "reported by source deletion check after a completed full listing"
            # Oracle deletions must reach the sidecar too, or replay resurrects
            # the deleted item (PR #37 review): the stored payload is the item's
            # last recorded list payload. The verdict travels with the bundle so
            # replay reproduces 'transferred' as well as 'deleted'. The bundle is
            # bound to the mark's commit by a token (issue #229 SC-5), so a crash
            # before the mark leaves it unacknowledged and replay refuses it.
            _gone_token = uuid.uuid4().hex if jsonl_handle is not None else None
            if jsonl_handle is not None:
                jsonl_handle.seek(0, os.SEEK_END)
                _gone_offset = jsonl_handle.tell()
            else:
                _gone_offset = None
            _write_gone_bundle(
                jsonl_handle, number, _stored_list_raw(conn, repo, number), gone_note,
                verdict=verdict, token=_gone_token, owner=_sidecar_owner(conn, repo),
            )
            _mark_gone(conn, repo, number, verdict, gone_note, sidecar_token=_gone_token,
                       sidecar_dir=_gone_sidecar_dir, sidecar_handle=jsonl_handle,
                       sidecar_offset=_gone_offset)
            if jsonl_handle is not None:
                _acknowledge_sidecar_bundle(jsonl_handle, _gone_token)
    clear_pending(conn, repo, reason="deletion")


def _error_text(exc: BaseException) -> str:
    text = str(exc) or type(exc).__name__
    return text[:2000]


def _truncate_jsonl_bundle(handle: TextIO, offset: int) -> None:
    handle.truncate(offset)
    handle.flush()


def _recover_torn_tail(path: Path) -> None:
    """Drop an incomplete trailing line so a later append starts clean.

    A sidecar record is newline-terminated. If the file does not end with a
    newline, the final line is a torn write (the process died mid-write). That
    line is an incomplete record, not a committed observation, so discarding it
    is safe and stops the next append from concatenating onto it.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size == 0:
        return
    with path.open("rb+") as fh:
        fh.seek(size - 1)
        if fh.read(1) == b"\n":
            return
        nl = -1
        pos = size - 1
        while pos >= 0:
            fh.seek(pos)
            if fh.read(1) == b"\n":
                nl = pos
                break
            pos -= 1
        fh.truncate(nl + 1)
        fh.flush()


def _sidecar_recovery_marker(jsonl_path: Path) -> Path:
    return jsonl_path / "events.jsonl.recovery"


def _record_sidecar_recovery(jsonl_path: Path, offset: int) -> None:
    """A durable recovery obligation independent of the events.jsonl write.

    Written when rollback truncation fails AND the in-band sentinel write also
    fails, so a later process can still detect the unresolved obligation even
    though the sidecar itself could not carry the marker.
    """
    _sidecar_recovery_marker(jsonl_path).write_text(
        json.dumps({"recovery": "sidecar-truncation-failed", "offset": offset}) + "\n",
        encoding="utf-8",
    )


def _sidecar_token_key(repo: str, sidecar_dir: Path) -> str:
    # Keyed by the sidecar DIRECTORY, not just the repo (issue #229 R21): two
    # sidecars for the same repository must not share one token slot, or the
    # second would invalidate the first's outstanding committed evidence.
    return f"sidecar_commit_token:{repo}:{Path(sidecar_dir).resolve()}"


def _sidecar_release_token_key(repo: str, sidecar_dir: Path) -> str:
    # The release snapshot's commit token (issue #229 R38/SC-4), keyed exactly
    # like the item token so two sidecars for one repo never share a slot. It
    # commits (or rolls back) in the SAME transaction as the releases, and
    # settlement re-acknowledges a committed-but-unacked release tail.
    return f"sidecar_release_commit_token:{repo}:{Path(sidecar_dir).resolve()}"


def _sidecar_dir_of(handle: TextIO | None) -> Path | None:
    """The sidecar directory an append-mode events.jsonl handle writes into."""
    return Path(handle.name).parent if handle is not None else None


def _db_identity(conn: sqlite3.Connection) -> str:
    """A stable identity for the database a connection is bound to (issue #229
    SC-4/R22). Two databases in one directory share the default sidecar dir, so
    the sidecar owner must bind the repository AND the database, not just the
    repository. An in-memory or unnamed database yields the empty string."""
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
    except sqlite3.Error:
        return ""
    if row is None or not row[2]:
        return ""
    try:
        return str(Path(row[2]).resolve())
    except (OSError, ValueError):
        return str(row[2])


def _sidecar_owner(conn: sqlite3.Connection, repo: str) -> str:
    """The owner identity stamped on every sidecar bundle this connection writes
    (issue #229 SC-4/R22). Settlement truncates a trailing bundle only when the
    bundle's owner is the connecting repository+database, so a committed bundle
    another repository or database wrote is never mistaken for an orphan."""
    return f"{repo}\x1f{_db_identity(conn)}"


def _acknowledge_sidecar_bundle(handle: TextIO | None, token: str | None) -> None:
    """Append the post-commit acknowledgement for a flushed bundle (issue
    #229). Written after conn.commit() so it lands only once the item and its
    commit token are durable; a crash before it leaves the bundle committed but
    un-acked, which _settle_sidecar re-acknowledges on the next open."""
    if handle is None or token is None:
        return
    _write_jsonl(handle, "item_bundle_commit", {"token": token})
    # Record the post-append size so the next append in this batch skips a full
    # rescan (issue #229 SC-12/R34). Callers hold the sidecar write lock.
    _sidecar_note_settled(Path(handle.name).parent)


@contextlib.contextmanager
def _sidecar_write_lock(handle: TextIO | None):
    """Serialize the destructive sidecar operations (settlement truncate and the
    item rollback truncate) against other writers of the same events.jsonl
    (issue #229 SC-4). Two database connections can share one sidecar directory;
    without a lock, one writer's rollback truncate — which cuts the file back to
    an offset captured before its own bundle — can delete a committed bundle and
    acknowledgement another writer appended in the meantime. The lock is held
    across append -> commit -> truncate/ack so no interleaving is possible.

    The lock is taken on a SIBLING lock file, not on events.jsonl itself: a
    mandatory byte-range lock on events.jsonl would block the same process's own
    read handle from reading the recording. An unnamed/in-memory handle (None) is
    a no-op."""
    if handle is None:
        yield
        return
    lock_path = Path(handle.name).parent / "events.jsonl.write-lock"
    lfd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o666)
    acquired = False
    deadline = time.monotonic() + 5.0
    try:
        while not acquired:
            try:
                os.lseek(lfd, 0, os.SEEK_SET)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(lfd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except (OSError, BlockingIOError) as exc:
                if time.monotonic() >= deadline:
                    raise ValueError(
                        f"timed out waiting for sidecar lock file {lock_path}"
                    ) from exc
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                os.lseek(lfd, 0, os.SEEK_SET)
                msvcrt.locking(lfd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lfd, fcntl.LOCK_UN)
    finally:
        os.close(lfd)


def _bulk_payloads_by_occurrence(
    source,
    fetch,
    child_batch: list,
    uncovered_batch: list,
    attempt_deliveries: dict[int, int],
) -> tuple[dict[tuple[int, int], dict], dict[tuple[int, int], list]]:
    """Bulk-fetch children for a listing page, keyed by (number, occurrence).

    The source's fetch_children returns one payload per NUMBER, so a number
    delivered more than once in a page cannot share a payload without the later
    delivery losing its own children (issue #229 R23). Each delivery of a
    duplicated number is fetched separately — covered deliveries included, so a
    memo invalidated mid-page still has its bulk-only sections — while
    single-delivery numbers are fetched in one batch. The occurrence matches the
    per-item loop's delivery counter (prior deliveries + within-page index), so
    the per-item lookup can key by (number, occurrence).

    Rows the listing validator rejects (_malformed_listing) are skipped here so
    the occurrence numbering matches the per-item loop, which increments its
    delivery counter only for accepted rows (issue #229 R23).

    Every GraphQL fetch_children call RESETS source.last_fetch_drops, so an
    earlier sub-fetch's drop diagnostics would be erased by a later one. This
    helper snapshots last_fetch_drops after each call and returns a per
    (number, occurrence) drop map alongside the payloads, so ingest reads the
    drops from the SAME fetch as the payload (issue #229 R24/SC-10)."""
    uncovered_ids = {id(raw) for raw in uncovered_batch}
    total: dict[int, int] = {}
    for raw in child_batch:
        if not isinstance(raw, dict):
            continue
        if _malformed_listing(raw)[0] is not None:
            continue
        n = strict_int(raw.get("number"))
        if n is not None:
            total[n] = total.get(n, 0) + 1
    out: dict[tuple[int, int], dict] = {}
    drops: dict[tuple[int, int], list] = {}
    single_rows: list[dict] = []
    seen: dict[int, int] = {}
    for raw in child_batch:
        if not isinstance(raw, dict):
            continue
        if _malformed_listing(raw)[0] is not None:
            continue
        n = strict_int(raw.get("number"))
        if n is None:
            continue
        if total.get(n, 1) == 1:
            if id(raw) in uncovered_ids:
                single_rows.append(raw)
        else:
            idx = seen.get(n, 0)
            seen[n] = idx + 1
            occ = attempt_deliveries.get(n, 0) + idx + 1
            sub = _retry_required_read(fetch, [raw]) or {}
            snap = getattr(source, "last_fetch_drops", None) or {}
            payload = sub.get(n)
            if payload is not None:
                out[(n, occ)] = payload
            # Capture the drop diagnostics independently of the payload: a fetch
            # can report a dropped section while omitting the payload entirely,
            # and that drop must still mark the memo incomplete (issue #229 R24).
            if n in snap:
                drops[(n, occ)] = snap[n]
    if single_rows:
        res = _retry_required_read(fetch, single_rows) or {}
        snap = getattr(source, "last_fetch_drops", None) or {}
        for raw in single_rows:
            n = strict_int(raw.get("number"))
            if n is None:
                continue
            occ = attempt_deliveries.get(n, 0) + 1
            if n in res:
                out[(n, occ)] = res[n]
            if n in snap:
                drops[(n, occ)] = snap[n]
    return out, drops


def _settle_sidecar(conn: sqlite3.Connection, jsonl_path: Path, repo: str) -> None:
    """Settle the events.jsonl tail against the committed store before any new
    observation is appended (issue #229).

    At most one bundle can be unresolved: the tail. A tail whose token matches
    the committed token in meta is committed but lost its acknowledgement —
    re-append the ack. A tail whose token is not committed was orphaned by a
    crash between the flush and the commit — truncate it back, so replay never
    accepts an observation the store never committed. If the store cannot be
    read the stream cannot be settled and this raises, refusing further writes
    rather than appending to a possibly-wrong corpus.
    """
    events = jsonl_path / "events.jsonl"
    if not events.exists():
        return
    # A durable recovery obligation written when truncation AND the in-band
    # sentinel both failed (R15): refuse to append to an unresolved sidecar at
    # every open, not only in replay, so the obligation cannot be buried.
    marker = _sidecar_recovery_marker(jsonl_path)
    if marker.exists():
        raise ValueError(
            f"sidecar has an unresolved truncation recovery obligation at {marker}; "
            f"delete {marker} to clear"
        )
    _recover_torn_tail(events)
    committed_tokens = {
        row[0]
        for row in conn.execute(
            "SELECT value FROM meta WHERE key LIKE ? OR key LIKE ?",
            (
                f"sidecar_commit_token:{repo}:%",
                f"sidecar_release_commit_token:{repo}:%",
            ),
        )
    }
    committed_token = get_meta(conn, _sidecar_token_key(repo, jsonl_path))
    committed_release_token = get_meta(
        conn, _sidecar_release_token_key(repo, jsonl_path)
    )
    current_owner = _sidecar_owner(conn, repo)
    last_token: str | None = None
    last_owner: str | None = None
    last_start = 0
    # "item" or "release": which tokenized record is the trailing bundle, so the
    # re-acknowledgement writes the matching commit resource (issue #229 R38).
    last_kind: str | None = None
    acked: set[str] = set()
    with events.open("r", encoding="utf-8") as fh:
        while True:
            start = fh.tell()
            line = fh.readline()
            if not line:
                break
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except json.JSONDecodeError:
                # _recover_torn_tail already removed an incomplete final line, so
                # any malformed line here is interior corruption: fail closed
                # instead of appending to a corpus replay would reject (R18).
                raise ValueError(
                    "sidecar has a malformed record that is not an incomplete tail"
                )
            if record.get("recovery") == "sidecar-truncation-failed":
                # An in-band recovery obligation (truncation failed but the
                # sentinel write succeeded): refuse to append before it is
                # repaired, exactly as replay does (R15).
                raise ValueError(
                    "sidecar has an unresolved in-band truncation recovery obligation"
                )
            resource = record.get("resource")
            payload = record.get("payload")
            if resource == "item_bundle" and isinstance(payload, dict):
                tok = payload.get("token")
                if isinstance(tok, str):
                    last_token = tok
                    last_owner = payload.get("owner")
                    last_start = start
                    last_kind = "item"
            elif resource == "item_bundle_commit" and isinstance(payload, dict):
                tok = payload.get("token")
                if isinstance(tok, str):
                    acked.add(tok)
            elif resource == "release_bundle" and isinstance(payload, dict):
                # The release snapshot is a tokenized bundle too (issue #229
                # R38): the trailing record can be a release whose transaction
                # never committed, so settlement must settle it like an item.
                tok = payload.get("token")
                if isinstance(tok, str):
                    last_token = tok
                    last_owner = payload.get("owner")
                    last_start = start
                    last_kind = "release"
            elif resource == "release_bundle_commit" and isinstance(payload, dict):
                tok = payload.get("token")
                if isinstance(tok, str):
                    acked.add(tok)
    if last_token is None or last_token in acked:
        return
    # A trailing bundle owned by another repository or database is not ours to
    # settle, but it is also not ours to append behind: an unresolved foreign
    # tail must be settled by its owner before any later record can bury it, or
    # a later acknowledgement would make this unverified bundle replayable
    # (issue #229 R22/SC-4). Refuse the append rather than truncate a bundle we
    # cannot prove is an orphan. An unknown owner (a pre-SC-4 tokenized bundle)
    # is refused too: fail closed.
    if last_owner != current_owner:
        raise ValueError(
            f"sidecar has an unresolved {last_kind}_bundle owned by another writer; "
            "the owning process must settle it, or delete the sidecar"
        )
    committed = committed_token if last_kind == "item" else committed_release_token
    if (
        (committed is not None and committed == last_token)
        or last_token in committed_tokens
    ):
        # Committed but un-acked: re-append the acknowledgement.
        commit_resource = (
            "item_bundle_commit" if last_kind == "item" else "release_bundle_commit"
        )
        with events.open("a", encoding="utf-8") as fh:
            _write_jsonl(fh, commit_resource, {"token": last_token})
        return
    # Orphaned by a crash before the commit: truncate the tail bundle back.
    with events.open("r+", encoding="utf-8") as fh:
        fh.seek(last_start)
        fh.truncate()


# Per-sidecar-directory recording IDENTITY (size, mtime_ns, inode) after the
# last settle or append, kept under the sidecar write lock (issue #229
# SC-12/R34/R35). Every append path checks it before a full rescan, so a batch
# of gone/torn/targeted appends does not rescan the growing recording once per
# item. Equal byte length alone is NOT sufficient: a same-size rewrite or a
# replaced file changes mtime/inode, which invalidates the entry.
_SIDECAR_SETTLED: dict[Path, tuple[int, int, int]] = {}


def _sidecar_recording_identity(jsonl_path: Path | None):
    """(size, mtime_ns, inode) of the sidecar recording, or None when there is
    no sidecar or it cannot be stat'd."""
    if jsonl_path is None:
        return None
    try:
        st = (jsonl_path / "events.jsonl").stat()
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns, st.st_ino)


def _sidecar_handle_matches_path(handle: TextIO | None, jsonl_path: Path | None) -> bool:
    """True when the open append handle and the sidecar path identify the SAME
    recording (issue #229 R36/SC-4/R37). On a filesystem that permits replacing
    or unlinking an open file, the path can be repointed under a live handle:
    settlement and the settled cache stat the PATH, while the bundle and
    acknowledgement are written through the HANDLE. Without this check the item,
    watermark and memo can commit while their bundle lands in a file no longer
    reachable as events.jsonl. A sidecar-less pair (no handle or no path) is
    trivially matching so a sidecar-less run is never blocked; but a REAL handle
    whose path cannot be stat'd (events.jsonl unlinked or replaced) must NOT
    match — that is exactly the divergence this check exists to catch (R37)."""
    if handle is None or jsonl_path is None:
        return True
    try:
        hst = os.fstat(handle.fileno())
        pst = (jsonl_path / "events.jsonl").stat()
    except OSError:
        return False
    return (hst.st_ino, hst.st_dev) == (pst.st_ino, pst.st_dev)


def _require_sidecar_handle_matches(
    handle: TextIO | None, jsonl_path: Path | None
) -> None:
    """Refuse when the open append handle and the sidecar path do not identify
    the SAME recording (issue #229 R36/SC-4/R37). A sidecar-less pair (no handle
    or no path) is trivially fine; a real handle whose path was replaced or
    unlinked must raise BEFORE the caller's transaction commits, so the item,
    watermark, memo or release state never commits to a recording no longer at
    the path. Shared by the bounded settlement helper and the release path so
    every settle-by-path writer enforces the same binding."""
    if handle is not None and jsonl_path is not None:
        if not _sidecar_handle_matches_path(handle, jsonl_path):
            raise ValueError(
                "sidecar recording was replaced under the open append handle"
            )


def _sidecar_note_settled(jsonl_path: Path | None) -> None:
    """Record the current recording identity as settled for this sidecar
    directory. Call under the sidecar write lock after a settle or an append+ack."""
    if jsonl_path is None:
        return
    identity = _sidecar_recording_identity(jsonl_path)
    if identity is not None:
        _SIDECAR_SETTLED[jsonl_path] = identity


def _settle_sidecar_bounded(
    conn: sqlite3.Connection, jsonl_path: Path, repo: str,
    handle: TextIO | None = None,
) -> None:
    """Settle the sidecar tail under the caller's write lock, skipping the full
    scan only when the recording identity is unchanged since the last
    settle/append for this directory. The recovery marker is a SEPARATE file and
    is checked independently (R33). Bounds repeated settlement work for batches
    of appends (R34) and is not fooled by a same-size rewrite or replacement
    (R35), while keeping the verify-under-the-lock rule. When the caller also
    holds the open append handle, the handle is verified against the path HERE,
    before any settle or append, so every path that settles by path while
    writing through a handle (item, torn retry, gone helper, deletion pass)
    refuses a replaced/unlinked recording instead of committing to a file no
    longer at the path (issue #229 R36/SC-4/R37)."""
    _marker = _sidecar_recovery_marker(jsonl_path)
    if _marker.exists():
        raise ValueError(
            f"sidecar has an unresolved truncation recovery obligation at {_marker}; "
            f"delete {_marker} to clear"
        )
    # The file verified under the lock must be the file that receives this
    # bundle: refuse before the caller's transaction commits when the path was
    # replaced or unlinked under the open append handle (R36/SC-4/R37).
    _require_sidecar_handle_matches(handle, jsonl_path)
    identity = _sidecar_recording_identity(jsonl_path)
    if identity is not None and identity == _SIDECAR_SETTLED.get(jsonl_path):
        return
    _settle_sidecar(conn, jsonl_path, repo)
    _sidecar_note_settled(jsonl_path)


def _settle_sidecar_for_handle(
    conn: sqlite3.Connection, jsonl_handle: TextIO | None, repo: str
) -> None:
    """Settle the sidecar tail for a writer that only holds the append handle
    (the gone/release paths): derive the sidecar directory from the handle and
    run bounded settlement under the caller's write lock, so an unresolved bundle
    of any size is found (R30) without rescanning the recording per append (R34)."""
    if jsonl_handle is None:
        return
    sidecar_dir = _sidecar_dir_of(jsonl_handle)
    if sidecar_dir is not None:
        # Pass the handle so the bounded helper verifies it against the path
        # before settling: a gone append that settles by path while writing
        # through a handle must refuse a replaced recording (R36/SC-4).
        _settle_sidecar_bounded(conn, sidecar_dir, repo, handle=jsonl_handle)


def _sidecar_file_size(jsonl_path: Path | None) -> int | None:
    """Current byte size of the sidecar recording, or None when there is no
    sidecar or it cannot be stat'd (issue #229 SC-12)."""
    if jsonl_path is None:
        return None
    try:
        return (jsonl_path / "events.jsonl").stat().st_size
    except OSError:
        return None


def _write_jsonl(handle: TextIO | None, resource: str, payload: object) -> None:
    if handle is None:
        return
    # One write for the record AND its terminating newline, so a torn write can
    # only leave an incomplete line, never a complete record missing its newline.
    handle.write(
        json.dumps({"resource": resource, "payload": payload}, ensure_ascii=False) + "\n"
    )
    handle.flush()


def _write_item_bundle(
    handle: TextIO | None,
    number: int,
    list_raw: dict,
    pull_raw: object,
    issue_comments: object,
    review_comments: object,
    reviews: object,
    files: list[dict],
    timeline: object,
    links: object,
    links_incomplete: object,
    pr_commits: object,
    children_complete: object,
    *,
    include_patches: bool,
    token: str | None = None,
    owner: str | None = None,
) -> None:
    """One replayable item_bundle from the listing loop or torn-pending retry.

    Replay reproduces every stored row (issue #23/#25; PR #76 review
    PRR-011: a resolved torn item missing from events.jsonl would make the
    replay corpus disagree with the store). A pull payload without its own
    number (GraphQL-shaped) is stamped on the bundle copy only — the raw
    dicts stay untouched so raw_json reproduces byte-identically. File rows
    include reconciled rename evidence and the retained markers used by storage.
    The recording follows the same patch opt-in as the store.
    """
    if handle is None:
        return
    if not include_patches:
        files = [{key: value for key, value in rec.items() if key != "patch"} for rec in files]
    pull_for_bundle = pull_raw
    if isinstance(pull_for_bundle, dict) and "number" not in pull_for_bundle:
        pull_for_bundle = {**pull_for_bundle, "number": number}
    _write_jsonl(
        handle,
        "item_bundle",
        {
            "number": number,
            # The commit token bound to this bundle in the same SQLite
            # transaction (issue #229): replay and reopen-recovery use it to
            # tell a committed bundle from one a crash orphaned.
            "token": token,
            "item": list_raw,
            "pull": pull_for_bundle,
            "issue_comments": issue_comments,
            "review_comments": review_comments,
            "reviews": reviews,
            "files": files,
            "timeline": timeline,
            # v10 sections (issue #27): the exact link and commit payloads
            # ingest saw, with the same presence semantics (None = never
            # carried) so replay reproduces the store.
            "links": links,
            "links_incomplete": links_incomplete,
            "pr_commits": pr_commits,
            # The exact completeness map ingest saw (issue #25): replay
            # applies it verbatim so it can never fabricate tombstones the
            # original run suppressed. Pre-#25 bundles lack the key; the
            # reader fails them closed.
            "children_complete": children_complete,
            "gone": False,
            "gone_status": None,
            # The repository+database that owns this bundle (issue #229
            # SC-4/R22): settlement truncates a trailing bundle only when the
            # owner matches, so a committed bundle another repository or
            # database wrote is never mistaken for an orphan.
            "owner": owner,
        },
    )


def _write_release_bundle(
    handle: TextIO | None, releases: list[dict], *,
    token: str | None = None, owner: str | None = None,
) -> None:
    """One replayable release_bundle: the WHOLE release snapshot as a single
    atomic record, commit-bound by token (issue #229 R38/SC-4).

    A single _write_jsonl call means a torn write can only leave an incomplete
    final line, never a partial multi-release snapshot. The token is bound in
    the SAME SQLite transaction as the releases and acknowledged by a
    post-commit release_bundle_commit, so replay imports the snapshot only once
    its transaction committed, and settlement can re-ack or truncate a tail the
    store never committed. The owner stamp is recording metadata for replay's
    mixed-repository check; the release dicts themselves carry no owner, so a
    replayed releases.raw_json reproduces the original GitHub payload (SC-9)."""
    if handle is None:
        return
    _write_jsonl(
        handle,
        "release_bundle",
        {"token": token, "owner": owner, "releases": releases},
    )


def _ensure_state_row(
    conn: sqlite3.Connection,
    repo: str,
    include_patches: bool,
    fetch_source: str | None = None,
) -> None:
    """Create/refresh the slug's sync_state profile row.

    Stamps the fetch source EXPLICITLY requested for this listing run
    (issue #48): the store's fetch profile is the operator's deliberate
    choice, so only an operator-stated source rewrites the stamp — a run
    that did not choose (the default-source path, or a caller with no
    source choice at all such as the MCP surface) leaves the recorded
    profile untouched (cubic re-review + review PRR-001-residual: an
    incidental sync must never silently flip a deliberately-rest store).
    The stamp is written at listing start in this dedicated prologue
    transaction (not inside the per-item watermark transaction). A
    mid-run GraphQL-to-REST degradation is a transient fact of one run —
    disclosed in the run result, never written back over the requested
    stamp.
    """
    if fetch_source is None:
        conn.execute(
            """
            INSERT INTO sync_state(repo, include_patches)
            VALUES (?, ?)
            ON CONFLICT(repo) DO UPDATE SET
                include_patches = excluded.include_patches
            """,
            (repo, 1 if include_patches else 0),
        )
    else:
        conn.execute(
            """
            INSERT INTO sync_state(repo, include_patches, fetch_source)
            VALUES (?, ?, ?)
            ON CONFLICT(repo) DO UPDATE SET
                include_patches = excluded.include_patches,
                fetch_source = excluded.fetch_source
            """,
            (repo, 1 if include_patches else 0, fetch_source),
        )
    changes.ensure_repo(conn, repo)
    conn.commit()


def _gh_version(gh_bin: str) -> str:
    """First line of `gh --version`, cached per executable (issue #23): two
    configured binaries in one process each report their own version."""
    cached = _GH_VERSION_CACHE.get(gh_bin)
    if cached is not None:
        return cached
    try:
        proc = subprocess.run(
            [gh_bin, "--version"],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=GH_TIMEOUT_S,
        )
        version = (proc.stdout or "").strip().splitlines()[0] if (proc.stdout or "").strip() else "unknown"
    except (OSError, subprocess.SubprocessError):
        version = "unknown"
    _GH_VERSION_CACHE[gh_bin] = version
    return version


_GH_VERSION_CACHE: dict[str, str] = {}


def _gh_host() -> str:
    """Host for the capability-cache key: GH_HOST when set, else github.com
    (gh's GraphQL endpoint follows the gh-configured/GH_HOST host)."""
    return os.environ.get("GH_HOST") or "github.com"


def _probe_failed_key(source: GitHubSource) -> str:
    """The meta key holding the LATEST capability-probe failure (empty when
    the last probe succeeded), keyed like the capability cache itself."""
    return (
        f"capability_probe_failed:v3:{_gh_host()}:"
        f"{_gh_version(getattr(source, 'gh_bin', 'gh'))}"
    )


def _clear_probe_failures(conn: sqlite3.Connection) -> None:
    """Drop THIS HOST's capability-probe failure markers on a successful
    probe.

    status.coverage counts every non-empty `capability_probe_failed:%` row,
    so clearing only this host+version's key would leave a superseded
    gh-version key reporting failure forever after an upgrade — the count
    the code comment promises is "never cumulative" (PR #76 review
    PRR-033). The delete is scoped to the CURRENT host's keys: probe
    markers are host-specific, and a success against one host must not
    erase another host's active failure (PR #76 review N8)."""
    conn.execute(
        "DELETE FROM meta WHERE key LIKE ?",
        (f"capability_probe_failed:%:{_gh_host()}:%",),
    )


def _attach_capabilities(conn: sqlite3.Connection, source: GitHubSource, repo: str) -> bool:
    """Hydrate or run the capability probe for sources that support it
    (issue #23). Returns True when the latest probe FAILED (the run then
    fails open with the full field set and the failure is reported in the
    sync result and status.coverage — issue #65 AC9), False otherwise.

    Duck-typed on BOTH members: every source without the probe pair (fakes,
    REST-only, replay) skips the whole step — no meta I/O, no subprocess.
    Meta reads/writes run OUTSIDE every per-item transaction. A probe
    failure fails open: the sync proceeds with the full field set and the
    failure is recorded in fetch_log."""
    probe_failed = False
    probe = getattr(source, "probe_capabilities", None)
    attach = getattr(source, "attach_capabilities", None)
    if not callable(probe) or not callable(attach):
        return
    # Omissions accumulate across every page query of this run; the list is
    # reset here (once per sync), never per page (issue #23).
    source.omitted_fields = []
    source._capabilities_from_cache = False
    # v3: the selection gained the five issue #27 fields and the timeline
    # enum introspection; v2/v1 caches cannot know them, and a stale map
    # would strip the new sections by the per-field drop rule instead of
    # degrading honestly. Versioning invalidates old caches instead.
    key = f"capability_probe:v3:{_gh_host()}:{_gh_version(getattr(source, 'gh_bin', 'gh'))}"
    cached = get_meta(conn, key)
    if cached:
        try:
            attach(json.loads(cached))
            # A cached map is a snapshot: if a later fatal error turns out to
            # be schema drift the snapshot cannot see, sync_repo invalidates
            # the row so the next run re-probes (PR #37 review — no
            # failure-triggered re-probe otherwise exists).
            source._capabilities_from_cache = True
            source._capabilities_meta_key = key
            # Clearing the latest-failure state is a write, so it commits
            # here like the fresh-probe path does: leaving it open would
            # hand the per-item loop a connection already in a transaction,
            # and its BEGIN IMMEDIATE would fail with "cannot start a
            # transaction within a transaction".
            _clear_probe_failures(conn)
            conn.commit()
            return probe_failed
        except ValueError:
            pass  # corrupt meta row: fall through to a fresh probe
    try:
        caps = probe()
    except GitHubError as exc:
        conn.execute("BEGIN IMMEDIATE")
        try:
            log_fetch(conn, repo, "graphql_probe", None, note=f"probe failed: {exc}")
            # The LATEST probe state, so status.coverage reads recovery-safe
            # (a later successful probe clears it) — issue #65 AC9: the
            # failure is reported, not only logged. Superseded keys are
            # dropped FIRST so the coverage count stays at the documented
            # one-per-latest-failure (PR #76 review PRR-033 body-claim
            # audit). The TEXT is bounded through _error_text like
            # last_error (PR #76 review PRR-046): raw gh stderr must not
            # land unbounded in the meta table.
            _clear_probe_failures(conn)
            set_meta(conn, _probe_failed_key(source), _error_text(exc))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return True
    attach(caps)
    # A successful probe clears the latest-failure state (recovery-safe).
    _clear_probe_failures(conn)
    set_meta(
        conn,
        key,
        json.dumps(
            {
                k: (sorted(v) if isinstance(v, (set, frozenset, list)) else v)
                for k, v in caps.items()
            },
            sort_keys=True,
        ),
    )
    conn.commit()
    return probe_failed


def sync_repo(
    conn: sqlite3.Connection,
    source: GitHubSource,
    repo: str,
    *,
    force: bool = False,
    include_patches: bool = False,
    jsonl_path: Path | None = None,
    numbers: list[int] | None = None,
    fetch_source: str | None = None,
    source_name: str | None = None,
) -> dict:
    """Incremental sync. Each item is one IMMEDIATE transaction.

    With `numbers` (sync --numbers, issue #23) this is a TARGETED refresh of
    exactly those items: the watermark never moves, no full sync starts or
    completes, the deletion oracle never runs, and a targeted finalizer
    clears last_error without touching freshness stamps. `fetch_source`
    (issue #48) stamps the source EXPLICITLY requested for this run —
    targeted runs stamp too when the operator stated a source; the
    watermark still never moves for them. None (the default) rewrites
    nothing: callers that construct the source directly (the MCP surface)
    or run on the CLI default leave the recorded profile exactly as the
    operator set it, so a deliberately-rest store never silently flips
    (cubic re-review). `source_name` is the EFFECTIVE source this run was
    built from (`graphql`/`rest`) and is what the result's `source` key
    reports; None (the default) keeps the historical answer, which reports
    `graphql` unless the run itself degraded to REST."""
    # Fail before state creation, source access, or any evidence mutation. This
    # is a caller-fixable configuration error, not a failed sync to record.
    changes.change_retention()
    # Everything that touches the database lives inside the try: the recorder
    # must see prologue failures too (force reset, state-row ensure, pending
    # marker) — a lock or disk fault landing there is still a failed sync and
    # may not escape with state looking clean. validate_slug is pure and stays
    # out; set_last_error upserts the state row, so recording works even when
    # the row was never created.
    repo = validate_slug(repo)  # canonical lowercase identity for every key
    # A sidecar recording bound to another repository must not be replayed into
    # this target, even when the caller did not pass expected_repo: bind the
    # recording's owning repository to the actual sync target here (issue #229
    # R25/SC-9). A non-replay source has no owner_repo and is unaffected. This
    # is a caller-fixable configuration error, like validate_slug, so it raises
    # before the recording try.
    _rec_owner = getattr(source, "owner_repo", None)
    if _rec_owner is not None and _rec_owner != repo:
        raise ValueError(
            "sidecar recording belongs to a different repository than the sync target"
        )
    ingested = 0
    ingested_numbers: set[int] = set()
    last_number: int | None = None
    jsonl_handle: TextIO | None = None
    listing_interrupted = False
    force_reset_open = False
    try:
        _ensure_state_row(conn, repo, include_patches, fetch_source)
        if force and numbers is None:
            # The force reset runs first so the pending marker below is
            # computed from the watermark this run will actually use.
            # An active recovery floor is NOT cleared here: a forced run
            # drains from the beginning (a NULL watermark subsumes the
            # floor's window — the floor read below only ever RAISES a
            # non-NULL watermark to the floor), and if this run then fails
            # for an unrelated reason the floor must still be there for the
            # next one. It clears on a clean finish like any other run's.
            # Keep this reset in the same transaction as a pre-listing
            # coverage marker below (floor or full-sync pending).  Committing the reset first would create a
            # crash window that falsely advertises a clean, from-zero store.
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE sync_state SET issues_since = NULL, last_error = NULL WHERE repo = ?",
                (repo,),
            )
            # Issue #229 R9: rotate the attempt id in the SAME transaction as
            # the force reset. Committing the reset before the rotation would
            # leave a crash window in which the store is reset but the old
            # pending attempt's skip rows are still live, so the next resume
            # would reuse them despite the force reset.
            if "full_sync_attempt" in {
                r[1] for r in conn.execute("PRAGMA table_info(sync_state)")
            }:
                new_attempt = uuid.uuid4().hex
                conn.execute(
                    "UPDATE sync_state SET full_sync_pending = 1,"
                    " full_sync_attempt = ? WHERE repo = ?",
                    (new_attempt, repo),
                )
                conn.execute(
                    "DELETE FROM sync_attempt_items WHERE repo = ? AND attempt <> ?",
                    (repo, new_attempt),
                )
            force_reset_open = True

        row = conn.execute(
            "SELECT issues_since, full_sync_pending, last_full_sync_at FROM sync_state WHERE repo = ?",
            (repo,),
        ).fetchone()
        since = None if row is None else row["issues_since"]
        # Recovery floor (issue #65 AC1): a previous run that could not
        # quiesce the listing persisted this floor; the run re-drains from
        # the earliest of it and the watermark, so an item the churn skipped
        # can never be sealed by the advancing per-item watermark bumps. A
        # NULL floor with the flag active is a full run's floor: from the
        # beginning. The columns arrive with migration v12; a pre-v12 store
        # simply has no floor.
        floor_cols = "listing_floor_active" in {
            r[1] for r in conn.execute("PRAGMA table_info(sync_state)")
        }
        if floor_cols:
            frow = conn.execute(
                "SELECT listing_floor, listing_floor_active FROM sync_state WHERE repo = ?",
                (repo,),
            ).fetchone()
            if frow is not None and frow["listing_floor_active"]:
                floor = frow["listing_floor"]
                if floor is None:
                    since = None
                elif since is not None and floor < since:
                    # Raise a stale watermark to the floor so the window the
                    # last run could not quiesce is re-drained. A NULL
                    # watermark already means "from the beginning", which
                    # SUBSUMES the floor's window (the plan's min() rule) —
                    # narrowing a from-the-beginning run to the floor would
                    # silently skip everything older than it.
                    since = floor
        pending_at_start = bool(row is not None and row["full_sync_pending"])
        # Issue #229: capture the resume flag BEFORE the full-start block
        # below overrides pending_at_start, so a pure resume (an interrupted
        # full sync re-walking from the beginning) is distinguishable from a
        # fresh full-sync start. A fresh start rotates the attempt; a resume
        # keeps it.
        resuming_full = pending_at_start
        if numbers is None and pending_at_start and since is not None:
            # An unfinished full sync completes as a FULL sync (issue #66
            # AC12/AC13 on the resumed path; PR #76 review PRR-013): the
            # run re-walks from the beginning instead of the watermark
            # tail, so the deletion oracle's absence derivation sees the
            # whole corpus. A tail walk's `seen` set cannot distinguish
            # "not yet listed this run" from "gone upstream", so finishing
            # on the tail would either skip the oracle (certifying a full
            # sync that never derived deletions) or fabricate candidates.
            # The from-the-beginning walk subsumes any recovery floor.
            since = None
        pending_torn = (
            pending_numbers(conn, repo, "torn")["torn"] if numbers is None else []
        )
        if numbers is None and floor_cols and not pending_torn:
            # Listing items commit independently.  Make the coverage
            # obligation visible *before* opening the iterator, so a reader
            # between an item commit and a later transport failure cannot
            # mistake a partial listing for a completed one.  This survives a
            # crash; only a clean ordinary listing clears the floor. When a
            # torn retry is owed, its identity check runs first; the retry
            # pins the floor immediately before its first watermark advance.
            if not force_reset_open:
                conn.execute("BEGIN IMMEDIATE")
            try:
                _pin_listing_floor(conn, repo, since)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        elif force_reset_open:
            # A deferred floor must not leave the reset looking complete if
            # the process dies before the later full-sync setup.
            if since is None:
                conn.execute(
                    "UPDATE sync_state SET full_sync_pending = 1 WHERE repo = ?",
                    (repo,),
                )
            conn.commit()
        if numbers is not None:
            # Targeted refresh (issue #23): never starts or completes a full
            # sync, and the deletion oracle never runs. A corpus that has
            # never completed a full sync stays incomplete - a numbers-only
            # store must not read as a complete graph - while an interrupted
            # full sync keeps its pending marker for the next real run.
            if row is None or (row["last_full_sync_at"] is None and not pending_at_start):
                conn.execute(
                    "UPDATE sync_state SET full_sync_pending = 1 WHERE repo = ?", (repo,)
                )
                conn.commit()
            full = False
            started_full = False
        else:
            if since is None:
                # Beginning a full sync (fresh repo or --force): mark it pending
                # so a crash mid-run leaves complete=false, and the resuming run
                # can stamp last_full_sync_at when it drains the listing.
                # Issue #229: rotate the attempt id on a FRESH start or --force;
                # a pure resume keeps the existing attempt (generating one if
                # absent) so its per-item skip memory keeps its identity.
                attempt_cols = "full_sync_attempt" in {
                    r[1] for r in conn.execute("PRAGMA table_info(sync_state)")
                }
                # Issue #229 R9: a --force run already rotated the attempt in
                # the force-reset transaction above, so it must not rotate
                # again here; only a fresh (non-resume, non-force) start does.
                if attempt_cols and not resuming_full and not force_reset_open:
                    new_attempt = uuid.uuid4().hex
                    conn.execute(
                        "UPDATE sync_state SET full_sync_pending = 1,"
                        " full_sync_attempt = ? WHERE repo = ?",
                        (new_attempt, repo),
                    )
                    conn.execute(
                        "DELETE FROM sync_attempt_items WHERE repo = ? AND attempt <> ?",
                        (repo, new_attempt),
                    )
                elif attempt_cols:
                    arow = conn.execute(
                        "SELECT full_sync_attempt FROM sync_state WHERE repo = ?",
                        (repo,),
                    ).fetchone()
                    att = arow["full_sync_attempt"] if arow is not None else None
                    if att is None:
                        conn.execute(
                            "UPDATE sync_state SET full_sync_attempt = ?"
                            " WHERE repo = ?",
                            (uuid.uuid4().hex, repo),
                        )
                else:
                    conn.execute(
                        "UPDATE sync_state SET full_sync_pending = 1 WHERE repo = ?",
                        (repo,),
                    )
                conn.commit()
                pending_at_start = True
            # "full" in the result means: this run completes a full sync (it
            # started one, or it resumed an interrupted one to a clean finish).
            full = since is None or pending_at_start
            started_full = since is None
        # Issue #229: the attempt id whose per-item skip memory this run reads
        # and writes (None on a pre-v16 store or before the first full sync),
        # and the run-local per-number delivery ordinal — the occurrence key
        # that gives two observations of one number distinct identities.
        current_attempt = _current_attempt(conn, repo)
        attempt_deliveries: dict[int, int] = {}
        seen_numbers: set[int] = set()
        # Issue #88: the run-local malformed-row obligation. `malformed_seen`
        # gates the deletion oracle, the clean-finish stamps and the floor
        # clear; `run_state` carries the flag out of the targeted generator.
        malformed_seen = False
        target_numbers = set(map(int, numbers)) if numbers is not None else None
        target_unavailable: set[int] = set()
        target_observed: set[int] = set()
        target_partial: set[int] = set()
        run_state: dict = {
            "malformed_seen": False,
            "target_unavailable": target_unavailable,
        }
        rate_window: tuple[int, str] | None = None
        # Sidecar setup is a failure path too (e.g. the target path is a
        # regular file). The finally guard tolerates a half-failed setup
        # because jsonl_handle is None until it opens. It opens BEFORE the
        # pending retry below: a torn number that turns out to be deleted
        # records its gone bundle through the same seam every other
        # deletion uses, and that needs the handle.
        if jsonl_path is not None:
            jsonl_path.mkdir(parents=True, exist_ok=True)
            jsonl_handle = (jsonl_path / "events.jsonl").open("a", encoding="utf-8")
            # Settle any unresolved tail from a prior crashed run against the
            # committed store before appending (issue #229). The write lock keeps
            # a concurrent writer from settling/truncating the same tail at once
            # (issue #229 SC-4).
            with _sidecar_write_lock(jsonl_handle):
                _settle_sidecar(conn, jsonl_path, repo)
                # Record the settled recording identity UNDER THE LOCK so the
                # per-item bounded settlement skips a rescan unless the recording
                # changed on any path (issue #229 SC-12/R32/R34).
                _sidecar_note_settled(jsonl_path)
        # Pending retry (issue #66 AC5): numbers an earlier run could not
        # resolve are refreshed first, through the exact-number seam, so
        # the advancing watermark can never seal them.
        if numbers is None:
            if pending_torn:
                added, torn_malformed = _retry_torn_pending(
                    conn, source, repo, pending_torn, include_patches,
                    seen_numbers, jsonl_handle, since, jsonl_path=jsonl_path,
                )
                ingested += added
                malformed_seen = malformed_seen or torn_malformed
                for n in pending_torn:
                    if n in seen_numbers and n not in ingested_numbers:
                        ingested_numbers.add(n)
                if floor_cols and added == 0:
                    # The retry made no watermark advance. Any failed identity
                    # check above therefore left no listing floor to roll back;
                    # pin now, before the listing iterator can commit rows.
                    _persist_listing_floor(conn, repo, since)

        # Capability probe (issue #23): hydrate the cached field map or run
        # the introspection once per host+gh-version, so a schema drift never
        # reaches the page query. Duck-typed: sources without the probe pair
        # skip the whole step. Outside every per-item transaction.
        probe_failed = _attach_capabilities(conn, source, repo)
        # The listing is consumed in pages and each item commits with its
        # own watermark bump, so everything delivered before a failure is
        # durable (issue #5 AC1). A rate-limit window is slept out on the
        # injectable clock and the listing restarts from a fresh generator;
        # re-ingesting committed items is a no-op upsert and the watermark
        # never regresses. Attr-bearing errors only: anything else fails
        # fast exactly as before. A source that exposes its live budget
        # (GraphQLSource) is also checked proactively at the top of each
        # attempt, so a budget already at the floor sleeps BEFORE burning
        # the attempt (issue #5 AC4's "reaches the floor" clause).
        #
        # Pass loop (issue #65 AC1): the attempt loop below is ONE pass over
        # the window. After a pass completes, the loop runs again unless the
        # pass delivered exactly the same item set as its predecessor (the
        # quiescence condition); a boundary shift detected inside the source
        # (ListingShiftedError) ends the pass early and forces another. The
        # run's coverage is the union of every pass's deliveries, and the
        # cap (_MAX_LISTING_PASSES) fails the run incomplete rather than
        # letting a churning listing look complete.
        attempts = 0
        listing_passes = 0
        prev_pass_numbers: set[int] | None = None
        pass_numbers: set[int] = set()
        # How many rows each pass delivered per number (issue #65 AC1). A
        # source may legitimately serve several versions of one number in a
        # single walk — a recorded replay does exactly that — so "already
        # ingested" cannot be decided by the row alone: a re-delivery is a
        # verification only when the PREVIOUS pass served at least as many
        # rows for that number (see _already_covered).
        pass_counts: dict[int, int] = {}
        prev_pass_counts: dict[int, int] = {}
        # REST degradation (issue #65 AC3): set once, when a qualifying
        # GraphQL failure proves the endpoint unavailable; the run then
        # finishes over the per-item REST path and reports it.
        rest_degraded = False
        # Items this run already skipped as torn (issue #65 AC6): a later
        # pass re-delivers them from the listing, but re-attempting the
        # resolution would burn the refresh budget twice and re-log the
        # same fault — the durable pending set already holds them.
        torn_skipped: set[int] = set()
        torn_transfer = _transfer_check(conn, source, repo)
        # The updated_at each number was ingested with this run, so a
        # verification pass can skip an unchanged re-delivery (no children
        # re-fetch, no re-ingest) while still re-ingesting a NEWER row and
        # ingesting anything the first pass skipped.
        ingested_versions: dict[int, str] = {}
        # walk_since is the floor the CURRENT walk uses; a rate-window restart
        # advances it to the committed watermark (issue #65 AC2), while every
        # new pass resets it to the run's floor so the pass loop's
        # completeness argument (re-walk the whole window) still holds.
        walk_since = since
        listing_retries = _ReadRetryBudget()
        while True:
            try:
                # Proactive floor check (issue #5 AC4 "reaches the floor"):
                # a source tracking its live budget sleeps BEFORE the attempt
                # instead of burning it on a guaranteed 429. Each floor sleep
                # counts toward the window cap, so this is bounded.
                floor = _source_budget_floor(source)
                if floor is not None and attempts < _MAX_RATE_WINDOWS:
                    rate_window = floor
                    attempts += 1
                    _rate_sleep(_BudgetWindow(*floor))
                if target_numbers is not None:
                    # Targeted refresh (issue #23): exactly the requested
                    # items, never the whole listing.
                    payloads = _numbered_payloads(
                        conn, source, repo, target_numbers, include_patches,
                        jsonl_handle, state=run_state,
                    )
                else:
                    # Keep the source iterator boundary distinct from work on
                    # an already delivered row. Only a listing fault proves
                    # that this run left an un-drained coverage window; child
                    # fetch faults retain their existing pending/error paths.
                    def listing_payloads():
                        nonlocal listing_interrupted
                        try:
                            yield from source.list_issues(walk_since)
                        except GitHubError:
                            listing_interrupted = True
                            raise

                    payloads = listing_payloads()
                for payload in payloads:
                    batch = _batch(payload)
                    # A non-dict element cannot contribute bulk children; the
                    # per-item loop below records it (issue #88).
                    child_batch = [raw for raw in batch if isinstance(raw, dict)]
                    # One bulk children call per listing page when the source
                    # offers it (issue #5 AC2); items the source did not
                    # answer fall through to the per-item REST path. A page
                    # every row of which this run already covered (the
                    # verification pass re-listing a stable window) is NOT
                    # re-fetched: the coverage proof needs the listing page
                    # again, never its children a second time.
                    provided_map: dict[tuple[int, int], dict] = {}
                    drops_map: dict[tuple[int, int], list] = {}
                    fetch = getattr(source, "fetch_children", None)
                    if callable(fetch) and child_batch and not rest_degraded:
                        # Issue #229: partition the page into rows the attempt
                        # already persisted-complete and rows that are not. Only
                        # the uncovered rows go to the bulk children call; a
                        # fully-covered page skips it entirely. The persisted
                        # check is OCCURRENCE-SPECIFIC and mirrors the per-item
                        # loop's delivery counter, so a re-delivery of one number
                        # at a NEW occurrence (two observations, same
                        # updated_at, different children) is not wrongly skipped
                        # here — each observation keeps its own skip row.
                        uncovered_batch = child_batch
                        # Issue #229 R8: a targeted refresh (--numbers) must
                        # fetch every requested item independently of the
                        # full-attempt skip memory, so the persisted partition
                        # only applies to an ordinary listing run.
                        if (
                            current_attempt is not None
                            and numbers is None
                            and _attempt_items_available(conn)
                        ):
                            bulk_mode = True
                            occ_seen: dict[int, int] = {}
                            uncovered_batch = []
                            for raw in child_batch:
                                # A malformed row is skipped by ingest before its
                                # delivery counter increments, so it must not
                                # consume a partition occurrence ordinal either
                                # (issue #229 R23). Skip it entirely, matching
                                # _bulk_payloads_by_occurrence's accepted-row rule,
                                # so a malformed same-number row cannot shift the
                                # valid row's occurrence and drop it from the batch.
                                if (
                                    isinstance(raw, dict)
                                    and _malformed_listing(raw)[0] is not None
                                ):
                                    continue
                                number = (
                                    strict_int(raw.get("number"))
                                    if isinstance(raw, dict) else None
                                )
                                if number is None:
                                    uncovered_batch.append(raw)
                                    continue
                                occurrence = (
                                    attempt_deliveries.get(number, 0)
                                    + occ_seen.get(number, 0) + 1
                                )
                                occ_seen[number] = occ_seen.get(number, 0) + 1
                                if not _persisted_covered(
                                    conn, repo, current_attempt, number,
                                    occurrence, raw.get("updated_at"),
                                    bulk_mode, include_patches,
                                ):
                                    uncovered_batch.append(raw)
                        if not uncovered_batch and child_batch:
                            advance_page = getattr(source, "advance_page", None)
                            if callable(advance_page):
                                advance_page()
                        if uncovered_batch and _batch_fully_covered(
                            uncovered_batch, ingested_versions, ingested_numbers,
                            prev_pass_counts,
                        ):
                            advance_page = getattr(source, "advance_page", None)
                            if callable(advance_page):
                                advance_page()
                        elif uncovered_batch:
                            try:
                                provided_map, drops_map = _bulk_payloads_by_occurrence(
                                    source, fetch, child_batch, uncovered_batch,
                                    attempt_deliveries,
                                )
                            except GitHubError as exc:
                                if _rate_attrs(exc) is not None:
                                    raise  # a window: the attempt loop sleeps it out
                                if not _degradable_error(exc):
                                    raise
                                # GraphQL is unavailable: degrade ONCE, log the
                                # one row, and let this and every later item take
                                # the per-item REST path.
                                rest_degraded = True
                                _log_graphql_unavailable(conn, repo, exc)
                    for list_raw in batch:
                        malformed_reason, number = _malformed_listing(list_raw)
                        if malformed_reason is not None:
                            if number is not None:
                                # A DELIVERED row: absence evidence for the
                                # deletion oracle (a delivered-but-skipped
                                # row must never read as absent), never an
                                # ingest.
                                seen_numbers.add(number)
                                pass_numbers.add(number)
                                pass_counts[number] = pass_counts.get(number, 0) + 1
                            _record_malformed_row(
                                conn, repo, malformed_reason, list_raw,
                                # A targeted run's watermark may be newer than
                                # the row (its true stamp is unknown here), so
                                # pin from the beginning like the exact-number
                                # seam; an ordinary run uses its stable start.
                                None if numbers is not None else since,
                                unobserved_number=number,
                            )
                            malformed_seen = True
                            continue
                        assert number is not None
                        seen_numbers.add(number)
                        pass_numbers.add(number)
                        pass_counts[number] = pass_counts.get(number, 0) + 1
                        # Issue #229: this is the k-th delivery of N across all
                        # passes; its occurrence key is k. Two observations of
                        # one number (same updated_at, different children) take
                        # distinct ordinals, so each is judged by its own row.
                        occurrence = attempt_deliveries.get(number, 0) + 1
                        attempt_deliveries[number] = occurrence
                        if _already_covered(
                            number,
                            ingested_versions.get(number),
                            list_raw.get("updated_at"),
                            ingested_numbers,
                            pass_counts[number],
                            prev_pass_counts,
                        ):
                            # A verification pass re-delivered a row this
                            # run already covered: coverage is proven, so
                            # nothing is re-fetched and no second
                            # observation is recorded.
                            last_number = number
                            continue
                        provided = provided_map.pop((number, occurrence), None)
                        # Issue #229: the run-local coverage gates said nothing;
                        # consult the attempt's persisted skip memory. A hit
                        # means this attempt already completed this exact
                        # observation, so the detail fetch is skipped and
                        # coverage is recorded for the run-local gates. A
                        # targeted refresh (--numbers) is excluded (R8): it
                        # always fetches the requested items.
                        if (
                            current_attempt is not None
                            and numbers is None
                            and _attempt_items_available(conn)
                            and _persisted_covered(
                                conn, repo, current_attempt, number, occurrence,
                                list_raw.get("updated_at"),
                                bool(callable(getattr(source, "fetch_children", None)))
                                and not rest_degraded,
                                include_patches,
                            )
                        ):
                            ingested_numbers.add(number)
                            ingested_versions[number] = list_raw.get("updated_at")
                            last_number = number
                            continue
                        kind = item_kind(list_raw)
                        # Consume this delivery's bulk payload, keyed by
                        # (number, occurrence) so a second delivery of the same
                        # number in this page does not reuse the first's payload
                        # (issue #229 R23).
                        is_replay = isinstance(provided, dict) and isinstance(
                            provided.get("children_complete"), dict
                        )
                        if isinstance(provided, dict) and provided.get("gone"):
                            # A recorded deletion replaying from a sidecar
                            # (issue #23): the same first-sighting ingest-and-
                            # mark path as a live 404, with the note carried
                            # verbatim from the bundle (which recorded exactly
                            # what the live run wrote) so state_reason
                            # reproduces byte-identically for every deletion
                            # shape — HTTP 404/410, the oracle, or a targeted
                            # refresh.
                            carried_note = provided.get("gone_note")
                            carried_verdict = provided.get("gone_verdict")
                            status = provided.get("gone_status")
                            # EVERY gone observation is applied — the mark
                            # records that observation's verdict, so a later
                            # bundle (410/transferred after 404/deleted) must
                            # still land — while the run's `ingested` count
                            # stays DISTINCT per number (C2's restarted-pass
                            # contract). Only the counting is once per number.
                            marked = _ingest_and_mark_gone(
                                conn, repo, list_raw, number,
                                status if isinstance(status, int) else 404,
                                include_patches=include_patches,
                                jsonl_handle=jsonl_handle,
                                advance_watermark=numbers is None,
                                note=carried_note if isinstance(carried_note, str) else None,
                                verdict=(
                                    carried_verdict
                                    if isinstance(carried_verdict, str)
                                    and carried_verdict in ("deleted", "transferred")
                                    else "deleted"
                                ),
                            )
                            if target_numbers is not None:
                                target_unavailable.add(number)
                            if number not in ingested_numbers:
                                ingested_numbers.add(number)
                                ingested += marked
                            ingested_versions[number] = list_raw.get("updated_at")
                            last_number = number
                            continue
                        try:
                            (pull_raw, issue_comments, review_comments, reviews,
                             files, timeline, flags, children_complete,
                             links, links_incomplete, pr_commits) = (
                                _resolve_children(
                                    source, list_raw, kind, include_patches,
                                    provided=provided,
                                )
                            )
                        except GitHubError as exc:
                            missing_status = exc.confirmed_missing_status
                            if missing_status is not None:
                                # Same rule as the replayed-gone branch: the
                                # mark applies to every live 404/410
                                # observation, the distinct-item count moves
                                # once per number.
                                #
                                # Repository reachability decides whether
                                # this per-item verdict is real (issue #66
                                # AC5 extended to the listing walk, PR #76
                                # review PRR-010): a repository that became
                                # unreadable between the served listing page
                                # and this fetch would otherwise fabricate
                                # a deletion for every remaining item while
                                # the run reports success. ONE probe per
                                # 404/410 decides it — a probe passed now
                                # keeps the mark, an unreadable repository
                                # fails the run before anything is marked.
                                # A source with no probe read keeps the
                                # per-item verdict (test fakes; every
                                # shipped source has the probe —
                                # GraphQLSource inherits it from
                                # GhApiSource).
                                if callable(
                                    getattr(source, "probe_repository", None)
                                ):
                                    _assert_repository_readable(source, repo)
                                marked = _ingest_and_mark_gone(
                                    conn, repo, list_raw, number, missing_status,
                                    include_patches=include_patches,
                                    jsonl_handle=jsonl_handle,
                                    advance_watermark=numbers is None,
                                )
                                if target_numbers is not None:
                                    target_unavailable.add(number)
                                if number not in ingested_numbers:
                                    ingested_numbers.add(number)
                                    ingested += marked
                                ingested_versions[number] = list_raw.get("updated_at")
                                last_number = number
                                continue
                            raise

                        # Torn-row resolution (issue #65 AC6): the pull
                        # payload's updated_at strictly newer than the
                        # listing row's means the two snapshots disagree —
                        # re-fetch the listing row until it catches up. A
                        # listing that stays skewed skips the item into the
                        # durable pending set (never the forbidden mixture,
                        # and never the ABSENT-preservation path that would
                        # keep a stored row's old pull-owned trio).
                        pull_ts = (
                            pull_raw.get("updated_at")
                            if isinstance(pull_raw, dict) else None
                        )
                        list_ts = list_raw.get("updated_at")
                        if number in torn_skipped:
                            last_number = number
                            continue
                        if (
                            isinstance(pull_ts, str) and isinstance(list_ts, str)
                            and pull_ts > list_ts
                        ):
                            # The store may already hold state at least as
                            # new as the pull payload — this run's pending
                            # retry resolved it, or an earlier run did — and
                            # the listing row in hand is simply stale. The
                            # stale row must not regress the stored row, and
                            # there is no obligation left to record: the
                            # pending set exists to bring the STORE to
                            # pull-freshness, which it already is (PR #76
                            # review PRR-013's resumed-full re-walk makes
                            # a resolved item re-encounter its own stale
                            # listing row inside one run).
                            stored_row = conn.execute(
                                "SELECT updated_at, state FROM items"
                                " WHERE repo = ? AND number = ?",
                                (repo, number),
                            ).fetchone()
                            stored_ts = (
                                stored_row["updated_at"] if stored_row else None
                            )
                            stored_state = (
                                stored_row["state"] if stored_row else None
                            )
                            # Terminal rows are excluded: a deleted or
                            # transferred row whose listing is served live
                            # again must fall through and re-ingest, never
                            # be preserved by the freshness shortcut (PR #76
                            # review N4).
                            if (
                                isinstance(stored_ts, str)
                                and stored_ts >= pull_ts
                                and stored_state not in ("deleted", "transferred")
                            ):
                                last_number = number
                                continue
                            refreshed = _resolve_torn_row(source, list_raw, pull_ts)
                            if refreshed is None or torn_transfer(number, refreshed):
                                # No usable local refresh: skip the item,
                                # leave its stored row byte-unchanged, and
                                # record the durable retry.
                                torn_skipped.add(number)
                                # Issue #229 SC-3: the delivery ordinal the
                                # observation tore at is written INSIDE
                                # write_pending's transaction, so an interrupt
                                # can never leave a pending tear whose ordinal
                                # was lost to a second commit (a re-tear
                                # refreshes it). NULL stays NULL on a pre-v16
                                # store.
                                write_pending(
                                    conn, repo, [number], "torn",
                                    torn_occurrence=occurrence,
                                )
                                conn.execute("BEGIN IMMEDIATE")
                                try:
                                    log_fetch(
                                        conn, repo, "item", str(number),
                                        note=(
                                            "torn_row_unresolved: the listing row"
                                            " stayed older than the pull payload"
                                            f" (listing {list_ts}, pull {pull_ts});"
                                            " the item is pending retry"
                                        ),
                                    )
                                    conn.commit()
                                except Exception:
                                    conn.rollback()
                                    raise
                                last_number = number
                                continue
                            list_raw = refreshed
                            # Issue #88: the refreshed replacement lands at
                            # the final ingest boundary, so it is validated
                            # HERE, after the swap and before ingest_item —
                            # a refreshed row with a bad id must record and
                            # pin, never raise out of the transaction.
                            refreshed_reason, refreshed_number = _malformed_listing(
                                list_raw
                            )
                            if refreshed_reason is not None:
                                if refreshed_number is not None:
                                    seen_numbers.add(refreshed_number)
                                    pass_numbers.add(refreshed_number)
                                    pass_counts[refreshed_number] = (
                                        pass_counts.get(refreshed_number, 0) + 1
                                    )
                                _record_malformed_row(
                                    conn, repo, refreshed_reason, list_raw,
                                    None if numbers is not None else since,
                                    unobserved_number=number,
                                )
                                malformed_seen = True
                                last_number = number
                                continue

                        # Acquire the sidecar write lock BEFORE the SQLite
                        # transaction, so every writer takes the two locks in the
                        # same order (sidecar, then SQLite). Settlement takes the
                        # sidecar lock before it reads SQLite too, so no inversion
                        # deadlock is possible (issue #229 R26). The lock is held
                        # across offset capture, bundle append, commit and the
                        # rollback truncate/ack, and released exactly once in the
                        # finally/except paths below (SC-11).
                        _sidecar_lock = _sidecar_write_lock(jsonl_handle)
                        _sidecar_lock.__enter__()
                        _bundle_offset = None
                        try:
                            # Settle any unresolved tail from another writer
                            # UNDER the lock before this writer appends, so an
                            # already-open writer cannot bury an unacknowledged
                            # bundle behind its own (R30/SC-4). Fail-closed: a
                            # settlement fault propagates and the finally below
                            # still releases the lock. A sidecar-less run has
                            # nothing to settle. The bounded helper honors the
                            # recovery marker independently (R33) and skips the
                            # full rescan only when the recording identity is
                            # unchanged since the last settle/append on ANY path
                            # (SC-12/R34), so a mixed live/gone listing does not
                            # rescan after every gone bundle.
                            if jsonl_path is not None:
                                # The bounded helper verifies the open append
                                # handle against the path under the lock and
                                # refuses a replaced/unlinked recording before
                                # the item transaction commits (R36/SC-4/R37).
                                _settle_sidecar_bounded(
                                    conn, jsonl_path, repo, handle=jsonl_handle
                                )
                            conn.execute("BEGIN IMMEDIATE")
                            partial_observation = change_tracking.run_tracked(conn, lambda: ingest_item(
                                conn,
                                repo,
                                list_raw,
                                pull_raw=pull_raw,
                                issue_comments=issue_comments,
                                review_comments=review_comments,
                                reviews=reviews,
                                files=files,
                                include_patches=include_patches,
                                timeline=timeline,
                                children_complete=children_complete,
                                links=links,
                                links_incomplete=links_incomplete,
                                pr_commits=pr_commits,
                                advance_watermark=numbers is None,
                                is_replay=is_replay,
                                legacy_zero=(
                                    numbers is not None and 0 in numbers
                                    and number == 0 and _number_of(list_raw) == 0
                                ),
                            ))
                            # The note covers the fetch-fallback sections
                            # only. The v10 connection gates (links_*/,
                            # pr_commits) are NOT fallback signals: an absent
                            # connection is recorded ONCE per run by the
                            # probe's omitted_fields row, and repeating it
                            # per item would drown the real degradation
                            # notes (the PR #37 noise rule).
                            incomplete = sorted(
                                s
                                for s, ok in children_complete.items()
                                if not ok and s in _LOGGABLE_SECTIONS
                            )
                            if incomplete:
                                log_fetch(
                                    conn,
                                    repo,
                                    "item",
                                    str(number),
                                    note="children incomplete: " + ", ".join(incomplete),
                                    status=None,
                                )
                            # Read the drop diagnostics from the SAME fetch as
                            # this delivery's payload (issue #229 R24/SC-10): a
                            # bulk-fetched item uses the per-occurrence map the
                            # helper snapshotted, because a later fetch_children
                            # call resets source.last_fetch_drops. Prefer the
                            # occurrence snapshot whenever that occurrence has
                            # one, REGARDLESS of whether the payload is present:
                            # a fetch can report a dropped section while omitting
                            # the payload entirely, and that drop must still mark
                            # the memo incomplete (R24). Only a per-item item with
                            # no bulk drop map falls back to the legacy global
                            # read (empty for REST-only items).
                            dropped = drops_map.get((number, occurrence))
                            if dropped is None:
                                dropped = (
                                    getattr(source, "last_fetch_drops", None) or {}
                                ).get(number, [])
                            for section, etype, emsg in dropped:
                                log_fetch(
                                    conn,
                                    repo,
                                    "item",
                                    str(number),
                                    note=f"dropped {section}: {etype} {emsg}",
                                    status=None,
                                )
                            if not is_replay and flags.get("timeline_incomplete"):
                                log_fetch(
                                    conn,
                                    repo,
                                    "item",
                                    str(number),
                                    note=(
                                        f"timeline truncated: retained newest {len(timeline or [])} events"
                                    ),
                                    status=None,
                                )
                            for flag_name, note in sorted(
                                (f, n)
                                for f, n in (
                                    (
                                        "pr_commits_incomplete",
                                        "commits truncated: retained first"
                                        f" {len(pr_commits or [])} messages"
                                        " (union-only)",
                                    ),
                                )
                                if not is_replay and flags.get(f)
                            ):
                                log_fetch(
                                    conn,
                                    repo,
                                    "item",
                                    str(number),
                                    note=note,
                                    status=None,
                                )
                            for flag_name in sorted(
                                f for f in flags
                                if not is_replay and f.startswith("links_overflow_")
                            ):
                                log_fetch(
                                    conn,
                                    repo,
                                    "item",
                                    str(number),
                                    note=(
                                        "links connection overflowed"
                                        f" ({flag_name.removeprefix('links_overflow_')}):"
                                        " union-only"
                                    ),
                                    status=None,
                                )
                            if flags.get("closing_refs_incomplete"):
                                closing_refs = (pull_raw or {}).get(
                                    "closing_issues_references"
                                ) or []
                                log_fetch(
                                    conn,
                                    repo,
                                    "item",
                                    str(number),
                                    note=(
                                        "closing references truncated: retained "
                                        f"first {len(closing_refs)}"
                                    ),
                                    status=None,
                                )
                            if len(files) >= 3000:
                                log_fetch(
                                    conn,
                                    repo,
                                    "pr_files",
                                    str(number),
                                    note="truncated at GitHub 3000-file cap",
                                )
                                # Issue #229 R1: a capped inventory is truncated,
                                # so it must persist as incomplete and be
                                # re-fetched on resume, never skipped.
                                flags["files_capped"] = True
                            # Issue #229: record the attempt's skip memory for
                            # this observation, atomically with the ingest. A
                            # listing delivery keys the row at its delivery
                            # ordinal; an out-of-band targeted refresh keys it
                            # at the reserved occurrence 0, which no listing
                            # delivery consults.
                            # Issue #229 SC-2: a targeted refresh REPLACES the
                            # item's children, so every prior skip memo for it is
                            # stale. Clear them in the same transaction so the
                            # next full resume re-fetches instead of skipping on
                            # an out-of-date observation (e.g. a patches-off
                            # refresh invalidating a patches-on memo).
                            if target_numbers is not None and _attempt_items_available(conn):
                                conn.execute(
                                    "DELETE FROM sync_attempt_items"
                                    " WHERE repo = ? AND number = ?",
                                    (repo, number),
                                )
                            _bundle_offset = None
                            _record_attempt_item(
                                conn, repo, current_attempt, number,
                                0 if target_numbers is not None else occurrence,
                                list_raw, children_complete, flags,
                                bool(partial_observation) or bool(dropped),
                                # bulk_children means "children were delivered via
                                # the bulk path": the same source-capability gate
                                # the partition and per-item skip checks use, ANDed
                                # with an actual delivered payload, so the recorded
                                # profile and the skip predicate agree (issue #229).
                                (
                                    callable(getattr(source, "fetch_children", None))
                                    and not rest_degraded
                                    and isinstance(provided, dict)
                                ),
                                include_patches,
                                # A replay-bundle observation carries recorded
                                # children_complete provenance, not a live REST
                                # fetch, so its False must not normalize to
                                # complete (issue #229 PC-4).
                                recorded=is_replay,
                            )
                            # This is the last JSONL write before commit. The
                            # sidecar lock is already held (acquired before
                            # BEGIN IMMEDIATE). Seek to the true end of file under
                            # the lock before capturing the offset: the append
                            # handle is opened once per run, so its tell() cookie
                            # can be stale if another writer appended between
                            # items, and a stale offset would truncate that
                            # writer's records on rollback (issue #229 SC-4).
                            if jsonl_handle is not None:
                                jsonl_handle.seek(0, os.SEEK_END)
                            _bundle_offset = jsonl_handle.tell() if jsonl_handle is not None else None
                            _sidecar_token = uuid.uuid4().hex if jsonl_handle is not None else None
                            if jsonl_handle is not None:
                                _write_item_bundle(
                                    jsonl_handle, number, list_raw, pull_raw,
                                    issue_comments, review_comments, reviews, files,
                                    timeline, links, links_incomplete, pr_commits,
                                    children_complete, include_patches=include_patches,
                                    token=_sidecar_token,
                                    owner=_sidecar_owner(conn, repo),
                                )
                                # Bind the commit token in the SAME transaction as
                                # the ingest, so it commits (or rolls back) with the
                                # item (issue #229): the committed meta token is the
                                # authority replay and reopen-recovery consult. Only
                                # a sidecar run writes a token, so a sidecar-less run
                                # never overwrites the evidence an outstanding sidecar
                                # needs to settle (R21).
                                set_meta(conn, _sidecar_token_key(repo, jsonl_path), _sidecar_token)
                            conn.commit()
                        except BaseException as orig:
                            # Cleanup runs under its own guard so a rollback or
                            # recovery-marker fault can neither mask the original
                            # failure nor skip the lock release: the finally
                            # releases the lock unconditionally and the bare
                            # `raise` re-raises the ORIGINAL exception (R31/SC-11).
                            # A cleanup fault is still OBSERVABLE: it is recorded
                            # on the original as a note rather than silently
                            # discarded, so a failed rollback or recovery-marker
                            # persistence is not lost (R31).
                            cleanup_fault: BaseException | None = None
                            try:
                                conn.rollback()
                                if jsonl_handle is not None and _bundle_offset is not None:
                                    try:
                                        _truncate_jsonl_bundle(jsonl_handle, _bundle_offset)
                                    except OSError:
                                        try:
                                            jsonl_handle.write(json.dumps({
                                                "recovery": "sidecar-truncation-failed",
                                                "offset": _bundle_offset,
                                            }) + "\n")
                                            jsonl_handle.flush()
                                        except OSError:
                                            # In-band sentinel failed too: persist
                                            # the obligation in a sibling file so a
                                            # later process still sees it (#229 R15).
                                            if jsonl_path is not None:
                                                _record_sidecar_recovery(
                                                    jsonl_path, _bundle_offset
                                                )
                            except BaseException as cf:
                                cleanup_fault = cf
                            finally:
                                _sidecar_lock.__exit__(None, None, None)
                            if cleanup_fault is not None:
                                orig.add_note(
                                    f"sidecar cleanup fault during rollback: {cleanup_fault!r}"
                                )
                            raise
                        # Post-commit acknowledgement: OUTSIDE the rollback path, so
                        # a failed ack never truncates an already-committed bundle
                        # (R13). The bundle and its token are durable; settlement
                        # re-appends the lost acknowledgement on the next open. The
                        # finally releases the sidecar lock even if the ack raises,
                        # so the lock is never retained and the original fault is
                        # not masked (issue #229 R27/SC-11).
                        try:
                            if jsonl_handle is not None:
                                # The acknowledgement records the post-append
                                # recording identity UNDER THE LOCK, so the next
                                # append on any path skips a rescan only when the
                                # recording is unchanged (issue #229 SC-12/R32/R34).
                                _acknowledge_sidecar_bundle(jsonl_handle, _sidecar_token)
                        finally:
                            _sidecar_lock.__exit__(None, None, None)
                        if target_numbers is not None:
                            target_observed.add(number)
                            target_unavailable.discard(number)
                            if (
                                partial_observation or flags or dropped
                                or any(section != "timeline" for section in incomplete)
                                or len(files) >= 3000
                            ):
                                target_partial.add(number)
                            else:
                                target_partial.discard(number)
                        if number not in ingested_numbers:
                            ingested_numbers.add(number)
                            ingested += 1
                        ingested_versions[number] = list_raw.get("updated_at")
                        last_number = number
                # Pass-loop control (issue #65 AC1): this pass is done. A
                # targeted refresh is one walk and never re-drains; otherwise
                # the loop runs again unless this pass delivered exactly the
                # same item set as its predecessor (quiescence), and the cap
                # fails the run incomplete with the recovery floor persisted.
                if numbers is not None:
                    break
                listing_passes += 1
                if pass_numbers == prev_pass_numbers:
                    break
                if listing_passes >= _MAX_LISTING_PASSES:
                    raise _fail_not_quiescent(conn, repo, since, listing_passes)
                prev_pass_numbers = pass_numbers
                pass_numbers = set()
                prev_pass_counts = pass_counts
                pass_counts = {}
                attempts = 0  # a fresh pass gets its own retry budgets
                listing_retries = _ReadRetryBudget()
                walk_since = since  # ...and re-walks from the run's floor
                continue
            except ListingShiftedError:
                # The source's boundary verification saw the order shift
                # mid-walk: this pass ends early (its delivered items are
                # durable) and the next pass re-walks the window.
                if numbers is not None:
                    raise
                listing_passes += 1
                if listing_passes >= _MAX_LISTING_PASSES:
                    raise _fail_not_quiescent(conn, repo, since, listing_passes)
                pass_numbers = set()
                prev_pass_counts = pass_counts
                pass_counts = {}
                attempts = 0
                listing_retries = _ReadRetryBudget()
                walk_since = since
                continue
            except GitHubError as exc:
                window = _rate_attrs(exc)
                if window is not None:
                    if attempts >= _MAX_RATE_WINDOWS:
                        raise
                    rate_window = window
                    attempts += 1
                    _rate_sleep(exc)
                elif not listing_interrupted:
                    raise

                # Renew the transient budget only on durable forward progress.
                # Replaying an inclusive boundary row cannot prolong a failure.
                if numbers is None:
                    committed_since = _committed_watermark(conn, repo)
                    if committed_since is not None and (
                        walk_since is None or committed_since > walk_since
                    ):
                        walk_since = committed_since
                        listing_retries = _ReadRetryBudget()
                if window is None and not listing_retries.wait(exc):
                    raise
                # The next walk establishes coverage again. A later child
                # failure does not pin a floor for this recovered interruption.
                listing_interrupted = False

        # Deletion oracle: a drained FULL listing may derive new candidates
        # (issue #5 AC5) — absence from an incremental listing means "not
        # updated", never "gone". A run that finds an OPEN deletion pass
        # re-runs it over exactly the pending set (the plan's later-run
        # recovery), so a failed pass is retried by a plain re-run instead
        # of requiring --force and instead of sitting on the error forever.
        # Runs under the bounded retry so a window cannot fail an
        # otherwise-complete run. A targeted refresh never runs it (issue
        # #23): absence from its filtered view is meaningless for every
        # other item, and its own retry seam is the torn set.
        # A targeted generator may have recorded an exact-number malformed
        # observation (issue #88); fold its flag into the run's for BOTH
        # finish paths (a targeted run never enters the deletion block below).
        malformed_seen = malformed_seen or bool(run_state["malformed_seen"])
        if numbers is None:
            pending_deletion = pending_numbers(conn, repo, "deletion")["deletion"]
            if started_full or pending_deletion:
                _deletion_pass(
                    conn, source, repo, seen_numbers, jsonl_handle,
                    # Issue #88: absence derivation needs COMPLETE listing
                    # evidence. A run that could not parse a row never marks
                    # stored items absent; independently pending deletion
                    # retries (derive_new=False) keep their own semantics.
                    derive_new=started_full and not malformed_seen,
                )

        # Fields the capability probe dropped from the page queries
        # (issue #23): one fetch_log row per distinct omitted field.
        omitted_fields = sorted(set(getattr(source, "omitted_fields", None) or []))
        if omitted_fields:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for field in omitted_fields:
                    log_fetch(conn, repo, "graphql_probe", None, note=f"omitted {field}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        if numbers is not None:
            # Targeted refresh: releases are corpus-level, not item-level;
            # a targeted run does not refresh them (issue #23).
            releases: list[dict] = []
        else:
            try:
                releases = _call_with_rate_retry(source.list_releases, retry_transient=True)
            except GitHubError as exc:
                conn.execute("BEGIN IMMEDIATE")
                set_last_error(conn, repo, str(exc))
                conn.commit()
                raise SyncError(str(exc)) from exc

        if rate_window is None:
            # A clean run that slept no window still reports the last budget
            # the source observed (GraphQLSource tracks it per page query).
            rate_window = _source_budget_floor(source)

        # Publish the release snapshot to the sidecar UNDER the lock and hold
        # the lock across the release transaction, so publication and commit
        # are serialized per writer (issue #229 R36/SC-4/R38/R39). One atomic
        # release_bundle record means a torn write can only leave an incomplete
        # line, never a partial snapshot; its token is bound in the SAME
        # transaction as the releases and acknowledged after commit, so a
        # binding or settlement refusal leaves the transaction uncommitted AND
        # an uncommitted snapshot is never replayable. The owner stamp is
        # recording metadata for replay's mixed-repository check; the release
        # dicts carry no owner, so replayed releases.raw_json reproduces the
        # original GitHub payload (SC-9).
        with _sidecar_write_lock(jsonl_handle):
            _require_sidecar_handle_matches(jsonl_handle, jsonl_path)
            if jsonl_path is not None:
                _settle_sidecar(conn, jsonl_path, repo)
            # Record EVERY committed full release replacement, including an
            # EMPTY one: replace_releases deletes the repository's releases even
            # for an empty list, so an empty snapshot is a deletion replay must
            # reproduce, not a no-op (issue #229 R40/SC-15). A targeted refresh
            # (numbers is not None) never re-drains the listing and must not
            # publish an empty replacement.
            _release_token = (
                uuid.uuid4().hex
                if (jsonl_handle is not None and numbers is None)
                else None
            )
            _release_offset = None
            if _release_token is not None:
                jsonl_handle.seek(0, os.SEEK_END)
                _release_offset = jsonl_handle.tell()
                _write_release_bundle(
                    jsonl_handle, releases,
                    token=_release_token, owner=_sidecar_owner(conn, repo),
                )
            try:
                conn.execute("BEGIN IMMEDIATE")
                if numbers is None:
                    change_tracking.run_tracked(conn, lambda: replace_releases(conn, repo, releases))
                if _release_token is not None:
                    # Bind the commit token in the SAME transaction as the
                    # releases, so it commits (or rolls back) with them
                    # (issue #229 R38).
                    set_meta(
                        conn, _sidecar_release_token_key(repo, jsonl_path),
                        _release_token,
                    )
                mark_sync_finished(
                    conn,
                    repo,
                    rate_limit_remaining=None if rate_window is None else rate_window[0],
                    rate_limit_reset_at=None if rate_window is None else rate_window[1],
                    targeted=numbers is not None,
                    ingested_count=ingested,
                    malformed_open=malformed_seen,
                )
                if numbers is None and floor_cols and not malformed_seen:
                    # The listing quiesced, every row parsed, and the run
                    # finished clean: the recovery floor is resolved and cleared
                    # (a targeted refresh never re-drains the listing, so it
                    # never clears it; a run that skipped a malformed row keeps
                    # the pin until a skip-free run, issue #88).
                    conn.execute(
                        "UPDATE sync_state SET listing_floor = NULL,"
                        " listing_floor_active = 0 WHERE repo = ?",
                        (repo,),
                    )
                recount(conn, repo)
                conn.commit()
            except BaseException:
                # Cleanup must not mask the transaction fault: a failed rollback
                # or truncation is swallowed here, and the untruncated tail is
                # still fail-closed (settlement re-checks it on the next open).
                try:
                    conn.rollback()
                    if jsonl_handle is not None and _release_offset is not None:
                        _truncate_jsonl_bundle(jsonl_handle, _release_offset)
                except BaseException:
                    pass
                raise
            # Post-commit acknowledgement, OUTSIDE the rollback path: a failed
            # ack never truncates an already-committed snapshot. The bundle and
            # its token are durable; settlement re-appends the lost
            # acknowledgement on the next open (issue #229 R38).
            if _release_token is not None:
                _write_jsonl(
                    jsonl_handle, "release_bundle_commit", {"token": _release_token}
                )
                _sidecar_note_settled(jsonl_path)
        # Best-effort planner maintenance (issue #22): SQLite decides what to
        # analyze (observed: the FTS shadow tables on this schema). The data,
        # counts, and finish stamps above are already durably committed, and
        # the hot read paths use forced indexes or explicit UNION ALL equality
        # seeks in the per-item/per-call paths — so a maintenance failure must
        # never turn a committed sync into a reported one. Only lock
        # contention is swallowed: disk-full or corruption during the ANALYZE
        # write is a storage fault and still propagates, per the
        # report-don't-swallow rule.
        try:
            conn.execute("PRAGMA optimize")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                raise
    except BaseException as exc:
        # Every failure leaves a truthful trail. A BaseException (decode
        # error, AttributeError on a dead reader thread, KeyboardInterrupt)
        # can escape between BEGIN IMMEDIATE and commit, so roll any open
        # transaction back before recording, or the recorder itself would
        # hit "cannot start a transaction within a transaction". The rollback
        # is cleanup, not the reported fault: a persistent rollback failure
        # must not replace the original error, so it is guarded and recorded
        # on the original as a note (issue #229 SC-11).
        if conn.in_transaction:
            try:
                conn.rollback()
            except BaseException as rollback_exc:
                exc.add_note(
                    f"rollback during cleanup also failed: {rollback_exc!r}"
                )
        if listing_interrupted and numbers is None:
            try:
                _record_listing_interruption(conn, repo, since, exc)
            except sqlite3.Error:
                pass  # a dying database cannot record; propagate the original
        if isinstance(exc, (GitHubError, SyncError)) and getattr(
            source, "_capabilities_from_cache", False
        ):
            # Self-heal the capability cache (PR #37 review): a fatal error
            # while running on a CACHED capability map may be server-side
            # schema drift the snapshot cannot see, and nothing else
            # invalidates the row. Drop it best-effort so the next sync
            # re-probes; the current run still fails and reports.
            try:
                key = getattr(
                    source, "_capabilities_meta_key",
                    f"capability_probe:v2:{_gh_host()}:{_gh_version(getattr(source, 'gh_bin', 'gh'))}",
                )
                conn.execute("DELETE FROM meta WHERE key = ?", (key,))
                conn.commit()
                source._capabilities_from_cache = False
            except sqlite3.Error:
                pass  # a dying database cannot heal its cache either
        try:
            conn.execute("BEGIN IMMEDIATE")
            set_last_error(conn, repo, _error_text(exc))
            conn.commit()
        except sqlite3.Error:
            pass  # a dying database cannot record; propagate the original
        if isinstance(exc, (GitHubError, sqlite3.Error)):
            raise SyncError(str(exc)) from exc
        raise
    finally:
        if jsonl_handle is not None:
            # Every record is flushed as it is written, so a failing close
            # loses nothing; and an exception raised in finally is not caught
            # by the sibling except, so it must not escape unrecorded.
            try:
                jsonl_handle.close()
            except OSError:
                pass

    state = conn.execute(
        "SELECT * FROM sync_state WHERE repo = ?", (repo,)
    ).fetchone()
    result = {
        "repo": repo,
        "ingested": ingested,
        "last_number": last_number,
        "full": full and not malformed_seen,
        "finished_at": utcnow(),
        "issues_since": None if state is None else state["issues_since"],
        "item_count": None if state is None else state["item_count"],
        "comment_count": None if state is None else state["comment_count"],
        "edge_count": None if state is None else state["edge_count"],
        "last_error": None if state is None else state["last_error"],
        "rate_limit_remaining": None if rate_window is None else rate_window[0],
        "rate_limit_reset_at": None if rate_window is None else rate_window[1],
        "source": (
            "rest (graphql unavailable)"
            if rest_degraded
            else (source_name if source_name in ("graphql", "rest") else "graphql")
        ),
        "graphql_probe_failed": bool(probe_failed),
    }
    if target_numbers is not None:
        observed = (target_numbers & target_observed) - target_unavailable
        unavailable = target_numbers & target_unavailable
        result["target_refresh"] = {
            "requested": sorted(target_numbers),
            "observed": sorted(observed),
            "unavailable": sorted(unavailable),
            "unresolved": sorted(target_numbers - observed - unavailable),
            "partial": sorted(target_partial & observed),
        }
    return result


# --- whole-run sync lock (issue #2 AC5) -------------------------------------
#
# Layout: byte 0 is a sentinel kept under an OS byte-range lock; the JSON
# payload {"pid", "host", "started_at"} lives at offset >= 1. Windows range
# locks are MANDATORY, so per-reader rules differ: the acquirer reads through
# its own locked descriptor (exempt from the lock) including byte 0 and
# parses from the first "{", which also tolerates hand-written files whose
# payload starts at 0; unlocked observers (e.g. `where`) read from offset 1
# best-effort and degrade when no "{" is found. The file is never unlinked
# by a process that does not own it: takeover rewrites the payload in place
# while holding the range lock, which makes concurrent stale-recovery atomic.


def lock_path_for(db_path: Path) -> Path:
    # Resolve first (PRR-002): raw --db spellings of the same file (relative
    # forms, trailing dots, symlink aliases) must share one lock.
    return Path(str(Path(db_path).resolve()) + ".sync.lock")


def _lock_range(fd: int) -> None:
    """Exclusive non-blocking lock on byte 0; raises OSError when held."""
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            # The CRT reports byte-range contention as EACCES on a file
            # already opened for read/write. Normalize the signal to match
            # flock while the owner is still writing its payload.
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise BlockingIOError(exc.errno, exc.strerror) from exc
            raise
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_range(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _write_payload_locked(fd: int, payload: dict) -> None:
    """Truncate-then-write at the sentinel layout (byte 0 = NUL sentinel,
    payload at offset 1). Truncation matters: an in-place shorter write over
    a longer hand-written payload would leave tail residue and a stale `{`
    at byte 0 that breaks parse-from-first-`{` for every later reader."""
    blob = b"\x00" + json.dumps(payload).encode("utf-8")
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    os.write(fd, blob)


def _read_payload_locked(fd: int) -> dict | None:
    """Acquirer-side read through the locked descriptor: from byte 0, parse
    from the first '{' (covers both the sentinel layout and hand-written
    files). None = no payload (free lock)."""
    os.lseek(fd, 0, os.SEEK_SET)
    data = os.read(fd, 65536)
    idx = data.find(b"{")
    if idx < 0:
        return None
    try:
        payload = json.loads(data[idx:].decode("utf-8", errors="replace"))
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _observe_lock_file(lock_path: Path) -> dict | str | None:
    """Read an ALREADY-DERIVED lock file path (offset 1, best-effort)."""
    try:
        with open(lock_path, "rb") as fh:
            fh.seek(1)
            data = fh.read(65536)
    except OSError:
        return None
    idx = data.find(b"{")
    if idx < 0:
        if data:
            return "held (holder unreadable)"
        return None
    try:
        payload = json.loads(data[idx:].decode("utf-8", errors="replace"))
    except ValueError:
        return "held (holder unreadable)"
    return payload if isinstance(payload, dict) else "held (holder unreadable)"


def read_lock_observer(db_path: Path) -> dict | str | None:
    """Observer-side read (`where`): derives the lock path from the db."""
    return _observe_lock_file(lock_path_for(db_path))


def _pid_alive(pid: int) -> bool:
    """Liveness of a recorded lock pid. Windows never uses os.kill(pid, 0)
    for this (it can terminate the process); OpenProcess failure with
    ERROR_ACCESS_DENIED means ALIVE - fail closed, never steal."""
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 0x103
        ERROR_ACCESS_DENIED = 5
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ctypes.GetLastError() == ERROR_ACCESS_DENIED
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
        k32.CloseHandle(handle)
        if not ok:
            return False
        return code.value == STILL_ACTIVE
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class SyncLock:
    """A held whole-run lock. `release_owned` only on the acquired path;
    `abandon` on join/held paths so a joining sync never wipes the holder's
    payload."""

    def __init__(self, path: Path, fd: int) -> None:
        self.path = path
        self.fd = fd

    def release_owned(self) -> None:
        try:
            os.lseek(self.fd, 0, os.SEEK_SET)
            os.ftruncate(self.fd, 0)
        finally:
            self._abandon()

    def abandon(self) -> None:
        """Unlock + close without touching the payload. The join/held paths
        in acquire_sync_lock call this; only the owner may truncate."""
        self._abandon()

    def _abandon(self) -> None:
        try:
            _unlock_range(self.fd)
        except OSError:
            pass
        finally:
            os.close(self.fd)
            self.fd = -1


_FAULT_REPROBE_PAUSE = 0.02  # bounded re-probe pause (PRR-008)


def acquire_sync_lock(
    db_path: Path, *, wait: bool = False, poll_s: float = 0.2,
    timeout_s: float | None = None,
) -> SyncLock | None:
    """Acquire the whole-run lock. None means held or wait deadline reached.

    A bounded wait uses a monotonic deadline. Omitting the timeout preserves
    the indefinite wait for callers who explicitly choose wait=True. The
    first non-blocking probe runs even when the explicit timeout is zero.
    Same-host dead holders are recovered atomically; foreign ones are never stolen.
    """
    if timeout_s is not None and (not math.isfinite(timeout_s) or timeout_s < 0):
        raise ValueError("sync lock timeout must be finite and nonnegative")
    deadline = time.monotonic() + timeout_s if wait and timeout_s is not None else None

    def remaining_delay(delay: float) -> float:
        if deadline is None:
            return delay
        return max(0.0, min(delay, deadline - time.monotonic()))

    def wait_for_retry() -> bool:
        if not wait or (deadline is not None and time.monotonic() >= deadline):
            return False
        time.sleep(remaining_delay(poll_s))
        return deadline is None or time.monotonic() < deadline

    path = lock_path_for(db_path)

    def take_ownership(fd: int) -> SyncLock:
        lock = SyncLock(path, fd)
        try:
            _write_payload_locked(
                fd, {"pid": os.getpid(), "host": socket.gethostname(), "started_at": utcnow()}
            )
        except BaseException:
            lock.abandon()
            raise
        return lock

    while True:
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            _lock_range(fd)
        except OSError as lock_fault:
            os.close(fd)
            # Distinguish contention from an environmental fault (PRR-008).
            # The first instant is ambiguous: a genuine holder may hold the
            # range lock with its payload not yet (re)written, while a
            # transient environmental fault fails identically. Bounded
            # re-probe (reviewer prescription): after one short pause,
            # a holder still locks the file AND its payload is observable;
            # a persistent fault keeps failing with nothing to observe -
            # report it (a silent joined:true here was the original
            # PRR-008 silent false-success).
            time.sleep(remaining_delay(_FAULT_REPROBE_PAUSE))
            fd2 = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
            try:
                _lock_range(fd2)
            except OSError as retry_fault:
                os.close(fd2)
                holder = _observe_lock_file(path)
                # Only an explicit finite wait reports a payload-less lock as busy.
                known_busy = (
                    wait and timeout_s is not None and isinstance(retry_fault, BlockingIOError)
                )
                if holder is None and not known_busy:
                    raise lock_fault
                if not wait_for_retry():
                    return None
                continue
            except BaseException:
                os.close(fd2)
                raise
            # The second probe acquired the range lock. A prior holder may
            # have exited during the bounded re-probe window.
            return take_ownership(fd2)
        except BaseException:
            os.close(fd)
            raise
        try:
            payload = _read_payload_locked(fd)
            can_take = payload is None
            if payload is not None and payload.get("host") == socket.gethostname():
                try:
                    holder_pid = int(payload.get("pid", -1))
                except (TypeError, ValueError):
                    holder_pid = -1
                can_take = not _pid_alive(holder_pid)
        except BaseException:
            SyncLock(path, fd).abandon()
            raise
        if can_take:
            return take_ownership(fd)
        SyncLock(path, fd).abandon()
        if not wait_for_retry():
            return None
