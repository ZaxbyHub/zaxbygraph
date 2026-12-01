"""Transactional change-feed identity and storage primitives.

The feed is local to a store. Callers own the surrounding transaction.
"""
from __future__ import annotations

import secrets
import sqlite3


class TrackerCapacity(sqlite3.OperationalError):
    """A deliberate tracker capacity limit, distinct from SQLite faults."""


class ChangeConfigError(ValueError):
    """A caller-fixable change-feed configuration error."""


def change_retention() -> int:
    """Read and validate the per-repository journal retention setting."""
    import os

    value = os.environ.get("ZAXBYGRAPH_CHANGE_RETENTION", "10000")
    try:
        retention = int(value)
    except (ValueError, TypeError):
        raise ChangeConfigError(
            "ZAXBYGRAPH_CHANGE_RETENTION must be a positive integer"
        ) from None
    if not 1 <= retention <= 1000000:
        raise ChangeConfigError(
            "ZAXBYGRAPH_CHANGE_RETENTION must be between 1 and 1000000"
        )
    return retention


def migrate_v13(conn: sqlite3.Connection) -> None:
    """Install feed storage and seed existing repositories without history."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS change_repos (
            repo TEXT PRIMARY KEY,
            epoch TEXT NOT NULL,
            head_seq INTEGER NOT NULL,
            head_digest TEXT NOT NULL,
            horizon_seq INTEGER NOT NULL,
            horizon_digest TEXT NOT NULL,
            comparison_digest BLOB
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS change_events (
            repo TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            batch_id TEXT NOT NULL,
            batch_complete INTEGER NOT NULL,
            observed_at TEXT NOT NULL,
            number INTEGER NOT NULL,
            kind TEXT,
            open_before INTEGER NOT NULL,
            open_after INTEGER NOT NULL,
            facets TEXT NOT NULL,
            invalidation INTEGER NOT NULL,
            chain_digest TEXT NOT NULL,
            PRIMARY KEY (repo, sequence)
        )
    """)
    for row in conn.execute(
        "SELECT repo FROM sync_state UNION SELECT repo FROM items ORDER BY repo"
    ):
        ensure_repo(conn, row[0])


def _repo_exists(conn: sqlite3.Connection, repo: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sync_state WHERE repo = ? "
        "UNION ALL SELECT 1 FROM items WHERE repo = ? "
        "UNION ALL SELECT 1 FROM change_repos WHERE repo = ? LIMIT 1",
        (repo, repo, repo),
    ).fetchone() is not None


def ensure_repo(conn: sqlite3.Connection, repo: str) -> None:
    """Create a genesis once for a stored repo; caller owns commit."""
    if not _repo_exists(conn, repo):
        raise ValueError("change-feed repository is not initialized")
    epoch = secrets.token_hex(32)
    genesis = secrets.token_hex(32)
    conn.execute(
        "INSERT OR IGNORE INTO change_repos "
        "(repo, epoch, head_seq, head_digest, horizon_seq, horizon_digest) "
        "VALUES (?, ?, 0, ?, 0, ?)", (repo, epoch, genesis, genesis),
    )


def reset_repo(conn: sqlite3.Connection, repo: str) -> None:
    """Atomically invalidate this repo's cursors in the caller's transaction."""
    if not conn.in_transaction:
        raise ValueError("reset_repo requires an active transaction")
    if not _repo_exists(conn, repo):
        raise ValueError("change-feed repository is not initialized")
    ensure_repo(conn, repo)
    epoch = secrets.token_hex(32)
    genesis = secrets.token_hex(32)
    conn.execute("DELETE FROM change_events WHERE repo = ?", (repo,))
    conn.execute(
        "UPDATE change_repos SET epoch = ?, head_seq = 0, head_digest = ?, "
        "horizon_seq = 0, horizon_digest = ? WHERE repo = ?",
        (epoch, genesis, genesis, repo),
    )


