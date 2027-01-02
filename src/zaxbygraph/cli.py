from __future__ import annotations

import argparse
from contextlib import nullcontext
import difflib
import errno
import json
import math
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from zaxbygraph import __version__
from zaxbygraph import changes
from zaxbygraph import claims as claims_mod
from zaxbygraph import derive
from zaxbygraph import export
from zaxbygraph.db import (
    CURRENT_USER_VERSION,
    connect,
    connect_readonly_query,
    init_schema,
    open_existing,
)
from zaxbygraph.doctor import doctor as doctor_run, inspect_graphify
from zaxbygraph.snapshot import SnapshotError, publish as snapshot_publish, pull as snapshot_pull
# The default sync source is the GraphQL bulk source (issue #5); it is bound
# under the name the test suite patches (`zaxbygraph.cli.GhApiSource`), and
# the REST fallback stays reachable as GhRestSource for `--source rest`.
from zaxbygraph.gh_route import explicit_host, github_host
from zaxbygraph.github import GhApiSource as GhRestSource
from zaxbygraph.graphql import GraphQLSource as GhApiSource
from zaxbygraph.paths import (
    default_jsonl_dir,
    legacy_db_inventory,
    resolve_db,
    store_db_path,
)
from zaxbygraph.query import (
    _MAX_FETCH_LIMIT,
    _MAX_SQL_LIMIT,
    apply_item_bounds,
    assert_read_sql,
    churn,
    _clamp_limit,
    export_graph,
    file_history,
    item,
    item_as_of,
    item_history,
    _read_snapshot,
    issue_statuses,
    open_items,
    path_between,
    pr_overlap,
    related,
    resolve_file_history_path,
    run_sql,
    search,
    sql_deadline_from_env,
    sql_max_bytes_from_env,
    SqlTimeoutError,
    status,
    store_tables_hint,
    UnknownFilePathError,
    what_closed,
)
from zaxbygraph.repo import DEFAULT_HOST, GitDiscoveryTimeout, RepoError, remote_info, validate_slug
from zaxbygraph.resolve import (
    NoCorpusError,
    list_references,
    parse_reference,
    require_live_store_host,
    resolve_reference,
)
from zaxbygraph.schema_notes import describe_schema
from zaxbygraph.sync import (
    SyncError,
    SyncLock,
    acquire_sync_lock,
    read_lock_observer,
    sync_repo,
)


def _force_utf8_streams() -> None:
    """Pin stdout/stderr to UTF-8 regardless of the ambient locale.

    On Windows without UTF-8 overrides, a piped stdout is cp1252 and
    `json.dump(..., ensure_ascii=False)` aborts mid-encode on the first
    emoji, leaving truncated JSON on a zero-exit-looking pipe. `replace`
    keeps a lone surrogate in legacy garbled rows from crashing output.
    """
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            # stdin included: the MCP server decodes protocol frames from
            # it, and MCP stdio frames are UTF-8 by spec — a piped stdin
            # left on the Windows locale encoding would mojibake (or
            # crash decoding) non-ASCII frames.
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def _stdout_is_tty() -> bool:
    """A missing or unusable stdout is non-interactive."""
    stream = sys.stdout
    if stream is None:
        return False
    try:
        return bool(stream.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def _format_of(args: argparse.Namespace) -> str:
    fmt = getattr(args, "format", None)
    if fmt in ("json", "compact", "jsonl", "text"):
        return fmt
    return "text" if _stdout_is_tty() else "json"


def _fields_of(args: argparse.Namespace) -> list[str]:
    raw = getattr(args, "fields", None)
    if not raw:
        return []
    return [f.strip() for f in str(raw).split(",") if f.strip()]


def _freshness(conn: sqlite3.Connection | None, slug: str | None) -> dict:
    """The envelope's freshness block (issue #3 AC2).

    NULL-safe by construction: `mark_sync_finished` stamps exactly one of
    `last_full_sync_at`/`last_incr_sync_at` per run, so after a first full
    sync the other column is NULL — never max() the raw pair.
    """
    out: dict[str, Any] = {"synced_at": None, "age_s": None, "complete": False}
    if conn is None or not slug:
        return out
    try:
        row = conn.execute(
            "SELECT * FROM sync_state WHERE lower(repo) = ?", (slug,)
        ).fetchone()
    except sqlite3.Error:
        return out
    if row is None:
        return out
    keys = set(row.keys())
    stamps = [row[key] for key in ("last_full_sync_at", "last_incr_sync_at") if key in keys and row[key]]
    if stamps:
        synced_at = max(stamps)
        out["synced_at"] = synced_at
        try:
            parsed = datetime.fromisoformat(synced_at.replace("Z", "+00:00"))
            out["age_s"] = max(0, int((datetime.now(timezone.utc) - parsed).total_seconds()))
        except ValueError:
            out["age_s"] = None
    pending = (
        bool(row["full_sync_pending"])
        if "full_sync_pending" in keys
        else row["last_full_sync_at"] is None
    )
    out["complete"] = (
        not pending
        and "last_error" in keys
        and row["last_error"] is None
        and not ("listing_floor_active" in keys and row["listing_floor_active"])
    )
    return out


def _item_count(conn: sqlite3.Connection | None, slug: str | None) -> int:
    if conn is None or not slug:
        return 0
    try:
        row = conn.execute(
            "SELECT item_count FROM sync_state WHERE lower(repo) = ?", (slug,)
        ).fetchone()
    except sqlite3.Error:
        return 0
    if row is None or row["item_count"] is None:
        return 0
    return int(row["item_count"])


def corpus_state(
    conn: sqlite3.Connection | None, repo: str | None
) -> tuple[int, str | None]:
    """(live repo-scoped item count, sync_state.last_full_sync_at) — the ONE
    shared no-corpus decision input (issue #72 C10 / plan CF-E).

    The count is a live COUNT(*) over items, never the cached
    sync_state.item_count finish-time snapshot: a run that committed items
    but never finished can sit at item_count=0 while real rows exist, and
    such a store must NOT be rejected as no-corpus. A missing items table
    counts 0. The decision rule (both adapters, CLI `_open_for_read` and
    the MCP resolution path, call this same helper so neither drifts):
    no corpus iff the live count is 0 AND last_full_sync_at IS NULL —
    zero items whose first full sync never completed.
    """
    count = 0
    last_full: str | None = None
    if conn is None or not repo:
        return count, last_full
    try:
        # EXISTS/LIMIT-1 decides the same zero-items gate without scanning
        # the whole items table per read (FB-019: the COUNT's lower(repo)
        # predicate defeated the repo index and cost ~47 ms per read at
        # 300k items; the caller only ever tests count == 0).
        row = conn.execute(
            "SELECT 1 FROM items WHERE lower(repo) = ? LIMIT 1", (repo,)
        ).fetchone()
        count = 0 if row is None else 1
    except sqlite3.Error:
        # A store predating the items table (or unreadable now) has no
        # corpus this decision can see.
        count = 0
    try:
        row = conn.execute(
            "SELECT last_full_sync_at FROM sync_state WHERE lower(repo) = ?",
            (repo,),
        ).fetchone()
        if row is not None:
            last_full = row[0]
    except sqlite3.Error:
        last_full = None
    return count, last_full


def _identity_line(
    conn: sqlite3.Connection | None, slug: str | None, db_path: Path | None
) -> str | None:
    """The one stderr identity line every successful read prints (AC7).

    `synced` is the whole-second age (digits only — 0 means "no recorded
    sync age", always accompanied by complete=no); never the ISO timestamp.
    """
    if not slug:
        return None
    fresh = _freshness(conn, slug)
    age = fresh["age_s"]
    return (
        f"# db={db_path} repo={slug} items={_item_count(conn, slug)}"
        f" synced={age if age is not None else 0}"
        f" complete={'yes' if fresh['complete'] else 'no'}"
    )


_ERROR_CODES = {
    3: "no_corpus",
    2: "bad_request",
    1: "runtime",
    # The claim lifecycle outcomes (issues #77/#74): taken (pre-held issue,
    # invalid issue, partial-post rollback, pr-guard collisions), lost_race
    # (the read-after-post race lost twice) and github_unreachable (gh
    # failed before anything was posted) each exit with their OWN code so
    # retry logic can tell them apart.
    4: "taken",
    5: "lost_race",
    6: "github_unreachable",
}

#: The claim commands' outcome -> exit table. claimed/not_applicable are
#: quiet successes (exit 0); every other outcome is a failure envelope.
_CLAIM_OUTCOME_EXIT = {
    "claimed": 0,
    "not_applicable": 0,
    "taken": 4,
    "lost_race": 5,
    "github_unreachable": 6,
}


def _error_for(code_key: str, message: str, hint: str | None = None) -> dict:
    err: dict[str, Any] = {"code": code_key, "message": message}
    if hint:
        err["hint"] = hint
    return err


def _failure(code: int, message: str, hint: str | None = None) -> dict:
    return _error_for(_ERROR_CODES.get(code, "runtime"), message, hint)


def _project(row: Any, fields: list[str]) -> Any:
    if not fields or not isinstance(row, dict):
        return row
    out = {k: row[k] for k in fields if k in row}
    if row.get("not_found") is True:
        # The reserved per-row marker (multi-number item, issue #72 C22)
        # survives projection: it is the row's honest "this number is not
        # stored" flag, not a data field a caller narrows away.
        out["not_found"] = True
    return out


#: The per-command list selectors (issue #72 C13 / plan CF-F): the data key
#: whose list is that command's row stream for --fields projection and
#: --format jsonl. Commands whose data is already a bare list (open, churn,
#: multi-number item) need no selector; payloads without an entry here keep
#: their existing paths (single-number item stays an object with current fields,
#: sql keeps its {columns, rows} projection).
_LIST_KEY_BY_COMMAND = {
    "search": "items",
    "related": "nodes",
    "similar": "candidates",
    "triage": "rows",
    "bundle": "bundles",
    "claims": "claims",
    "resolve-ref": "refs",
}


def _selected_rows(payload: Any, list_key: str | None) -> list[Any] | None:
    """The row stream a --fields/--format jsonl caller targets: a bare list
    payload, or the selector-named list inside a dict payload. None when
    this payload has no row stream."""
    if isinstance(payload, list):
        return payload
    if (
        list_key is not None
        and isinstance(payload, dict)
        and isinstance(payload.get(list_key), list)
    ):
        return payload[list_key]
    return None


def _projection_report(
    command: str | None,
    data: Any,
    fields: list[str],
    *,
    error: dict | None,
) -> dict:
    """Describe the CLI row collections affected by ``--fields``.

    Missing keys are evidence-based: an empty row collection reports the
    selected keys, but does not claim that any of them were absent.
    """
    supports_projection = command in _LIST_KEY_BY_COMMAND or command in {
        "churn", "item", "open", "sql"
    }
    if not supports_projection:
        return {"supported": False, "collections": []}

    if error is not None or not fields:
        return {"supported": True, "collections": []}

    collection: tuple[str, list[Any]] | None = None
    if isinstance(data, list):
        collection = ("", data)
    elif command == "item" and isinstance(data, dict) and "number" in data:
        collection = ("", [data])
    elif (
        command in _LIST_KEY_BY_COMMAND
        and isinstance(data, dict)
        and isinstance(data.get(_LIST_KEY_BY_COMMAND[command]), list)
    ):
        key = _LIST_KEY_BY_COMMAND[command]
        collection = ("/" + key.replace("~", "~0").replace("/", "~1"), data[key])
    elif isinstance(data, dict) and isinstance(data.get("rows"), list):
        rows = data["rows"]
        columns = data.get("columns")
        if rows and isinstance(rows[0], list) and isinstance(columns, list):
            common_width = min(len(row) for row in rows if isinstance(row, list))
            available = set(columns[:common_width])
            missing = set(fields) - available
            return {
                "supported": True,
                "collections": [{
                    "path": "/rows",
                    "selected_fields": list(fields),
                    "missing_fields": sorted(missing),
                    "rows": len(rows),
                }],
            }
        collection = ("/rows", rows)

    if collection is None:
        return {"supported": True, "collections": []}

    path, rows = collection
    missing = set()
    if rows:
        for row in rows:
            if isinstance(row, dict):
                missing.update(field for field in fields if field not in row)
    return {
        "supported": True,
        "collections": [{
            "path": path,
            "selected_fields": list(fields),
            "missing_fields": sorted(missing),
            "rows": len(rows),
        }],
    }


#: The envelope contract version (issues #92/#93 AC12): every envelope names
#: the contract it answers with, additively after `truncated`.
ENVELOPE_VERSION = "0.3"

#: Per-invocation context (issues #92/#93 AC3): whatever _open_for_read
#: resolved and the freshness captured WHILE the connection was open, so
#: every post-open failure arm (and main's catch-all) reports the opened
#: store's truthful identity/freshness even after the connection closed.
#: Reset at the start of main() and cleared when main() returns.
_INVOCATION: dict[str, Any] = {}

#: Set once a stdout write died (issues #92/#93 AC1): later writes no-op so
#: the command still returns its OWN exit code instead of a traceback.
_STDOUT_DEAD = False


def _single_repo_freshness(conn: sqlite3.Connection | None) -> dict:
    """The no-filter fallback (plan round-3 clarification): a post-open
    failure that resolved no repo filter reports the freshness of the
    store's SINGLE stored repo (exactly one distinct repo in sync_state);
    with zero or several stored repos the null block is the honest answer
    (no guessing among repos)."""
    out: dict[str, Any] = {"synced_at": None, "age_s": None, "complete": False}
    if conn is None:
        return out
    try:
        repos = [row["repo"] for row in conn.execute("SELECT DISTINCT repo FROM sync_state")]
    except sqlite3.Error:
        return out
    if len(repos) != 1:
        return out
    return _freshness(conn, repos[0])


def _open_freshness(conn: sqlite3.Connection | None, slug: str | None) -> dict:
    """Best-effort freshness of an OPEN connection for the failure arms
    that must close it before emitting (issues #92/#93 AC3): the resolved
    slug's block, the single-stored-repo fallback when no slug resolved,
    or the null block when there is no connection to read — or when the
    read itself faults (a guard rejection must not become a traceback,
    so the capture inside a failing arm degrades to the null block)."""
    null: dict[str, Any] = {"synced_at": None, "age_s": None, "complete": False}
    if conn is None:
        return null
    try:
        return _freshness(conn, slug) if slug else _single_repo_freshness(conn)
    except Exception:
        return null


def _readonly_freshness(db_path: Path, slug: str) -> dict:
    """Read the selected store's freshness without creating or migrating it."""
    try:
        conn = open_existing(db_path)
    except Exception:
        return _freshness(None, slug)
    try:
        return _freshness(conn, slug)
    except Exception:
        return _freshness(None, slug)
    finally:
        conn.close()


def _joined_sync_freshness(db_path: Path, slug: str) -> dict:
    """Validate an existing store before reporting that sync joined it.

    The owner may hold the lock before creating its database, so an absent
    path is a valid joined state with unknown freshness. Once a file exists,
    however, it must be readable and supported before we report success.
    This stays read-only and never migrates the store.
    """
    try:
        conn = open_existing(db_path)
    except FileNotFoundError:
        return _freshness(None, slug)
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version > CURRENT_USER_VERSION:
            raise RuntimeError(
                f"database schema version {version} is newer than this build supports "
                f"({CURRENT_USER_VERSION}); upgrade zaxbygraph"
            )
        return _freshness(conn, slug)
    finally:
        conn.close()


def _note_open(conn: sqlite3.Connection, slug: str | None, db_path: Path) -> None:
    """Record the invocation context at open time (AC3): the resolved
    identity plus the freshness read while the connection is open, so the
    failure arms that close first still answer it."""
    _INVOCATION["repo"] = slug
    _INVOCATION["db"] = str(db_path) if db_path else None
    _INVOCATION["freshness"] = _open_freshness(conn, slug)


def build_envelope(
    data: Any,
    *,
    conn: sqlite3.Connection | None = None,
    slug: str | None = None,
    db_path: Path | str | None = None,
    error: dict | None = None,
    truncated: bool = False,
    freshness: dict | None = None,
) -> dict:
    """The one envelope shape (issue #3 AC2): ok, db, repo, freshness,
    data, truncated, version — plus error on failures."""
    if freshness is None:
        if conn is not None:
            freshness = _freshness(conn, slug)
        elif error is not None and _INVOCATION.get("freshness") is not None:
            # A post-open failure arm that closed the connection (or never
            # passed it) still reports the freshness captured at open
            # (issues #92/#93 AC3); pre-open refusals keep the null block.
            freshness = _INVOCATION["freshness"]
        else:
            freshness = _freshness(None, slug)
    env: dict[str, Any] = {
        "ok": error is None,
        "db": str(db_path) if db_path else None,
        "repo": slug,
        "freshness": freshness,
        "data": None if error is not None else data,
        "truncated": bool(truncated),
        "version": ENVELOPE_VERSION,
    }
    if error is not None:
        env["error"] = error
    return env


def _write_stdout(text: str) -> None:
    """One stdout write, translated at the boundary: Windows reports a dead
    pipe as plain OSError(EINVAL) from the buffered writer, which main()'s
    dispatch-level BrokenPipeError catch would never see - a mid-render
    failure on a large output must reach the quiet-exit handler (final-critic
    r1 f2; check C24's small-output leg cannot discriminate this).
    Issues #92/#93 AC1: the boundary now ABSORBS the dead pipe - the write
    is dropped, the invocation's stdout is marked dead (later writes
    no-op), and the caller returns normally so the command keeps its OWN
    exit code instead of a flattened 0."""
    global _STDOUT_DEAD
    if _STDOUT_DEAD or sys.stdout is None:
        _STDOUT_DEAD = True
        return
    try:
        sys.stdout.write(text)
    except BrokenPipeError:
        _STDOUT_DEAD = True
    except OSError as exc:
        if exc.errno in (errno.EINVAL, errno.EPIPE, errno.EBADF):
            _STDOUT_DEAD = True
            return
        raise


def _render_json(env: dict, indent: int | None) -> None:
    _write_stdout(json.dumps(env, indent=indent, ensure_ascii=False, default=str))
    _write_stdout("\n")


def _echo_stderr(text: str) -> None:
    """One best-effort stderr write (review F1, issues #92/#93 AC1): the
    human echo must never decide the process outcome. A dead stderr pipe
    — BrokenPipeError, or Windows OSError(EINVAL)/POSIX EPIPE/closed-fd
    EBADF — is absorbed HERE so the command still renders its envelope on a
    live stdout and returns its OWN exit code instead of feeding the
    dispatch-level dead-pipe arm a bare 0."""
    if sys.stderr is None:
        return
    try:
        print(text, file=sys.stderr)
    except BrokenPipeError:
        _silence_broken_stderr()
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.EPIPE, errno.EBADF):
            raise
        _silence_broken_stderr()


def emit_result(
    args: argparse.Namespace,
    data: Any,
    *,
    conn: sqlite3.Connection | None = None,
    slug: str | None = None,
    db_path: Path | str | None = None,
    error: dict | None = None,
    truncated: bool = False,
    freshness: dict | None = None,
    identity_line: str | None = None,
    identity: bool = True,
    echo: bool = True,
) -> None:
    """The single output owner (issue #3): envelope assembly, all formats,
    --fields projection, the stderr identity line on text-mode success
    (machine formats stay silent on stderr; the json/compact envelope keeps
    db, repo and freshness - not the line's items count - while jsonl list
    payloads print rows only with no envelope at all - issue #17; a dict
    payload's selected row list streams the same way, issue #72 C13), and the
    one-line stderr error echo on
    failure (the human contract the error-channel tests pin; the structured
    envelope goes to stdout)."""
    # --max-age refreshed the store on this invocation (issue #31 AC5): the
    # flag is stamped by _refresh_if_stale and merged into every dispatcher's
    # freshness block here, the one shared envelope builder.
    if (
        error is not None
        and getattr(args, "_refresh_failed", False)
        and freshness is None
        and conn is None
        and _INVOCATION.get("freshness") is not None
    ):
        # This is a pre-refresh snapshot, not a post-failure inspection.
        # The label is additive, so success envelopes remain byte-stable.
        freshness = {**_INVOCATION["freshness"], "observation": "pre_refresh"}
    if getattr(args, "_refreshed", False):
        if freshness is None:
            if (
                conn is None
                and error is not None
                and _INVOCATION.get("freshness") is not None
            ):
                # A post-open failure arm that closed the connection first:
                # keep the freshness captured at open (issues #92/#93 AC3),
                # not the null block (PR #98 cubic round 2).
                freshness = _INVOCATION["freshness"]
            else:
                freshness = _freshness(conn, slug)
        if freshness is not None:
            freshness = {**freshness, "refreshed": True}
    fields = _fields_of(args)
    list_key = _LIST_KEY_BY_COMMAND.get(getattr(args, "cmd", None))
    projection = None
    if getattr(args, "projection_diagnostics", False):
        projection = _projection_report(
            getattr(args, "cmd", None), data, fields, error=error
        )
    payload = data
    columns: list[str] | None = None
    if fields and error is None:
        if isinstance(data, list):
            payload = [_project(row, fields) for row in data]
        elif (
            getattr(args, "cmd", None) == "item"
            and isinstance(data, dict)
            and "number" in data
        ):
            # Single-number item under --fields: AC4 names item; the frozen
            # check pins the multi-number stream, this projects the one-item
            # dict. WITHOUT the flag the payload is untouched byte-for-byte;
            # WITH it the item projects (final-critic r1 f4, r2 pin).
            payload = _project(data, fields)
        elif (
            list_key is not None
            and isinstance(data, dict)
            and isinstance(data.get(list_key), list)
        ):
            # The command's named row list (issue #72 C13): --fields narrows
            # the dict payload to that stream with its rows projected — the
            # projection is observable even when the stream is empty, and
            # the envelope still carries db/repo/freshness for identity.
            payload = {list_key: [_project(row, fields) for row in data[list_key]]}
        elif isinstance(data, dict) and isinstance(data.get("rows"), list):
            # sql's rows project despite dict-shaped data (plan item 5).
            # Objects mode projects keys; array mode projects positions so
            # columns and rows stay aligned (PRR-002).
            cols = data.get("columns")
            payload = dict(data)
            if (
                data["rows"]
                and isinstance(data["rows"][0], list)
                and isinstance(cols, list)
            ):
                idxs = [i for i, c in enumerate(cols) if c in fields]
                payload["rows"] = [
                    [row[i] for i in idxs if i < len(row)] for row in data["rows"]
                ]
                payload["columns"] = [cols[i] for i in idxs]
            else:
                payload["rows"] = [_project(row, fields) for row in data["rows"]]
                if isinstance(cols, list):
                    payload["columns"] = [c for c in cols if c in fields]
    env = build_envelope(
        payload,
        conn=conn,
        slug=slug,
        db_path=db_path,
        error=error,
        truncated=truncated,
        freshness=freshness,
    )
    if projection is not None:
        env["projection"] = projection
    if error is not None and echo:
        # Review F1: the echo is best-effort — a dead stderr must not stop
        # the envelope rendering on a live stdout below.
        _echo_stderr(f"error: {error.get('message', '')}")
    fmt = _format_of(args)
    global _STDOUT_DEAD
    try:
        if fmt == "text":
            # Failures answer through the stderr echo; rendering the null payload
            # would print a literal "None" to stdout (4.5 review finding 2).
            if error is None:
                _emit_text(payload)
        elif fmt == "jsonl":
            stream = None if error is not None else _selected_rows(payload, list_key)
            if stream is not None:
                for row in stream:
                    _write_stdout(json.dumps(row, ensure_ascii=False, default=str) + "\n")
            else:
                _render_json(env, indent=None)
        elif fmt == "compact":
            _render_json(env, indent=None)
        else:
            _render_json(env, indent=2)
    except BrokenPipeError:
        # The render boundary (issues #92/#93 AC1): a dead stdout is
        # absorbed here - the command returns its OWN exit code (failures
        # their nonzero code, successes 0); later writes no-op.
        _STDOUT_DEAD = True
    if identity_line is None and identity and error is None and slug:
        identity_line = _identity_line(conn, slug, db_path)
    if identity_line and fmt == "text":
        # Text mode only (issue #17): machine formats must stay strict-parse
        # safe under merged-stream captures. The json/compact envelope still
        # carries db, repo and freshness (not the items count the line
        # printed); jsonl list payloads print rows only, so on that surface
        # the identity data is simply absent. Best-effort (review F1): the
        # line rides after the render, so a dead stderr cannot cost the
        # caller its (successful) answer either.
        _echo_stderr(identity_line)
    if projection is not None and fmt in ("jsonl", "text"):
        _echo_stderr(json.dumps({"projection": projection}, ensure_ascii=False))


