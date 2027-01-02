"""Read-only resolution of stored repo-qualified references (issue #113)."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from zaxbygraph.db import open_existing
from zaxbygraph.paths import (
    _legacy_has_repo,
    legacy_db_paths,
    store_db_path,
)
from zaxbygraph.repo import (
    DEFAULT_HOST,
    RemoteAliasError,
    RepoError,
    _clean_host,
    remote_info,
    validate_slug,
)

DEFAULT_LIST_LIMIT = 50
MAX_LIST_LIMIT = 200
_REFERENCE_NUMBER = re.compile(r"[0-9]{1,10}", re.ASCII)


class Reference:
    """Canonical parsed reference identity."""

    __slots__ = ("host", "repo", "number")

    def __init__(self, host: str, repo: str, number: int) -> None:
        self.host = host
        self.repo = repo
        self.number = number

    def __iter__(self):
        yield self.host
        yield self.repo
        yield self.number

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Reference) and tuple(self) == tuple(other)

    def __repr__(self) -> str:
        return f"Reference(host={self.host!r}, repo={self.repo!r}, number={self.number!r})"


def parse_reference(ref: str) -> Reference:
    """Parse ``[host/]owner/repo#N`` with canonical host and repo keys."""
    if not isinstance(ref, str) or not ref:
        raise ValueError("reference must be a non-empty [host/]owner/repo#N string")
    left, marker, tail = ref.rpartition("#")
    if not marker or _REFERENCE_NUMBER.fullmatch(tail) is None:
        raise ValueError(f"malformed reference: {ref!r}")
    number = int(tail)
    if number < 1:
        raise ValueError(f"reference number must be at least 1: {ref!r}")
    parts = left.split("/")
    if len(parts) == 2:
        host, slug = DEFAULT_HOST, left
    elif len(parts) == 3:
        raw_host, owner, name = parts
        host = _clean_host(raw_host)
        if host is None:
            raise ValueError(f"invalid reference host: {raw_host!r}")
        slug = f"{owner}/{name}"
    else:
        raise ValueError(f"malformed reference identity: {left!r}")
    try:
        slug = validate_slug(slug)
    except RepoError as exc:
        raise ValueError(f"invalid reference repo: {exc}") from exc
    return Reference(host, slug, number)


def _source_repo(conn: sqlite3.Connection, repo: str | None) -> str:
    try:
        rows = conn.execute(
            "SELECT repo FROM sync_state UNION SELECT repo FROM items"
        ).fetchall()
    except sqlite3.OperationalError as exc:
        raise ValueError(f"source store identity is unreadable: {exc}") from exc
    stored = sorted({str(row[0]) for row in rows if row[0]})
    held = {name.lower() for name in stored}
    if repo is not None:
        try:
            source_repo = validate_slug(repo)
        except (RepoError, AttributeError) as exc:
            raise ValueError(f"invalid source repo: {exc}") from exc
        if held and source_repo not in held:
            # The shared read contract (README; cli._read_failure path): a
            # store holding OTHER repos is a wrong-store request error that
            # LISTS them.
            raise ValueError(
                f"no corpus for {source_repo}; this database holds: "
                + ", ".join(stored)
            )
        prefold = [name for name in stored if name.lower() == source_repo and name != source_repo]
        if prefold and source_repo not in stored:
            # ...and a store holding only a pre-fold (mixed-case) row of the
            # resolved repo is never silently treated as its corpus: it points
            # at the consolidation, exactly as every other read does.
            raise ValueError(
                f"no corpus for {source_repo}; this database holds "
                f"{', '.join(prefold)} - the same repo with pre-fold casing; "
                f"run: zaxbygraph doctor --consolidate --repo {source_repo}"
            )
        return source_repo
    if len(held) != 1:
        raise ValueError("source repo is ambiguous; pass repo explicitly")
    return validate_slug(held.pop())