class ChangeError(Exception):
    """A stable error returned by the public feed adapter."""

    def __init__(self, code: str, message: str, *, reason: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason = reason
        self.details = {"reason": reason} if reason else {}
        self.hint = ("Bootstrap with an empty cursor." if code == "reset_required"
                     else "Run sync to initialize the change feed." if code == "not_initialized"
                     else None)


def _cursor(repo: str, epoch: str, sequence: int, digest: str) -> str:
    import base64
    import json

    raw = json.dumps([1, repo, epoch, sequence, digest], separators=(",", ":"),
                     ensure_ascii=True).encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(token: str) -> tuple:
    import base64
    import json
    import re

    if not isinstance(token, str) or len(token) > 4096:
        raise ValueError("invalid cursor")
    raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
    value = json.loads(raw.decode("ascii"))
    if (not isinstance(value, list) or len(value) != 5 or type(value[0]) is not int
            or value[0] != 1
            or not isinstance(value[1], str) or not isinstance(value[2], str)
            or type(value[3]) is not int or value[3] < 0
            or not isinstance(value[4], str)
            or re.fullmatch(r"[0-9a-f]{64}", value[4]) is None):
        raise ValueError("invalid cursor")
    return tuple(value)


def read_changes(conn: sqlite3.Connection, repo: str, since: str | None = None,
                 limit: int = 100, scan_budget: int | None = None,
                 item: int | None = None, open_only: bool = False,
                 max_bytes: int | None = None) -> dict:
    """Read one pinned snapshot; the cursor advances over filtered records."""
    import hmac
    import json
    import re

    # Bound both cursor encoding and the repo field in a minimum-size page.
    # This applies only to the feed, leaving existing repo validation intact.
    if len(repo) > 1024 or len(json.dumps(repo, ensure_ascii=True)) > 2048:
        raise ChangeError("bad_request", "Repository identifier exceeds the change-feed size limit.")

    limit = min(max(int(limit), 1), 1000)
    scan_budget = min(max(int(scan_budget if scan_budget is not None else 10000), 1), 100000)
    max_bytes = min(max(int(max_bytes if max_bytes is not None else 1048576), 16384), 1048576)
    owns_snapshot = not conn.in_transaction
    if owns_snapshot:
        conn.execute("BEGIN")
    try:
        from .db import _TABLE_INTRODUCED_VERSION

        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version < _TABLE_INTRODUCED_VERSION["change_repos"]:
            raise ChangeError("not_initialized", "Repository change feed is not initialized.")
        state = conn.execute(
            "SELECT epoch, head_seq, head_digest, horizon_seq, horizon_digest "
            "FROM change_repos WHERE repo = ?", (repo,),
        ).fetchone()
        if state is None:
            raise ChangeError("not_initialized", "Repository change feed is not initialized.")
        epoch, head, head_digest, horizon, horizon_digest = state
        coverage_row = conn.execute(
            "SELECT full_sync_pending, listing_floor_active, last_error, "
            "last_full_sync_at, last_incr_sync_at FROM sync_state WHERE repo = ?", (repo,),
        ).fetchone()
        coverage = {"complete": bool(coverage_row and not coverage_row[0]
                                     and not coverage_row[1] and not coverage_row[2]
                                     and (coverage_row[3] or coverage_row[4])),
                    "full_sync_pending": bool(coverage_row and coverage_row[0]),
                    "listing_floor_active": bool(coverage_row and coverage_row[1])}
        head_cursor = _cursor(repo, epoch, head, head_digest)
        result = {"coverage": coverage, "events": [], "next_cursor": head_cursor, "has_more": False,
                  "scan_limited": False, "scanned": 0, "last_scanned_batch_id": None,
                  "last_scanned_batch_complete": True}
        if not since:
            return result
        try:
            _version, token_repo, token_epoch, seq, digest = _decode_cursor(since)
        except (ValueError, TypeError, UnicodeError, RecursionError):
            raise ChangeError("reset_required", "Invalid change cursor.", reason="invalid") from None
        if token_repo != repo or token_epoch != epoch:
            raise ChangeError("reset_required", "Cursor belongs to another repository or epoch.", reason="foreign")
        if seq < horizon:
            raise ChangeError("reset_required", "Change cursor has expired.", reason="expired")
        if seq > head:
            raise ChangeError("reset_required", "Change cursor is ahead of this store.", reason="future")
        if seq == horizon:
            expected = horizon_digest
        elif seq == head:
            expected = head_digest
        else:
            found = conn.execute("SELECT chain_digest FROM change_events WHERE repo = ? AND sequence = ?", (repo, seq)).fetchone()
            expected = found[0] if found else ""
        if (not isinstance(expected, str)
                or re.fullmatch(r"[0-9a-f]{64}", expected) is None
                or not hmac.compare_digest(digest, expected)):
            raise ChangeError("reset_required", "Change cursor diverges from this store.", reason="divergent")
        result["next_cursor"] = since
        scanned = 0
        size = 0
        for row in conn.execute(
            "SELECT sequence, batch_id, batch_complete, observed_at, number, kind, "
            "open_before, open_after, facets, invalidation, chain_digest FROM change_events "
            "WHERE repo = ? AND sequence > ? AND sequence <= ? ORDER BY sequence", (repo, seq, head)
        ):
            sequence, batch, complete, observed, number, kind, was_open, is_open, facets, invalidation, chain = row
            event = {"repo": repo, "number": number, "sequence": sequence,
                     "batch_id": batch, "batch_complete": bool(complete),
                     "observed_at": observed, "facets": json.loads(facets),
                     "invalidation": bool(invalidation)}
            if kind is not None:
                event["kind"] = kind
            matches = (item is None or number == item) and (not open_only or was_open or is_open)
            event_size = len(json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf8"))
            if matches and (len(result["events"]) >= limit or size + event_size > max_bytes):
                break
            scanned += 1
            seq = sequence
            result["next_cursor"] = _cursor(repo, epoch, seq, chain)
            result["last_scanned_batch_id"] = batch
            result["last_scanned_batch_complete"] = bool(complete)
            if matches:
                result["events"].append(event)
                size += event_size
            if scanned >= scan_budget:
                break
        result["scanned"] = scanned
        result["has_more"] = seq < head
        result["scan_limited"] = bool(result["has_more"] and scanned >= scan_budget)
        return result
    finally:
        if owns_snapshot:
            conn.rollback()


def append_events(conn: sqlite3.Connection, repo: str, events: list[dict]) -> None:
    """Append one repository's coalesced transaction batch, or reset on overflow.

    This low-level primitive does not discover mutations. The caller must supply
    every affected subject and own the evidence transaction.
    """
    import datetime
    import hashlib
    import json

    if not conn.in_transaction:
        raise ValueError("append_events requires an active transaction")
    if not events:
        return
    retention = change_retention()
    if len(events) > retention:
        reset_repo(conn, repo)
        return
    ensure_repo(conn, repo)
    state = conn.execute("SELECT epoch, head_seq, head_digest, horizon_seq FROM change_repos WHERE repo = ?", (repo,)).fetchone()
    epoch, sequence, previous, horizon = state
    ordered = sorted(events, key=lambda entry: entry["number"])
    if len({entry["number"] for entry in ordered}) != len(ordered):
        raise ValueError("events must be coalesced per item")
    batch = secrets.token_hex(16)
    observed = datetime.datetime.now(datetime.timezone.utc).isoformat()
    for index, entry in enumerate(ordered):
        number = entry["number"]
        if type(number) is not int or number <= 0:
            raise ValueError("invalid change subject")
        facets = entry["facets"]
        if not isinstance(facets, list) or not facets or any(not isinstance(f, str) or len(f) > 80 for f in facets):
            raise ValueError("invalid change facets")
        facets_json = json.dumps(sorted(set(facets)), ensure_ascii=True, separators=(",", ":"))
        if len(facets_json) > 8192:
            raise ValueError("change facets exceed event budget")
        kind = entry.get("kind")
        if kind not in (None, "issue", "pr"):
            raise ValueError("invalid item kind")
        sequence += 1
        complete = index == len(ordered) - 1
        before, after = bool(entry.get("open_before")), bool(entry.get("open_after"))
        invalidation = bool(entry.get("invalidation"))
        projection = [repo, epoch, sequence, batch, complete, observed, number,
                      kind, before, after, json.loads(facets_json), invalidation]
        payload = json.dumps(projection, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        chain = hashlib.sha256(bytes.fromhex(previous) + payload).hexdigest()
        conn.execute(
            "INSERT INTO change_events(repo, sequence, batch_id, batch_complete, observed_at, "
            "number, kind, open_before, open_after, facets, invalidation, chain_digest) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (repo, sequence, batch, int(complete), observed, number, kind,
             int(before), int(after), facets_json, int(invalidation), chain),
        )
        previous = chain
    conn.execute("UPDATE change_repos SET head_seq = ?, head_digest = ? WHERE repo = ?", (sequence, previous, repo))
    # Supported writers append contiguous sequences and prune complete prefixes.
    # The horizon is the last deleted sequence, so this is the exact row count
    # without scanning the retained journal on every item.
    if sequence - horizon > retention:
        cutoff = sequence - retention
        boundary = conn.execute(
            "SELECT sequence, chain_digest FROM change_events WHERE repo = ? "
            "AND sequence >= ? AND batch_complete = 1 ORDER BY sequence LIMIT 1", (repo, cutoff),
        ).fetchone()
        conn.execute("DELETE FROM change_events WHERE repo = ? AND sequence <= ?", (repo, boundary[0]))
        conn.execute("UPDATE change_repos SET horizon_seq = ?, horizon_digest = ? WHERE repo = ?", (boundary[0], boundary[1], repo))


# Tracker rows live in TEMP tables so savepoint and transaction rollback restore
# the preimages as well as the evidence. No connection-global Python cache is
# authoritative.
_TRACKER_ROW_BUDGET = 100000
_TRACKER_ACTOR_BUDGET = 10000
_TRACKER_SCAN_ROW_BUDGET = 100000
_TRACKER_OLD_REF_BUDGET = 100000
_TRACKER_OLD_REF_BYTES = 8 * 1024 * 1024
_TRACKER_ACTOR_REPO_BUDGET = 10000
_TRACKER_ACTOR_REPO_BYTES = 8 * 1024 * 1024


def _fanout_cap() -> int:
    import os
    raw = os.environ.get("ZAXBYGRAPH_CHANGE_ENDPOINT_FANOUT_CAP", "4096")
    try:
        cap = int(raw)
    except ValueError:
        raise ValueError("invalid change endpoint fanout cap") from None
    if not 1 <= cap <= 10000:
        raise ValueError("change endpoint fanout cap must be between 1 and 10000")
    return cap


def begin_tracking(conn: sqlite3.Connection) -> None:
    """Start a transaction-local capture; caller owns commit and rollback."""
    if not conn.in_transaction:
        raise ValueError("begin_tracking requires an active transaction")
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS zc_actor (login TEXT PRIMARY KEY, snapshot TEXT NOT NULL)")
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS zc_actor_refs (login TEXT NOT NULL, repo TEXT NOT NULL, number INTEGER NOT NULL, kind TEXT, is_open INTEGER NOT NULL, PRIMARY KEY(login, repo, number))")
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS zc_actor_overflow (login TEXT NOT NULL, repo TEXT NOT NULL, PRIMARY KEY(login, repo))")
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS zc_actor_repos (login TEXT NOT NULL, repo TEXT NOT NULL, PRIMARY KEY(login, repo))")
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS zc_old_actor_refs (login TEXT NOT NULL, repo TEXT NOT NULL, number INTEGER NOT NULL, kind TEXT, is_open INTEGER NOT NULL, PRIMARY KEY(login, repo, number))")
    conn.execute("DELETE FROM zc_old_actor_refs")
    conn.execute("DELETE FROM zc_actor")
    conn.execute("DELETE FROM zc_actor_refs")
    conn.execute("DELETE FROM zc_actor_overflow")
    conn.execute("DELETE FROM zc_actor_repos")


def _actor_refs(conn: sqlite3.Connection, login: str, repo: str, cap: int):
    """Yield distinct local owners with bounded scratch and raw-row work.

    Each source is streamed separately; a raw-row overflow conservatively
    invokes the bulk-comparison fallback rather than dropping a later owner.
    Canonical text checks prevent foreign or noncanonical edge ids from
    joining a same-numbered local item.
    """
    sources = (
        ("SELECT number FROM items INDEXED BY idx_items_repo_author WHERE repo = ? AND author = ? LIMIT ?", False),
        ("SELECT number FROM items INDEXED BY idx_items_repo_merged_by WHERE repo = ? AND merged_by = ? LIMIT ?", False),
        ("SELECT number FROM comments INDEXED BY idx_comments_repo_author WHERE repo = ? AND author = ? LIMIT ?", False),
        ("SELECT number FROM reviews INDEXED BY idx_reviews_repo_author WHERE repo = ? AND author = ? LIMIT ?", False),
        ("SELECT number FROM assignees INDEXED BY idx_assignees_repo_login WHERE repo = ? AND login = ? LIMIT ?", False),
        ("SELECT substr(dst_id, 1, 21), length(dst_id), instr(dst_id, char(0)) FROM edges INDEXED BY idx_edges_src "
         "WHERE repo = ? AND src_type = 'actor' AND src_id = ? AND dst_type = 'item' LIMIT ?", True),
        ("SELECT substr(src_id, 1, 21), length(src_id), instr(src_id, char(0)) FROM edges INDEXED BY idx_edges_dst "
         "WHERE repo = ? AND dst_type = 'actor' AND dst_id = ? AND src_type = 'item' LIMIT ?", True),
    )
    seen: set[int] = set()
    scanned = 0
    for sql, edge_id in sources:
        remaining = max(0, _TRACKER_SCAN_ROW_BUDGET - scanned)
        cursor = conn.execute(sql, (repo, login, remaining + 1))
        try:
            for row in cursor:
                scanned += 1
                if scanned > _TRACKER_SCAN_ROW_BUDGET:
                    raise TrackerCapacity("change tracker actor scan budget exceeded")
                number = row[0]
                if edge_id:
                    # Match the canonical decimal spelling of the item number.
                    if not isinstance(number, str) or row[1] is None or row[1] > 20 or row[2] != 0:
                        continue
                    try:
                        parsed = int(number)
                    except ValueError:
                        continue
                    if str(parsed) != number or not -(1 << 63) <= parsed < (1 << 63):
                        continue
                    number = parsed
                item = conn.execute(
                    "SELECT number, kind, state FROM items WHERE repo = ? AND number = ?",
                    (repo, number),
                ).fetchone()
                if item is None or item[0] in seen:
                    continue
                seen.add(item[0])
                yield item[0], item[1], item[2]
                if len(seen) > cap:
                    return
        finally:
            cursor.close()


def _actor_repos(conn: sqlite3.Connection, login: str):
    """Return only repos carrying an old or current reference to ``login``.

    The actor table is global, but its change feed is repo-local.  Scanning
    every initialized repo and probing all seven ownership paths per repo
    turns one profile update into unbounded unrelated work.  The TEMP set is
    transaction/savepoint scoped; rows removed earlier in this transaction
    enter through ``zc_old_actor_refs`` and therefore remain candidates.
    """
    sources = (
        ("SELECT substr(repo, 1, 4097), length(CAST(repo AS BLOB)) FROM items "
         "INDEXED BY idx_items_author_repo_number WHERE author = ?", (login,)),
        ("SELECT substr(repo, 1, 4097), length(CAST(repo AS BLOB)) FROM items "
         "INDEXED BY idx_items_merged_by_repo_number WHERE merged_by = ?", (login,)),
        ("SELECT substr(repo, 1, 4097), length(CAST(repo AS BLOB)) FROM comments "
         "INDEXED BY idx_comments_author_repo_number WHERE author = ?", (login,)),
        ("SELECT substr(repo, 1, 4097), length(CAST(repo AS BLOB)) FROM reviews "
         "INDEXED BY idx_reviews_author_repo_number WHERE author = ?", (login,)),
        ("SELECT substr(repo, 1, 4097), length(CAST(repo AS BLOB)) FROM assignees "
         "INDEXED BY idx_assignees_login_repo_number WHERE login = ?", (login,)),
        ("SELECT substr(repo, 1, 4097), length(CAST(repo AS BLOB)) FROM edges "
         "INDEXED BY idx_edges_actor_src_lookup "
         "WHERE src_type = 'actor' AND src_id = ? AND dst_type = 'item'", (login,)),
        ("SELECT substr(repo, 1, 4097), length(CAST(repo AS BLOB)) FROM edges "
         "INDEXED BY idx_edges_actor_dst_lookup "
         "WHERE dst_type = 'actor' AND dst_id = ? AND src_type = 'item'", (login,)),
        ("SELECT substr(repo, 1, 4097), length(CAST(repo AS BLOB)) "
         "FROM zc_old_actor_refs WHERE login = ?", (login,)),
    )
    conn.execute("DELETE FROM zc_actor_repos WHERE login = ?", (login,))
    try:
        scanned = retained = retained_bytes = 0
        for sql, params in sources:
            remaining = max(0, _TRACKER_SCAN_ROW_BUDGET - scanned)
            cursor = conn.execute(sql + " LIMIT ?", (*params, remaining + 1))
            try:
                for repo, repo_bytes in cursor:
                    scanned += 1
                    if scanned > _TRACKER_SCAN_ROW_BUDGET:
                        raise TrackerCapacity("change tracker actor repository scan budget exceeded")
                    if (not isinstance(repo, str) or not isinstance(repo_bytes, int)
                            or repo_bytes < 0 or repo_bytes > 4096):
                        raise TrackerCapacity("invalid actor reference repository")
                    inserted = conn.execute(
                        "INSERT OR IGNORE INTO zc_actor_repos VALUES (?, ?)", (login, repo)
                    ).rowcount
                    if inserted:
                        retained += 1
                        retained_bytes += repo_bytes + len(login.encode("utf-8")) + 32
                        if (retained > _TRACKER_ACTOR_REPO_BUDGET
                                or retained_bytes > _TRACKER_ACTOR_REPO_BYTES):
                            raise TrackerCapacity("change tracker actor repository budget exceeded")
            finally:
                cursor.close()
        for (repo,) in conn.execute(
            "SELECT repo FROM zc_actor_repos WHERE login = ? ORDER BY repo", (login,)
        ):
            yield repo
    finally:
        conn.execute("DELETE FROM zc_actor_repos WHERE login = ?", (login,))


def _actor_value(conn: sqlite3.Connection, login: str) -> str:
    import json
    row = conn.execute("SELECT login, html_url, is_bot FROM actors WHERE login = ?", (login,)).fetchone()
    return json.dumps(list(row) if row is not None else None, ensure_ascii=True, separators=(",", ":"))


def capture_actor(conn: sqlite3.Connection, login: str | None) -> None:
    """Capture the actor and its current local owners before its first write."""
    if not login:
        return
    if conn.execute("SELECT 1 FROM zc_actor WHERE login = ?", (login,)).fetchone():
        return
    count = conn.execute("SELECT COUNT(*) FROM zc_actor").fetchone()[0]
    if count >= _TRACKER_ACTOR_BUDGET:
        raise TrackerCapacity("change tracker actor budget exceeded")
    conn.execute("INSERT INTO zc_actor(login, snapshot) VALUES (?, ?)", (login, _actor_value(conn, login)))
    cap = _fanout_cap()
    # Count once per actor capture. The local count follows every insert and
    # delete; both it and the TEMP rows are discarded on exceptional return.
    retained = conn.execute("SELECT COUNT(*) FROM zc_actor_refs").fetchone()[0]
    for repo in _actor_repos(conn, login):
        count = 0

        def add_ref(number, kind, was_open):
            nonlocal count, retained
            inserted = conn.execute(
                "INSERT OR IGNORE INTO zc_actor_refs VALUES (?, ?, ?, ?, ?)",
                (login, repo, number, kind, int(was_open)),
            ).rowcount
            count += inserted
            retained += inserted
            if count <= cap and retained <= _TRACKER_ROW_BUDGET:
                return True
            # Never emit an incomplete actor preimage. The repository resets
            # only if the actor's stored value actually changes.
            conn.execute("INSERT OR IGNORE INTO zc_actor_overflow(login, repo) VALUES (?, ?)", (login, repo))
            removed = conn.execute(
                "DELETE FROM zc_actor_refs WHERE login = ? AND repo = ?", (login, repo)
            ).rowcount
            retained -= removed
            return False

        # References removed earlier in this transaction were captured locally
        # before their owning item changed. Preserve their old open state.
        overflow = False
        for number, kind, was_open in conn.execute(
            "SELECT number, kind, is_open FROM zc_old_actor_refs WHERE login = ? AND repo = ?",
            (login, repo),
        ):
            if not add_ref(number, kind, was_open):
                overflow = True
                break
        if overflow:
            continue
        for number, kind, state in _actor_refs(conn, login, repo, cap):
            if not add_ref(number, kind, state == "open"):
                break


def collect_actor_changes(conn: sqlite3.Connection) -> tuple[dict, set]:
    """Return coalesced actor invalidations and repos requiring a reset.

    A caller combines these with item/edge events before appending any batch.
    """
    cap = _fanout_cap()
    changes: dict[str, dict[int, dict]] = {}
    resets: set[str] = set()
    for login, before in conn.execute("SELECT login, snapshot FROM zc_actor ORDER BY login"):
        if before == _actor_value(conn, login):
            continue
        for (repo,) in conn.execute("SELECT repo FROM zc_actor_overflow WHERE login = ?", (login,)):
            resets.add(repo)
        for repo, number, kind, was_open in conn.execute(
            "SELECT repo, number, kind, is_open FROM zc_actor_refs WHERE login = ?", (login,)
        ):
            per_repo = changes.setdefault(repo, {})
            event = per_repo.setdefault(number, {"number": number, "kind": kind,
                "open_before": False, "open_after": False, "facets": ["actor"], "invalidation": True})
            event["open_before"] = event["open_before"] or bool(was_open)
        for repo in _actor_repos(conn, login):
            count = 0
            per_repo = changes.setdefault(repo, {})
            for number, kind, state in _actor_refs(conn, login, repo, cap):
                count += 1
                if count > cap:
                    resets.add(repo)
                    break
                event = per_repo.setdefault(number, {"number": number, "kind": kind,
                    "open_before": False, "open_after": False, "facets": ["actor"], "invalidation": True})
                event["kind"] = kind
                event["open_after"] = event["open_after"] or state == "open"
            if len(per_repo) > cap:
                resets.add(repo)
    for repo in resets:
        changes.pop(repo, None)
    return {repo: list(rows.values()) for repo, rows in changes.items() if rows}, resets