def _emit_text(data: Any) -> None:
    """The historical text-mode rendering: bare data, never envelope keys.
    Writes ride _write_stdout so a dead pipe mid-render (text mode on a
    large payload) still reaches the quiet BrokenPipe exit (final-critic
    r2 R2-1)."""
    if isinstance(data, dict):
        for key, val in data.items():
            if isinstance(val, (dict, list)):
                _write_stdout(f"{key}:\n")
                _write_stdout(json.dumps(val, indent=2, ensure_ascii=False, default=str) + "\n")
            else:
                _write_stdout(f"{key}: {val}\n")
        return
    if isinstance(data, list):
        _write_stdout(json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n")
        return
    _write_stdout(f"{data}\n")


def emit_failure(
    args: argparse.Namespace,
    code: int,
    message: str,
    *,
    slug: str | None = None,
    db_path: Path | str | None = None,
    code_key: str | None = None,
    hint: str | None = None,
    freshness: dict | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Post-parse failure: structured error envelope on stdout, the one-line
    human echo on stderr, exit code unchanged. `freshness` is used verbatim
    when given; else it is built from `conn`; else (issues #92/#93 AC3) the
    per-invocation context captured at open answers for arms that already
    closed the connection."""
    err = (
        _error_for(code_key, message, hint)
        if code_key
        else _failure(code, message, hint)
    )
    emit_result(
        args,
        None,
        conn=conn,
        slug=slug,
        db_path=db_path,
        error=err,
        identity=False,
        freshness=freshness,
    )
    return code


class _ReadFailure(Exception):
    """A read that must not proceed: carries its result envelope details."""

    def __init__(
        self,
        code: int,
        message: str,
        code_key: str | None = None,
        *,
        hint: str | None = None,
        freshness: dict | None = None,
        repo: str | None = None,
        db_path: Path | str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.code_key = code_key
        self.hint = hint
        self.freshness = freshness
        self.repo = repo
        self.db_path = db_path


def _emit_read_failure(
    args: argparse.Namespace,
    failure: _ReadFailure,
    repo: str | None,
    db_path: Path | None,
) -> int:
    return emit_failure(
        args,
        failure.code,
        failure.message,
        slug=failure.repo or repo or getattr(args, "repo", None) or None,
        db_path=failure.db_path or db_path or getattr(args, "db", None),
        code_key=failure.code_key,
        hint=failure.hint,
        freshness=failure.freshness,
    )


def _resolved_repo(args: argparse.Namespace) -> tuple[str | None, str]:
    """(repo, host) for a command. An explicitly empty --repo means
    "no filter" (repo None). A bare --repo slug carries no host: it keys
    the store under github.com (README documents the boundary)."""
    repo_flag = getattr(args, "repo", None)
    if repo_flag is None:
        host, slug = remote_info()
        return slug, host
    if repo_flag == "":
        return None, DEFAULT_HOST
    return validate_slug(repo_flag), DEFAULT_HOST


def _parse_max_age(value: str) -> int:
    """--max-age D: integer seconds or <n><s|m|h|d> (issue #31 AC5).

    A negative or malformed value raises ArgumentTypeError, which argparse
    turns into the standard usage error (exit 2)."""
    text = str(value).lower()
    if not text:
        raise argparse.ArgumentTypeError("empty --max-age value")
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if text[-1] in units and text[:-1]:
        num, unit = text[:-1], text[-1]
    else:
        num, unit = text, "s"
    # ASCII digits only: int() also accepts "1_0", "+5" and non-ASCII
    # numerics, silently reinterpreting mistyped budgets (PR review).
    if re.fullmatch(r"[0-9]+", num) is None:
        raise argparse.ArgumentTypeError(
            f"invalid --max-age value: {value!r}"
        )
    return int(num) * units[unit]


def _parse_wait_timeout(value: str) -> float:
    """Finite, nonnegative seconds for an explicit lock wait deadline."""
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(
            f"invalid --wait-timeout value: {value!r}"
        ) from exc
    if not math.isfinite(timeout) or timeout < 0:
        raise argparse.ArgumentTypeError(
            f"--wait-timeout must be a finite nonnegative number: {value!r}"
        )
    return timeout


def _parse_sample(value: str) -> int:
    """Parse a positive ASCII --sample size."""
    text = str(value).strip()
    if re.fullmatch(r"[0-9]+", text) is None or int(text) < 1:
        raise argparse.ArgumentTypeError("--sample must be a positive integer")
    return int(text)


def _parse_comment_cap(value: str) -> int:
    """--max-comments K: ASCII non-negative integer, rejected at the parser
    so the answer does not depend on the item existing (PR review)."""
    text = str(value).strip()
    if re.fullmatch(r"[0-9]+", text) is None:
        raise argparse.ArgumentTypeError(
            f"invalid --max-comments value: {value!r}"
        )
    return int(text)


def _parse_body_chars(value: str) -> int:
    """--max-body-chars N (08b review Q2, unified with the MCP get_item
    contract): ASCII non-negative integer. 0 is the EXPLICIT "uncapped"
    override — the default 20 KiB body bound does not apply — and a
    negative value is the standard usage error (exit 2 / bad_request
    envelope under machine formats), never a silently-ignored flag."""
    text = str(value).strip()
    if re.fullmatch(r"[0-9]+", text) is None:
        raise argparse.ArgumentTypeError(
            f"invalid --max-body-chars value: {value!r}"
        )
    return int(text)


def _parse_offset(value: str) -> int:
    """--offset N (search paging, issue #72 C14): ASCII non-negative integer;
    negative values are rejected at the parser, never silently clamped. The
    magnitude shares --limit's ceiling: a huge offset reaches the SQL bind
    as window=offset+limit and would raise OverflowError past every
    envelope (FB-002, the #55 class)."""
    text = str(value).strip()
    if re.fullmatch(r"[0-9]+", text) is None:
        raise argparse.ArgumentTypeError(
            f"invalid --offset value: {value!r}"
        )
    parsed = int(text)
    if parsed > _MAX_FETCH_LIMIT:
        raise argparse.ArgumentTypeError(
            f"--offset value too large: {value!r}"
            f" (maximum {_MAX_FETCH_LIMIT})"
        )
    return parsed


def _sync_core(
    conn: sqlite3.Connection,
    slug: str,
    *,
    force: bool,
    include_patches: bool,
    jsonl_path: Path | None,
    numbers: list[int] | None,
    source_name: str,
    stamp_source: str | None = None,
) -> dict:
    """One quiet sync_repo call against an open writable connection (issue #31).

    cmd_sync and the --max-age refresh share this so both paths issue exactly
    one sync_repo call. Neither path acquires the lock here — the caller owns
    the lock and maps failures to its own reporting channel (cmd_sync to its
    result envelope, the refresh path to a coded _ReadFailure). source_name
    constructs the fetch source (graphql default); stamp_source is what the
    run records as its requested profile — None (an unstated source) leaves
    any recorded value untouched (issue #48, cubic re-review)."""
    if source_name == "rest":
        source: object = GhRestSource(*slug.split("/", 1))
    else:
        source = GhApiSource(*slug.split("/", 1))
    return sync_repo(
        conn,
        source,
        slug,
        force=force,
        include_patches=include_patches,
        jsonl_path=jsonl_path,
        numbers=numbers,
        fetch_source=stamp_source,
        source_name=source_name,
    )


class _EnvironmentGuard(RuntimeError):
    """A non-retryable environment fault (schema newer than this build,
    SQLite floor) raised out of the refresh seam; the caller maps it to the
    coded environment_guard envelope, exit 2 — matching the sync path —
    while every other refresh failure stays refresh_failed, exit 1 (the
    frozen C11 contract)."""


def _run_refresh_sync(
    conn: sqlite3.Connection,
    slug: str,
    *,
    include_patches: bool = False,
    source_name: str | None = None,
) -> int:
    """The --max-age refresh seam (issue #31 AC5): one quiet incremental sync
    against the open writable connection, returning 0 on success and raising
    on failure (the caller reports the error envelope — never a stale answer
    with a false refreshed bit). Checks stub this module-level symbol to
    exercise the refresh offline. include_patches carries the store's own
    retention so a refresh never downgrades a patch-synced store (PR review).
    source_name carries the store's recorded fetch_source (issue #48) —
    NULL/unset keeps the documented graphql default; a store deliberately
    kept on `--source rest` refreshes over REST instead of profile-drifting."""
    try:
        init_schema(conn)
    except RuntimeError as exc:
        # store_too_new / floor: environment, not a sync failure.
        raise _EnvironmentGuard(str(exc)) from exc
    _sync_core(
        conn,
        slug,
        force=False,
        include_patches=include_patches,
        jsonl_path=None,
        numbers=None,
        source_name="graphql" if not source_name else source_name,
        stamp_source=source_name,
    )
    return 0


def _refresh_if_stale(args: argparse.Namespace, db_path: Path, slug: str | None) -> bool:
    """--max-age D: refresh the resolved store first when it is older than D
    seconds (issue #31 AC5).

    The staleness decision is made on a READ-ONLY open (a --max-age read
    never touches a store it does not have to: foreign SQLite files, legacy
    candidates and read-only media behave exactly as without the flag). The
    writable connection is opened only under the sync lock, after the
    under-lock re-check confirms a refresh is still needed. The refresh runs
    with the store's own include_patches retention. On failure the error is
    re-raised as a coded _ReadFailure: the read never answers a stale
    payload after a failed refresh. Without the flag this is a no-op and
    reads never write (AC12). An explicit wait timeout bounds only this
    invocation's lock wait; omission retains the existing unbounded wait."""
    budget = getattr(args, "max_age", None)
    if budget is None or slug is None:
        return False
    if not db_path.exists():
        return False
    try:
        ro = open_existing(db_path)
        # Closeout NF-1: the store opened — record the invocation context
        # NOW (pre-refresh), so every _ReadFailure this probe raises later
        # (held lock, refresh fault, environment guard, storage fault)
        # carries the store's real freshness. A SUCCESSFUL refresh is
        # still reported post-refresh: _open_for_read's own open below
        # re-records over this with the fresh state.
        _note_open(ro, slug, db_path)
    except RuntimeError as exc:
        raise _ReadFailure(2, str(exc), code_key="environment_guard")
    except sqlite3.DatabaseError as exc:
        # Newer SQLite raises from the first prepared statement on a corrupt
        # file; the read path answers the same store_unreadable envelope.
        raise _ReadFailure(
            1, f"{db_path} is not a zaxbygraph database: {exc}",
            code_key="store_unreadable",
        )
    try:
        try:
            row = ro.execute(
                "SELECT repo FROM sync_state WHERE lower(repo) = ?",
                (slug,),
            )
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                # A valid SQLite file that is not this repo's corpus store:
                # refresh never seeds one; the read path's own guards answer.
                return False
            # A transient storage fault (e.g. a locked database): fail the
            # read rather than silently serving a stale payload.
            raise _ReadFailure(
                1, f"refresh failed: {exc}", code_key="refresh_failed"
            )
        row = row.fetchone()
        if row is None:
            return False
        # The pre-lock query is a store-identity probe only (repo row
        # exists); the refresh's actual configuration is read under the
        # lock below, never from this snapshot (review PRR-020).
        age = _freshness(ro, slug).get("age_s")
        if age is not None and age <= budget:
            return False
        try:
            require_live_store_host(
                db_path, slug, getattr(args, "_resolved_host", None)
            )
        except RepoError as exc:
            raise _ReadFailure(
                1, f"refresh failed: {exc}", code_key="refresh_failed",
                repo=slug, db_path=db_path,
            ) from exc
        try:
            wait_timeout = getattr(args, "wait_timeout", None)
            if wait_timeout is None:
                lock = acquire_sync_lock(db_path, wait=True)
            else:
                lock = acquire_sync_lock(
                    db_path, wait=True, timeout_s=wait_timeout
                )
        except OSError as exc:
            raise _ReadFailure(
                1, f"refresh failed: {exc}", code_key="refresh_failed"
            )
        if lock is None:
            explicit_deadline = getattr(args, "wait_timeout", None) is not None
            fresh = _freshness(ro, slug)
            if explicit_deadline:
                # The store may contain committed rows from an incomplete
                # writer. A busy result cannot certify the corpus complete.
                fresh["complete"] = False
            raise _ReadFailure(
                1,
                "could not acquire the sync lock for the --max-age refresh",
                code_key="sync_busy" if explicit_deadline else "refresh_failed",
                hint=(
                    "Retry the same read after the writer finishes, or choose"
                    " a larger --wait-timeout."
                    if explicit_deadline else None
                ),
                freshness=fresh if explicit_deadline else None,
                repo=slug,
                db_path=db_path,
            )
        try:
            # Re-check under the lock: another writer may have refreshed
            # while we waited, so this invocation never double-syncs. (The
            # boundary is intentionally approximate to +-1s of the budget:
            # age is second-truncated wall-clock time, re-read here.)
            row = ro.execute(
                "SELECT repo FROM sync_state WHERE lower(repo) = ?", (slug,)
            ).fetchone()
            if row is None:
                return False
            age = _freshness(ro, slug).get("age_s")
            if age is None or age > budget:
                try:
                    conn = connect(db_path)
                except RuntimeError as exc:
                    raise _ReadFailure(2, str(exc), code_key="environment_guard")
                try:
                    # Issue #48 AC2: the refresh configuration is re-read
                    # UNDER the lock, on the writable connection, AFTER
                    # init_schema has migrated it to v11 — a concurrent
                    # writer that changed fetch_source or include_patches
                    # (or migrated a v10 store) while this read waited on
                    # the lock must never be reverted by the waiting
                    # refresh. The pre-lock query is a v10-compatible
                    # store-identity probe only; nothing about the refresh
                    # is decided from it (review PRR-020).
                    try:
                        init_schema(conn)
                    except RuntimeError as exc:
                        raise _EnvironmentGuard(str(exc)) from exc
                    cfg = conn.execute(
                        "SELECT include_patches, fetch_source FROM sync_state"
                        " WHERE lower(repo) = ?",
                        (slug,),
                    ).fetchone()
                    if cfg is None:
                        return False
                    refresh_patches = bool(cfg["include_patches"])
                    raw_source = cfg["fetch_source"]
                    # Out-of-domain stored values (a tampered or foreign
                    # candidate-adopted row) heal to the documented graphql
                    # default instead of silently persisting through the
                    # refresh's re-stamp (review PRR-021). The refresh
                    # always re-stamps the concrete value it honored, so a
                    # profile only ever moves to a value a source actually
                    # fetched with.
                    refresh_source = (
                        raw_source if raw_source in ("graphql", "rest") else "graphql"
                    )
                    # A failed refresh can commit some rows before its error
                    # is recorded. Mark the eventual error envelope as a
                    # pre-refresh observation rather than a post-failure one.
                    try:
                        with github_host(getattr(args, "_resolved_host", None)):
                            _run_refresh_sync(
                                conn,
                                slug,
                                include_patches=refresh_patches,
                                source_name=refresh_source,
                            )
                    except BaseException:
                        # Only the refresh's own failure makes the invocation
                        # snapshot pre-refresh.  A later command failure must
                        # describe the successfully refreshed state instead.
                        setattr(args, "_refresh_failed", True)
                        raise
                except _EnvironmentGuard as exc:
                    # Non-retryable environment guards (schema too new,
                    # SQLite floor) exit 2 like the sync path (PR review);
                    # other failures keep the frozen C11 exit-1 contract.
                    raise _ReadFailure(2, str(exc), code_key="environment_guard")
                except Exception as exc:
                    raise _ReadFailure(
                        1,
                        f"refresh failed: {exc}",
                        code_key="refresh_failed",
                    )
                finally:
                    conn.close()
            return True
        finally:
            lock.release_owned()
    except sqlite3.OperationalError as exc:
        # A transient storage fault under the lock (e.g. database locked):
        # fail the read loudly, but do not call a healthy store corrupt.
        raise _ReadFailure(
            1, f"refresh failed: {exc}", code_key="refresh_failed"
        )
    except sqlite3.DatabaseError as exc:
        # A corrupt/non-store file: the same store_unreadable envelope the
        # read path itself will answer.
        raise _ReadFailure(
            1, f"{db_path} is not a zaxbygraph database: {exc}",
            code_key="store_unreadable",
        )
    finally:
        ro.close()

def _warm_candidate(args: argparse.Namespace, op: str, **params):
    if os.environ.get("ZAXBYGRAPH_IPC") != "1" or getattr(args, "max_age", None) is not None:
        return None
    session = os.environ.get("ZAXBYGRAPH_IPC_SESSION")
    if not session:
        return None
    from .warm_read import Candidate

    return Candidate(session, op, params)


def _open_for_read(
    args: argparse.Namespace, *, allow_uninitialized: bool = False, warm=None
) -> tuple[sqlite3.Connection, str | None, Path]:
    """Resolution + corpus guards for every read command (issue #2 AC3/AC4).

    Returns (readonly connection, repo-or-None, resolved path). Never
    creates a file or directory. Raises _ReadFailure with exit 3 (no corpus
    for the resolved repo: DB missing or empty) or exit 2 (DB holds other
    repos but not this one) or exit 1 (file is not a zaxbygraph database).
    """
    if (
        getattr(args, "wait_timeout", None) is not None
        and getattr(args, "max_age", None) is None
    ):
        raise _ReadFailure(
            2,
            "--wait-timeout requires --max-age on read commands",
            code_key="bad_request",
        )
    try:
        repo, host = _resolved_repo(args)
    except RepoError as exc:
        # RepoError's own message already ends with the remedy; appending it
        # here named it twice (issue #89).
        raise _ReadFailure(2, f"could not determine repo ({exc})")
    explicit = getattr(args, "db", None)
    try:
        db_path, _chain = resolve_db(repo, explicit=explicit, host=host)
    except RepoError as exc:
        raise _ReadFailure(2, str(exc))
    args._resolved_host = host
    if repo is not None and getattr(args, "max_age", None) is not None:
        # --max-age D (issue #31 AC5): refresh a stale store before reading.
        # Scoped to repo-resolved reads; the no-filter branch below skips it
        # because a sync needs a slug to scope to.
        setattr(args, "_refreshed", _refresh_if_stale(args, db_path, repo))
    if repo is None:
        # Explicit no-filter: open whatever file was named, guards skipped.
        try:
            conn = open_existing(db_path)
            _note_open(conn, None, db_path)
        except FileNotFoundError:
            raise _ReadFailure(
                3,
                f"no database at {db_path}; run: zaxbygraph sync --repo OWNER/REPO",
            )
        except RuntimeError as exc:
            # Environment guards (SQLite floor, FTS5 probe, issue #31 AC2)
            # can never succeed on retry: coded bad_request, matching the
            # sync path's exit-2 contract.
            raise _ReadFailure(2, str(exc), code_key="environment_guard")
        except sqlite3.DatabaseError as exc:
            # A corrupt/non-store file raises from the first page-touching
            # statement (now the FTS5 probe): keep the store_unreadable
            # contract wherever the first failing statement sits.
            raise _ReadFailure(
                1, f"no database at {db_path}: {exc}",
                code_key="store_unreadable",
            )
        return conn, None, db_path
    slug = repo
    if warm is not None:
        # Do not pin a local SQLite reader while waiting for a peer.
        warm.fetch(db_path, slug)
    try:
        conn = open_existing(db_path)
        if warm is not None and not warm.verify(conn, db_path):
            conn.close()
            conn = open_existing(db_path)
        # PR #98 review P5: recorded the moment the open succeeds, BEFORE
        # any guard below can refuse — a guard refusal (mismatched casing,
        # no-corpus) is still a post-open failure whose envelope deserves
        # the opened store's identity/freshness.
        _note_open(conn, slug, db_path)
    except FileNotFoundError:
        raise _ReadFailure(
            3,
            f"no graph for {slug}; resolved database: {db_path}; "
            f"run: zaxbygraph sync --repo {slug}",
        )
    except RuntimeError as exc:
        # Environment guards (SQLite floor, FTS5 probe, issue #31 AC2) can
        # never succeed on retry: coded bad_request, matching the sync
        # path's exit-2 contract.
        raise _ReadFailure(2, str(exc), code_key="environment_guard")
    except sqlite3.DatabaseError as exc:
        # A corrupt/non-store file raises from the first page-touching
        # statement (now the FTS5 probe): keep the store_unreadable
        # contract wherever the first failing statement sits.
        raise _ReadFailure(
            1, f"{db_path} is not a zaxbygraph database: {exc}",
            code_key="store_unreadable",
        )
    try:
        try:
            # Case-fold the guard: a pre-#9 legacy DB stores the slug with
            # user-typed casing. Telling the caller it holds "another repo"
            # when the row IS the resolved repo would be the exact
            # identity-ambiguity defect this issue removes.
            row = conn.execute(
                "SELECT repo FROM sync_state WHERE lower(repo) = ?", (slug,)
            ).fetchone()
        except sqlite3.DatabaseError as exc:
            raise _ReadFailure(
                1, f"{db_path} is not a zaxbygraph database: {exc}",
                code_key="store_unreadable",
            )
        if row is not None:
            if row["repo"] != slug:
                raise _ReadFailure(
                    2,
                    f"no corpus for {slug} in {db_path}; this database holds "
                    f"{row['repo']} - the same repo with pre-fold casing; "
                    f"run: zaxbygraph doctor --consolidate --repo {slug} to adopt it "
                    f"(or zaxbygraph sync --repo {slug} to rebuild)",
                )
            # The no-corpus gate (issue #72 C10 / plan CF-E): a sync_state
            # row alone is not a corpus. Zero LIVE items AND no completed
            # full sync (the store a FAILED first sync leaves) is exit-3
            # no_corpus on every read — decided by the shared corpus_state
            # helper, never the lagging item_count snapshot.
            live_items, last_full_sync_at = corpus_state(conn, slug)
            if not allow_uninitialized and live_items == 0 and last_full_sync_at is None:
                raise _ReadFailure(
                    3,
                    f"no graph for {slug}; resolved database: {db_path}; "
                    f"run: zaxbygraph sync --repo {slug}",
                )
        elif not allow_uninitialized:
            others = [
                r["repo"] for r in conn.execute("SELECT repo FROM sync_state ORDER BY repo")
            ]
            if others:
                raise _ReadFailure(
                    2,
                    f"no corpus for {slug} in {db_path}; this database holds: "
                    + ", ".join(others),
                )
            raise _ReadFailure(
                3,
                f"no graph for {slug}; resolved database: {db_path}; "
                f"run: zaxbygraph sync --repo {slug}",
            )
    except BaseException:
        conn.close()
        raise
    return conn, slug, db_path


def _open_candidate_read(args: argparse.Namespace, warm):
    """Keep the ordinary reader unchanged for operations without a candidate."""
    if warm is None:
        return _open_for_read(args)
    return _open_for_read(args, warm=warm)


def _run_read(args: argparse.Namespace, query_fn, *extra, warm=None, with_truncation=False) -> int:
    repo: str | None = None
    db_path: Path | None = None
    try:
        conn, repo, db_path = _open_candidate_read(args, warm)
    except _ReadFailure as exc:
        return _emit_read_failure(args, exc, repo, db_path)
    try:
        if warm and warm.hit:
            if with_truncation:
                data, truncated = warm.data["rows"], warm.data["truncated"]
            else:
                data, truncated = warm.data, False
        else:
            data = query_fn(conn, *extra, repo=repo)
            truncated = False
            if with_truncation:
                data, truncated = data
        fresh = _freshness(conn, repo)
        line = _identity_line(conn, repo, db_path)
    except LookupError as exc:
        # A ghost input (issue #72 C11): an unstored item number answers
        # the coded not_found envelope, exit 1 — the same mapping the
        # derived and product runners already apply.
        return emit_failure(
            args,
            1,
            str(exc),
            slug=repo,
            db_path=db_path,
            code_key="not_found",
        )
    except ValueError as exc:
        # A caller-supplied row limit outside the driver's range is a
        # malformed request, not a store fault, and is mapped exactly as
        # _run_read_promote_truncated maps it so every read command answers
        # one way (issue #55). The arm is deliberately narrow: an INTERNAL
        # ValueError from the query layer is a different fault and must not
        # be reported as a caller error with a non-retryable exit code.
        if not _LIMIT_RE.match(str(exc)):
            raise
        return emit_failure(
            args,
            2,
            str(exc),
            slug=repo,
            db_path=db_path,
            code_key="bad_request",
        )
    except sqlite3.Error as exc:
        # A store that cannot be read mid-query (a pre-v7 store hitting a
        # v7-only table, a corrupt page, a read-only directory blocking the
        # -shm) is a coded store_unreadable, matching the derived-read
        # runner — never a raw traceback (pr45 review K01).
        return emit_failure(
            args,
            1,
            f"store unreadable: {exc}",
            slug=repo,
            db_path=db_path,
            code_key="store_unreadable",
        )
    finally:
        conn.close()
    emit_result(
        args, data, slug=repo, db_path=db_path, freshness=fresh, identity_line=line,
        truncated=truncated,
    )
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    try:
        changes.change_retention()
    except changes.ChangeConfigError as exc:
        return emit_failure(
            args, 2, str(exc), code_key="config_error",
            hint="set ZAXBYGRAPH_CHANGE_RETENTION to an integer from 1 through 1000000",
        )
    numbers: list[int] | None = None
    numbers_raw = getattr(args, "numbers", None)
    if numbers_raw is not None:
        try:
            numbers = _canonical_issue_numbers(numbers_raw, "--numbers")
        except ValueError as exc:
            return emit_failure(args, 2, str(exc))
        if not numbers:
            return emit_failure(args, 2, f"invalid --numbers value: {numbers_raw!r}")
        if getattr(args, "force", False):
            return emit_failure(args, 2, "--numbers cannot be combined with --force")
    try:
        if args.repo:
            slug = validate_slug(args.repo)
            host = DEFAULT_HOST
        else:
            host, slug = remote_info()
        explicit_host(host)  # reject ambiguous store keys before any live work
    except RepoError as exc:
        return emit_failure(args, 2, str(exc), slug=None)
    try:
        db_path, _chain = resolve_db(slug, explicit=args.db, host=host)
    except RepoError as exc:
        return emit_failure(args, 2, str(exc), slug=slug)
    try:
        require_live_store_host(db_path, slug, host)
    except RepoError as exc:
        return emit_failure(
            args, 2, str(exc), slug=slug, db_path=db_path, code_key="bad_request"
        )
    wait = bool(getattr(args, "wait", False))
    wait_timeout = getattr(args, "wait_timeout", None)
    if wait_timeout is not None and not wait:
        return emit_failure(
            args,
            2,
            "--wait-timeout requires --wait on sync",
            slug=slug,
            db_path=db_path,
            code_key="bad_request",
        )

    lock: SyncLock | None = None
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if wait and wait_timeout is not None:
            lock = acquire_sync_lock(
                db_path, wait=True, timeout_s=wait_timeout
            )
        else:
            # Preserve the established call shape when no explicit deadline
            # is supplied. Omitted --wait-timeout keeps waiting unbounded.
            lock = acquire_sync_lock(db_path, wait=wait)
    except OSError as exc:
        fresh = _readonly_freshness(db_path, slug)
        emit_result(
            args,
            None,
            slug=slug,
            db_path=db_path,
            error=_error_for("runtime", str(exc)),
            identity=False,
            freshness=fresh,
        )
        return 1
    except Exception:
        # Preserve the resolved target for main()'s catch-all without
        # flattening an unexpected lock-preflight exception into a result.
        _INVOCATION["repo"] = slug
        _INVOCATION["db"] = str(db_path)
        _INVOCATION["freshness"] = _readonly_freshness(db_path, slug)
        raise

    if lock is None:
        # A contending writer may have committed a prefix of its listing.
        # Observe only through a read-only connection. Timed-out waits cannot
        # certify completeness while the writer's lock remains unavailable.
        if wait:
            fresh = _readonly_freshness(db_path, slug)
            fresh["complete"] = False
            emit_result(
                args,
                None,
                slug=slug,
                db_path=db_path,
                error=_error_for(
                    "sync_busy",
                    "could not acquire the sync lock before --wait-timeout expired",
                    "Retry after the active writer finishes, or choose a larger"
                    " --wait-timeout.",
                ),
                identity=False,
                freshness=fresh,
            )
            return 1
        try:
            fresh = _joined_sync_freshness(db_path, slug)
        except RuntimeError as exc:
            fresh = _readonly_freshness(db_path, slug)
            return emit_failure(
                args,
                2,
                str(exc),
                slug=slug,
                db_path=db_path,
                freshness=fresh,
                code_key="environment_guard",
            )
        except Exception as exc:
            fresh = _readonly_freshness(db_path, slug)
            emit_result(
                args,
                None,
                slug=slug,
                db_path=db_path,
                error=_error_for("runtime", str(exc)),
                identity=False,
                freshness=fresh,
            )
            return 1
        emit_result(
            args,
            {"joined": True},
            slug=slug,
            db_path=db_path,
            freshness=fresh,
            identity=False,
        )
        return 0

    conn: sqlite3.Connection | None = None
    try:
        try:
            conn = connect(db_path)
            init_schema(conn)
        except RuntimeError as exc:
            # Environment guards (SQLite floor, database newer than this build)
            # can never succeed on retry — README's exit-2 contract. The store's
            # real freshness is captured while the connection is open (AC3), so
            # the refusal still says what the store last synced.
            fresh = _open_freshness(conn, slug)
            return emit_failure(
                args, 2, str(exc), slug=slug, db_path=db_path, freshness=fresh
            )
        except Exception as exc:
            # A storage fault before the sync starts is reported as the same
            # result object, not a traceback (AGENTS.md: reported, not swallowed).
            fresh = _open_freshness(conn, slug)
            emit_result(
                args,
                None,
                slug=slug,
                db_path=db_path,
                error=_error_for("runtime", str(exc)),
                identity=False,
                freshness=fresh,
            )
            return 1
        # PR #98 review P6: the store is open and schema-checked — record the
        # invocation context so an unexpected exception from the sync itself
        # keeps the selected store identity and the freshness captured at open.
        _note_open(conn, slug, db_path)
        jsonl: Path | None = None
        if args.jsonl:
            jsonl = Path(args.jsonl)
        elif args.jsonl_flag:
            jsonl = default_jsonl_dir(db_path)
        try:
            # Profile inheritance (issue #65 AC4): a run WITHOUT --source or
            # --include-patches uses the store's recorded profile, read UNDER
            # the sync lock so a concurrent writer cannot flip it mid-run
            # (the PR #47 review race). An explicit flag still wins, and only
            # an explicitly stated source is forwarded as the stamp (issue
            # #48: an incidental default-source sync never rewrites the
            # store's recorded profile). The default CONSTRUCTION source is
            # the GraphQL bulk source (issue #5); `--source rest` keeps the
            # plain REST source (now page-streaming). The call goes through
            # the shared quiet core (issue #31) so the --max-age refresh path
            # issues exactly the same one sync_repo call.
            stored = conn.execute(
                "SELECT include_patches, fetch_source FROM sync_state WHERE repo = ?",
                (slug,),
            ).fetchone()
            stored_patches = bool(stored["include_patches"]) if stored else False
            stored_source = (
                stored["fetch_source"] if stored and stored["fetch_source"] else None
            ) or "graphql"
            effective_patches = (
                args.include_patches if args.include_patches else stored_patches
            )
            effective_source = getattr(args, "source", None) or stored_source
            with github_host(host):
                result = _sync_core(
                    conn,
                    slug,
                    force=args.force,
                    include_patches=effective_patches,
                    jsonl_path=jsonl,
                    numbers=numbers,
                    source_name=effective_source,
                    stamp_source=getattr(args, "source", None),
                )
        except SyncError as exc:
            emit_result(
                args,
                None,
                conn=conn,
                slug=slug,
                db_path=db_path,
                error=_error_for("runtime", str(exc)),
                identity=False,
            )
            return 1
        except Exception as exc:  # recorded by sync_repo; reported, not a traceback
            emit_result(
                args,
                None,
                conn=conn,
                slug=slug,
                db_path=db_path,
                error=_error_for("runtime", str(exc)),
                identity=False,
            )
            return 1
        fresh = _freshness(conn, slug)
    finally:
        try:
            if conn is not None:
                conn.close()
        finally:
            lock.release_owned()
    data = {k: v for k, v in result.items() if k not in ("repo", "db")}
    emit_result(
        args,
        data,
        slug=slug,
        db_path=db_path,
        freshness=fresh,
        identity=False,
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    return _run_read(args, status)


def cmd_search(args: argparse.Namespace) -> int:
    # Issue #72 C14: --offset pages the deduplicated strict-first stream and
    # the payload's limit-independent `truncated` (page < matched) is
    # promoted to the envelope; --no-bots (issue #71 C6) filters bot-authored
    # item/comment/review matches out of the SQL, pre-ranking.
    offset = max(0, int(getattr(args, "offset", 0) or 0))
    exclude_bots = bool(getattr(args, "no_bots", False))

    def _query(conn: sqlite3.Connection, repo: str | None):
        if args.intent != "all" or args.match_policy != "default":
            # Keep verified evidence, counts, rows and freshness on one read snapshot.
            conn.execute("BEGIN")
        return search(
            conn,
            args.query,
            args.limit,
            repo=repo,
            offset=offset,
            exclude_bots=exclude_bots,
            intent=args.intent,
            match_policy=args.match_policy,
        )

    warm = None
    if args.intent == "all" and args.match_policy == "default":
        warm = _warm_candidate(
            args, "search", query=args.query, limit=args.limit, offset=offset,
            exclude_bots=exclude_bots,
        )
    return _run_read_promote_truncated(args, _query, warm=warm)


def _parse_as_of(value: str) -> datetime:
    """Validate a user-supplied --as-of timestamp (issue #25). Delegates to
    the query layer's parser so CLI and read semantics cannot diverge; naive
    and malformed input raise ValueError, which cmd_item turns into a coded
    error rather than a traceback."""
    from zaxbygraph.query import _parse_instant

    return _parse_instant(value)


def _item_not_found_row(number: int) -> dict:
    """The per-row not_found entry a multi-number item call answers for an
    unstored number (issue #72 C22): the reserved `not_found: true` marker
    (which survives --fields projection) plus the coded error object."""
    return {
        "number": number,
        "not_found": True,
        "error": {"code": "not_found", "message": f"item {number} is not stored"},
    }


def cmd_item(args: argparse.Namespace) -> int:
    repo: str | None = None
    db_path: Path | None = None
    warm = None
    numbers = list(getattr(args, "number") or [])
    exclude_bots = bool(getattr(args, "no_bots", False))
    if (len(numbers) == 1 and not getattr(args, "history", False)
            and getattr(args, "as_of", None) is None):
        warm = _warm_candidate(args, "item", number=numbers[0], exclude_bots=exclude_bots)
    try:
        conn, repo, db_path = _open_candidate_read(args, warm)
    except _ReadFailure as exc:
        return _emit_read_failure(args, exc, repo, db_path)
    try:
        at: datetime | None = None
        if getattr(args, "as_of", None) is not None and getattr(args, "history", False):
            conn.close()
            return emit_failure(
                args,
                2,
                "--history and --as-of are mutually exclusive",
                slug=repo,
                db_path=db_path,
                code_key="bad_flags",
            )
        if getattr(args, "as_of", None) is not None:
            try:
                at = _parse_as_of(args.as_of)
            except ValueError as exc:
                conn.close()
                return emit_failure(
                    args,
                    1,
                    f"invalid --as-of value: {exc}",
                    slug=repo,
                    db_path=db_path,
                    code_key="bad_as_of",
                )
        if len(numbers) <= 1:
            # Single number: return the historical object payload when neither
            # evidence-history flag is passed (including current issue fields).
            number = numbers[0] if numbers else None
            if at is not None:
                data = item_as_of(conn, number, at, repo=repo, exclude_bots=exclude_bots)
            elif getattr(args, "history", False):
                data = item_history(conn, number, repo=repo, exclude_bots=exclude_bots)
            else:
                data = (warm.data if warm and warm.hit
                        else item(conn, number, repo=repo, exclude_bots=exclude_bots))
            if data is not None:
                # --max-body-chars keeps its explicit semantics (issue #25
                # AC6; 0 = the explicit uncapped override, 08b review Q2);
                # the default bounds (issue #71 C5: body <= 20 KiB with
                # a marker, comments/reviews <= 5, omission counts, envelope
                # truncated on any cut) apply wherever a flag is absent.
                truncated = _truncate_bodies(data, args.max_body_chars)
                truncated = apply_item_bounds(
                    data,
                    repo,
                    max_body_chars=args.max_body_chars,
                    max_comments=getattr(args, "max_comments", None),
                ) or truncated
                fresh = _freshness(conn, repo)
                line = _identity_line(conn, repo, db_path)
        else:
            # Multi-number (issue #72 C22): a BARE LIST of per-number rows in
            # input order — unstored numbers answer per-row not_found entries
            # instead of failing the call (all-missing included), and every
            # row gets the same --max-comments/--max-body-chars treatment.
            with (
                _read_snapshot(conn)
                if at is None and not getattr(args, "history", False)
                else nullcontext()
            ):
                rows: list[dict] = []
                truncated = False
                for number in numbers:
                    if at is not None:
                        row = item_as_of(conn, number, at, repo=repo, exclude_bots=exclude_bots)
                    elif getattr(args, "history", False):
                        row = item_history(conn, number, repo=repo, exclude_bots=exclude_bots)
                    else:
                        row = item(conn, number, repo=repo, exclude_bots=exclude_bots, _include_status=False)
                    if row is None:
                        rows.append(_item_not_found_row(number))
                        continue
                    row_cut = _truncate_bodies(row, args.max_body_chars)
                    row_cut = apply_item_bounds(
                        row,
                        repo,
                        max_body_chars=args.max_body_chars,
                        max_comments=getattr(args, "max_comments", None),
                    ) or row_cut
                    truncated = truncated or row_cut
                    rows.append(row)
                if at is None and not getattr(args, "history", False):
                    by_repo: dict[str, list[dict]] = {}
                    for row in rows:
                        if row.get("kind") == "issue":
                            by_repo.setdefault(row["repo"], []).append(row)
                    for row_repo, issues in by_repo.items():
                        statuses = issue_statuses(conn, row_repo, (r["number"] for r in issues))
                        for row in issues:
                            if row["number"] in statuses:
                                row["issue_status"] = statuses[row["number"]]
            data = rows
            fresh = _freshness(conn, repo)
            line = _identity_line(conn, repo, db_path)
    except ValueError as exc:
        # The pre-v12 bot-flag gate (FB-004) raises ValueError from
        # query.item: a structured bad_request naming the sync remedy,
        # never a raw traceback.
        return emit_failure(
            args,
            2,
            str(exc),
            slug=repo,
            db_path=db_path,
            code_key="bad_request",
        )
    except sqlite3.Error as exc:
        # A mid-query storage fault is reported, not a traceback (AGENTS
        # invariant; FB-003): cmd_item carried no arm while its siblings
        # did.
        return emit_failure(
            args,
            1,
            f"store unreadable: {exc}",
            slug=repo,
            db_path=db_path,
            code_key="store_unreadable",
        )
    except LookupError as exc:
        return emit_failure(
            args,
            1,
            str(exc),
            slug=repo,
            db_path=db_path,
            code_key="not_found",
        )
    finally:
        conn.close()
    if data is None:
        return emit_failure(
            args,
            1,
            f"item #{numbers[0]} not found",
            slug=repo,
            db_path=db_path,
            code_key="not_found",
        )
    emit_result(
        args,
        data,
        slug=repo,
        db_path=db_path,
        truncated=truncated,
        freshness=fresh,
        identity_line=line,
    )
    return 0


def _truncate_bodies(data: dict, limit: int) -> bool:
    """AC6: cut item/comment/review bodies to --max-body-chars and mark each
    truncated object `truncated: true`. Returns whether anything was cut.
    Revision history content (--history) truncates the same way (issue #25)."""
    if limit is None or limit <= 0:
        return False
    cut = False
    body = data.get("body")
    if isinstance(body, str) and len(body) > limit:
        data["body"] = body[:limit]
        data["truncated"] = True
        cut = True
    for key in ("comments", "reviews"):
        for obj in data.get(key) or []:
            if not isinstance(obj, dict):
                continue
            text = obj.get("body")
            if isinstance(text, str) and len(text) > limit:
                obj["body"] = text[:limit]
                obj["truncated"] = True
                cut = True
    for rev in data.get("revisions") or []:
        if not isinstance(rev, dict):
            continue
        text = rev.get("content")
        if isinstance(text, str) and len(text) > limit:
            rev["content"] = text[:limit]
            rev["truncated"] = True
            cut = True
    return cut


def cmd_related(args: argparse.Namespace) -> int:
    # Issue #71 C7 / plan CF-D: the bounded expansion reports its own
    # `truncated` data flag; promote it to the envelope like file-history.
    return _run_read_promote_truncated(args, related, args.number, args.depth)


def cmd_resolve_ref(args: argparse.Namespace) -> int:
    """Resolve one foreign reference or list an item's references (issue #113)."""
    repo: str | None = None
    db_path: Path | None = None
    try:
        repo, host = _resolved_repo(args)
        if repo is None:
            raise ValueError("resolve-ref requires a resolved source repository")
        if args.list:
            if args.number is None or args.ref is not None:
                raise ValueError("list mode requires --number N and does not accept REF")
        elif args.number is not None or args.ref is None:
            raise ValueError("resolve mode requires REF and does not accept --number")
        if not args.list:
            parse_reference(args.ref)
        db_path, _chain = resolve_db(repo, explicit=args.db, host=host)
        conn = open_existing(db_path)
        _note_open(conn, repo, db_path)
    except (RepoError, ValueError) as exc:
        return emit_failure(args, 2, str(exc), slug=repo,
                            db_path=db_path or getattr(args, "db", None),
                            code_key="bad_request")
    except FileNotFoundError:
        return emit_failure(
            args, 3, f"no graph for {repo}; resolved database: {db_path}; "
            f"run: zaxbygraph sync --repo {repo}", slug=repo, db_path=db_path,
            code_key="no_corpus",
        )
    except RuntimeError as exc:
        return emit_failure(args, 2, str(exc), slug=repo, db_path=db_path,
                            code_key="environment_guard")
    except sqlite3.Error as exc:
        return emit_failure(args, 1, f"store unreadable: {exc}", slug=repo,
                            db_path=db_path, code_key="store_unreadable")
    try:
        # Keep envelope freshness in the same read snapshot as the resolver.
        conn.execute("BEGIN")
        if args.list:
            data = list_references(conn, args.number, repo=repo, host=host, limit=args.limit)
            truncated = bool(data.get("truncated", False))
        else:
            data = resolve_reference(conn, args.ref, repo=repo, host=host, limit=args.limit)
            truncated = bool(data.get("truncated", False))
        fresh = _freshness(conn, repo)
        line = _identity_line(conn, repo, db_path)
    except NoCorpusError as exc:
        return emit_failure(
            args, 3, f"{exc}; resolved database: {db_path}; "
            f"run: zaxbygraph sync --repo {repo}", slug=repo, db_path=db_path,
            code_key="no_corpus",
        )
    except LookupError as exc:
        return emit_failure(args, 1, str(exc), slug=repo, db_path=db_path,
                            code_key="not_found")
    except ValueError as exc:
        return emit_failure(args, 2, str(exc), slug=repo, db_path=db_path,
                            code_key="bad_request")
    except sqlite3.Error as exc:
        return emit_failure(args, 1, f"store unreadable: {exc}", slug=repo,
                            db_path=db_path, code_key="store_unreadable")
    finally:
        conn.close()
    emit_result(args, data, slug=repo, db_path=db_path, truncated=truncated,
                freshness=fresh, identity_line=line)
    return 0


def cmd_churn(args: argparse.Namespace) -> int:
    # churn/open_items are keyword-only after their positional page window
    # (pr45 review K03), so the flags ride a closure instead of _run_read's
    # positional *extra.
    limit = args.limit
    merged_only = bool(getattr(args, "merged_only", False))

    def _query(conn: sqlite3.Connection, repo: str | None):
        return churn(conn, limit, merged_only=merged_only, repo=repo)

    return _run_read(args, _query)


def cmd_changes(args: argparse.Namespace) -> int:
    from zaxbygraph import changes

    if _format_of(args) == "jsonl" or _fields_of(args):
        return emit_failure(args, 2, "changes requires its cursor and batch metadata; --fields and jsonl are unavailable")
    repo = None
    db_path = None
    try:
        conn, repo, db_path = _open_for_read(args, allow_uninitialized=True)
    except _ReadFailure as exc:
        return _emit_read_failure(args, exc, repo, db_path)
    try:
        if not repo:
            return emit_failure(args, 2, "changes requires a repository", slug=repo,
                                db_path=db_path, code_key="repo_required", conn=conn)
        try:
            data = changes.read_changes(conn, repo, since=args.since, limit=args.limit,
                                        scan_budget=args.scan_budget, item=args.item,
                                        open_only=args.open, max_bytes=args.max_bytes)
        except changes.ChangeError as exc:
            error = _error_for(exc.code, exc.message, exc.hint)
            if exc.details:
                error.update(exc.details)
            emit_result(args, None, conn=conn, slug=repo, db_path=db_path,
                        error=error, identity=False)
            return 2 if exc.code in ("bad_request", "not_initialized") else 1
        except sqlite3.Error as exc:
            return emit_failure(
                args,
                1,
                f"store unreadable: {exc}",
                slug=repo,
                db_path=db_path,
                code_key="store_unreadable",
            )
        emit_result(
            args,
            data,
            conn=conn,
            slug=repo,
            db_path=db_path,
            truncated=bool(data.get("has_more")),
        )
        return 0
    finally:
        conn.close()


def _open_page(conn, limit, offset, *, kind, label, repo):
    page_size = _clamp_limit(limit) if limit is not None else None
    fetch = page_size
    if page_size is not None and page_size < _MAX_SQL_LIMIT:
        fetch += 1
    rows = open_items(conn, fetch, offset, kind=kind, label=label, repo=repo)
    truncated = page_size is not None and len(rows) > page_size
    if truncated:
        rows.pop()
    return rows, truncated


def cmd_open(args: argparse.Namespace) -> int:
    limit = getattr(args, "limit", None)
    offset = getattr(args, "offset", 0)
    kind = getattr(args, "kind", None)
    label = getattr(args, "label", None)

    def _query(conn: sqlite3.Connection, repo: str | None):
        return _open_page(conn, limit, offset, kind=kind, label=label, repo=repo)

    warm = _warm_candidate(args, "open_page", limit=limit, offset=offset, kind=kind, label=label)
    return _run_read(args, _query, warm=warm, with_truncation=True)


def cmd_path(args: argparse.Namespace) -> int:
    return _run_read(args, path_between, args.a, args.b)


def _no_ground_truth() -> type[ValueError]:
    """evaluate.NoGroundTruthError, imported lazily (evaluate pulls derive
    at module level; the CLI import graph stays one-way)."""
    from zaxbygraph.evaluate import NoGroundTruthError

    return NoGroundTruthError


def _coded_value_error() -> tuple[type[ValueError], ...]:
    """Every evaluate error type that carries its own ``code`` attribute
    (imported lazily; the CLI import graph stays one-way). The shared
    handler below emits ``error.code`` verbatim for any of these instead
    of letting the generic ValueError arm relabel them ``bad_request``
    (cubic 4576304784: StoreTooOldError was surfacing as bad_request)."""
    from zaxbygraph.evaluate import (
        NoGroundTruthError, PairReplayDivergenceError, StoreTooOldError,
    )

    return (NoGroundTruthError, PairReplayDivergenceError, StoreTooOldError)


def _run_derived_read(args: argparse.Namespace, query_fn, *extra) -> int:
    """Derived-tier read runner: same resolution and envelope as
    ``_run_read``, over the same ``mode=ro`` connection ``open_existing``
    already provides (temp objects work there; main-db writes are
    impossible). Query-time failures map to coded envelopes, never
    tracebacks: unknown items to ``not_found``, weight-configuration
    problems to ``config_error`` and other bad requests to exit 2,
    store-level failures to ``store_unreadable``; every command routed
    here refuses an unresolved repository with the canonical
    ``repo_required`` code instead of answering from an empty filter
    (pr43 review PRR-014/016)."""
    repo: str | None = None
    db_path: Path | None = None
    try:
        conn, repo, db_path = _open_for_read(args)
    except _ReadFailure as exc:
        return _emit_read_failure(args, exc, repo, db_path)
    if not repo:
        conn.close()
        return emit_failure(
            args,
            2,
            "repo_required: the derived tier needs a resolved repository"
            " (pass --repo, or sync the store so its repo can be detected)",
            slug=getattr(args, "repo", None) or None,
            db_path=db_path or getattr(args, "db", None),
            code_key="repo_required",
        )
    try:
        live_host = getattr(args, "_resolved_host", None) if getattr(args, "live", False) else None
        if getattr(args, "live", False):
            require_live_store_host(db_path, repo, live_host)
        with github_host(live_host):
            data = query_fn(conn, *extra, repo=repo, db_path=db_path)
        fresh = _freshness(conn, repo)
        line = _identity_line(conn, repo, db_path)
    except RepoError as exc:
        return emit_failure(
            args, 2, str(exc), slug=repo, db_path=db_path, code_key="bad_request"
        )
    except LookupError as exc:
        return emit_failure(
            args, 1, str(exc), slug=repo, db_path=db_path, code_key="not_found"
        )
    except derive.ConfigError as exc:
        message = str(exc) + (f" (config file: {exc.path})" if exc.path else "")
        return emit_failure(
            args, 2, message, slug=repo, db_path=db_path, code_key="config_error"
        )
    except claims_mod.ConfigError as exc:
        # The [claims] chain reports exactly like the [derive]/[triage]
        # chains (issues #77/#74): a coded config_error, never a traceback.
        message = str(exc) + (f" (config file: {exc.path})" if exc.path else "")
        return emit_failure(
            args, 2, message, slug=repo, db_path=db_path, code_key="config_error"
        )
    except _coded_value_error() as exc:
        # Dedicated handler BEFORE the generic ValueError branch: these
        # errors carry their own code (issue #68 AC6; cubic 4576304784)
        # and the generic arm would relabel them bad_request and mask it.
        error = _error_for(getattr(exc, "code", "bad_request"), str(exc))
        details = getattr(exc, "payload", None)
        if details:
            error["details"] = details
        emit_result(
            args, None, slug=repo, db_path=db_path, error=error,
            identity=False,
        )
        return 2
    except ValueError as exc:
        return emit_failure(args, 2, str(exc), slug=repo, db_path=db_path)
    except sqlite3.Error as exc:
        # A store that cannot be read (corrupt file, or a read-only
        # directory blocking the -shm) is a store_unreadable, distinct from
        # a generic runtime error: the envelope names the actionable cause.
        return emit_failure(
            args,
            1,
            f"store unreadable: {exc}",
            slug=repo,
            db_path=db_path,
            code_key="store_unreadable",
        )
    finally:
        conn.close()
    emit_result(
        args, data, slug=repo, db_path=db_path, freshness=fresh, identity_line=line,
        truncated=isinstance(data, dict) and bool(data.get("truncated")),
    )
    return 0


def _resolve_weight_config(
    db_path: Path | None, explicit: str | None
) -> tuple[dict | None, str | None, str | None]:
    """Weight-config discovery per the plan's precedence chain: defaults,
    then ``<store>/config.toml``, then ``.zaxbygraph.toml`` (cwd), then an
    explicit ``--config`` path (highest). Returns the paths that exist."""
    store_cfg: str | None = None
    if db_path is not None:
        store_candidate = db_path.parent / "config.toml"
        if store_candidate.is_file():
            store_cfg = str(store_candidate)
    cwd_cfg: str | None = None
    candidate = Path(".zaxbygraph.toml")
    if candidate.is_file():
        cwd_cfg = str(candidate)
    return store_cfg, cwd_cfg, explicit


def _git_ls_files() -> tuple[list[str] | None, str | None]:
    """Opt-in ``git ls-files`` of the invoking checkout plus its HEAD sha.
    Degrades to ``(None, None)`` outside a git checkout — the response then
    carries ``ls_files_applied: false``.

    ``--full-name -- :/`` is load-bearing: plain ``git ls-files`` prints
    cwd-relative names for the cwd's subtree only, so from any subdirectory
    the intersection with the store's root-relative vocabulary would drop
    every path while the envelope still claimed ``ls_files_applied: true``
    (pr43 review PRR-002). ``-z`` returns NUL-delimited, never-quoted raw
    names — newline/quote parsing would drop any path git would otherwise
    C-quote even with ``quotePath`` off (names containing ``"`` or control
    characters), and ``splitlines()`` would also break on Unicode
    separators (cubic run-3). ``core.quotePath=false`` is belt-and-braces
    for older gits, and ``core.fsmonitor=false`` keeps a hostile checkout's
    fsmonitor hook out of a read-only listing.
    """
    import subprocess

    try:
        files = subprocess.run(
            [
                "git",
                "-c",
                "core.quotePath=false",
                "-c",
                "core.fsmonitor=false",
                "ls-files",
                "-z",
                "--full-name",
                "--",
                ":/",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        if files.returncode != 0:
            return None, None
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return (
            [line for line in files.stdout.split("\0") if line],
            head.stdout.strip() if head.returncode == 0 else None,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, None


def _similar_query(
    conn: sqlite3.Connection,
    number: int,
    limit: int,
    config: str | None,
    ls_files_flag: bool,
    repo: str,
    db_path: Path | None = None,
) -> dict:
    from zaxbygraph import derive as _derive

    store_cfg, cwd_cfg, explicit = _resolve_weight_config(db_path, config)
    weights = _derive.load_weights(store_cfg, cwd_cfg, explicit)
    ls_files: list[str] | None = None
    ls_head: str | None = None
    applied = False
    if ls_files_flag:
        ls_files, ls_head = _git_ls_files()
        applied = ls_files is not None
    out = _derive.similar(
        conn,
        repo,
        number,
        limit=_clamp_limit(limit),
        weights=weights,
        ls_files=ls_files,
    )
    out["ls_files_applied"] = applied
    out["ls_files_head"] = ls_head
    return out


def _explain_query(
    conn: sqlite3.Connection,
    a: int,
    b: int,
    config: str | None,
    ls_files_flag: bool,
    repo: str,
    db_path: Path | None = None,
) -> dict:
    from zaxbygraph import derive as _derive

    store_cfg, cwd_cfg, explicit = _resolve_weight_config(db_path, config)
    weights = _derive.load_weights(store_cfg, cwd_cfg, explicit)
    ls_files: list[str] | None = None
    ls_head: str | None = None
    applied = False
    if ls_files_flag:
        ls_files, ls_head = _git_ls_files()
        applied = ls_files is not None
    out = _derive.explain(
        conn, repo, a, b, weights=weights, ls_files=ls_files
    )
    out["ls_files_applied"] = applied
    out["ls_files_head"] = ls_head
    return out


def _coupling_query(
    conn: sqlite3.Connection,
    path: str,
    limit: int,
    repo: str,
    db_path: Path | None = None,
) -> dict:
    from zaxbygraph import derive as _derive

    # coupling uses no weight config, so db_path is accepted for runner
    # signature uniformity and unused.
    return _derive.coupling(conn, repo, path, limit=_clamp_limit(limit))


def _eval_query(
    conn: sqlite3.Connection,
    mode: str,
    config: str | None,
    sample: int | None,
    pair_replay: bool,
    repo: str,
    db_path: Path | None = None,
) -> dict:
    from zaxbygraph import derive as _derive, evaluate as _evaluate

    store_cfg, cwd_cfg, explicit = _resolve_weight_config(db_path, config)
    # Always resolved (defaults when no config source exists) so the eval
    # envelope carries the EFFECTIVE weights, the same contract similar and
    # explain honour (pr43 review PRR-021).
    weights = _derive.load_weights(store_cfg, cwd_cfg, explicit)
    return _evaluate.run_eval(
        conn, repo, mode, weights=weights, sample=sample, pair_replay=pair_replay
    )


def cmd_similar(args: argparse.Namespace) -> int:
    return _run_derived_read(
        args, _similar_query, args.number, args.limit, args.config, args.ls_files
    )


def cmd_explain(args: argparse.Namespace) -> int:
    return _run_derived_read(
        args, _explain_query, args.a, args.b, args.config, args.ls_files
    )


def cmd_coupling(args: argparse.Namespace) -> int:
    return _run_derived_read(args, _coupling_query, args.path, args.limit)


def cmd_eval(args: argparse.Namespace) -> int:
    if args.mode != "triage":
        if args.sample is not None:
            return emit_failure(args, 2, "bad_request: --sample is triage-only")
        if args.pair_replay:
            return emit_failure(args, 2, "bad_request: --pair-replay is triage-only")
    return _run_derived_read(
        args, _eval_query, args.mode, args.config, args.sample, args.pair_replay
    )


def _triage_query(
    conn: sqlite3.Connection,
    limit: int,
    cursor: str | None,
    top_k: int | None,
    include_gated: bool,
    config: str | None,
    as_of: str | None = None,
    explain: bool = False,
    repo: str | None = None,
    db_path: Path | None = None,
) -> dict:
    from zaxbygraph import derive as _derive

    # The [derive] weights ride the same store/cwd/explicit chain as
    # similar's --config: the stage-2 analog scan must score under the
    # caller's effective table, not silently the defaults (pr45 K05).
    store_cfg, cwd_cfg, explicit = _resolve_weight_config(db_path, config)
    weights = _derive.load_weights(store_cfg, cwd_cfg, explicit)
    return _derive.triage(
        conn,
        repo,
        limit=limit,
        cursor=cursor,
        top_k=top_k,
        include_gated=include_gated,
        config=config,
        weights=weights,
        as_of=as_of,
        explain=explain,
    )


def _bundle_query(
    conn: sqlite3.Connection,
    size: str,
    count: int,
    pool_raw: str | None,
    exclude_raw: str | None,
    allow_shared_files: bool,
    max_files: int | None,
    budget_tokens: int | None,
    config: str | None,
    as_of: str | None = None,
    with_briefs: bool = False,
    repo: str | None = None,
    db_path: Path | None = None,
) -> dict:
    from zaxbygraph import derive as _derive

    # Parsed INSIDE the derived-read runner's protected try (an invalid
    # --pool/--exclude value is a bad_request envelope at exit 2, never a
    # traceback — the same contract --size already has through _parse_size).
    pool = _csv_numbers(pool_raw, "--pool")
    exclude = _csv_numbers(exclude_raw, "--exclude")
    if max_files is not None and max_files < 1:
        # The [triage] max_files config key already requires a positive
        # integer (derive's own validation) and the MCP handler refuses
        # max_files < 1; the CLI override honoured neither, so `--max-files 0`
        # answered ok with an empty bundle list (review finding D1).
        raise ValueError("max-files must be a positive integer")
    store_cfg, cwd_cfg, explicit = _resolve_weight_config(db_path, config)
    weights = _derive.load_weights(store_cfg, cwd_cfg, explicit)
    return _derive.bundle(
        conn,
        repo,
        size=size,
        count=count,
        pool=pool,
        exclude=exclude,
        allow_shared_files=allow_shared_files,
        max_files=max_files,
        config=config,
        budget_tokens=budget_tokens,
        weights=weights,
        as_of=as_of,
        with_briefs=with_briefs,
    )


def _brief_query(
    conn: sqlite3.Connection,
    number: int,
    budget_tokens: int,
    live: bool,
    exclude_bots: bool,
    config: str | None,
    view: str,
    repo: str,
    db_path: Path | None = None,
) -> dict:
    from zaxbygraph import derive as _derive

    store_cfg, cwd_cfg, explicit = _resolve_weight_config(db_path, config)
    weights = _derive.load_weights(store_cfg, cwd_cfg, explicit)
    # Both public readers close this connection after building the envelope.
    # Keep the decision payload and envelope on the same database snapshot.
    if view == "decision" and not conn.in_transaction:
        conn.execute("BEGIN")
    return _derive.brief(
        conn,
        repo,
        number,
        budget_tokens=budget_tokens,
        config=config,
        live=live,
        weights=weights,
        exclude_bots=exclude_bots,
        view=view,
    )


#: ASCII digits only: int() also accepts "1_0", "+5", "-5" and non-ASCII
#: numerics, silently reinterpreting a mistyped issue number. The same rule
#: _parse_max_age documents for its budget (issue #89).
_ISSUE_NUMBER_TOKEN_RE = re.compile(r"[0-9]+")


def _positional_number(text: str) -> int:
    """Parse one canonical positional issue number for argparse."""
    try:
        if _ISSUE_NUMBER_TOKEN_RE.fullmatch(text) is None:
            raise ValueError
        number = int(text)
    except (TypeError, ValueError, OverflowError):
        raise argparse.ArgumentTypeError(
            f"invalid item number value: {text!r} (use ASCII digits only)"
        ) from None
    if not 1 <= number <= 2**63 - 1:
        raise argparse.ArgumentTypeError(
            f"invalid item number value: {text!r} (issue numbers fit the signed 64-bit range)"
        )
    return number


def _canonical_issue_numbers(raw: str | None, flag: str) -> list[int] | None:
    """Parse a comma-separated issue-number list, canonically.

    A blank value is treated as absent (``None`` -> the default pool). Every
    token must be ASCII digits and every value must satisfy
    ``1 <= n <= 2**63 - 1`` -- the database's signed 64-bit range, so no
    accepted number can reach a SQL bind and surface as an
    ``OverflowError``/runtime failure. Conversion is guarded because CPython
    refuses to convert a digit run past its integer-string limit -- an
    oversized token is a coded refusal, never a traceback. A malformed token
    raises ``ValueError`` carrying the original text so the caller's existing
    coded-error path applies unchanged.
    """
    if raw is None or not str(raw).strip():
        return None
    # Split on commas FIRST, then strip each entry's surrounding whitespace.
    # A blanket replace(" ", "") would join digits across a malformed entry
    # (`1 0` -> 10) and silently select a different issue (issue #89 review).
    tokens = [piece.strip() for piece in str(raw).split(",")]
    tokens = [token for token in tokens if token]
    if not tokens:
        raise ValueError(f"invalid {flag} value: {raw!r}")
    for token in tokens:
        if _ISSUE_NUMBER_TOKEN_RE.fullmatch(token) is None:
            raise ValueError(f"invalid {flag} value: {raw!r}")
    try:
        numbers = [int(token) for token in tokens]
    except ValueError:
        # An oversized digit run (CPython's int-string limit): still a coded
        # refusal, not a traceback.
        raise ValueError(f"invalid {flag} value: {raw!r}") from None
    if any(number < 1 for number in numbers):
        raise ValueError(
            f"invalid {flag} value: {raw!r} (issue numbers start at 1)"
        )
    if any(number > 2**63 - 1 for number in numbers):
        # SQLite binds signed 64-bit integers: a larger value raises
        # OverflowError inside the query, which escapes as a runtime failure
        # (or a traceback on the CLI). Refuse it in the grammar instead.
        raise ValueError(
            f"invalid {flag} value: {raw!r}"
            " (issue numbers fit the signed 64-bit range)"
        )
    return numbers


def _csv_numbers(raw: str | None, flag: str) -> list[int] | None:
    """Parse a comma-separated number list. A BLANK value is treated as
    absent (None -> the default pool), so `--pool ""` cannot silently mean
    "an explicit empty pool" (pr45 review CUB#b08069ad). The token grammar is
    the same canonical one `--numbers` uses (issue #89): ASCII digits, >= 1."""
    return _canonical_issue_numbers(raw, flag)


def cmd_triage(args: argparse.Namespace) -> int:
    return _run_derived_read(
        args,
        _triage_query,
        args.limit,
        args.cursor,
        args.top_k,
        bool(getattr(args, "include_gated", False)),
        args.config,
        getattr(args, "as_of", None),
        bool(getattr(args, "explain", False)),
    )


def cmd_bundle(args: argparse.Namespace) -> int:
    # --pool/--exclude travel as RAW strings: they are parsed inside
    # _bundle_query, within _run_derived_read's protected try, so invalid
    # values answer the coded bad_request envelope instead of a traceback.
    return _run_derived_read(
        args,
        _bundle_query,
        args.size,
        args.count,
        args.pool,
        args.exclude,
        bool(getattr(args, "allow_shared_files", False)),
        args.max_files,
        args.budget_tokens,
        args.config,
        getattr(args, "as_of", None),
        bool(getattr(args, "with_briefs", False)),
    )


def _brief_batch_query(
    conn: sqlite3.Connection,
    numbers: list[int],
    budget_tokens: int,
    exclude_bots: bool,
    config: str | None,
    view: str,
    repo: str,
    db_path: Path | None = None,
) -> dict:
    weights = derive.load_weights(*_resolve_weight_config(db_path, config))
    # The public reader closes its connection after reading envelope metadata.
    if not conn.in_transaction:
        conn.execute("BEGIN")
    packets = derive.brief_many(
        conn, repo, numbers, budget_tokens=budget_tokens, config=config,
        weights=weights, exclude_bots=exclude_bots, view=view,
    )
    data = {"briefs": packets, "truncated": any(p.get("truncated") for p in packets)}
    ledgers = [packet["omissions"] for packet in packets if "omissions" in packet]
    if ledgers:
        from zaxbygraph.packet_budget import json_chars, tokens_for_chars

        counts: dict[str, int] = {}
        for ledger in ledgers:
            for key, count in ledger["sections"].items():
                counts[key] = counts.get(key, 0) + count
        data["omissions"] = {
            "reason": "budget",
            "estimated_tokens": max(tokens_for_chars(json_chars(p)) for p in packets),
            "minimum_tokens": max(ledger["minimum_tokens"] for ledger in ledgers),
            "sections": counts,
        }
    return data


def cmd_brief(args: argparse.Namespace) -> int:
    also = getattr(args, "also", None)
    if also:
        if getattr(args, "live", False):
            return emit_failure(args, 2, "--also cannot be combined with --live")
        if len(also) >= derive.BRIEF_BATCH_MAX:
            return emit_failure(args, 2, f"brief supports at most {derive.BRIEF_BATCH_MAX} issue numbers")
        return _run_derived_read(
            args, _brief_batch_query, [args.number, *also], args.budget_tokens,
            bool(getattr(args, "no_bots", False)), args.config, getattr(args, "view", "full"),
        )
    return _run_derived_read(
        args,
        _brief_query,
        args.number,
        args.budget_tokens,
        bool(getattr(args, "live", False)),
        bool(getattr(args, "no_bots", False)),
        args.config,
        getattr(args, "view", "full"),
    )


# ---------------------------------------------------------------------------
# The claim lifecycle commands (issues #77/#74): claim / release / pr-guard /
# claims [--live]. The live commands talk to GitHub through the
# zaxbygraph.claims run_gh seam and never write the store; the derived
# `claims` listing is a normal store read.


def _emit_claims_envelope(
    args: argparse.Namespace,
    data,
    *,
    slug: str | None,
    db_path: Path | str | None,
    freshness: dict | None,
    error: dict | None = None,
) -> None:
    """The claims commands' DATA-PRESERVING emitter: unlike emit_failure
    (which nulls data on every failure), a nonzero claim outcome keeps its
    data payload -- the outcome, its details, the winner/rollback evidence
    and the claims_config echo -- beside error{code: <outcome>, message},
    because the outcome IS the answer, not an excuse to drop it. Supports
    the same --fields/--format handling as the read emitter over the
    claims row list."""
    fields = _fields_of(args)
    payload = data
    if fields and error is None:
        claims_list = data.get("claims") if isinstance(data, dict) else None
        if isinstance(claims_list, list):
            payload = dict(data)
            payload["claims"] = [_project(row, fields) for row in claims_list]
    env = build_envelope(
        payload,
        conn=None,
        slug=slug,
        db_path=db_path,
        error=error,
        freshness=freshness,
        # FB-007: promote the payload's truncation flag here too -- this
        # emitter REBUILDS the envelope, so the promotion done inside
        # claims_command_envelope would otherwise be dropped.
        truncated=bool(isinstance(payload, dict) and payload.get("truncated")),
    )
    if error is not None:
        # The data-preserving override (see claims_command_envelope): the
        # claim outcome's data survives the failure envelope. The echo is
        # best-effort (review F1): a dead stderr must not cost the claim
        # outcome its OWN exit code.
        env["data"] = payload
        _echo_stderr(f"error: {error.get('message', '')}")
    fmt = _format_of(args)
    global _STDOUT_DEAD
    try:
        if fmt == "text":
            if error is None:
                _emit_text(payload)
        elif fmt == "jsonl":
            claims_list = (
                payload.get("claims")
                if isinstance(payload, dict) and error is None
                else None
            )
            if isinstance(claims_list, list):
                for row in claims_list:
                    _write_stdout(json.dumps(row, ensure_ascii=False, default=str) + "\n")
            else:
                _render_json(env, indent=None)
        elif fmt == "compact":
            _render_json(env, indent=None)
        else:
            _render_json(env, indent=2)
    except BrokenPipeError:
        # The render boundary (issues #92/#93 AC1): a dead stdout is
        # absorbed so the claim outcome keeps its OWN exit code.
        _STDOUT_DEAD = True


def _claims_config_for(args: argparse.Namespace, db_path: Path | None) -> dict:
    """The effective [claims] table through the same 3-level chain the
    [derive]/[triage] tables use (store config.toml -> cwd
    .zaxbygraph.toml -> --config), with --settle-seconds as the
    highest-precedence settle override (it changes the value IN EFFECT and
    therefore the echo)."""
    store_cfg, cwd_cfg, explicit = _resolve_weight_config(
        db_path, getattr(args, "config", None)
    )
    cfg = claims_mod.load_claims_config(store_cfg, cwd_cfg, explicit)
    settle = getattr(args, "settle_seconds", None)
    if settle is not None:
        # The shared validator (FB-001): a negative/NaN/inf override is
        # refused BEFORE the flow posts anything, not raised from sleep()
        # after the claim wave is already on GitHub.
        cfg["settle_seconds"] = claims_mod._coerce_settle(
            settle, "--settle-seconds"
        )
    return cfg


def _claims_freshness(
    db_path: Path | None, slug: str
) -> tuple[dict, sqlite3.Connection | None]:
    """Best-effort freshness for the live claim commands: the resolved
    store is opened read-only when it exists (identity only -- no corpus
    guard, no stale-refresh; these commands never sync)."""
    if db_path is None or not db_path.exists():
        return {"synced_at": None, "age_s": None, "complete": False}, None
    try:
        conn = open_existing(db_path)
    except (RuntimeError, sqlite3.Error, FileNotFoundError):
        return {"synced_at": None, "age_s": None, "complete": False}, None
    return _freshness(conn, slug), conn


def claims_command_envelope(
    repo: str,
    db_path: Path | None,
    cfg: dict,
    flow,
) -> tuple[dict, int]:
    """Shared outcome->envelope assembly for the LIVE claim commands (used
    by the CLI runner and the MCP handlers alike): best-effort freshness on
    a read-only open (never a stale-refresh, never a sync), the flow
    through the module gh seam, and the outcome envelope with data
    PRESERVED on failure. Returns (envelope, exit code)."""
    fresh, conn = _claims_freshness(db_path, repo)
    try:
        outcome, data, message = flow(repo, cfg)
    finally:
        if conn is not None:
            conn.close()
    exit_code = _CLAIM_OUTCOME_EXIT.get(outcome, 1)
    error = None
    if exit_code != 0:
        error = _error_for(outcome, message or outcome)
    env = build_envelope(
        data,
        conn=None,
        slug=repo,
        db_path=db_path,
        error=error,
        freshness=fresh,
        # FB-007: a capped live listing must report truncated at the
        # ENVELOPE level (the convention every other read command
        # follows), not only inside data.
        truncated=bool(isinstance(data, dict) and data.get("truncated")),
    )
    if error is not None:
        # The data-preserving override: build_envelope nulls data on every
        # failure (the read contract), but a claim outcome's data IS the
        # answer -- outcome, details, winner/rollback evidence and the
        # claims_config echo ride beside the error object.
        env["data"] = data
    return env, exit_code


def _run_claims_live(
    args: argparse.Namespace,
    flow,
    *,
    fallback_slug: str | None = None,
) -> int:
    """Shared runner for claim/release/pr-guard and `claims --live`:
    resolve the repo and the store PATH (never creating or requiring a
    corpus), load the [claims] chain, run the flow through the module gh
    seam, and emit the outcome envelope -- data preserved on failure, the
    outcome's exit code returned."""
    repo: str | None = None
    host: str | None = None
    try:
        repo, host = _resolved_repo(args)
    except RepoError as exc:
        return emit_failure(
            args,
            2,
            # RepoError's message already ends with the remedy (issue #89).
            f"could not determine repo ({exc})",
            slug=getattr(args, "repo", None) or fallback_slug,
        )
    if not repo:
        return emit_failure(
            args,
            2,
            "repo_required: the claim commands need a resolved repository"
            " (pass --repo OWNER/REPO)",
            slug=None,
            code_key="repo_required",
        )
    explicit = getattr(args, "db", None)
    try:
        db_path, _chain = resolve_db(repo, explicit=explicit, host=host)
    except RepoError as exc:
        return emit_failure(args, 2, str(exc), slug=repo)
    try:
        require_live_store_host(db_path, repo, host)
    except RepoError as exc:
        return emit_failure(
            args, 2, str(exc), slug=repo, db_path=db_path, code_key="bad_request"
        )
    try:
        cfg = _claims_config_for(args, db_path)
    except claims_mod.ConfigError as exc:
        message = str(exc) + (f" (config file: {exc.path})" if exc.path else "")
        return emit_failure(
            args, 2, message, slug=repo, db_path=db_path, code_key="config_error"
        )
    try:
        with github_host(host):
            env, exit_code = claims_command_envelope(repo, db_path, cfg, flow)
    except RepoError as exc:
        return emit_failure(args, 2, str(exc), slug=repo, db_path=db_path, code_key="bad_request")
    _emit_claims_envelope(
        args,
        env.get("data"),
        slug=repo,
        db_path=db_path,
        freshness=env.get("freshness"),
        error=env.get("error"),
    )
    return exit_code


def cmd_claim(args: argparse.Namespace) -> int:
    numbers = [int(n) for n in args.numbers]

    def _flow(repo: str, cfg: dict):
        return claims_mod.take_claims(
            repo,
            numbers,
            cfg,
            settle_seconds=(
                float(args.settle_seconds)
                if getattr(args, "settle_seconds", None) is not None
                else None
            ),
        )

    return _run_claims_live(args, _flow)


def cmd_release(args: argparse.Namespace) -> int:
    numbers = [int(n) for n in args.numbers]
    token = getattr(args, "token", None)
    tokenless = bool(getattr(args, "tokenless", False))
    if tokenless:
        token = None
    elif not token:
        return emit_failure(
            args,
            2,
            "release needs --token TOK or --tokenless",
            slug=getattr(args, "repo", None) or None,
            code_key="bad_request",
            hint="pass the session token to release, or --tokenless for the"
            " tokenless claim form",
        )

    def _flow(repo: str, cfg: dict):
        return claims_mod.release_claims(repo, numbers, cfg, token)

    return _run_claims_live(args, _flow)


def cmd_pr_guard(args: argparse.Namespace) -> int:
    numbers = [int(n) for n in args.numbers]

    def _flow(repo: str, cfg: dict):
        return claims_mod.pr_guard(repo, numbers, cfg)

    return _run_claims_live(args, _flow)


def _claims_query(
    conn: sqlite3.Connection,
    config: str | None,
    repo: str,
    db_path: Path | None = None,
) -> dict:
    """The derived `claims` listing: stored comments of the repo's open
    issues, classified under the [claims] values in effect. Ages use the later
    of the last incremental listing stamp and the last completed full sync's
    stamp; with no stamp, a claim is dated by its logged-fetch proof. A claim
    dated after a listing stamp is likewise re-anchored to the newest successful
    issue fetch or its stored update time when later and at/after the claim.
    Fetch recency is ingestion order, never timestamp order; the update time
    counts only beside a readable logged fetch. Without that fetch there is no
    proof, and a request-gap comment on a lagging clock can stay inactive until
    a later fetch or listing. A storage fault in the listing-stamp read
    propagates as an unreadable store. Never the wall clock."""
    store_cfg, cwd_cfg, explicit = _resolve_weight_config(db_path, config)
    cfg = claims_mod.load_claims_config(store_cfg, cwd_cfg, explicit)
    return claims_mod.claims_listing(conn, repo, cfg)


def cmd_claims(args: argparse.Namespace) -> int:
    if bool(getattr(args, "window_only", False)) and not bool(
        getattr(args, "live", False)
    ):
        return emit_failure(
            args,
            2,
            "--window-only requires --live",
            code_key="bad_request",
            hint="pass --live with --window-only to read the active claim window",
        )
    if bool(getattr(args, "live", False)):

        def _flow(repo: str, cfg: dict):
            try:
                return "claimed", claims_mod.list_claims_live(
                    repo, cfg, window_only=bool(getattr(args, "window_only", False))
                ), None
            except claims_mod.GhFailure as exc:
                return (
                    "github_unreachable",
                    {
                        "outcome": "github_unreachable",
                        "details": {
                            "reason": exc.message,
                            **({"kind": exc.kind} if exc.kind else {}),
                        },
                        "claims_config": claims_mod.claims_config_echo(cfg),
                        "config_source": cfg.get("_config_source") or "built-ins",
                        # FB-024: the listing's always-present keys. A live
                        # read that failed IS a live attempt, so the payload
                        # names its liveness (the MCP surface does the same,
                        # so both answer one shape). The claims and
                        # stale_claims listings stay ABSENT rather than
                        # fabricated empty from a read that never happened.
                        "live": True,
                        **({"window_only": True} if getattr(args, "window_only", False) else {}),
                        "derived": False,
                    },
                    f"GitHub could not be reached: {exc.message}",
                )

        return _run_claims_live(args, _flow)
    return _run_derived_read(args, _claims_query, getattr(args, "config", None))


def _run_read_promote_truncated(
    args: argparse.Namespace, query_fn, *extra, warm=None
) -> int:
    """_run_read for the product queries (issue #7): a data-level
    `truncated` key (file_history's over-fetch evidence) is promoted to
    the envelope's truncated flag instead of hiding inside data."""
    repo: str | None = None
    db_path: Path | None = None
    try:
        conn, repo, db_path = _open_candidate_read(args, warm)
    except _ReadFailure as exc:
        return _emit_read_failure(args, exc, repo, db_path)
    try:
        data = warm.data if warm and warm.hit else query_fn(conn, *extra, repo=repo)
        truncated = False
        if isinstance(data, dict) and "truncated" in data:
            truncated = bool(data.pop("truncated"))
        fresh = _freshness(conn, repo)
        line = _identity_line(conn, repo, db_path)
    except UnknownFilePathError as exc:
        # file-history's ghost path (issue #72 C11): unknown_path, exit 1,
        # with the suggestion hint. The gate itself is shared with the MCP
        # file_history tool (query.resolve_file_history_path).
        return emit_failure(
            args,
            1,
            exc.message,
            slug=repo,
            db_path=db_path,
            code_key="unknown_path",
            hint=exc.hint,
        )
    except LookupError as exc:
        return emit_failure(
            args,
            1,
            str(exc),
            slug=repo,
            db_path=db_path,
            code_key="not_found",
        )
    except ValueError as exc:
        # The product queries are number-keyed: a no-filter scan would
        # collapse distinct same-numbered items across repos (review F8).
        return emit_failure(
            args,
            2,
            str(exc),
            slug=repo,
            db_path=db_path,
            code_key="bad_request",
        )
    except sqlite3.Error as exc:
        # A mid-query storage fault is reported, not a traceback (AGENTS
        # invariant; FB-003): search/related/item ran through this runner
        # without the arm _run_read has had since the pr45 review.
        return emit_failure(
            args,
            1,
            f"store unreadable: {exc}",
            slug=repo,
            db_path=db_path,
            code_key="store_unreadable",
        )
    finally:
        conn.close()
    emit_result(
        args,
        data,
        slug=repo,
        db_path=db_path,
        truncated=truncated,
        freshness=fresh,
        identity_line=line,
    )
    return 0


def cmd_overlap(args: argparse.Namespace) -> int:
    if len(args.numbers) < 2:
        return emit_failure(
            args,
            2,
            "overlap needs at least two numbers to form a pair",
            slug=getattr(args, "repo", None) or None,
            code_key="bad_request",
        )
    return _run_read_promote_truncated(args, pr_overlap, args.numbers)


def cmd_file_history(args: argparse.Namespace) -> int:
    raw_path = str(getattr(args, "path", ""))

    def _query(conn: sqlite3.Connection, repo: str | None):
        # C11/AC2 gate shared with the MCP file_history tool
        # (query.resolve_file_history_path): backslashes normalize, then the
        # lookup is EXACT-CASE against the stored pr_files vocabulary. A
        # miss answers unknown_path with suggestions — never a silent
        # case-fold, never a disk resolve. The no-filter branch keeps the
        # query layer's own guard (a repo is required) and its existing
        # bad_request mapping.
        from zaxbygraph.renames import read_snapshot

        with read_snapshot(conn):
            normalized = resolve_file_history_path(conn, repo, raw_path)
            return file_history(conn, normalized, args.limit, repo=repo)

    return _run_read_promote_truncated(args, _query)


def cmd_what_closed(args: argparse.Namespace) -> int:
    return _run_read_promote_truncated(args, what_closed, args.number)


#: The MCP registration line init reports (issue #73 AC3): first use ends
#: at a working agent surface, not just a populated store.
MCP_REGISTRATION_LINE = "claude mcp add zaxbygraph -- zaxbygraph mcp"

#: Per-client MCP registration snippets (issues #92/#93 AC6): init (healthy
#: AND joined) and doctor carry all three documented clients through this
#: one shared dict. Claude Code is the unchanged command line; zcode and
#: opencode are JSON config strings parsing to the documented shapes
#: (opencode per the current official mcp.servers.<name> form — the older
#: mcp.<name> shape is replaced).
MCP_REGISTRATION_SNIPPETS = {
    "claude": MCP_REGISTRATION_LINE,
    "zcode": (
        '{"mcp": {"servers": {"zaxbygraph":'
        ' {"command": "zaxbygraph", "args": ["mcp"], "type": "stdio"}}}}'
    ),
    "opencode": (
        '{"mcp": {"servers": {"zaxbygraph":'
        ' {"type": "local", "command": ["zaxbygraph", "mcp"]}}}}'
    ),
}

#: gh-presence markers: a failed ``gh --version`` whose combined output says
#: the BINARY could not run (vs. any other nonzero exit — e.g. an
#: unauthenticated host) classifies as gh-missing.
_GH_MISSING_MARKERS = (
    "could not run",
    "cannot find",
    "no such file",
    "winerror",
    "filenotfound",
    "is not recognized",
    "not installed",
)


#: gh-auth markers: the subset of a failed ``gh auth status`` output that
#: UNAMBIGUOUSLY evidences a credential verdict. Only the no-account state
#: qualifies: gh 2.92's failed-login block (``X Failed to log in to <host>
#: account <login> (<source>)`` + ``- The token in <source> is invalid.``
#: — the phrase "invalid token" never appears) is rendered by gh's
#: authEntryStateError for BOTH a rejected token AND non-timeout network
#: failures, and gh's human formatter suppresses the underlying error, so
#: the block is byte-ambiguous and MUST NOT claim a credential verdict
#: (closeout-critic r1 + re-gate r1/r2 against gh's status.go). That block
#: codes gh_unavailable with an honest both-remedies message; only
#: ``gh_unauthenticated``'s no-account state names the fix outright.
_GH_NO_ACCOUNT_MARKERS = (
    "not logged in",
    "no account",
)
#: The ambiguous failed-login block (any error-state rendering that is not
#: the no-account state and not the verbatim timeout).
_GH_FAILED_LOGIN_MARKERS = ("failed to log in",)
_GH_TIMEOUT_MARKERS = ("timeout trying to log in",)


def _preflight_gh(host: str) -> tuple[str, str | None]:
    """issue #73 AC3: gh presence + authentication for the TARGET host,
    through the SAME ``zaxbygraph.claims.run_gh`` seam the claim commands
    use — late-bound at CALL time via the module attribute, never a
    from-import alias, so a patched seam stays in charge.

    Returns ``("ok", None)`` or ``(code, detail)`` with DISTINCT coded
    error keys: ``gh_missing`` (hint: install gh), ``gh_unauthenticated``
    (hint: gh auth login — claimed only when the output EVIDENCES a
    credential verdict), and ``gh_unavailable`` (hint: connectivity; never
    a credential diagnosis on a failure the output does not evidence —
    PR #81 review F-10)."""
    runner = claims_mod.run_gh
    rc, out, err = runner(["gh", "--version"])
    if rc != 0:
        if any(m in f"{out} {err}".lower() for m in _GH_MISSING_MARKERS):
            return "gh_missing", (err or out).strip()[:300] or "gh could not run"
        # gh is present but --version itself failed for an unmatched
        # reason: an unavailability verdict, never an auth diagnosis.
        return "gh_unavailable", (err or out).strip()[:300] or "gh --version failed"
    with github_host(host):
        rc, out, err = runner(["gh", "auth", "status", "--hostname", host])
    if rc != 0:
        combined = f"{out} {err}".lower()
        # gh distinguishes a timeout verbatim — the one network case with
        # its own text; it codes gh_unavailable (closeout-critic round 1).
        if any(m in combined for m in _GH_TIMEOUT_MARKERS):
            return (
                "gh_unavailable",
                (err or out).strip()[:300] or "gh auth status failed",
            )
        if any(m in combined for m in _GH_NO_ACCOUNT_MARKERS):
            # UNAMBIGUOUS: gh says no credential exists for this host.
            return (
                "gh_unauthenticated",
                (err or out).strip()[:300] or "gh auth status failed",
            )
        # Everything else — gh's failed-login block included — is
        # byte-ambiguous between a rejected token and a non-timeout network
        # failure (gh suppresses the underlying error in its human output;
        # closeout re-gate rounds 1-3), so NO credential verdict is claimed:
        # the message says so, the echoed detail is attributed to gh ("gh
        # reported:" — its invalid-token assertion is the ambiguous part),
        # and cmd_init's hint carries both remedies.
        return "gh_unavailable", (
            "its status output cannot distinguish an invalid token from a"
            " network problem. gh reported: "
            + ((err or out).strip()[:170] or "gh auth status failed")
        )
    return "ok", None


def cmd_init(args: argparse.Namespace) -> int:
    """``init --repo O/R`` (issue #73 AC3): preflight gh, then build the
    store through the CLI's own sync path — the shared quiet ``_sync_core``
    seam under the sync lock, with the store-profile inheritance and error
    reporting cmd_sync applies — and report the MCP registration line in
    the envelope payload."""
    try:
        if args.repo:
            slug = validate_slug(args.repo)
            host = DEFAULT_HOST
        else:
            host, slug = remote_info()
        explicit_host(host)  # reject ambiguous store keys before any live work
    except RepoError as exc:
        return emit_failure(args, 2, str(exc), slug=None)
    try:
        db_path, _chain = resolve_db(slug, explicit=args.db, host=host)
    except RepoError as exc:
        return emit_failure(args, 2, str(exc), slug=slug)
    try:
        require_live_store_host(db_path, slug, host)
    except RepoError as exc:
        return emit_failure(
            args, 2, str(exc), slug=slug, db_path=db_path, code_key="bad_request"
        )
    # Preflight BEFORE any store work (AC3): a missing, unauthenticated, or
    # unreachable gh fails fast with its coded error and never attempts the
    # first sync.
    verdict, detail = _preflight_gh(host)
    if verdict == "gh_missing":
        return emit_failure(
            args,
            1,
            f"gh is not available: {detail}",
            slug=slug,
            db_path=db_path,
            code_key="gh_missing",
            hint="install the GitHub CLI (https://cli.github.com/), make sure"
            " gh is on PATH, then re-run zaxbygraph init",
        )
    if verdict == "gh_unauthenticated":
        return emit_failure(
            args,
            1,
            f"gh is not authenticated with GitHub: {detail}",
            slug=slug,
            db_path=db_path,
            code_key="gh_unauthenticated",
            hint="run `gh auth login` to authenticate with GitHub, then"
            " re-run zaxbygraph init",
        )
    if verdict == "gh_unavailable":
        return emit_failure(
            args,
            1,
            f"gh could not confirm authentication for {host}: {detail}",
            slug=slug,
            db_path=db_path,
            code_key="gh_unavailable",
            hint="gh's status output cannot distinguish an invalid token"
            " from a network problem. Run `gh auth status --hostname"
            f" {host}` to see the state yourself; if the token is stale,"
            f" run `gh auth login -h {host}`, then re-run zaxbygraph init",
        )
    conn: sqlite3.Connection | None = None
    try:
        conn = connect(db_path)
        init_schema(conn)
    except RuntimeError as exc:
        # Environment guards (SQLite floor, database newer than this build):
        # never retryable — the same exit-2 contract as cmd_sync. The
        # store's real freshness is captured while the connection is open
        # (AC3), mirroring cmd_sync's arms.
        fresh = _open_freshness(conn, slug)
        if conn is not None:
            conn.close()
        return emit_failure(
            args, 2, str(exc), slug=slug, db_path=db_path, freshness=fresh
        )
    except Exception as exc:
        # A storage fault before the sync starts is a result object, not a
        # traceback (AGENTS.md: reported, not swallowed).
        fresh = _open_freshness(conn, slug)
        if conn is not None:
            conn.close()
        emit_result(
            args,
            None,
            slug=slug,
            db_path=db_path,
            error=_error_for("runtime", str(exc)),
            identity=False,
            freshness=fresh,
        )
        return 1
    # PR #98 review P6: mirror cmd_sync — record the invocation context so
    # an unexpected exception from here on keeps the catch-all's identity.
    _note_open(conn, slug, db_path)
    lock: SyncLock | None = None
    try:
        lock = acquire_sync_lock(db_path, wait=False)
    except OSError as exc:
        fresh = _open_freshness(conn, slug)
        conn.close()
        emit_result(
            args,
            None,
            slug=slug,
            db_path=db_path,
            error=_error_for("runtime", str(exc)),
            identity=False,
            freshness=fresh,
        )
        return 1
    if lock is None:
        # The cmd_sync contract: another process is already syncing this
        # store — join it (zero GitHub calls) instead of double-syncing,
        # and still report the registration line.
        fresh = _freshness(conn, slug)
        conn.close()
        emit_result(
            args,
            {
                "repo": slug,
                "joined": True,
                "mcp": MCP_REGISTRATION_LINE,
                "mcp_clients": dict(MCP_REGISTRATION_SNIPPETS),
            },
            slug=slug,
            db_path=db_path,
            freshness=fresh,
            identity=False,
        )
        return 0
    try:
        # Profile inheritance, mirroring cmd_sync: a run without an explicit
        # source uses the store's recorded profile read UNDER the sync lock
        # (a fresh store has no row yet and takes the graphql default), and
        # an unstated source never re-stamps the recorded profile (issue
        # #48). The call goes through the shared quiet core (issue #31) —
        # the same zaxbygraph.cli._sync_core seam cmd_sync uses.
        stored = conn.execute(
            "SELECT include_patches, fetch_source FROM sync_state WHERE repo = ?",
            (slug,),
        ).fetchone()
        stored_patches = bool(stored["include_patches"]) if stored else False
        stored_source = (
            stored["fetch_source"] if stored and stored["fetch_source"] else None
        ) or "graphql"
        with github_host(host):
            result = _sync_core(
                conn,
                slug,
                force=False,
                include_patches=stored_patches,
                jsonl_path=None,
                numbers=None,
                source_name=stored_source,
                stamp_source=None,
            )
    except SyncError as exc:
        emit_result(
            args,
            None,
            conn=conn,
            slug=slug,
            db_path=db_path,
            error=_error_for("runtime", str(exc)),
            identity=False,
        )
        return 1
    except Exception as exc:  # recorded by sync_repo; reported, not a traceback
        emit_result(
            args,
            None,
            conn=conn,
            slug=slug,
            db_path=db_path,
            error=_error_for("runtime", str(exc)),
            identity=False,
        )
        return 1
    finally:
        lock.release_owned()
        fresh = _freshness(conn, slug)
        conn.close()
    sync_summary = {k: v for k, v in result.items() if k not in ("repo", "db")}
    emit_result(
        args,
        {
            "repo": slug,
            "sync": sync_summary,
            "mcp": MCP_REGISTRATION_LINE,
            "mcp_clients": dict(MCP_REGISTRATION_SNIPPETS),
            "skill_hint": "zaxbygraph skill --install DIR installs the"
            " packaged agent skill",
        },
        slug=slug,
        db_path=db_path,
        freshness=fresh,
        identity=False,
    )
    return 0


def cmd_skill(args: argparse.Namespace) -> int:
    """``skill`` (issue #73 AC6/AC7): print the packaged skill, ``--install
    DIR`` write a stamped copy to DIR/zaxbygraph/SKILL.md, or ``--check``
    classify installed copies by body hash through the ONE scanner doctor
    shares. ``--check`` writes nothing — ``--install`` is the only writer."""
    from zaxbygraph import skill as skill_mod

    if args.check and args.install:
        return emit_failure(
            args, 2, "--check and --install are mutually exclusive"
        )
    if args.install:
        try:
            record = skill_mod.install_skill(Path(args.install))
        except FileNotFoundError as exc:
            return emit_failure(
                args,
                1,
                str(exc),
                code_key="skill_missing",
                hint="re-install the zaxbygraph package; the skill ships as"
                " package data",
            )
        except OSError as exc:
            return emit_failure(
                args,
                1,
                f"could not write the skill copy: {exc}",
                code_key="runtime",
            )
        emit_result(args, record, identity=False)
        return 0
    if args.check:
        dirs = [Path(d) for d in (args.dir or [])]
        emit_result(
            args,
            skill_mod.scan_skill_copies(dirs, include_defaults=not dirs),
            identity=False,
        )
        return 0
    try:
        text = skill_mod.packaged_skill_text()
    except FileNotFoundError as exc:
        return emit_failure(
            args,
            1,
            str(exc),
            code_key="skill_missing",
            hint="re-install the zaxbygraph package; the skill ships as"
            " package data",
        )
    except OSError as exc:
        return emit_failure(args, 1, f"could not read the packaged skill: {exc}")
    emit_result(
        args,
        {
            "skill": "zaxbygraph",
            "version": __version__,
            "body_sha256": skill_mod.body_sha256(skill_mod.skill_body(text)),
            "content": text,
        },
        identity=False,
    )
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    if getattr(args, "close_warm_read", None) is not None:
        from .warm_ipc import close_session

        if not close_session(args.close_warm_read):
            return emit_failure(args, 1, "warm read session did not acknowledge close")
        return 0
    if getattr(args, "warm_read", False):
        if not args.repo or not args.db:
            return emit_failure(args, 2, "--warm-read requires explicit --repo and --db")
        from .mcp_server import serve_warm_read

        try:
            conn, repo, db_path = _open_for_read(args)
        except _ReadFailure as exc:
            return _emit_read_failure(args, exc, args.repo, args.db)
        conn.close()
        serve_warm_read(sys.stdout, db_path, repo)
        return 0
    # Deferred import: mcp_server imports this module's helpers, so the
    # dependency only ever points one way at import time.
    from zaxbygraph.mcp_server import serve

    try:
        # MCP stdio frames are LF-delimited; a Windows pipe would
        # otherwise translate every frame's \n to \r\n.
        sys.stdout.reconfigure(newline="")
    except (ValueError, OSError, AttributeError):
        pass
    serve(
        sys.stdin,
        sys.stdout,
        stale_after_s=args.stale_seconds,
        repo=getattr(args, "repo", None) or None,
        db=getattr(args, "db", None) or None,
    )
    return 0


_NO_SUCH_RE = re.compile(r"^(no such column|no such table)", re.IGNORECASE)
_TABLE_RE = re.compile(r"\b(?:from|join)\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)
# The row-limit refusal raised by query._clamp_fetch_limit / _clamp_limit. A
# caller-supplied limit outside the driver's range is a malformed request, so
# it must be classified like every other guard refusal (bad_request / exit 2)
# rather than as a retryable runtime fault (issue #55).
_LIMIT_RE = re.compile(r"^row limit .+ exceeds the maximum of", re.IGNORECASE)


def _hint_table(sql_text: str) -> str | None:
    """First FROM/JOIN table in CODE spans only (PRR-006): a plain regex
    over raw SQL matches the words inside string literals and comments and
    mis-targets the hint. query._sql_tokens already classifies spans, so
    scan only its 'code' output."""
    from zaxbygraph.query import _sql_tokens

    code = " ".join(text for kind, text in _sql_tokens(sql_text) if kind == "code")
    match = _TABLE_RE.search(code)
    if match is None:
        return None
    return match.group(1)


def _column_hint(conn: sqlite3.Connection, sql_text: str) -> str | None:
    """Real column names for the first FROM/JOIN table (issue #3 AC1).

    PRAGMA-free by design: the hint probe is a plain `SELECT * FROM <token>
    LIMIT 0` on the already-open authorizer-guarded connection, read through
    cursor.description — no path through the `sql` subcommand ever issues a
    PRAGMA (AGENTS.md escape-hatch invariant). The token is identifier-
    charset-only so it cannot break out of the SELECT. Any probe failure
    (missing table, CTE names) omits the hint; the envelope still emits.
    """
    token = _hint_table(sql_text)
    if token is None:
        return None
    try:
        probe = conn.execute(f"SELECT * FROM {token} LIMIT 0")
        cols = [d[0] for d in probe.description or []]
    except sqlite3.Error:
        return None
    if not cols:
        return None
    return f"columns of {token}: " + ", ".join(cols)


#: Hint for the first-keyword/PRAGMA refusal (issue #71 AC11): a rejected
#: PRAGMA or INSERT must point at the read contract and the schema command.
_SQL_GUARD_HINT = (
    "the sql subcommand runs ONE read-only SELECT/WITH/EXPLAIN statement; "
    "see `zaxbygraph schema [TABLE]` for the store's tables and columns"
)

#: Hint for a deadline expiry (issue #71 AC1): the error is coded `timeout`
#: (never `runtime`), so the fix is narrowing the statement or widening the
#: env budget — not retrying the identical call.
_SQL_TIMEOUT_HINT = (
    "narrow the statement (LIMIT, tighter predicates) or raise "
    "ZAXBYGRAPH_SQL_TIMEOUT_S (clamped to (0, 600])"
)


def cmd_sql(args: argparse.Namespace) -> int:
    # Write rejection comes FIRST: the read-only contract is about the
    # statement, and it must keep its exit 2 before any DB access.
    try:
        assert_read_sql(args.statement)
    except ValueError as exc:
        return emit_failure(
            args,
            2,
            str(exc),
            slug=getattr(args, "repo", None) or None,
            db_path=getattr(args, "db", None),
            code_key="bad_sql",
            hint=_SQL_GUARD_HINT,
        )
    repo: str | None = None
    db_path: Path | None = None
    try:
        conn, repo, db_path = _open_for_read(args)
    except _ReadFailure as exc:
        return _emit_read_failure(args, exc, repo, db_path)
    conn.close()
    try:
        ro_conn = connect_readonly_query(db_path)
    except (ValueError, FileNotFoundError) as exc:
        code = 3 if isinstance(exc, FileNotFoundError) else 2
        return emit_failure(args, code, str(exc), slug=repo, db_path=db_path)
    except RuntimeError as exc:
        # Environment guards (SQLite floor, FTS5 probe, issue #31 AC2) on the
        # sql command's second connection surface as coded bad_request like
        # every other read, never a traceback.
        return emit_failure(
            args, 2, str(exc), slug=repo, db_path=db_path,
            code_key="environment_guard",
        )
    except sqlite3.Error as exc:
        # A corrupt/non-store file raises from the first page-touching
        # statement: the store_unreadable envelope, never a traceback.
        return emit_failure(
            args, 1, f"store unreadable: {exc}", slug=repo,
            db_path=db_path, code_key="store_unreadable",
        )
    try:
        try:
            data = run_sql(
                ro_conn,
                args.statement,
                limit=args.limit,
                repo=repo,
                deadline=sql_deadline_from_env(),
                max_bytes=sql_max_bytes_from_env(),
            )
        except SqlTimeoutError as exc:
            # A deadline expiry is its own coded failure (issue #71 AC1):
            # `timeout`, exit 1 — retrying the identical statement cannot
            # succeed, but it is not a bad_request either.
            emit_result(
                args,
                None,
                conn=ro_conn,
                slug=repo,
                db_path=db_path,
                error=_error_for("timeout", str(exc), _SQL_TIMEOUT_HINT),
                identity=False,
            )
            return 1
        except ValueError as exc:
            message = str(exc)
            match = _NO_SUCH_RE.match(message)
            if match is not None:
                code_key = match.group(1).lower().replace(" ", "_")
                if code_key == "no_such_table":
                    # Issue #71 AC11: a missing table gets the store's real
                    # table list (PRAGMA-free, from sqlite_master) — the
                    # per-column probe cannot know a table's columns when
                    # the table itself does not exist.
                    hint = store_tables_hint(ro_conn)
                else:
                    hint = _column_hint(ro_conn, args.statement)
            elif _LIMIT_RE.match(message):
                # A caller-supplied row limit outside the driver's range is a
                # malformed request, not an internal fault: `file-history`
                # reports the identical refusal as bad_request / exit 2, and
                # README reserves exit 1 for a runtime failure that may succeed
                # on retry. Reporting `runtime` here told an agent to retry a
                # request that can never succeed unchanged (issue #55).
                code_key, hint = "bad_request", None
            else:
                code_key, hint = "runtime", None
            emit_result(
                args,
                None,
                conn=ro_conn,
                slug=repo,
                db_path=db_path,
                error=_error_for(code_key, message, hint),
                identity=False,
            )
            # Caller-shape SQL errors are request refusals; other execution
            # failures keep the runtime exit code.
            return 2 if code_key in ("bad_request", "no_such_table", "no_such_column") else 1
        fresh = _freshness(ro_conn, repo)
        line = _identity_line(ro_conn, repo, db_path)
    finally:
        ro_conn.close()
    truncated = bool(data.get("truncated"))
    cols = data["columns"]
    rows = data["rows"]
    if args.rows_mode == "objects":
        # A SELECT can yield duplicate column names (joins of tables sharing
        # columns, `SELECT a, a`); a plain dict(zip) would silently drop the
        # later positions. Repeats get suffixed keys, generated collision-
        # safe against every ORIGINAL name (so a real `n_2` column keeps its
        # own key and the generated duplicate moves to `n_3`), so every
        # value survives under a deterministic key; `columns` keeps the true
        # names and `--rows array` preserves positions exactly.
        reserved = set(cols)
        used: set[str] = set()
        counts: dict[str, int] = {}
        keys: list[str] = []
        for c in cols:
            counts[c] = counts.get(c, 0) + 1
            if counts[c] == 1 and c not in used:
                keys.append(c)
                used.add(c)
                continue
            i = 2
            while f"{c}_{i}" in used or f"{c}_{i}" in reserved:
                i += 1
            keys.append(f"{c}_{i}")
            used.add(f"{c}_{i}")
        rows = [dict(zip(keys, row)) for row in rows]
    payload: dict = {"columns": cols, "rows": rows}
    if data.get("total_rows") is not None:
        # The honest unfiltered total rides the CLI payload like the MCP
        # twin and the shared shape registry declare (FB-014/ROOT-014).
        payload["total_rows"] = data["total_rows"]
    if data.get("warnings"):
        # Issue #71 AC10: out-of-vocabulary warnings ride at the payload
        # top level so they survive --fields projection (which only touches
        # rows/columns).
        payload["warnings"] = data["warnings"]
    if data.get("hints"):
        # Issues #92/#93 AC14: the annotate-only zero-row vocabulary hint
        # rides the payload top level the same way.
        payload["hints"] = data["hints"]
    emit_result(
        args,
        payload,
        slug=repo,
        db_path=db_path,
        truncated=truncated,
        freshness=fresh,
        identity_line=line,
    )
    return 0


def cmd_where(args: argparse.Namespace) -> int:
    try:
        repo, host = _resolved_repo(args)
    except RepoError as exc:
        return emit_failure(args, 2, str(exc))
    try:
        serving, _chain = resolve_db(repo, explicit=getattr(args, "db", None), host=host)
        store_path = store_db_path(host, repo) if repo else serving
    except RepoError as exc:
        # e.g. `where --repo ''` with no --db: no slug, no store to resolve.
        return emit_failure(args, 2, str(exc), slug=repo)
    cwd = Path.cwd()
    common, legacy_paths, legacy_scan_error = legacy_db_inventory(cwd)
    exists = False
    items = 0
    watermark = None
    complete = False
    store_error = None
    fresh = None
    line = None
    if repo and store_path.exists():
        try:
            conn = open_existing(store_path)
            try:
                row = conn.execute(
                    "SELECT * FROM sync_state WHERE lower(repo) = ?",
                    (repo,),
                ).fetchone()
                items = int(
                    conn.execute(
                        "SELECT COUNT(*) AS c FROM items WHERE lower(repo) = ?", (repo,)
                    ).fetchone()["c"]
                )
                fresh = _freshness(conn, repo)
                line = _identity_line(conn, repo, serving)
            finally:
                conn.close()
            if row is not None:
                watermark = row["issues_since"]
                complete = (
                    not row["full_sync_pending"]
                    and row["last_error"] is None
                    and not (
                        "listing_floor_active" in row.keys()
                        and row["listing_floor_active"]
                    )
                )
                exists = True
        except sqlite3.DatabaseError as exc:
            # A corrupt/unreadable store must stay distinguishable from a
            # never-created one (PRR-007) without crashing the diagnostic.
            store_error = str(exc)
            fresh = None
            line = None
        except RuntimeError as exc:
            # Environment guards (SQLite floor, FTS5 probe) are reported in
            # the payload like any other store fault — where is the
            # diagnostic a broken environment needs most (PR #47 review).
            store_error = str(exc)
            fresh = None
            line = None
    elif not repo and store_path.exists():
        # Slug-less where: report file-scoped facts. items is the UNFILTERED
        # count (matching --repo '' = no-filter); watermark/complete are
        # per-slug concepts and stay null/false rather than claiming a row.
        exists = True
        fresh = None
        line = None
        try:
            conn = open_existing(store_path)
            try:
                items = int(
                    conn.execute("SELECT COUNT(*) AS c FROM items").fetchone()["c"]
                )
            finally:
                conn.close()
        except sqlite3.DatabaseError as exc:
            store_error = str(exc)
        except RuntimeError as exc:
            store_error = str(exc)
    data = {
        "cwd": str(cwd),
        "git_common_dir": str(common) if common is not None else None,
        "slug": repo,
        "db": str(store_path),
        "exists": exists,
        "items": items,
        "watermark": watermark,
        "complete": complete,
        "legacy": [str(path) for path in legacy_paths],
        **({"legacy_scan_error": legacy_scan_error} if legacy_scan_error else {}),
        "serving": str(serving),
        "sync_lock": read_lock_observer(serving),
        "store_error": store_error,
    }
    emit_result(
        args,
        data,
        slug=repo,
        db_path=serving,
        freshness=fresh,
        identity_line=line,
    )
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    graphify_path = getattr(args, "graphify_path", None)
    graphify_check = bool(getattr(args, "graphify_check", False))
    has_graphify_path = (
        graphify_path is not None and bool(str(graphify_path).strip())
    )
    if graphify_check != has_graphify_path:
        return emit_failure(
            args,
            2,
            "--graphify-check and --graphify-path must be supplied together",
            code_key="bad_request",
        )
    if graphify_check and args.consolidate:
        return emit_failure(
            args,
            2,
            "--graphify-check cannot be combined with --consolidate",
            code_key="bad_request",
        )
    try:
        if args.repo:
            repo, host = validate_slug(args.repo), DEFAULT_HOST
        else:
            host, repo = remote_info()
    except RepoError as exc:
        return emit_failure(args, 2, str(exc), slug=None)
    store_db = store_db_path(host, repo)
    if args.db:
        store_db = Path(args.db)
    scans = [Path(s) for s in args.scan]
    try:
        data = doctor_run(
            Path.cwd(),
            repo,
            store_db,
            extra_scans=scans,
            consolidate_flag=args.consolidate,
        )
        if graphify_check:
            data["graphify"] = inspect_graphify(
                Path(graphify_path), Path.cwd(), store_db
            )
    except GitDiscoveryTimeout as exc:
        return emit_failure(args, 2, str(exc), slug=repo, db_path=store_db)
    except Exception as exc:
        # A storage fault during report/consolidation is a result object,
        # never a traceback (AGENTS.md: reported, not swallowed; PRR-010).
        emit_result(
            args,
            None,
            slug=repo,
            db_path=store_db,
            error=_error_for("runtime", str(exc)),
            identity=False,
        )
        return 1
    data.pop("store", None)
    # doctor's own ok/True is dead weight under the envelope (root ok is the
    # contract); dropping it keeps one source of truth for success.
    data.pop("ok", None)
    # The per-client registration guidance rides doctor like init (issues
    # #92/#93 AC6), through the same shared snippet dict.
    data.setdefault("mcp_clients", dict(MCP_REGISTRATION_SNIPPETS))
    emit_result(args, data, slug=repo, db_path=store_db, identity=False)
    return 0


def _snapshot_freshness(db_path: Path | str | None, slug: str | None) -> dict:
    """The store's REAL freshness for a snapshot envelope (issue #72 C16 /
    plan CF-H): opened READ-ONLY through the same guard connection the sql
    path uses, so stamping the envelope never writes to (or creates) the
    store. A store that cannot be opened -- absent, busy, unreadable, or
    rejected by the environment guard -- answers the null freshness block
    (synced_at null, complete false), which is itself the truth about a
    store this operation could not read."""
    if not db_path or not slug:
        return _freshness(None, None)
    try:
        conn = connect_readonly_query(Path(db_path))
    except (FileNotFoundError, RuntimeError, OSError, sqlite3.Error):
        return _freshness(None, slug)
    try:
        return _freshness(conn, slug)
    finally:
        conn.close()


def _emit_snapshot_failure(
    args: argparse.Namespace,
    code: int,
    message: str,
    *,
    slug: str | None,
    db_path: Path | str | None,
    code_key: str,
    hint: str | None = None,
    freshness: dict | None = None,
) -> int:
    """emit_failure + the store's real freshness: a snapshot refusal must
    still say WHEN the store last synced (issue #72 C16), which the plain
    failure path cannot do (it opens no connection)."""
    emit_result(
        args,
        None,
        slug=slug,
        db_path=db_path,
        error=_error_for(code_key, message, hint),
        identity=False,
        freshness=freshness,
    )
    return code


def cmd_snapshot_publish(args: argparse.Namespace) -> int:
    try:
        if args.repo:
            repo, host = validate_slug(args.repo), DEFAULT_HOST
        else:
            host, repo = remote_info()
    except RepoError as exc:
        return emit_failure(args, 2, str(exc), slug=None)
    # the snapshot commands resolve the store exactly like sync and every
    # read command: --db > ZAXBYGRAPH_DB > existing store > legacy in-repo
    # DB > the would-be store path (paths.resolve_db)
    try:
        store_db, _chain = resolve_db(repo, explicit=args.db, host=host)
    except RepoError as exc:
        return emit_failure(args, 2, str(exc), slug=repo)
    # The store's real freshness rides EVERY publish envelope (issue #72
    # C16): stamped BEFORE the operation from a read-only connection, so a
    # refusal (and a success) both say what the store actually holds rather
    # than the null block the connection-less envelope defaulted to.
    pre_fresh = _snapshot_freshness(store_db, repo)
    try:
        result = snapshot_publish(
            store_db, args.target, args.publisher, expected_repo=repo,
            allow_revision_loss=args.allow_revision_loss,
        )
    except SnapshotError as exc:
        # Publish reports a source_unreachable fetch failure even when another
        # snapshot ref is readable. A guard refusal retains its own code.
        return _emit_snapshot_failure(
            args, exc.exit_code, exc.message, slug=repo, db_path=store_db,
            code_key=exc.code, hint=exc.hint, freshness=pre_fresh)
    except (OSError, sqlite3.Error) as exc:
        # a storage fault is a result object, never a traceback
        return _emit_snapshot_failure(
            args, 1, str(exc), slug=repo, db_path=store_db,
            code_key="runtime", freshness=pre_fresh)
    emit_result(args, result, slug=repo, db_path=store_db, identity=False,
                freshness=pre_fresh)
    return 0


def cmd_snapshot_pull(args: argparse.Namespace) -> int:
    try:
        if args.repo:
            repo, host = validate_slug(args.repo), DEFAULT_HOST
        else:
            host, repo = remote_info()
    except RepoError as exc:
        return emit_failure(args, 2, str(exc), slug=None)
    try:
        store_db, _chain = resolve_db(repo, explicit=args.db, host=host)
    except RepoError as exc:
        return emit_failure(args, 2, str(exc), slug=repo)
    # Freshness BEFORE the operation (issue #72 C16): every failure envelope
    # carries what the store held when the pull started -- pull may replace
    # the whole file, so the pre-operation stamp is the only honest one a
    # refusal can report.
    pre_fresh = _snapshot_freshness(store_db, repo)
    verify_sample = max(0, int(args.verify_sample))
    if verify_sample > 0:
        try:
            require_live_store_host(store_db, repo, host)
        except RepoError as exc:
            return _emit_snapshot_failure(
                args, 2, str(exc), slug=repo, db_path=store_db,
                code_key="bad_request", freshness=pre_fresh,
            )
    try:
        result = snapshot_pull(store_db, args.source, force=args.force,
                               verify_sample=verify_sample,
                               expected_repo=repo, expected_host=host)
    except SnapshotError as exc:
        # The refusal's own exit code. The default is 2; the exit-1 raises
        # are the per-attempt refusals -- dest_uninspectable (a stat or open
        # fault on the destination or store path) and source_unreachable (a
        # git transport/auth failure against the snapshot SOURCE that exited
        # nonzero without the absent-ref signature; issue #72 C16). A hint
        # that says "re-pull" does NOT by itself mean 1: git_timeout,
        # dest_open, dest_sidecar_stale and corpus_mismatch all say that and
        # stay 2. That is a policy, not a claim about their causes --
        # dest_open can be a busy destination and dest_sidecar_stale's first
        # leg is an uninspectable -wal. Three of the four fire once the
        # install is underway or has landed; git_timeout fires earlier
        # still, from the transport before the destination is inspected, and
        # stays 2 as transport-policy continuity rather than because of
        # where it fires (README's exit-code table).
        return _emit_snapshot_failure(
            args, exc.exit_code, exc.message, slug=repo, db_path=store_db,
            code_key=exc.code, hint=exc.hint, freshness=pre_fresh)
    except (OSError, sqlite3.Error) as exc:
        # a storage fault is a result object, never a traceback
        return _emit_snapshot_failure(
            args, 1, str(exc), slug=repo, db_path=store_db,
            code_key="runtime", freshness=pre_fresh)
    # The store was REPLACED: re-open read-only and stamp the SUCCESS
    # envelope with the installed store's own freshness, never the stale
    # pre-pull block (issue #72 C16).
    emit_result(args, result, slug=repo, db_path=store_db, identity=False,
                freshness=_snapshot_freshness(store_db, repo))
    return 0


def cmd_export_corpus(args: argparse.Namespace) -> int:
    repo: str | None = None
    db_path: Path | None = None
    try:
        conn, repo, db_path = _open_for_read(args)
    except _ReadFailure as exc:
        return _emit_read_failure(args, exc, repo, db_path)
    if repo is None:
        # Explicit --repo "" skips every corpus guard in _open_for_read; the
        # corpus is defined per repo, so refuse rather than guess a filter.
        if conn is not None:
            conn.close()
        return emit_failure(
            args,
            2,
            "export-corpus requires a resolved repository; --repo '' is not"
            " supported here",
            slug=None,
            db_path=db_path,
            code_key="repo_required",
        )
    include = frozenset(
        item.strip() for item in (args.include or "").split(",") if item.strip()
    )
    unknown = sorted(include - set(export.INCLUDE_CHOICES))
    if unknown:
        conn.close()
        return emit_failure(
            args,
            2,
            f"unknown --include value(s): {', '.join(unknown)}",
            slug=repo,
            db_path=db_path,
            code_key="bad_include",
            hint=f"--include accepts: {', '.join(export.INCLUDE_CHOICES)}",
        )
    out_path = getattr(args, "out", None)
    if out_path == "":
        conn.close()
        return emit_failure(
            args,
            2,
            "--out requires a non-empty path",
            slug=repo,
            db_path=db_path,
            code_key="bad_flags",
            hint="pass --out F with a destination file, or omit --out for stdout",
        )
    ok = False
    try:
        target = None if out_path else sys.stdout.buffer
        export.write_corpus(
            conn,
            repo,
            target,
            out_path,
            include,
            bool(getattr(args, "require_complete", False)),
            str(db_path),
        )
        ok = True
    except export.ExportError as exc:
        return emit_failure(
            args,
            exc.exit_code,
            exc.message,
            slug=repo,
            db_path=db_path,
            code_key=exc.code,
            hint=exc.hint,
        )
    except (OSError, sqlite3.Error) as exc:
        # Storage faults answer with the envelope like every other refusal
        # (AGENTS: reported, not swallowed and not a traceback).
        return emit_failure(
            args,
            1,
            f"export failed: {exc}",
            slug=repo,
            db_path=db_path,
        )
    finally:
        if ok and _format_of(args) == "text":
            # The same stderr trust summary every read prints in text mode
            # (issue #17 contract); machine formats stay silent so piped
            # captures parse. Best-effort (review F1): a finally-block echo
            # must never replace the command's own outcome.
            line = _identity_line(conn, repo, db_path)
            if line:
                _echo_stderr(line)
        try:
            conn.close()
        except sqlite3.Error:
            pass
        if not out_path and ok:
            try:
                sys.stdout.flush()
            except OSError:
                pass
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    repo: str | None = None
    db_path: Path | None = None
    try:
        conn, repo, db_path = _open_for_read(args)
    except _ReadFailure as exc:
        return _emit_read_failure(args, exc, repo, db_path)
    try:
        data = export_graph(conn, repo=repo)
        fresh = _freshness(conn, repo)
        line = _identity_line(conn, repo, db_path)
    finally:
        conn.close()
    emit_result(
        args, data, slug=repo, db_path=db_path, freshness=fresh, identity_line=line
    )
    return 0


def cmd_schema(args: argparse.Namespace) -> int:
    output = getattr(args, "output", None)
    if output:
        return _schema_output_shape(args, output)
    repo: str | None = None
    db_path: Path | None = None
    try:
        conn, repo, db_path = _open_for_read(args)
    except _ReadFailure as exc:
        return _emit_read_failure(args, exc, repo, db_path)
    try:
        try:
            data = describe_schema(conn, args.table)
        except LookupError as exc:
            return emit_failure(
                args,
                1,
                f"no such table: {exc.args[0]}",
                slug=repo,
                db_path=db_path,
                code_key="not_found",
            )
        fresh = _freshness(conn, repo)
        line = _identity_line(conn, repo, db_path)
    finally:
        conn.close()
    emit_result(
        args, data, slug=repo, db_path=db_path, freshness=fresh, identity_line=line
    )
    return 0


def _schema_output_shape(args: argparse.Namespace, command: str) -> int:
    """`schema --output COMMAND` (issue #72 C23 / plan CF-L): print one read
    command's declared result shape — the SAME shape the shape registry in
    mcp_server.py declares for that command's MCP twin (single source of
    truth: tools/list outputSchemas, this command and the SKILL.md shape
    table all read it) — plus, since issues #92/#93 (AC10/AC11), the FULL
    envelope JSON Schema the real success and failure envelopes validate
    against. The shape is static, so no store is opened and no corpus guard
    applies; an unknown or undeclared command name is a bad_request naming
    the commands that do declare shapes (the CLI-only derived commands —
    explain, coupling, eval — are read commands whose shape declarations
    land with #70's registry extension)."""
    # Lazy import: mcp_server imports this module at scope, so the CLI only
    # pulls the registry (and its heavier imports) when --output runs.
    from zaxbygraph.mcp_server import CLI_OUTPUT_SHAPES, _brief_envelope_data_schema

    entry = CLI_OUTPUT_SHAPES.get(command)
    if entry is None:
        known = ", ".join(sorted(CLI_OUTPUT_SHAPES))
        return emit_failure(
            args,
            2,
            f"unknown or undeclared command {command!r}: --output declares the"
            " shape of a read command's result payload",
            slug=getattr(args, "repo", None) or None,
            db_path=getattr(args, "db", None),
            code_key="bad_request",
            hint=f"read commands with declared shapes: {known}",
        )
    schema = _full_envelope_schema(command)
    if command == "brief":
        schema["properties"]["data"] = _brief_envelope_data_schema(
            schema["properties"]["data"]
        )
    emit_result(
        args,
        {
            "command": command,
            "data_keys": list(entry["data_keys"]),
            "data_kind": entry.get("data_kind", "object"),
            "description": entry["description"],
            "mcp_tool": entry.get("mcp_tool"),
            "schema": schema,
        },
        slug=getattr(args, "repo", None) or None,
        db_path=getattr(args, "db", None),
        identity=False,
    )
    return 0


#: Types for the item columns the registry's get_item data schema leaves
#: open (additionalProperties): the full-envelope schema for `item` still
#: describes every declared data key with a real type.
_ITEM_COLUMN_TYPES = {
    "additions": {"type": ["integer", "null"]},
    "api_url": {"type": ["string", "null"]},
    "author_association": {"type": ["string", "null"]},
    "base_ref": {"type": ["string", "null"]},
    "branch_token": {"type": ["string", "null"]},
    "changed_files": {"type": ["integer", "null"]},
    "closed_at": {"type": ["string", "null"]},
    "comment_count": {"type": "integer"},
    "commits": {"type": ["integer", "null"]},
    "deletions": {"type": ["integer", "null"]},
    "dependencies_blocked_by": {"type": ["integer", "null"]},
    "dependencies_blocking": {"type": ["integer", "null"]},
    "dependencies_total_blocked_by": {"type": ["integer", "null"]},
    "dependencies_total_blocking": {"type": ["integer", "null"]},
    "draft": {"type": ["boolean", "integer", "null"]},
    "head_ref": {"type": ["string", "null"]},
    "id": {"type": "integer"},
    "item_type": {"type": ["string", "null"]},
    "labels_text": {"type": ["string", "null"]},
    "locked": {"type": ["boolean", "integer", "null"]},
    "merge_commit": {"type": ["string", "null"]},
    "merged_at": {"type": ["string", "null"]},
    "merged_by": {"type": ["string", "null"]},
    "milestone": {"type": ["string", "null"]},
    "node_id": {"type": ["string", "null"]},
    "paths_text": {"type": ["string", "null"]},
    "reactions_total": {"type": ["integer", "null"]},
    "state_reason": {"type": ["string", "null"]},
    "sub_issues_completed": {"type": ["integer", "null"]},
    "sub_issues_total": {"type": ["integer", "null"]},
}


def _full_envelope_schema(command: str) -> dict:
    """The FULL-envelope JSON Schema for `schema --output COMMAND` (issues
    #92/#93 AC10/AC11): one object describing the whole answer envelope —
    every required envelope key (version included), the error object
    (required string code/message, optional string hint; failure envelopes
    validate against the SAME schema with data:null), and the command's
    data member derived from the shape registry. CLI-specific derivations:
    `open` is the bare row list; `item` is the union object | array | null
    covering the single-number object and the multi-number row list
    (per-row not_found rows included)."""
    import copy

    from zaxbygraph.mcp_server import CLI_OUTPUT_SHAPES, _TOOL_SHAPES

    entry = CLI_OUTPUT_SHAPES[command]
    tool = entry.get("mcp_tool")
    data_schema: dict = {}
    if tool is not None and tool in _TOOL_SHAPES:
        data_schema = copy.deepcopy(_TOOL_SHAPES[tool].get("data") or {})
    declared = data_schema.get("type")
    names = declared if isinstance(declared, list) else ([declared] if declared else [])
    if command == "open":
        # The CLI streams the bare row list the open_items tool wraps under
        # data.items (typed rows: labels/assignees arrays of string,
        # linked_open_prs array of integer).
        row_props: dict = {}
        open_shape = _TOOL_SHAPES["open_items"]
        for field in (
            open_shape["row_fields"]["items"]
            + open_shape["conditional_row_fields"]["items"]
        ):
            if field == "number":
                row_props[field] = {"type": "integer"}
            elif field in ("labels", "assignees"):
                row_props[field] = {"type": "array", "items": {"type": "string"}}
            elif field in ("linked_open_prs", "closes", "closes_keyword"):
                row_props[field] = {"type": "array", "items": {"type": "integer"}}
            elif field == "draft":
                row_props[field] = {"type": ["boolean", "null"]}
            elif field == "latest_reviews":
                row_props[field] = {"type": "array", "items": {
                    "type": "object", "properties": {
                        key: {"type": ["string", "null"]}
                        for key in ("author", "state", "submitted_at")
                    },
                }}
            elif field == "issue_status":
                row_props[field] = copy.deepcopy(
                    _TOOL_SHAPES["get_item"]["data"]["properties"]["issue_status"]
                )
            elif field in ("author", "html_url", "updated_at", "created_at"):
                # PR #98 review P7: genuinely nullable columns (schema.sql
                # leaves them without NOT NULL) — a ghost/legacy row with
                # NULL identity fields must still validate.
                row_props[field] = {"type": ["string", "null"]}
            else:
                # state is NOT NULL in schema.sql; title/kind/repo too.
                row_props[field] = {"type": "string"}
        data_schema = {
            "type": ["array", "null"],
            "items": {"type": "object", "properties": row_props},
        }
    elif command == "item":
        # The union (single-number object | multi-number row list | null):
        # both arms carry the same typed row fields, the additional
        # always-present columns the registry leaves open included.
        obj_props = dict(data_schema.get("properties") or {})
        for key, prop in _ITEM_COLUMN_TYPES.items():
            obj_props.setdefault(key, prop)
        data_schema = {
            "type": ["object", "array", "null"],
            "properties": obj_props,
            "items": {"type": "object", "properties": dict(obj_props)},
        }
    elif "null" not in names:
        data_schema["type"] = [*names, "null"] if names else ["object", "null"]
    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "required": [
            "ok", "db", "repo", "freshness", "data", "truncated", "version",
        ],
        "properties": {
            "ok": {"type": "boolean"},
            "db": {"type": ["string", "null"]},
            "repo": {"type": ["string", "null"]},
            "freshness": {"type": ["object", "null"]},
            "data": data_schema,
            "truncated": {"type": "boolean"},
            "version": {"type": "string"},
            "error": {
                "type": ["object", "null"],
                "required": ["code", "message"],
                "properties": {
                    "code": {"type": "string"},
                    "message": {"type": "string"},
                    "hint": {"type": "string"},
                },
            },
        },
    }


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(
        prog="zaxbygraph",
        description="Local incremental GitHub issue/PR knowledge graph.",
    )
    p.add_argument("--version", action="version", version=f"zaxbygraph {__version__}")
    # Dual placement (issue #72 AC12): --db/--repo/--format are accepted
    # BEFORE the subcommand too. The subparser copies (added in add_common)
    # use default=SUPPRESS so an absent child flag never overwrites the
    # parent-parsed value, while a child-parsed value still lands.
    p.add_argument("--db", help="SQLite path (default: user-level store for the repo)")
    p.add_argument(
        "--format",
        choices=("json", "compact", "jsonl", "text"),
        default=None,
        help="json when stdout is not a TTY, text when it is; jsonl/compact for streams",
    )
    p.add_argument("--repo", help="OWNER/REPO (default: git origin)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(
        sp: argparse.ArgumentParser, *, repo: bool = True, max_age: bool = False
    ) -> None:
        sp.add_argument("--db", default=argparse.SUPPRESS,
                        help="SQLite path (default: user-level store for the repo)")
        sp.add_argument(
            "--format",
            choices=("json", "compact", "jsonl", "text"),
            default=argparse.SUPPRESS,
            help="json when stdout is not a TTY, text when it is; jsonl/compact for streams",
        )
        sp.add_argument(
            "--fields",
            default=None,
            help="Comma-separated keys to project result rows to (e.g. repo,number)",
        )
        sp.add_argument(
            "--projection-diagnostics",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Report projected collections and fields missing from returned rows",
        )
        if repo:
            sp.add_argument("--repo", default=argparse.SUPPRESS,
                            help="OWNER/REPO (default: git origin)")
        if max_age:
            # --max-age D (issue #31 AC5): reads may bound staleness and pay
            # one locked incremental sync for freshness. Off by default —
            # without the flag reads never write (AC12). Deliberately absent
            # from `sql` and the export/doctor writers: the sql escape hatch
            # must never write, and the writers manage their own freshness.
            sp.add_argument(
                "--max-age",
                dest="max_age",
                type=_parse_max_age,
                default=None,
                metavar="D",
                help="Refresh the store first when older than D seconds"
                " (or Ns/Nm/Nh/Nd) via a locked incremental sync; reports"
                " freshness.refreshed; without the flag reads never write",
            )
            sp.add_argument(
                "--wait-timeout",
                type=_parse_wait_timeout,
                default=None,
                metavar="SECONDS",
                help="Bound the lock wait used by --max-age; requires --max-age",
            )

    sp = sub.add_parser("sync", help="Fetch issues/PRs into the local graph")
    add_common(sp)
    sp.add_argument("--force", action="store_true", help="Ignore watermark; full pull")
    sp.add_argument(
        "--numbers",
        default=None,
        metavar="N,M",
        help="Refresh exactly these items; the watermark is untouched",
    )
    sp.add_argument("--include-patches", action="store_true", help="Store pull file patches")
    sp.add_argument(
        "--source",
        choices=("graphql", "rest"),
        default=None,
        help="Fetch source: graphql bulk pages (default) or plain REST"
        " pages. Only an explicitly stated source re-stamps the store's"
        " recorded fetch profile (issue #48)",
    )
    sp.add_argument(
        "--jsonl",
        nargs="?",
        const=True,
        default=False,
        dest="jsonl_raw",
        help="Append JSONL sidecar (optional DIR; default sibling jsonl/)",
    )
    sp.add_argument(
        "--wait",
        action="store_true",
        help="Wait for the sync lock instead of returning joined:true",
    )
    sp.add_argument(
        "--wait-timeout",
        type=_parse_wait_timeout,
        default=None,
        metavar="SECONDS",
        help="Bound the lock wait; requires --wait",
    )
    sp.set_defaults(func=_sync_entry)

    sp = sub.add_parser(
        "status",
        help="Counts, watermark and corpus coverage (no bodies)",
    )
    add_common(sp, max_age=True)
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("changes", help="Read compact evidence change notifications")
    add_common(sp)
    sp.add_argument("--since", default="", help="Opaque cursor; empty starts at the current head")
    sp.add_argument("--limit", type=int, default=100, help="Maximum events per page")
    sp.add_argument("--scan-budget", type=int, default=None, help="Maximum journal rows scanned")
    sp.add_argument("--max-bytes", type=int, default=None, help="Maximum serialized event bytes")
    sp.add_argument("--item", type=int, default=None, help="Filter to one item number")
    sp.add_argument("--open", action="store_true", help="Include events open before or after the change")
    sp.set_defaults(func=cmd_changes)

    sp = sub.add_parser(
        "search",
        help="relevance-ranked FTS search over titles, bodies, labels, comments, review bodies, and PR touched paths",
    )
    add_common(sp, max_age=True)
    sp.add_argument("query")
    sp.add_argument(
        "--intent",
        choices=("all", "report"),
        default="all",
        help="report scopes search to issues and their discussions before counting and ranking",
    )
    sp.add_argument(
        "--match",
        dest="match_policy",
        choices=("default", "literal", "broad"),
        default="default",
        help="default keeps standard search; literal verifies one exact identifier in stored text; broad labels lexical expansion",
    )
    sp.add_argument(
        "--limit",
        type=int,
        default=20,
        help="page size; also the AND-to-OR fallback threshold",
    )
    sp.add_argument(
        "--offset",
        type=_parse_offset,
        default=0,
        metavar="N",
        help="Skip the first N rows of the deduplicated strict-first result"
        " stream (strict hits first, then broadened non-duplicates)",
    )
    sp.add_argument(
        "--no-bots",
        dest="no_bots",
        action="store_true",
        help="Omit bot-authored matches (actors.is_bot=1): bot-authored items,"
        " comments and reviews are filtered out of the match SQL before"
        " ranking, counts and snippets; reports bots_omitted (excluded"
        " bot-authored matches)",
    )
    sp.set_defaults(func=cmd_search)

    sp = sub.add_parser("item", help="One issue/PR with comments, files, edges")
    add_common(sp, max_age=True)
    sp.add_argument(
        "number",
        type=_positional_number,
        nargs="+",
        metavar="NUMBER",
        help="One or more item numbers; a single number answers the item"
        " object, several answer one row per number in order (unstored"
        " numbers answer per-row not_found, issue #72 C22)",
    )
    sp.add_argument(
        "--max-body-chars",
        type=_parse_body_chars,
        default=None,
        metavar="N",
        help="Truncate the item/comment/review bodies to N chars (marks"
        " truncated); 0 is the explicit uncapped override (the default"
        " 20 KiB body bound does not apply), negatives are a usage error",
    )
    sp.add_argument(
        "--max-comments",
        dest="max_comments",
        type=_parse_comment_cap,
        default=None,
        metavar="K",
        help="Cap the comment list to K entries (first, last and maintainer"
        " comments preferred; reports comments_omitted); without the flag the"
        " default bound is 5 comments and 5 reviews (comments_omitted/"
        " reviews_omitted report the cut, and the body is bounded to 20 KiB"
        " with a truncation marker)",
    )
    sp.add_argument(
        "--no-bots",
        dest="no_bots",
        action="store_true",
        help="Omit bot-authored comments and reviews (actors.is_bot=1),"
        " filtered in the query before omission counting; reports"
        " bots_omitted (excluded live rows). Historical views also omit"
        " deleted child text and report deleted_histories_omitted.",
    )
    sp.add_argument(
        "--history",
        action="store_true",
        help="List the item's stored revision pre-images (issue #25)",
    )
    sp.add_argument(
        "--as-of",
        dest="as_of",
        default=None,
        metavar="T",
        help="Reconstruct text and undo later dated closures and merges at T (ISO-8601)",
    )
    sp.set_defaults(func=cmd_item)

    sp = sub.add_parser("related", help="1-hop neighborhood")
    add_common(sp, max_age=True)
    sp.add_argument("number", type=_positional_number)
    sp.add_argument("--depth", type=int, default=1)
    sp.set_defaults(func=cmd_related)

    sp = sub.add_parser("resolve-ref", help="Resolve or list repo-qualified cross-references")
    add_common(sp)
    sp.add_argument("ref", nargs="?", help="Foreign reference [host/]OWNER/REPO#N")
    sp.add_argument("--number", type=_positional_number, default=None,
                    help="Local item number for --list mode")
    sp.add_argument("--list", action="store_true", help="List this item's foreign references")
    sp.add_argument("--limit", type=int, default=50,
                    help="Maximum references to return (hard cap 200)")
    sp.set_defaults(func=cmd_resolve_ref)

    sp = sub.add_parser("churn", help="Files ranked by PR touch count")
    add_common(sp, max_age=True)
    sp.add_argument("--limit", type=int, default=30)
    sp.add_argument(
        "--merged-only",
        dest="merged_only",
        action="store_true",
        help="Count only PRs that actually merged (drop closed-unmerged work)",
    )
    sp.set_defaults(func=cmd_churn)

    sp = sub.add_parser("open", help="Open issues and pull requests")
    add_common(sp, max_age=True)
    sp.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Page size (default: every open item)",
    )
    sp.add_argument(
        "--offset",
        type=int,
        default=0,
        help="Skip the first N rows (applies with or without --limit)",
    )
    sp.add_argument(
        "--kind",
        choices=("issue", "pr"),
        default=None,
        help="Restrict to issues or pull requests",
    )
    sp.add_argument(
        "--label",
        default=None,
        help="Only items carrying this exact label name",
    )
    sp.set_defaults(func=cmd_open)

    sp = sub.add_parser("path", help="Undirected path between two item numbers or file paths")
    add_common(sp, max_age=True)
    sp.add_argument("a")
    sp.add_argument("b")
    sp.set_defaults(func=cmd_path)

    sp = sub.add_parser(
        "similar", help="Related items with per-signal evidence (derived, read-only)"
    )
    add_common(sp, max_age=True)
    sp.add_argument("number", type=_positional_number)
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument(
        "--ls-files",
        action="store_true",
        help="Intersect resolved paths with this checkout's git ls-files",
    )
    sp.add_argument("--config", help="Explicit [derive] weights TOML (highest precedence)")
    sp.set_defaults(func=cmd_similar)

    sp = sub.add_parser(
        "explain", help="Full per-signal breakdown for one pair (derived, read-only)"
    )
    add_common(sp, max_age=True)
    sp.add_argument("a", type=_positional_number)
    sp.add_argument("b", type=_positional_number)
    sp.add_argument("--ls-files", action="store_true")
    sp.add_argument("--config", help="Explicit [derive] weights TOML (highest precedence)")
    sp.set_defaults(func=cmd_explain)

    sp = sub.add_parser(
        "coupling",
        help="Files that change together with PATH (merged PRs, support/confidence/lift)",
    )
    add_common(sp, max_age=True)
    sp.add_argument("path")
    sp.add_argument("--limit", type=int, default=20)
    sp.set_defaults(func=cmd_coupling)

    sp = sub.add_parser(
        "eval",
        help=(
            "Measure derived-tier quality against GitHub-reported and"
            " keyword-derived ground truth"
        ),
    )
    add_common(sp, max_age=True)
    sp.add_argument("mode", choices=["similar", "localize", "bundle", "triage"])
    sp.add_argument("--config", help="Explicit [derive] weights TOML (highest precedence)")
    sp.add_argument("--sample", type=_parse_sample, default=None, metavar="N", help="Hash-rank and replay N triage cases (triage only)")
    sp.add_argument("--pair-replay", action="store_true", help="Compare reference and optimized triage scoring routes")
    sp.set_defaults(func=cmd_eval)

    sp = sub.add_parser(
        "triage",
        help="Rank open issues by demand/leverage/risk/priority (derived, read-only)",
    )
    add_common(sp, max_age=True)
    sp.add_argument("--limit", type=int, default=20, help="Page size (default 20)")
    sp.add_argument("--cursor", default=None, metavar="T:N", help="Page cursor from a previous payload")
    sp.add_argument(
        "--top-k", dest="top_k", type=int, default=None,
        help="Stage-2 fan over the top-K ungated rows (default: [triage] top_k)",
    )
    sp.add_argument(
        "--include-gated", dest="include_gated", action="store_true",
        help="Keep gated rows in the response (ranked: false, gates named)",
    )
    sp.add_argument(
        "--as-of", dest="as_of", default=None, metavar="T",
        help="Answer from the as-of snapshot view at instant T (ISO-8601 Z)",
    )
    sp.add_argument(
        "--explain", action="store_true",
        help="Add the per-feature dumps to every row (the default rows are"
        " slim; the requires-sentences ride the payload-level legend)",
    )
    sp.add_argument("--config", help="Explicit [triage] TOML (highest precedence)")
    sp.set_defaults(func=cmd_triage)

    sp = sub.add_parser(
        "bundle",
        help="Greedy work bundles over the triage pool (derived, read-only)",
    )
    add_common(sp, max_age=True)
    sp.add_argument("--size", default="2-3", metavar="N-M", help="Bundle size range (default 2-3)")
    sp.add_argument("--count", type=int, default=5, help="Maximum bundles (default 5)")
    sp.add_argument(
        "--pool", default=None, metavar="N,M",
        help=(
            "Restrict all bundle members, including relaxed members, to these "
            "issue numbers"
        ),
    )
    sp.add_argument(
        "--exclude", default=None, metavar="N,M",
        help="Remove these numbers from the pool entirely",
    )
    sp.add_argument(
        "--allow-shared-files", dest="allow_shared_files", action="store_true",
        help="Permit bundles to share files across bundles",
    )
    sp.add_argument("--max-files", dest="max_files", type=int, default=None,
                    help="Bundle file-set cap (default: [triage] max_files)")
    sp.add_argument("--budget-tokens", dest="budget_tokens", type=int, default=None,
                    help="Cap the serialized payload at N tokens (chars/4; positive integer)")
    sp.add_argument(
        "--with-briefs", dest="with_briefs", action="store_true",
        help="Enrich every member with its decision fields (labels, dates,"
        " author, URL, body excerpt, gates, files split"
        " existing/not-yet-existing) within the payload budget",
    )
    sp.add_argument(
        "--as-of", dest="as_of", default=None, metavar="T",
        help="Answer from the as-of snapshot view at instant T (ISO-8601 Z)",
    )
    sp.add_argument("--config", help="Explicit [triage] TOML (highest precedence)")
    sp.set_defaults(func=cmd_bundle)

    sp = sub.add_parser(
        "brief",
        help="One issue's work packet: features, body, comments, files, analog (derived, read-only)",
    )
    add_common(sp, max_age=True)
    sp.add_argument("number", type=_positional_number)
    sp.add_argument(
        "--budget-tokens", dest="budget_tokens", type=int, default=4000,
        help="Packet budget in tokens (chars/4; positive integer, default 4000)",
    )
    sp.add_argument(
        "--live", action="store_true",
        help="Also read linked-PR CI state/reviews via gh (never stored; failures degrade)",
    )
    sp.add_argument(
        "--no-bots",
        dest="no_bots",
        action="store_true",
        help="Omit bot-authored content: bot comments are filtered out of the"
        " comment ranking and bot-authored items (linked PRs, the analog)"
        " out of the packet; reports bots_omitted (filtered rows)",
    )
    sp.add_argument("--config", help="Explicit [triage] TOML (highest precedence)")
    sp.add_argument(
        "--view", choices=("full", "decision"), default="full",
        help="Return the full work packet or a compact decision view",
    )
    sp.add_argument(
        "--also", type=_positional_number, action="append", metavar="N",
        help=f"Add an issue to the offline batch (up to {derive.BRIEF_BATCH_MAX} total)",
    )
    sp.set_defaults(func=cmd_brief)

    sp = sub.add_parser(
        "claim",
        help="Post an Agent claim on every named issue (live GitHub write; never the store)",
    )
    add_common(sp, repo=True)
    sp.add_argument(
        "numbers", type=_positional_number, nargs="+", metavar="N",
        help="Issue numbers to claim (posted in ascending order)",
    )
    sp.add_argument(
        "--settle-seconds", dest="settle_seconds", type=float, default=None,
        metavar="S",
        help="Override the post-settle read delay (default: [claims] settle_seconds, 2s)",
    )
    sp.add_argument("--config", help="Explicit [claims] TOML (highest precedence)")
    sp.set_defaults(func=cmd_claim)

    sp = sub.add_parser(
        "release",
        help="Post a claim release for the given session token (live GitHub write)",
    )
    add_common(sp, repo=True)
    sp.add_argument(
        "numbers", type=_positional_number, nargs="+", metavar="N",
        help="Issue numbers whose active claim carries the token",
    )
    sp.add_argument(
        "--token", default=None, metavar="TOK",
        help="The session token whose active claims are released",
    )
    sp.add_argument(
        "--tokenless", action="store_true",
        help="Release the TOKENLESS claim form (never ends a tokened claim)",
    )
    sp.add_argument("--config", help="Explicit [claims] TOML (highest precedence)")
    sp.set_defaults(func=cmd_release)

    sp = sub.add_parser(
        "pr-guard",
        help="List open PRs that close a named issue (run before gh pr create)",
    )
    add_common(sp, repo=True)
    sp.add_argument(
        "numbers", type=_positional_number, nargs="+", metavar="N",
        help="Issue numbers to check for an open closing PR",
    )
    sp.add_argument("--config", help="Explicit [claims] TOML (highest precedence)")
    sp.set_defaults(func=cmd_pr_guard)

    sp = sub.add_parser(
        "claims",
        help="Active and stale work-claim comments (derived from the store; --live reads GitHub)",
    )
    add_common(sp, max_age=True)
    sp.add_argument(
        "--live", action="store_true",
        help="Read the repo-wide comment feed from GitHub at call time"
        " (live: true, derived: false; the store is never written)",
    )
    sp.add_argument(
        "--window-only", action="store_true",
        help="Limit the live comments feed to the active claim window (requires --live)",
    )
    sp.add_argument("--config", help="Explicit [claims] TOML (highest precedence)")
    sp.set_defaults(func=cmd_claims)

    sp = sub.add_parser("sql", help="Read-only SQL (SELECT/WITH/EXPLAIN)")
    add_common(sp)
    sp.add_argument("statement")
    sp.add_argument(
        "--rows",
        choices=("objects", "array"),
        default="objects",
        dest="rows_mode",
        help="Row shape: objects keyed by column (default) or positional arrays",
    )
    sp.add_argument(
        "--limit",
        type=int,
        default=200,
        help="Maximum rows to return (default 200)",
    )
    sp.set_defaults(func=cmd_sql)

    sp = sub.add_parser("schema", help="Table DDL and per-column notes from the live DB")
    add_common(sp, max_age=True)
    sp.add_argument(
        "table",
        nargs="?",
        default=None,
        help="One table name (default: every table)",
    )
    sp.add_argument(
        "--output",
        default=None,
        metavar="COMMAND",
        help="Print one read command's declared result shape"
             " (data keys; the same shape registry the MCP outputSchemas"
             " derive from) instead of the live DDL",
    )
    sp.set_defaults(func=cmd_schema)

    sp = sub.add_parser("export-graph", help="Graphify-shaped {nodes, edges} JSON")
    add_common(sp)
    sp.set_defaults(func=cmd_export)
    sp = sub.add_parser(
        "export-corpus",
        help="Deterministic hash-stamped corpus snapshot (JSONL, zaxbygraph.corpus.v1)",
    )
    add_common(sp)
    sp.add_argument("--out", default=None, metavar="F", help="Write to file F (default: stdout, binary)")
    sp.add_argument(
        "--include",
        default="",
        metavar="ITEMS",
        help="Comma-separated extras: raw,patches,revisions",
    )
    sp.add_argument(
        "--require-complete",
        action="store_true",
        help="Refuse (exit 1) unless the store is complete and error-free",
    )
    sp.set_defaults(func=cmd_export_corpus)

    sp = sub.add_parser(
        "snapshot",
        help="Verified snapshot transport (publish|pull; issue #34)",
    )
    snap_sub = sp.add_subparsers(dest="snapshot_command", required=True)
    sp_pub = snap_sub.add_parser("publish", help="Push a verified store snapshot as one orphan commit")
    add_common(sp_pub)
    sp_pub.add_argument("target", help="Target git repository (path or URL)")
    sp_pub.add_argument("--publisher", default=None, help="Publisher name recorded in the manifest")
    sp_pub.add_argument(
        "--allow-revision-loss", action="store_true",
        help="Allow replacing more remote revisions or an invalid revision count",
    )
    sp_pub.set_defaults(func=cmd_snapshot_publish)
    sp_pull = snap_sub.add_parser("pull", help="Verify and install a snapshot")
    add_common(sp_pull)
    sp_pull.add_argument("source", help="Source git repository (path or URL)")
    sp_pull.add_argument("--force", action="store_true",
                         help="Overwrite a newer local store")
    sp_pull.add_argument("--verify-sample", dest="verify_sample", type=int,
                         default=0, metavar="N",
                         help="Re-fetch N random items from the live source"
                              " and compare their stored fields (title/body/"
                              "state/timestamps/author/labels/pull-marker)"
                              " for drift (issue #34)")
    sp_pull.set_defaults(func=cmd_snapshot_pull)

    sp = sub.add_parser("where", help="Print the resolution chain for this checkout")
    add_common(sp)
    sp.set_defaults(func=cmd_where)

    sp = sub.add_parser("doctor", help="Report (and optionally consolidate) legacy DBs")
    add_common(sp)
    sp.add_argument(
        "--scan",
        action="append",
        default=[],
        metavar="DIR",
        help="Extra directory to scan for history.db files (repeatable)",
    )
    sp.add_argument(
        "--consolidate",
        action="store_true",
        help="Adopt the freshest complete corpus into the store (copies, never deletes)",
    )
    sp.add_argument(
        "--graphify-check",
        action="store_true",
        help="Inspect provenance for an explicitly selected Graphify artifact",
    )
    sp.add_argument(
        "--graphify-path",
        default=None,
        metavar="GRAPH.JSON",
        help="Graphify artifact for --graphify-check",
    )
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser(
        "overlap",
        help="Shared files for each pair of PRs (the collision check)",
    )
    add_common(sp, max_age=True)
    sp.add_argument("numbers", type=_positional_number, nargs="+", metavar="NUMBER")
    sp.set_defaults(func=cmd_overlap)

    sp = sub.add_parser(
        "file-history",
        help="PRs that touched a path, newest first, with the issues they closed",
    )
    add_common(sp, max_age=True)
    sp.add_argument("path")
    sp.add_argument("--limit", type=int, default=30)
    sp.set_defaults(func=cmd_file_history)

    sp = sub.add_parser(
        "what-closed",
        help="Closing PRs and commits for an issue, with edge provenance",
    )
    add_common(sp, max_age=True)
    sp.add_argument("number", type=_positional_number)
    sp.set_defaults(func=cmd_what_closed)

    sp = sub.add_parser(
        "init",
        help="First-use bootstrap: preflight gh (presence + auth), build the"
        " store through the sync path, print the MCP registration line",
    )
    add_common(sp)
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser(
        "skill",
        help="The packaged agent skill: print it, --install a stamped copy,"
        " or --check installed copies for staleness",
    )
    # --repo/--db ride the common surface for envelope-shape uniformity (the
    # skill command reads package data, not a store, so the values are
    # accepted and ignored).
    add_common(sp)
    sp.add_argument(
        "--install",
        default=None,
        metavar="DIR",
        help="Write the stamped skill to DIR/zaxbygraph/SKILL.md"
        " (the only write path)",
    )
    sp.add_argument(
        "--check",
        action="store_true",
        help="Classify installed copies by body hash against the packaged"
        " skill; writes nothing (refresh with --install)",
    )
    sp.add_argument(
        "--dir",
        action="append",
        default=[],
        metavar="DIR",
        help="Skill home to scan under --check (repeatable) instead of the"
        " four documented default homes (~/.claude, ~/.agents, ~/.zcode,"
        " ~/.opencode)",
    )
    sp.set_defaults(func=cmd_skill)

    sp = sub.add_parser(
        "mcp", help="Run the stdio MCP server (typed tools over JSON-RPC 2.0)"
    )
    add_common(sp)
    sp.add_argument(
        "--stale-seconds",
        type=int,
        default=None,
        dest="stale_seconds",
        help=(
            "Freshness age that triggers a background refresh on reads "
            "(default 900; env ZAXBYGRAPH_MCP_STALE_SECONDS)"
        ),
    )
    session = sp.add_mutually_exclusive_group()
    session.add_argument("--warm-read", action="store_true",
                         help="Serve local item, open and search reads for --repo and --db")
    session.add_argument("--close-warm-read", metavar="SESSION",
                         help="Close a local foreground read session")
    sp.set_defaults(func=cmd_mcp)
    return p


def _sync_entry(args: argparse.Namespace) -> int:
    raw = getattr(args, "jsonl_raw", False)
    args.jsonl_flag = bool(raw)
    args.jsonl = None if raw is True or raw is False else str(raw)
    return cmd_sync(args)


class UsageError(Exception):
    """A failed command-line parse (issue #72 AC12): argparse's own message
    plus the nearest valid flag, raised by the parser base instead of
    printing usage, so a machine-format caller gets an envelope."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


def _nearest_flag_hint(message: str, parser: argparse.ArgumentParser) -> str | None:
    """The nearest valid flag for an unknown-flag/invalid-value message
    (difflib over the parser's own option strings); for messages without a
    flag token (missing positional), point at the parser's --help."""
    known: list[str] = []
    own: list[str] = []
    for action in parser._actions:  # noqa: SLF001 - argparse introspection
        own.extend(a for a in action.option_strings if a not in own)
    actions = list(parser._actions)  # noqa: SLF001 - argparse introspection
    for action in parser._actions:  # noqa: SLF001 - argparse introspection
        choices = getattr(action, "choices", None)
        if isinstance(choices, dict):
            # Union the subparsers: "unrecognized arguments" is detected at
            # the top level, after the subparser consumed the rest.
            for sp in choices.values():
                actions.extend(sp._actions)  # noqa: SLF001
    for action in actions:
        known.extend(a for a in action.option_strings if a not in known)
    tokens = re.findall(r"--?[A-Za-z][\w-]*", message)
    # A subparser's prog already carries the full invocation path
    # ("zaxbygraph search"); prefixing the program name again produced the
    # doubled "zaxbygraph zaxbygraph search --help" (08b review nit). The
    # bare top-level prog keeps the "zaxbygraph COMMAND --help" shape.
    help_ref = (
        f"{parser.prog} --help"
        if " " in parser.prog
        else "zaxbygraph COMMAND --help"
    )
    # NOTE: the match pool is the raising parser's own flags UNION every
    # subcommand's: a single best match wins, so `--limt` still finds
    # --limit (frozen C21). A cross-command nearest flag (item --number ->
    # sync's --numbers) is mildly confusing but names a real flag; left as
    # documented behavior (final-critic r1 note).
    unrecognized = message.lstrip().lower().startswith("unrecognized arguments:")
    for token in tokens:
        match = difflib.get_close_matches(token, known, n=1, cutoff=0.55)
        # When the nearest "valid flag" IS the token argparse just rejected,
        # suggesting it (or an arbitrary neighbour once it is excluded) is not
        # a usable hint: point at the command's help instead. This is the
        # issue-#90 case (`sql --max-age` used to answer "did you mean
        # --max-age?"); it also keeps `sql --max-files` from being answered
        # with a nonsense `--ls-files` neighbour. Cross-command hints for a
        # DIFFERENT, valid flag (`item --number` -> `--numbers`, `--limt` ->
        # `--limit`) are unchanged, and every non-unrecognized message shape
        # ("argument --x: invalid value") keeps naming its own flag.
        if match and unrecognized and match[0] == token:
            return f"see `{help_ref}` for this command's arguments"
        if match:
            return f"did you mean {match[0]}? (see `{help_ref}`)"
    return f"see `{help_ref}` for this command's arguments"


class _Parser(argparse.ArgumentParser):
    """Parser base whose error() raises UsageError instead of printing
    usage (issue #72 AC12): main() decides the output channel. Help and
    --version still exit through their own SystemExit(0) paths."""

    def error(self, message: str):  # type: ignore[override]
        raise UsageError(message, _nearest_flag_hint(message, self))


def _usage_envelope_exit(
    exc: UsageError, argv: list[str] | None
) -> int:
    """Answer a usage failure: under a machine format (explicit json/
    compact/jsonl in argv, or stdout not a TTY) a bad_request envelope goes
    to stdout with argparse's message and the nearest-flag hint (exit 2);
    text mode on a TTY keeps the human one-liner on stderr. The db/repo
    identity is best-effort pre-scanned from argv (parsing already failed)."""
    fmt = None
    db = repo = None
    if argv is None:
        # The real entry points (python -m zaxbygraph, the console script)
        # call main() with no list: the pre-scan must read the process argv,
        # or an explicit --format json on a TTY would fall back to text and
        # the usage error would bypass the envelope (final-critic r1 f1).
        argv = sys.argv[1:]
    for i, tok in enumerate(argv):
        name, sep, value = tok.partition("=")
        if name == "--format" and (sep or i + 1 < len(argv)):
            # Keep only a REAL choice: an invalid value (argparse's error,
            # which is what we are reporting) must fall through to the
            # TTY/non-TTY default or a piped caller loses the envelope
            # (final-critic r2 R2-2).
            candidate = value if sep else (argv[i + 1] if i + 1 < len(argv) else None)
            if candidate in ("json", "compact", "jsonl", "text"):
                fmt = candidate
        elif name == "--db" and (sep or i + 1 < len(argv)):
            db = value if sep else (argv[i + 1] if i + 1 < len(argv) else None)
        elif name == "--repo" and (sep or i + 1 < len(argv)):
            repo = value if sep else (argv[i + 1] if i + 1 < len(argv) else None)
    if fmt is None:
        fmt = "json" if not _stdout_is_tty() else "text"
    error = {"code": "bad_request", "message": exc.message}
    if exc.hint:
        error["hint"] = exc.hint
    if fmt in ("json", "compact", "jsonl"):
        env = build_envelope(
            None, conn=None, slug=repo, db_path=db, error=error
        )
        _render_json(env, indent=None)
    else:
        _echo_stderr(f"error: {exc.message}")
    return 2


def _silence_broken_stream(name: str) -> None:
    """Give a broken standard stream a valid destination for shutdown."""
    stream = getattr(sys, name)
    if stream is None:
        return
    try:
        stream.flush()
    except (AttributeError, BrokenPipeError, OSError):
        pass
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return
    if devnull == fd:
        return
    try:
        os.dup2(devnull, fd)
    except (OSError, ValueError):
        pass
    finally:
        os.close(devnull)


def _silence_broken_stderr() -> None:
    """Give the dying process a valid stderr so its shutdown flush is quiet."""
    _silence_broken_stream("stderr")


def _silence_broken_stdout() -> int:
    """Give the dying process a valid stdout so interpreter shutdown does not
    raise unraisable 'Exception ignored in' noise (issue #71, check C24).
    Narrowly scoped: only reached from a broken-stdout shape."""
    _silence_broken_stream("stdout")
    return 0


def _is_broken_stdout_flush(exc: OSError) -> bool:
    """Windows reports the dead pipe at flush time as a plain OSError with
    errno EINVAL (22), not BrokenPipeError; POSIX raises EPIPE. A closed
    descriptor raises EBADF. Only a failure flushing sys.stdout is this shape
    — the guard that consults this predicate wraps the stdout flush alone,
    never the dispatch, so unrelated storage/runtime OSErrors keep propagating."""
    return exc.errno in (errno.EINVAL, errno.EPIPE, errno.EBADF)


def _runtime_catchall(args: argparse.Namespace, exc: Exception) -> int:
    """Issues #92/#93 AC2: an unexpected exception escaping a command is a
    coded `runtime` envelope ("{TypeName}: {message}"), nonzero exit, no
    traceback — using the per-invocation context so a fault AFTER the store
    was opened still reports the store's db/repo identity and the freshness
    captured at open (AC3)."""
    global _STDOUT_DEAD
    error = {
        "code": "runtime",
        "message": f"{type(exc).__name__}: {exc}",
    }
    freshness = _INVOCATION.get("freshness")
    if getattr(args, "_refreshed", False) and freshness is not None:
        # PR #98 review P8: a --max-age refresh that ran keeps its marker
        # in the catch-all exactly as emit_result merges it — the fault
        # happened after a refresh this invocation performed, and hiding
        # that would understate what ran.
        freshness = {**freshness, "refreshed": True}
    env = build_envelope(
        None,
        slug=_INVOCATION.get("repo"),
        db_path=_INVOCATION.get("db"),
        error=error,
        freshness=freshness,
    )
    try:
        _echo_stderr(f"error: {error['message']}")
        fmt = _format_of(args)
        if fmt != "text":
            # Failures answer through the stderr echo in text mode (the
            # emit_result contract); machine formats get the envelope.
            _render_json(env, indent=2 if fmt == "json" else None)
    except BrokenPipeError:
        # Review F1: the echo itself is best-effort now, so this arm only
        # covers a dead STDOUT render — the coded envelope still exits 1.
        _STDOUT_DEAD = True
    return 1


def _quiet_flush_exit(code: int) -> int:
    """The final-stdout-flush guard for main()'s early-return arms
    (final-critic FC-1): the same shutdown-shape handling the dispatch
    path applies. An arm that returns before the dispatch block never
    reaches that block's flush guard, so with a dead stdout the
    interpreter's own exit flush hit the dead pipe as an unraisable
    OSError ('Exception ignored ... [Errno 22]') and the process exited
    120 instead of the arm's code. Here the dead flush is silenced
    (devnull on fd 1) and the arm's OWN code returns."""
    if sys.stdout is None:
        return code
    try:
        sys.stdout.flush()
    except (AttributeError, BrokenPipeError, OSError) as exc:
        if isinstance(exc, (AttributeError, BrokenPipeError)) or _is_broken_stdout_flush(exc):
            _silence_broken_stdout()
            return code
        raise
    return code


def main(argv: list[str] | None = None) -> int:
    global _INVOCATION, _STDOUT_DEAD
    # Pin the streams before argparse runs: its usage/error text is the first
    # user-facing output and can carry non-ASCII from bad arguments.
    _force_utf8_streams()
    _INVOCATION = {}
    _STDOUT_DEAD = False
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code == 0:
            _quiet_flush_exit(0)
        raise
    except UsageError as exc:
        # A failed parse answers the structured envelope under a machine
        # format (issue #72 AC12); text mode on a TTY keeps the human line.
        try:
            code = _usage_envelope_exit(exc, argv)
        except BrokenPipeError:
            # The usage envelope itself can hit the dead pipe (FB-022):
            # quiet, and the usage failure keeps its OWN exit code 2
            # (issues #92/#93 AC1).
            _silence_broken_stdout()
            code = 2
        return _quiet_flush_exit(code)
    if getattr(args, "repo", None):
        try:
            args.repo = validate_slug(args.repo)
        except RepoError as exc:
            # Post-parse validation: still answers with the structured
            # envelope on stdout (argparse's own usage errors stay on stderr).
            try:
                code = emit_failure(args, 2, str(exc))
            except BrokenPipeError:
                _silence_broken_stdout()
                code = 2
            return _quiet_flush_exit(code)
    try:
        # `code` is pre-bound (review F1): a pipe death that escapes the
        # render/echo boundaries before dispatch returns has no code of
        # its own, and the arm below must return what IS known rather
        # than unconditionally 0 — with the boundaries absorbing dead
        # pipes, dispatch normally completes and this stays the quiet
        # success exit.
        code = 0
        try:
            code = int(args.func(args))
        except BrokenPipeError:
            # The reader went away (`| head` exited): the quiet exit.
            # Failures are absorbed at the render AND echo boundaries and
            # keep their own code; this arm is the defense in depth for a
            # pipe death neither boundary saw.
            _silence_broken_stdout()
            return code
        except Exception as exc:  # issues #92/#93 AC2: the coded catch-all
            # FC-1 sweep: this return also skips the dispatch block's flush
            # guard — route it through the same quiet flush so a dead stdout
            # cannot turn the coded runtime exit 1 into the interpreter's
            # unraisable-flush 120.
            return _quiet_flush_exit(_runtime_catchall(args, exc))
        if sys.stdout is None:
            return code
        try:
            sys.stdout.flush()
        except (AttributeError, BrokenPipeError, OSError) as exc:
            # The shutdown-time shape: the output sat buffered past dispatch
            # and the interpreter's exit flush hit the dead pipe (Windows
            # EINVAL). The dispatched command's OWN code survives the dead
            # flush (issues #92/#93 AC1): a failure keeps 1/2/3/4/5/6, a
            # success 0.
            if isinstance(exc, (AttributeError, BrokenPipeError)) or _is_broken_stdout_flush(exc):
                _silence_broken_stdout()
                return code
            raise
    finally:
        _INVOCATION = {}
    return code