def _canonical_store_host(path: Path, repo: str) -> str | None:
    """Return a host only for the canonical host/owner/repo/history.db path."""
    try:
        path = path.resolve()
        candidate = path.parents[2].name
        cleaned = _clean_host(candidate)
        if cleaned and store_db_path(cleaned, repo).resolve() == path:
            return cleaned
    except (OSError, RuntimeError, IndexError, ValueError):
        pass
    return None


def require_live_store_host(db_path: Path, repo: str, host: str | None) -> None:
    """Refuse a live request whose selected host conflicts with a canonical store."""
    identity_host = _canonical_store_host(db_path, repo)
    if identity_host is None:
        return
    selected_host = DEFAULT_HOST if host is None else _clean_host(host)
    if selected_host is None:
        raise RepoError("invalid GitHub host for a live operation")
    if selected_host != identity_host:
        raise RepoError(
            f"live host mismatch: resolved {selected_host!r}, but the database is "
            f"the {identity_host!r} store for {repo!r}"
        )


def _host_from_db(conn: sqlite3.Connection, repo: str, host: str | None) -> str:
    rows = conn.execute("PRAGMA database_list").fetchall()
    main = next((row[2] for row in rows if row[1] == "main"), "")
    path = Path(main) if main else None
    identity_host = _canonical_store_host(path, repo) if path is not None else None
    # The connection's own store-layout path is the authoritative source
    # identity when it resolves: an explicit `host` hint may not override
    # where the database actually lives, or a github.com source opened by an
    # enterprise-pinned caller would alias the enterprise store of the same
    # slug (impl-review round-2 regression: the self-alias test). The hint
    # applies only when the path carries no canonical identity.
    if identity_host is not None:
        if host is not None:
            cleaned = _clean_host(host)
            if cleaned is None:
                raise ValueError(f"invalid source host: {host!r}")
            if cleaned != identity_host:
                raise ValueError(
                    f"source host mismatch: the supplied connection is the "
                    f"{identity_host} store for {repo!r}, not {cleaned!r}"
                )
        return identity_host
    if host is not None:
        cleaned = _clean_host(host)
        if cleaned is None:
            raise ValueError(f"invalid source host: {host!r}")
        return cleaned
    try:
        origin_host, origin_repo = remote_info()
    except RemoteAliasError as exc:
        if exc.slug == validate_slug(repo):
            raise
        return DEFAULT_HOST
    except RepoError:
        return DEFAULT_HOST
    if origin_repo != repo:
        return DEFAULT_HOST
    return origin_host


def _freshness(conn: sqlite3.Connection, repo: str) -> dict:
    row = conn.execute(
        "SELECT * FROM sync_state WHERE lower(repo) = ? "
        "ORDER BY (repo = ?) DESC LIMIT 1", (repo.lower(), repo)
    ).fetchone()
    if row is None:
        return {"synced_at": None, "complete": None}
    keys = set(row.keys())
    stamps = [row[key] for key in ("last_incr_sync_at", "last_full_sync_at") if key in keys and row[key]]
    if "full_sync_pending" in keys:
        pending = bool(row["full_sync_pending"])
    else:
        pending = row["last_full_sync_at"] is None
    complete = (
        not pending
        and "last_error" in keys
        and row["last_error"] is None
        and not ("listing_floor_active" in keys and row["listing_floor_active"])
    )
    return {"synced_at": max(stamps) if stamps else None, "complete": bool(complete)}


def _source_identity(conn: sqlite3.Connection, repo: str | None, host: str | None) -> tuple[str, str]:
    source_repo = _source_repo(conn, repo)
    source_host = _host_from_db(conn, source_repo, host)
    return source_host, source_repo


def _legacy_destination(host: str, repo: str) -> Path | None:
    """Return a legacy candidate only for the checkout's own origin identity."""
    try:
        origin_host, origin_repo = remote_info()
    except RemoteAliasError as exc:
        if exc.slug == validate_slug(repo):
            raise
        return None
    except RepoError:
        return None
    if (origin_host, origin_repo) != (host, repo):
        return None
    for candidate in legacy_db_paths():
        if _legacy_has_repo(candidate, repo):
            return candidate
    return None


