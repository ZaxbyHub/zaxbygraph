"""Transaction-scoped orchestration for evidence change notifications.

Preimages live in TEMP tables so SQLite savepoint rollback also rolls back
tracking state. Callers begin and finish inside their evidence transaction.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
import io
import pickle
import sqlite3

from . import changes
from .change_bulk import capture_bulk
from .change_edges import capture_edges, compare_edges
from .change_fingerprint import capture_item, compare_items

_PREIMAGE_BUDGET = 64 * 1024 * 1024


class _PreimageTooLarge(Exception):
    pass


class _BoundedBuffer(io.BytesIO):
    def __init__(self, limit: int):
        super().__init__()
        self.limit = limit

    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > self.limit:
            raise _PreimageTooLarge
        return super().write(data)


def _serialize(value: object, limit: int) -> bytes:
    target = _BoundedBuffer(max(0, limit))
    pickle.Pickler(target, protocol=4).dump(value)
    return target.getvalue()


def begin_tracking(conn: sqlite3.Connection) -> None:
    changes.begin_tracking(conn)
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS zc_tracking (active INTEGER NOT NULL)")
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS zc_items (repo TEXT NOT NULL, number INTEGER NOT NULL, item BLOB NOT NULL, edges BLOB NOT NULL, PRIMARY KEY(repo, number))")
    # Keep the serialized preimage total as transaction-local SQLite state.
    # This table participates in every enclosing savepoint, unlike a Python
    # cache, so rollback restores both the retained rows and their budget.
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS zc_preimage_bytes (used INTEGER NOT NULL)")
    conn.execute("DELETE FROM zc_tracking")
    conn.execute("DELETE FROM zc_items")
    conn.execute("DELETE FROM zc_preimage_bytes")
    conn.execute("INSERT INTO zc_tracking VALUES (1)")
    conn.execute("INSERT INTO zc_preimage_bytes VALUES (0)")


def active(conn: sqlite3.Connection) -> bool:
    if not conn.execute("SELECT 1 FROM sqlite_temp_master WHERE type = 'table' AND name = 'zc_tracking'").fetchone():
        return False
    return conn.execute("SELECT 1 FROM zc_tracking WHERE active = 1").fetchone() is not None


def track_item(conn: sqlite3.Connection, repo: str, number: int) -> None:
    """Capture the first preimage and old actor owners before any mutation."""
    if not active(conn):
        raise sqlite3.OperationalError("evidence write outside change tracking boundary")
    if conn.execute("SELECT 1 FROM zc_items WHERE repo = ? AND number = ?", (repo, number)).fetchone():
        return
    used = conn.execute("SELECT used FROM zc_preimage_bytes").fetchone()[0]
    snapshot = capture_item(conn, repo, number)
    try:
        edges = _serialize(capture_edges(conn, repo, number), _PREIMAGE_BUDGET - used)
        available = _PREIMAGE_BUDGET - used - len(edges)
        try:
            item = _serialize(snapshot, available)
        except _PreimageTooLarge:
            # The complete facet digests were streamed during capture. Retain
            # those instead of the detailed cells: equal digests remain a
            # no-op, while any difference requires a conservative reset.
            compact = replace(snapshot, cells={}, revisions=Counter(), overflowed=True)
            item = _serialize(compact, available)
    except _PreimageTooLarge:
        raise changes.TrackerCapacity("change tracker preimage budget exceeded") from None
    conn.execute("INSERT INTO zc_items VALUES (?, ?, ?, ?)", (repo, number, item, edges))
    conn.execute("UPDATE zc_preimage_bytes SET used = used + ?", (len(item) + len(edges),))
    # Preserve only local old references. Global fanout is expanded later if
    # and only if an actor's stored value actually changes.
    if snapshot.kind is not None:
        count, used_bytes = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(length(CAST(login AS BLOB)) + "
            "length(CAST(repo AS BLOB)) + 32), 0) FROM zc_old_actor_refs"
        ).fetchone()
        sources = (
            ("items", "author", "repo = ? AND number = ?", (repo, number)),
            ("items", "merged_by", "repo = ? AND number = ?", (repo, number)),
            ("comments", "author", "repo = ? AND number = ?", (repo, number)),
            ("reviews", "author", "repo = ? AND number = ?", (repo, number)),
            ("assignees", "login", "repo = ? AND number = ?", (repo, number)),
            ("edges INDEXED BY idx_edges_dst", "src_id",
             "repo = ? AND dst_type = 'item' AND dst_id = ? AND src_type = 'actor'", (repo, str(number))),
            ("edges INDEXED BY idx_edges_src", "dst_id",
             "repo = ? AND src_type = 'item' AND src_id = ? AND dst_type = 'actor'", (repo, str(number))),
        )
        seen = 0
        for table, column, predicate, params in sources:
            # Bound each source independently before deduplication. If a
            # source exceeds the raw-row budget, replay with bulk comparison
            # instead of building an unbounded DISTINCT/UNION temp table.
            sql = (f"SELECT substr({column}, 1, 4097), length(CAST({column} AS BLOB)) "
                   f"FROM {table} WHERE {predicate} AND {column} IS NOT NULL "
                   f"AND {column} != '' LIMIT ?")
            remaining = max(0, changes._TRACKER_OLD_REF_BUDGET - seen)
            for login, login_bytes in conn.execute(sql, (*params, remaining + 1)):
                seen += 1
                if not isinstance(login, str):
                    raise changes.TrackerCapacity("invalid old actor reference")
                used_bytes += login_bytes + len(repo.encode("utf-8")) + 32
                if (seen > changes._TRACKER_OLD_REF_BUDGET or login_bytes > 4096
                        or used_bytes > changes._TRACKER_OLD_REF_BYTES):
                    raise changes.TrackerCapacity("change tracker old actor reference budget exceeded")
                inserted = conn.execute(
                    "INSERT OR IGNORE INTO zc_old_actor_refs VALUES (?, ?, ?, ?, ?)",
                    (login, repo, number, snapshot.kind, int(snapshot.state == "open")),
                ).rowcount
                count += inserted
                if count > changes._TRACKER_OLD_REF_BUDGET:
                    raise changes.TrackerCapacity("change tracker old actor reference budget exceeded")


def capture_actor(conn: sqlite3.Connection, login: str | None) -> None:
    if active(conn):
        changes.capture_actor(conn, login)


def _repo_names(conn: sqlite3.Connection):
    """Visit initialized or stored repos without retaining a corpus-sized list."""
    last = ""
    while True:
        row = conn.execute(
            "SELECT MIN(repo) FROM ("
            "SELECT (SELECT repo FROM change_repos WHERE repo > ? ORDER BY repo LIMIT 1) AS repo "
            "UNION ALL SELECT (SELECT repo FROM sync_state WHERE repo > ? ORDER BY repo LIMIT 1) "
            "UNION ALL SELECT (SELECT repo FROM items WHERE repo > ? ORDER BY repo LIMIT 1))",
            (last, last, last),
        ).fetchone()
        if row is None or row[0] is None:
            return
        last = row[0]
        yield last


def run_tracked(conn: sqlite3.Connection, callback):
    """Run a database-only mutation, retrying capacity overflow by comparison.

    The caller owns an active write transaction and commits or rolls it back.
    The callback must be repeatable and must not perform external side effects.
    """
    if not conn.in_transaction or active(conn):
        raise sqlite3.OperationalError("change tracking requires an untracked transaction")
    conn.execute("SAVEPOINT zc_attempt")
    try:
        begin_tracking(conn)
        result = callback()
        finish_tracking(conn)
    except changes.TrackerCapacity:
        if not conn.in_transaction:
            raise
        conn.execute("ROLLBACK TO SAVEPOINT zc_attempt")
        conn.execute("RELEASE SAVEPOINT zc_attempt")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK TO SAVEPOINT zc_attempt")
            conn.execute("RELEASE SAVEPOINT zc_attempt")
        raise
    else:
        conn.execute("RELEASE SAVEPOINT zc_attempt")
        return result

    conn.execute("SAVEPOINT zc_fallback")
    try:
        if conn.execute("SELECT 1 FROM change_repos WHERE comparison_digest IS NOT NULL LIMIT 1").fetchone():
            raise sqlite3.DatabaseError("stale change comparison state")
        # A repo created by the callback has an empty preimage. The NUL identity
        # cannot be a valid repo and therefore selects no corpus rows.
        empty = capture_bulk(conn, "\x00").digest
        for repo in _repo_names(conn):
            changes.ensure_repo(conn, repo)
            digest = capture_bulk(conn, repo).digest
            conn.execute("UPDATE change_repos SET comparison_digest = ? WHERE repo = ?", (digest, repo))
        result = callback()
        for repo in _repo_names(conn):
            changes.ensure_repo(conn, repo)
            row = conn.execute("SELECT comparison_digest FROM change_repos WHERE repo = ?", (repo,)).fetchone()
            before = row[0] if row[0] is not None else empty
            if before != capture_bulk(conn, repo).digest:
                changes.reset_repo(conn, repo)
        conn.execute("UPDATE change_repos SET comparison_digest = NULL WHERE comparison_digest IS NOT NULL")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK TO SAVEPOINT zc_fallback")
            conn.execute("RELEASE SAVEPOINT zc_fallback")
        raise
    conn.execute("RELEASE SAVEPOINT zc_fallback")
    return result


def finish_tracking(conn: sqlite3.Connection) -> None:
    """Compare final evidence and append coalesced batches before commit."""
    if not active(conn):
        raise sqlite3.OperationalError("change tracker is not active")
    actor_events, resets = changes.collect_actor_changes(conn)
    events: dict[str, dict[int, dict]] = {}

    def merge(repo: str, entry: dict) -> None:
        # Legacy stores can contain subjects outside the public positive-ID
        # domain. Commit their evidence, but invalidate the whole feed rather
        # than emit an unaddressable subject or wedge every later sync.
        if type(entry["number"]) is not int or entry["number"] <= 0:
            resets.add(repo)
            return
        by_number = events.setdefault(repo, {})
        previous = by_number.get(entry["number"])
        if previous is None:
            by_number[entry["number"]] = dict(entry)
            return
        previous["facets"] = sorted(set(previous["facets"]) | set(entry["facets"]))
        previous["open_before"] = previous.get("open_before", False) or entry.get("open_before", False)
        previous["open_after"] = previous.get("open_after", False) or entry.get("open_after", False)
        previous["invalidation"] = previous.get("invalidation", False) or entry.get("invalidation", False)
        previous["kind"] = entry.get("kind") or previous.get("kind")

    for repo, rows in actor_events.items():
        for row in rows:
            merge(repo, row)
    for repo, number, item_blob, edge_blob in conn.execute("SELECT repo, number, item, edges FROM zc_items ORDER BY repo, number"):
        before = pickle.loads(item_blob)
        after = capture_item(conn, repo, number)
        comparison = compare_items(before, after)
        if comparison.uncertain:
            resets.add(repo)
        elif comparison.changed_facets:
            merge(repo, {"number": number, "kind": after.kind or before.kind,
                         "open_before": before.state == "open", "open_after": after.state == "open",
                         "facets": sorted(comparison.changed_facets), "invalidation": False})
        edge_rows, reset = compare_edges(pickle.loads(edge_blob), capture_edges(conn, repo, number))
        if reset:
            resets.add(repo)
        for row in edge_rows:
            merge(repo, row)
    for repo in sorted(resets):
        changes.reset_repo(conn, repo)
    for repo, rows in sorted(events.items()):
        if repo not in resets:
            changes.append_events(conn, repo, list(rows.values()))
    conn.execute("DELETE FROM zc_tracking")
    conn.execute("DELETE FROM zc_items")
    conn.execute("DELETE FROM zc_preimage_bytes")
    conn.execute("DELETE FROM zc_old_actor_refs")