def _item_payload(conn: sqlite3.Connection, repo: str, number: int) -> dict | None:
    # Destination state is deliberately a bounded projection: selecting the
    # whole row would bypass the item surface's 20 KiB body bound and could
    # return multi-megabyte payloads (final-critic F2).
    row = conn.execute(
        "SELECT id, repo, number, kind, title, state, state_reason, author, "
        "created_at, updated_at, closed_at, merged_at, html_url, draft "
        "FROM items WHERE lower(repo) = ? AND number = ? "
        "ORDER BY (repo = ?) DESC LIMIT 1",
        (repo.lower(), number, repo),
    ).fetchone()
    return dict(row) if row is not None else None


def _reference_edge_page(
    conn: sqlite3.Connection,
    repo: str,
    canonical_id: str,
    limit: int,
) -> tuple[list[dict], int, bool]:
    where = (
        "lower(repo) = ? AND ((src_type = 'item' AND lower(src_id) = ?) "
        "OR (dst_type = 'item' AND lower(dst_id) = ?))"
    )
    params = (repo.lower(), canonical_id, canonical_id)
    total = conn.execute(
        f"SELECT COUNT(*) FROM edges WHERE {where}", params
    ).fetchone()[0]
    rows = conn.execute(
        "SELECT id, src_type, src_id, rel, dst_type, dst_id, confidence, evidence, source "
        f"FROM edges WHERE {where} ORDER BY id LIMIT ?",
        (*params, limit + 1),
    ).fetchall()
    return [dict(row) for row in rows[:limit]], int(total), int(total) > limit


def _has_edge_source(conn: sqlite3.Connection) -> bool:
    return any(row[1] == "source" for row in conn.execute("PRAGMA table_info(edges)"))


def _unsupported_source_schema(
    host: str, repo: str, number: int, freshness: dict, *, mode: str
) -> dict:
    return {
        "host": host,
        "repo": repo,
        "mode": mode,
        "number": number,
        "store": "store_unreadable",
        "store_error": "source schema does not support resolver evidence: edges.source is missing (requires schema v5)",
        "found": False,
        "item": None,
        "total_distinct": 0,
        "freshness": {
            "source": freshness,
            "destination": {"synced_at": None, "complete": None},
        },
        "refs": [],
        "truncated": False,
    }


class NoCorpusError(LookupError):
    """The SOURCE store holds no corpus for the repo (no sync_state row, or a
    failed first sync: zero items and no completed full sync — the shared
    issue-#72 C10 rule). Adapters map it to ``no_corpus``; every other
    LookupError (a missing local item) stays ``not_found``."""


def _validate_source_store(conn: sqlite3.Connection, repo: str) -> None:
    state = conn.execute(
        "SELECT repo, last_full_sync_at FROM sync_state WHERE lower(repo) = ?",
        (repo.lower(),),
    ).fetchone()
    if state is None:
        raise NoCorpusError(f"no corpus for {repo}")
    item = conn.execute(
        "SELECT 1 FROM items WHERE lower(repo) = ? LIMIT 1", (repo.lower(),)
    ).fetchone()
    if item is None and state["last_full_sync_at"] is None:
        raise NoCorpusError(f"no graph for {repo}; run zaxbygraph sync --repo {repo}")


@contextmanager
def _read_snapshot(conn: sqlite3.Connection) -> Iterator[None]:
    """Keep related reads consistent without ending a caller's transaction."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")


def _resolution_payload(
    conn: sqlite3.Connection,
    ref: Reference,
    source_host: str,
    source_repo: str,
    destination: Path | None,
    source_freshness: dict,
    source_refs: list[dict],
    total_distinct: int,
    truncated: bool,
) -> dict:
    base = {
        "host": ref.host,
        "repo": ref.repo,
        "mode": "resolve",
        "number": ref.number,
        "store": "no_store",
        "store_error": None,
        "found": False,
        "item": None,
        "total_distinct": total_distinct,
        "freshness": {
            "source": source_freshness,
            "destination": {"synced_at": None, "complete": None},
        },
        "refs": source_refs,
        "truncated": truncated,
    }
    if destination is None:
        return base
    target = conn
    owns_target = False
    try:
        # A self-reference resolves against the SUPPLIED connection whether
        # it is the canonical store, an explicit --db, or a legacy checkout
        # database — the caller's own corpus is the destination identity
        # when (host, slug) matches (impl-review F1; plan §Destination
        # identity). Only a genuinely foreign destination opens a second
        # store.
        same_source = (ref.host, ref.repo) == (source_host, source_repo)
        if not same_source:
            target = open_existing(destination)
            owns_target = True
        with _read_snapshot(target):
            base["store"] = "ok"
            base["freshness"]["destination"] = _freshness(target, ref.repo)
            base["item"] = _item_payload(target, ref.repo, ref.number)
            base["found"] = base["item"] is not None
            return base
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        base["store"] = "store_unreadable"
        base["store_error"] = str(exc)
        base["found"] = False
        base["item"] = None
        return base
    finally:
        if owns_target:
            target.close()


def resolve_reference(
    conn: sqlite3.Connection,
    ref: str,
    *,
    repo: str | None = None,
    host: str | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
) -> dict:
    """Resolve one stored foreign reference to destination cache state only."""
    page_size = _positive_limit(limit)
    parsed = parse_reference(ref)
    with _read_snapshot(conn):
        source_host, source_repo = _source_identity(conn, repo, host)
        _validate_source_store(conn, source_repo)
        source_freshness = _freshness(conn, source_repo)
        if not _has_edge_source(conn):
            return _unsupported_source_schema(
                parsed.host, parsed.repo, parsed.number, source_freshness, mode="resolve"
            )
        canonical_id = f"{parsed.repo}#{parsed.number}"
        source_refs, total_distinct, truncated = _reference_edge_page(
            conn, source_repo, canonical_id, page_size
        )
        canonical_path = store_db_path(parsed.host, parsed.repo)
        if (parsed.host, parsed.repo) == (source_host, source_repo):
            destination = canonical_path
        elif canonical_path.exists():
            destination = canonical_path
        else:
            destination = _legacy_destination(parsed.host, parsed.repo)
        return _resolution_payload(
            conn, parsed, source_host, source_repo, destination, source_freshness,
            source_refs, total_distinct, truncated,
        )


def _positive_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("limit must be a positive integer")
    return min(limit, MAX_LIST_LIMIT)


def list_references(
    conn: sqlite3.Connection,
    number: int,
    *,
    repo: str | None = None,
    host: str | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
) -> dict:
    """List distinct repo-qualified references adjacent to one local item."""
    if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= 2**63 - 1:
        raise ValueError("number must be a positive signed 64-bit integer")
    page_size = _positive_limit(limit)
    with _read_snapshot(conn):
        source_host, source_repo = _source_identity(conn, repo, host)
        _validate_source_store(conn, source_repo)
        local_id = str(number)
        item = conn.execute(
            "SELECT 1 FROM items WHERE lower(repo) = ? AND number = ? LIMIT 1",
            (source_repo, number),
        ).fetchone()
        if item is None:
            raise LookupError(f"item #{number} is not stored in {source_repo}")
        if not _has_edge_source(conn):
            return _unsupported_source_schema(
                source_host, source_repo, number, _freshness(conn, source_repo), mode="list"
            )
        candidate = (
            "SELECT e.id, CASE WHEN e.src_type = 'item' AND lower(e.src_id) = ? "
            "THEN e.dst_id ELSE e.src_id END AS ref_id, e.rel, e.source, e.evidence "
            "FROM edges AS e WHERE lower(e.repo) = ? AND "
            "((e.src_type = 'item' AND lower(e.src_id) = ?) OR "
            "(e.dst_type = 'item' AND lower(e.dst_id) = ?)) AND "
            "((e.src_type = 'item' AND lower(e.src_id) = ? AND e.dst_type = 'item') OR "
            "(e.dst_type = 'item' AND lower(e.dst_id) = ? AND e.src_type = 'item')) AND "
            "instr(CASE WHEN e.src_type = 'item' AND lower(e.src_id) = ? "
            "THEN e.dst_id ELSE e.src_id END, '/') > 0 AND "
            "instr(CASE WHEN e.src_type = 'item' AND lower(e.src_id) = ? "
            "THEN e.dst_id ELSE e.src_id END, '#') > 0 AND "
            "lower(CASE WHEN e.src_type = 'item' AND lower(e.src_id) = ? "
            "THEN e.dst_id ELSE e.src_id END) != ?"
        )
        params = (local_id, source_repo, local_id, local_id, local_id, local_id,
                  local_id, local_id, local_id, f"{source_repo}#{number}")
        cte = (
            "WITH candidates AS (" + candidate + "), valid AS ("
            "SELECT * FROM candidates WHERE "
            "length(ref_id) - length(replace(ref_id, '/', '')) = 1 AND "
            "length(ref_id) - length(replace(ref_id, '#', '')) = 1 AND "
            "instr(ref_id, char(0)) = 0 AND "
            "instr(ref_id, '/') > 1 AND "
            "instr(ref_id, '#') > instr(ref_id, '/') + 1 AND "
            "instr(ref_id, '#') < length(ref_id) AND "
            "substr(ref_id, 1, instr(ref_id, '/') - 1) NOT GLOB '*[^A-Za-z0-9_.-]*' AND "
            "substr(ref_id, 1, instr(ref_id, '/') - 1) NOT IN ('.', '..') AND "
            "substr(ref_id, instr(ref_id, '/') + 1, "
            "instr(ref_id, '#') - instr(ref_id, '/') - 1) NOT GLOB '*[^A-Za-z0-9_.-]*' AND "
            "substr(ref_id, instr(ref_id, '/') + 1, "
            "instr(ref_id, '#') - instr(ref_id, '/') - 1) NOT IN ('.', '..') AND "
            "substr(ref_id, instr(ref_id, '#') + 1) NOT GLOB '*[^0-9]*' AND "
            "substr(ref_id, instr(ref_id, '#') + 1, 1) != '0' AND "
            "length(substr(ref_id, instr(ref_id, '#') + 1)) BETWEEN 1 AND 10 AND "
            "CAST(substr(ref_id, instr(ref_id, '#') + 1) AS INTEGER) > 0 AND "
            "lower(ref_id) != ?"
            "), ranked AS ("
            "SELECT ref_id, rel, source, evidence, id, "
            "ROW_NUMBER() OVER (PARTITION BY lower(ref_id) ORDER BY id) AS rank "
            "FROM valid"
            "), first_edges AS (SELECT * FROM ranked WHERE rank = 1) "
        )
        params = (*params, f"{source_repo}#{number}")
        total = conn.execute(
            cte + "SELECT COUNT(*) FROM first_edges", params
        ).fetchone()[0]
        rows = conn.execute(
            cte + "SELECT ref_id, rel, source, evidence FROM first_edges "
            "ORDER BY ref_id COLLATE NOCASE, ref_id LIMIT ?",
            (*params, page_size + 1),
        ).fetchall()
        references = []
        for row in rows[:page_size]:
            ref_id = row["ref_id"]
            owner_repo, number_text = ref_id.rsplit("#", 1)
            references.append({
                "ref": ref_id,
                "repo": owner_repo.lower(),
                "number": int(number_text),
                "rel": row["rel"],
                "source": row["source"],
                "evidence": row["evidence"],
            })
        current_item = _item_payload(conn, source_repo, number)
        return {
            "found": True,
            "host": source_host,
            "mode": "list",
            "number": number,
            "repo": source_repo,
            "store": "ok",
            "store_error": None,
            "item": current_item,
            "freshness": {
                "source": _freshness(conn, source_repo),
                "destination": {"synced_at": None, "complete": None},
            },
            "refs": references,
            "total_distinct": int(total),
            "truncated": int(total) > page_size,
        }
