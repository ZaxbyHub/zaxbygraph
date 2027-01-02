"""Verified store snapshot transport (issue #34, Workstream E).

``snapshot publish`` moves a verified snapshot of one repo's corpus as a
single orphan commit (manifest + gzip parts) to a target repository;
``snapshot pull`` verifies and installs one. Everything is verified before
anything is replaced: part shas, the gzip stream, the DB sha, ``quick_check``,
the schema version, the local-watermark rule, and the post-install corpus
digest. The one-writer rule lives in the README; ``gh`` stays the only
credential.

Design notes:
- Every manifest field is derived from ONE staged backup (plan v2 finding 9):
  completeness, watermark, schema version, and the corpus digest are all read
  from the staged file, never from the live store, so a concurrent sync can
  never split them.
- Install happens under the sync lock (sync.acquire_sync_lock) with the
  watermark re-checked under the lock, one atomic os.replace, and stale
  WAL/SHM sidecar cleanup; a dest-open failure refuses cleanly.
- Provenance is written into the STAGED db before install, so provenance and
  corpus land together (finding 5).
- Consolidation (doctor consolidate) DROPS snapshot provenance with disclosure:
  the merged corpus is not the pulled snapshot (plan v2 finding 6).
"""
from __future__ import annotations

import errno
import gzip
import io
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import zlib
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from itertools import chain
from pathlib import Path

from .db import CURRENT_USER_VERSION, _readonly_uri, connect, init_schema
from .gh_route import github_host
from .repo import RepoError
from . import changes
from .export import MIN_EXPORT_VERSION, canonical, iter_corpus_content_lines

#: snapshot manifest format stamp
MANIFEST_FORMAT = "zaxbygraph.snapshot.v1"

#: max gzip part size (bytes): 100 MB per the issue's splitting rule
PART_MAX_BYTES = 100 * 1024 * 1024

#: per-invocation git credential configuration: gh's helper is the only
#: sanctioned bridge from GH_TOKEN (or an interactive gh login) to git, and
#: it is passed with -c so no config file is ever written
_CREDENTIAL_CONFIG = (
    ("credential.helper", ""),
    ("credential.helper", "!gh auth git-credential"),
    ("credential.useHttpPath", "true"),
)

#: hard ceiling on the expanded snapshot bytes a pull will accept. A small
#: published part can expand ~1030x; the pull path applies this while it
#: streams into a staged file rather than allocating the expansion in memory.
PULL_MAX_DB_BYTES = 8 * 1024 * 1024 * 1024

#: bounded working set for pull-side hashing and decompression. This remains
#: deliberately small beside the 8 GiB artifact ceiling: a valid restore must
#: work within the bounded runner's process budget.
PULL_STREAM_CHUNK_BYTES = 1024 * 1024

#: A valid gzip stream can be slightly larger than the source database.  This
#: finite allowance covers DEFLATE framing at the 8 GiB artifact ceiling while
#: refusing a manifest that would consume unbounded temporary disk.
PULL_GZIP_OVERHEAD_BYTES = 8 * 1024 * 1024
PULL_MAX_GZIP_BYTES = PULL_MAX_DB_BYTES + PULL_GZIP_OVERHEAD_BYTES
PULL_MAX_PARTS = 1024
PULL_MAX_MANIFEST_BYTES = 1024 * 1024

#: the published ref (issue #34 AC6 default location)
SNAPSHOT_REF = "refs/zaxbygraph/snapshot"

#: the fallback branch (AC6 fallback when the custom ref is refused)
SNAPSHOT_BRANCH = "zaxbygraph-snapshot"

#: deterministic commit identity: fixed timestamps keep the orphan commit
#: byte-deterministic for identical content (plan v2 finding 8)
_FIXED_DATE = "1970-01-01T00:00:00Z"

#: a SQLite `-wal` file's own header, which every open writes even when the
#: connection makes no change. A sidecar of exactly this size carries no
#: frames and cannot revert anything, so the post-install stale-WAL refusal
#: compares the size against it rather than against zero.
_WAL_HEADER_BYTES = 32

#: git's own wording for "the source was reached and it does not have that
#: ref" (issue #72 C16 / plan CF-H). Everything ELSE a failed fetch can say --
#: no such repository, no network, auth refused, terminal prompts disabled --
#: means the SOURCE could not be reached at all, which is a different failure
#: (and a different exit class) from a reachable source holding no snapshot.
#: Both spellings are matched ("ref" / "reference") because git changed the
#: wording across versions.
_ABSENT_REF_SIGNATURE_RE = re.compile(
    r"couldn'?t find remote ref(erence)?", re.IGNORECASE
)
#: Only git's OWN diagnostic lines carry the signatures (FB-024): remote-
#: controlled sideband text ("remote: ...") must never classify the failure.
_DIAGNOSTIC_LINE_RE = re.compile(r"^(fatal:|error:)", re.IGNORECASE)
#: Per-line bound for the carried message (FB-024): git stderr lines are
#: remote-influenced and must not push an unbounded payload into an envelope.
_ACTIONABLE_LINE_CAP = 200


def _fetch_failure(stderr: bytes, ref: str, source: str) -> SnapshotError | None:
    """Classify one failed ``git fetch`` of a snapshot ref (issue #72 C16).

    An absent-ref signature stays ``snapshot_absent``'s business (the caller
    keeps it as "this ref contributed no candidate" -- returns None); any
    OTHER nonzero exit is a transport/auth failure against the source and
    raises the coded ``source_unreachable`` carrying git's own error text,
    at exit 1 -- the per-attempt class, distinct from the exit-2 guard
    rejections."""
    text = stderr.decode("utf-8", "replace")
    diagnostic_lines = [
        line for line in text.splitlines() if _DIAGNOSTIC_LINE_RE.match(line)
    ]
    if any(_ABSENT_REF_SIGNATURE_RE.search(line) for line in diagnostic_lines):
        return None
    return SnapshotError(
        "source_unreachable",
        f"git could not fetch {ref} from the snapshot source:"
        f" {_actionable_stderr(stderr)}",
        hint="check the source path/URL and credentials (gh auth status),"
             " then re-pull",
        exit_code=1,
    )


class SnapshotError(Exception):
    """Snapshot failure with an envelope-shaped payload.

    ``exit_code`` is the process exit the CLI answers with. It defaults to 2
    (usage or guard rejection: ``README.md`` promises a 2 "will never succeed
    on retry unchanged"), so every existing raise site keeps its current exit
    code.

    A raise passes 1 when what blocked it was a per-attempt condition a retry
    can genuinely clear: a stat or open fault on the destination or store path
    itself (an uninspectable, busy or I/O-faulted destination), or -- issue
    #72 C16 -- ``source_unreachable``, a git transport/auth failure against
    the SNAPSHOT SOURCE (the fetch exited nonzero without the absent-ref
    signature, so the source itself could not be reached, as opposed to a
    reachable source that simply holds no snapshot).

    Everything else keeps the default 2, and that is a POLICY rather than a
    claim about causes or about where a refusal fires. Three reasons it cannot
    be stated any other way: ``dest_open`` can be caused by a busy destination,
    ``dest_sidecar_stale``'s first leg is an uninspectable ``-wal``, and
    ``git_timeout`` fires from the transport before the destination is inspected
    at all -- so neither "the cause was transient" nor "it fired before the
    destination was touched" separates the 1s from the 2s.
    """

    def __init__(self, code: str, message: str, hint: str | None = None,
                 *, exit_code: int = 2):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.exit_code = exit_code


#: Result codes that mean "this is a readable file that is not a usable
#: zaxbygraph store", as opposed to "this file could not be inspected".
#:
#: ``SQLITE_NOTADB`` -- the bytes are not a database. ``SQLITE_CORRUPT`` -- a
#: database whose pages are damaged. ``SQLITE_ERROR`` -- the reachable outcomes
#: for the two fixed SELECT literals below are all permanent and readable: no
#: ``sync_state`` table, no ``repo`` / ``issues_since`` column, an unregistered
#: collation, or a ``sync_state`` VIEW whose body evaluates ``json_extract`` on
#: a truncated document. The whole code is preserved rather than a subset of
#: it, because narrowing it would refuse readable destinations the base
#: ``pull`` replaces (plan-critic R2-1). All three are permanent, readable
#: conditions, so ``pull`` is still the documented recovery path for them
#: (frozen AC3).
#:
#: The comparison is on the PRIMARY code, never the raw ``sqlite_errorcode``:
#: Python exposes SQLite's extended result codes through that attribute, and
#: exact comparison to 1 and 11 does not implement those families. Two real
#: destination schemas reproduce the wrong refusal -- a ``sync_state`` with a
#: ``COLLATE`` column reopened without that collation answers
#: ``SQLITE_ERROR_MISSING_COLLSEQ`` (257), and an FTS5 ``sync_state`` with a
#: dropped shadow table answers ``SQLITE_CORRUPT_VTAB`` (267) -- and both are
#: replaced successfully by the base ``pull``. Masking with ``& 0xFF`` is what
#: makes the classifier read 267 as primary 11 (``SQLITE_CORRUPT``) rather than
#: as an unknown code it would refuse; an exact comparison to 11 would misroute
#: it, and a comparison to 1 would misroute it on any host that reports the
#: extended form.
_NOT_A_STORE_CODES = frozenset({
    getattr(sqlite3, "SQLITE_NOTADB", 26),
    getattr(sqlite3, "SQLITE_CORRUPT", 11),
    getattr(sqlite3, "SQLITE_ERROR", 1),
})


def _primary_code(exc: sqlite3.Error) -> int | None:
    """SQLite's primary result code for ``exc``, or None when unavailable."""
    raw = getattr(exc, "sqlite_errorcode", None)
    return None if raw is None else raw & 0xFF


def _is_not_a_store(exc: sqlite3.Error) -> bool:
    """True when ``exc`` means "a readable file that is not a usable store".

    Every ``SQLITE_ERROR`` outcome is in this set, not only the ones whose
    message names ``sync_state``. Narrowing it to a message match would refuse
    readable destinations whose ``sync_state`` exists but lacks the ``repo``
    or ``issues_since`` column -- a new refusal for a permanent, readable,
    schema-incompatible store, which the base ``pull`` replaces (plan-critic
    R2-1). Preserving the whole code keeps this change behaviour-preserving
    for every ``SQLITE_ERROR`` outcome: whatever the base did, this does too.
    """
    code = _primary_code(exc)
    return code is not None and code in _NOT_A_STORE_CODES


def _dest_uninspectable(db_path: Path) -> SnapshotError:
    """The refusal for a destination whose contents cannot be determined.

    Worded for both callers: `_check_destination_shape` asks whether the
    destination holds other repos, `_local_watermark` asks what its watermark
    is, and neither question is answerable when the file cannot be inspected."""
    return SnapshotError(
        "dest_uninspectable",
        f"the destination store {db_path} could not be inspected, so its"
        " contents cannot be determined",
        hint="close readers of the destination and re-pull, or check the"
             " path's permissions and the underlying storage",
        exit_code=1,
    )


def _reject_unless_not_a_store(exc: sqlite3.Error, db_path: Path) -> None:
    """Raise ``dest_uninspectable`` unless ``exc`` means "not a store".

    The base code answered every ``sqlite3.Error`` from these legs with a bare
    ``return``, which read a busy or I/O-faulted destination as "no local
    corpus" and "no other repos". Those are inspection failures, not absences,
    and they fail open on every interpreter -- so a stat-first fix alone would
    leave them open (frozen AC7).
    """
    if not _is_not_a_store(exc):
        raise _dest_uninspectable(db_path) from exc


def _run_git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    """One git invocation with the environment stripped down so the snapshot
    commit is deterministic and nothing from the ambient repo (hooks,
    autocrlf, signing config) can leak in."""
    env = dict(os.environ)
    env.update({
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_DATE": _FIXED_DATE,
        "GIT_COMMITTER_DATE": _FIXED_DATE,
        # The stderr classifiers match git's English diagnostics; a
        # localized catalog would translate them away and flip the
        # snapshot_absent/source_unreachable exit class per host (FB-024).
        "LC_ALL": "C",
        "LANG": "C",
    })
    # the temp-repo plumbing must not inherit an ambient checkout context
    # or an ambient identity (which would override the -c identity below
    # and make the orphan commit non-deterministic)
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
              "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE",
              "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
              "GIT_COMMITTER_DATE"):
        env.pop(k, None)
    env.update({
        "GIT_AUTHOR_DATE": _FIXED_DATE,
        "GIT_COMMITTER_DATE": _FIXED_DATE,
    })
    # gh is this repo's only credential (AGENTS.md), and the git subprocess
    # runs with the ambient git config neutralized for determinism — so the
    # credential helper is configured PER INVOCATION (never written to any
    # config file). That keeps the documented HTTPS push/fetch working with
    # GH_TOKEN or an interactive gh login, while a host without gh still
    # gets the clean GIT_TERMINAL_PROMPT=0 failure rather than a hang.
    argv = ["git"]
    for key, value in _CREDENTIAL_CONFIG:
        argv += ["-c", f"{key}={value}"]
    argv += args
    try:
        proc = subprocess.run(
            argv, cwd=str(cwd), capture_output=True, env=env,
            timeout=300,
        )
    except FileNotFoundError as exc:
        raise SnapshotError(
            "git_missing",
            f"git executable not found: {exc}",
            hint="snapshot transport drives git as a subprocess; "
                 "git must be on PATH",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise SnapshotError(
            "git_timeout",
            f"git {args[0]} timed out after 300s",
            hint="the snapshot transfer is too slow for the transport"
                 " timeout; retry or publish from a faster link",
        ) from exc
    except OSError as exc:
        raise SnapshotError(
            "git_failed",
            f"git {args[0]} could not run: {exc}",
            hint="check the git installation and the target path",
        ) from exc
    if check and proc.returncode != 0:
        raise SnapshotError(
            "git_failed",
            f"git {args[0]} failed: {_tail(proc.stderr)}",
            hint="snapshot transport drives git as a subprocess; "
                 "git must be on PATH",
        )
    return proc


def _tail(b: bytes) -> str:
    return b.decode("utf-8", "replace").strip().splitlines()[-1] if b.strip() else "(no output)"


#: how many of git's actionable lines a source_unreachable message carries
#: (08b review finding 4): enough to show the diagnostic AND its follow-up
#: line ("fatal: ... / Please make sure you have the correct access
#: rights"), never the whole noisy stream.
_ACTIONABLE_LINE_LIMIT = 3

#: Complete ANSI CSI/OSC sequences (cubic round 2): isprintable() strips the
#: ESC bytes but leaves the printable FRAGMENTS ('[31m', ']0;title') behind,
#: so complete sequences are removed first and the printable filter only
#: mops up anything the grammar does not cover.
_ANSI_CSI_RE = re.compile("\x1b\\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile("\x1b\\][^\x07\x1b]*(?:\x07|\x1b\\\\)")


def _strip_ansi(text: str) -> str:
    """Remove complete ANSI CSI/OSC escape sequences before the
    printable-character filter."""
    return _ANSI_OSC_RE.sub("", _ANSI_CSI_RE.sub("", text))


def _actionable_stderr(stderr: bytes) -> str:
    """The ACTIONABLE lines of git's stderr for the ``source_unreachable``
    message (08b review finding 4): the first lines git prefixed with
    ``fatal:``/``error:`` -- the diagnostics that say WHY the source could
    not be reached -- up to :data:`_ACTIONABLE_LINE_LIMIT`. Git's trailing
    footer can be the exact opposite of the condition ("and the repository
    exists." against a repository that does not), so the LAST line
    (:func:`_tail`) is only the fallback when git printed no actionable
    line at all."""
    lines = stderr.decode("utf-8", "replace").splitlines()
    actionable = [
        line.strip()
        for line in lines
        if line.strip().lower().startswith(("fatal:", "error:"))
    ][:_ACTIONABLE_LINE_LIMIT]
    if actionable:
        # Remote-influenced text: bound each line and strip control
        # characters (ANSI/OSC escapes survive strip()) so the envelope
        # message cannot carry terminal garbage (FB-024).
        cleaned = []
        for line in actionable:
            line = "".join(ch for ch in _strip_ansi(line) if ch.isprintable())[:_ACTIONABLE_LINE_CAP]
            cleaned.append(line)
        return "; ".join(cleaned)
    # The fallback tail is remote-influenced too: the same bound + scrub
    # applies (Stage B ROOT-024 — the actionable branch was capped, the
    # tail was not).
    tail = _tail(stderr)
    tail = "".join(ch for ch in _strip_ansi(tail) if ch.isprintable())[:_ACTIONABLE_LINE_CAP]
    return tail


def _check_completeness(conn: sqlite3.Connection, repo: str) -> None:
    """Refuse incomplete stores (issue #34 AC2). Completeness is derived on
    the staged backup (finding 9): full_sync_pending must be 0, last_error
    must be NULL, and no ordinary listing may have an active recovery floor.

    Reads are canonical (issue #91): every case-variant state row of the
    manifest repo participates, and ANY pending marker or error makes the
    store incomplete (conservative, deterministic)."""
    rows = conn.execute(
        "SELECT * FROM sync_state WHERE lower(repo) = ?",
        (repo.lower(),),
    ).fetchall()
    if not rows:
        raise SnapshotError(
            "repo_not_synced",
            f"no sync_state row for {repo}; run sync first",
            hint="snapshot publish moves a synced corpus",
        )
    pending = max(int(row["full_sync_pending"] or 0) for row in rows)
    errors = [row["last_error"] for row in rows if row["last_error"] is not None]
    floor_active = any(
        "listing_floor_active" in row.keys() and row["listing_floor_active"]
        for row in rows
    )
    if pending or errors or floor_active:
        raise SnapshotError(
            "store_incomplete",
            f"store for {repo} is incomplete (full_sync_pending="
            f"{pending}, listing_floor_active={floor_active}, "
            f"last_error={errors[0] if errors else None!r})",
            hint="snapshot publish refuses incomplete stores (issue #34 AC2)",
        )


def _parts_from_backup(staged: Path, tmp: Path) -> tuple[list[dict], Path, int, str, str]:
    """Stream a deterministic gzip file and calculate its part digests."""
    gzip_path = tmp / "snapshot.gz"
    db_digest = hashlib.sha256()
    gzip_digest = hashlib.sha256()
    db_size = 0

    class BoundedGzipOutput:
        def __init__(self, output):
            self.output = output
            self.size = 0

        def write(self, data):
            if self.size + len(data) > PULL_MAX_GZIP_BYTES:
                raise SnapshotError("snapshot_too_large", "snapshot gzip exceeds pull transport limit")
            written = self.output.write(data)
            gzip_digest.update(data[:written])
            self.size += written
            return written

        def tell(self):
            return self.size

        def flush(self):
            self.output.flush()

    with staged.open("rb") as source, gzip_path.open("wb") as compressed:
        bounded = BoundedGzipOutput(compressed)
        with gzip.GzipFile(filename="", fileobj=bounded, mode="wb", mtime=0) as gz:
            while chunk := source.read(PULL_STREAM_CHUNK_BYTES):
                db_size += len(chunk)
                if db_size > PULL_MAX_DB_BYTES:
                    raise SnapshotError("snapshot_too_large", "snapshot exceeds pull transport limit")
                db_digest.update(chunk)
                gz.write(chunk)

    parts = []
    with gzip_path.open("rb") as compressed:
        while True:
            digest = hashlib.sha256()
            part_size = 0
            while part_size < PART_MAX_BYTES:
                chunk = compressed.read(min(PULL_STREAM_CHUNK_BYTES, PART_MAX_BYTES - part_size))
                if not chunk:
                    break
                digest.update(chunk)
                part_size += len(chunk)
            if not part_size:
                break
            if len(parts) >= PULL_MAX_PARTS:
                raise SnapshotError("snapshot_too_large", "snapshot exceeds pull transport part limit")
            parts.append({
                "name": f"snapshot-{len(parts):04d}.gz",
                "sha256": digest.hexdigest(),
                "bytes": part_size,
            })
    return parts, gzip_path, db_size, db_digest.hexdigest(), gzip_digest.hexdigest()


#: Every table `schema.sql` declares a `repo` column on (issue #91). The
#: snapshot transport replaces/transfers the WHOLE file, so ownership is
#: every repo a PRESENT table can carry — not `sync_state` alone (a child
#: row without its state row is still destroyed by a pull and disclosed by a
#: publish). A guardrail test derives this set from an initialized database
#: and fails when a new repo-bearing table appears.
_REPO_BEARING_TABLES = (
    "items", "labels", "assignees", "issue_field_values", "comments",
    "reviews", "pr_files", "releases", "edges", "fetch_log", "sync_state",
    "revisions", "item_path_refs", "item_signatures", "item_events",
    "pr_commits", "sync_pending", "sync_attempt_items",
)


def _repo_owners(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """Every repo a PRESENT repo-bearing table carries (issue #91).

    Returns ``lower(repo) -> stored spellings``. Absent tables are tolerated
    (older schemas); a present table that errors propagates to the caller
    (pull fails closed via `_dest_uninspectable`, publish via
    `store_uninspectable`). A repo value that is not a non-empty string is an
    inspection failure, never a value to skip: the guard's oracle must not
    silently ignore a row it cannot attribute.

    Table names come from the module constant above, never from input, so the
    f-string identifier interpolation cannot be injected.
    """
    present = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    owners: dict[str, set[str]] = {}
    for table in _REPO_BEARING_TABLES:
        if table not in present:
            continue
        # sync_state is read WITHOUT DISTINCT: the documented replaceable
        # layouts include a sync_state carrying an unregistered collation,
        # which a bare column read tolerates (the base's identity probe did)
        # while a DISTINCT comparison raises. Every other table keeps
        # DISTINCT — a fault there is a real inspection failure.
        sql = (
            f"SELECT repo FROM {table}"
            if table == "sync_state"
            else f"SELECT DISTINCT repo FROM {table}"
        )
        for (repo,) in conn.execute(sql):
            if not isinstance(repo, str) or not repo:
                raise ValueError(
                    f"{table}.repo carries a non-string or empty value"
                )
            owners.setdefault(repo.lower(), set()).add(repo)
    return owners


def _digest_repo_spellings(
    conn: sqlite3.Connection, repo: str
) -> list[str]:
    """The stored spellings a canonical repo's digest must cover.

    Case-variant ownership is exactly what issue #91 unifies, so the digest
    must derive its spellings from the SAME oracle the ownership guard uses
    (`_repo_owners`, every present repo-bearing table), not from sync_state
    alone: an `ACME/x` item beside an `acme/x` state row is a row publish
    accepts, and a digest that skipped it would certify a corpus it never
    read (review finding G3). A single-spelling store answers exactly the
    old spelling, so its digest bytes are unchanged.

    An inspection failure PROPAGATES — a fallback to the bare manifest
    spelling would digest an empty projection and let publish and the
    post-install check silently agree on a corpus neither read.
    """
    try:
        owners = _repo_owners(conn)
    except (sqlite3.Error, ValueError) as exc:
        raise SnapshotError(
            "store_uninspectable",
            f"cannot read the store's repo ownership for the corpus digest: {exc}",
            hint="repair or re-create the store; the transport cannot"
                 " certify the corpus it would publish",
        ) from exc
    spellings = sorted(owners.get(repo.lower(), set()))
    if not spellings:
        raise SnapshotError(
            "repo_not_synced",
            f"no stored rows for repo {repo!r}; the corpus digest has"
            " nothing to certify",
            hint="run sync first",
        )
    return spellings


def _corpus_digest(staged: Path, repo: str) -> str:
    """The #28 canonical export digest, computed over the staged db through
    the same content-line stream the export-corpus command writes.

    Delegates to `_corpus_digest_conn` so the publish side and the
    post-install check compute the SAME projection: every stored spelling of
    the canonical repo, in sorted order (issue #91). A single-spelling store
    keeps the old byte stream exactly.
    """
    conn = connect(staged)
    conn.row_factory = sqlite3.Row
    try:
        return _corpus_digest_conn(conn, repo)
    finally:
        conn.close()
def _staged_backup(conn: sqlite3.Connection, staged: Path) -> None:
    """Connection.backup() into staged, then vacuum (finding 9: every
    manifest field is read from this staged file, never the live store)."""
    with sqlite3.connect(str(staged)) as dst:
        conn.backup(dst)
    c2 = sqlite3.connect(str(staged))
    try:
        # The journal is store-local identity, not transportable corpus.
        # Drop it only in the private backup before hashing or compression.
        c2.execute("PRAGMA foreign_keys = OFF")
        c2.execute("BEGIN IMMEDIATE")
        try:
            c2.execute("DELETE FROM meta WHERE key LIKE 'sidecar_%'")
            c2.execute("DROP TABLE IF EXISTS change_events")
            c2.execute("DROP TABLE IF EXISTS change_repos")
            c2.commit()
        except BaseException:
            c2.rollback()
            raise
        c2.execute("VACUUM")
    finally:
        c2.close()


def publish(db_path: Path, target: str, publisher: str,
            expected_repo: str | None = None, *,
            allow_revision_loss: bool = False) -> dict:
    """snapshot publish (issue #34 AC1-AC2): verified orphan-commit
    transport under the sync lock; every manifest field derives from one
    staged backup."""
    db_path = Path(db_path).resolve()
    publisher = (publisher or "").strip() or "unknown"
    from .sync import acquire_sync_lock

    # A store that does not exist (or is not a file) must refuse BEFORE
    # anything creates it: connect() would otherwise leave a schema-less
    # file at the canonical path that resolve_db prefers over the real
    # store, turning later reads into store_unreadable.
    if not db_path.is_file():
        raise SnapshotError(
            "no_corpus",
            f"no store at {db_path}; run sync first",
            hint="snapshot publish moves a synced corpus",
        )
    lock = acquire_sync_lock(db_path, wait=True)
    tmp: Path | None = None
    try:
        conn = connect(db_path)
        try:
            states = [
                row[0] for row in conn.execute("SELECT repo FROM sync_state")
            ]
            if not states:
                raise SnapshotError(
                    "repo_not_synced",
                    "no sync_state rows; run sync first",
                    hint="snapshot publish moves a synced corpus",
                )
            canonical = {
                state.lower() for state in states
                if isinstance(state, str) and state
            }
            if not canonical:
                raise SnapshotError(
                    "store_uninspectable",
                    "sync_state carries no usable repo identity",
                    hint="repair or re-create the store; the transport"
                         " cannot certify which repo it holds",
                )
            if len(canonical) != 1:
                raise SnapshotError(
                    "multi_repo_store",
                    "snapshot publish needs a single-repo store (found"
                    f" {', '.join(sorted(canonical))})",
                    hint="publish from a store holding exactly one repo",
                )
            # Issue #91: ownership is every present repo-bearing table, not
            # sync_state alone — the artifact carries them all.
            try:
                owners = _repo_owners(conn)
            except (sqlite3.Error, ValueError) as exc:
                raise SnapshotError(
                    "store_uninspectable",
                    f"cannot read the store's repo ownership: {exc}",
                    hint="repair or re-create the store; the transport"
                         " cannot certify which repos it holds",
                ) from exc
            repo = next(iter(canonical))
            foreign = sorted(
                spelling
                for key, spellings in owners.items()
                if key != repo
                for spelling in spellings
            )
            if foreign:
                raise SnapshotError(
                    "multi_repo_store",
                    f"store also holds {', '.join(foreign)}; publishing it"
                    " under a single-repo manifest would transfer them",
                    hint="publish from a store holding exactly one repo",
                )
            if expected_repo is not None and repo != expected_repo.lower():
                # the manifest is written from the store's canonical repo; an
                # envelope labelled with a different --repo would report a
                # corpus this store does not hold (cubic second-round
                # finding); the comparison is canonical (issue #91 AC5)
                raise SnapshotError(
                    "repo_mismatch",
                    f"store holds {repo!r} but the requested repo is"
                    f" {expected_repo!r}",
                    hint="publish from the matching repo's store, or pass"
                         " --repo for the store's repo",
                )
            tmp = Path(tempfile.mkdtemp(prefix="zaxbygraph-publish-"))
            staged = tmp / "staged.db"
            _staged_backup(conn, staged)
            uv = int(conn.execute("PRAGMA user_version").fetchone()[0])
        finally:
            conn.close()
        if uv < MIN_EXPORT_VERSION:
            # the corpus digest needs the v10 tables; refuse with the
            # same coded floor export-corpus already applies
            raise SnapshotError(
                "store_too_old",
                f"store schema v{uv} is below the export floor"
                f" (v{MIN_EXPORT_VERSION}); re-run sync once against this"
                " database to migrate",
                hint="snapshot transport needs a v10+ store",
            )
        return _publish_staged(
            staged, tmp, target, publisher, repo, db_path,
            allow_revision_loss=allow_revision_loss,
        )
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
        lock.release_owned()


def _publish_staged(staged: Path, tmp: Path, target: str,
                    publisher: str, repo: str, db_path: Path, *,
                    allow_revision_loss: bool = False) -> dict:
    """Manifest assembly + push; every field derives from the staged file."""
    sc = sqlite3.connect(str(staged))
    sc.row_factory = sqlite3.Row
    try:
        _check_completeness(sc, repo)
        uv = int(sc.execute("PRAGMA user_version").fetchone()[0])
        revision_count = (
            sc.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]
            if _has_revisions(sc) else 0
        )
        watermark = sc.execute(
            "SELECT MIN(issues_since) FROM sync_state WHERE lower(repo) = ?",
            (repo.lower(),)
        ).fetchone()[0]
        # MIN, canonical (issue #91): every case-variant state row of the
        # manifest repo participates, and the earliest non-NULL watermark is
        # the conservative one for a puller's continuation (it re-fetches
        # more, never less). A store with only NULL watermarks has none.
        # The same guard `pull` applies at the manifest boundary, applied here
        # at the producing end. A store for a repository with zero issues and
        # PRs carries a NULL watermark; publishing it produces a snapshot that
        # every pull refuses, so the transport would advertise a snapshot it
        # can never deliver (issue #55 AC6).
        #
        # The code is `no_watermark`, distinct from both `bad_manifest` (which
        # callers read as a malformed RECEIVED manifest on the pull side) and
        # `repo_not_synced` (which the publish path already raises for "no
        # sync_state rows" and `_check_completeness` raises for "no row for
        # this repo"). One code spanning three conditions with two different
        # remedies sends a consumer keyed on error.code to the wrong fix: an
        # empty repository is already synced, so "run sync first" can never
        # clear it. The hint names the real precondition instead.
        if not isinstance(watermark, str) or not watermark:
            raise SnapshotError(
                "no_watermark",
                "store watermark is empty; publish needs a store that has"
                " ingested at least one item for this repository",
                hint="a repository with no issues or pull requests has no"
                     " watermark to publish; sync a repository that has items",
            )
    finally:
        sc.close()
    if staged.stat().st_size > PULL_MAX_DB_BYTES:
        raise SnapshotError(
            "snapshot_too_large",
            "snapshot exceeds this build's pull transport limits",
            hint="reduce the store before publishing a portable snapshot",
        )
    corpus_sha256 = _corpus_digest(staged, repo)
    parts, gzip_path, db_size, db_sha256, gz_sha256 = _parts_from_backup(staged, tmp)
    if (db_size > PULL_MAX_DB_BYTES or gzip_path.stat().st_size > PULL_MAX_GZIP_BYTES
            or len(parts) > PULL_MAX_PARTS):
        raise SnapshotError(
            "snapshot_too_large",
            "snapshot exceeds this build's pull transport limits",
            hint="reduce the store before publishing a portable snapshot",
        )
    manifest = {
        "format": MANIFEST_FORMAT,
        "user_version": uv,
        "repo": repo,
        "host": _host_of(db_path),
        "watermark": watermark,
        "revision_count": revision_count,
        "corpus_sha256": corpus_sha256,
        "gz_sha256": gz_sha256,
        "db_sha256": db_sha256,
        "db_bytes": db_size,
        "parts": parts,
        "publisher": publisher,
    }
    # The receiver must never be handed a manifest it is configured to refuse.
    # Measure the same serialized JSON bytes used by the publisher.
    if len(json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")) > PULL_MAX_MANIFEST_BYTES:
        raise SnapshotError("snapshot_too_large", "snapshot manifest exceeds pull intake limit",
                            hint="reduce snapshot metadata before publishing")
    commit, ref, warnings = _git_publish(
        tmp, target, publisher, parts, manifest, gzip_path,
        allow_revision_loss=allow_revision_loss,
    )
    result = {"manifest": manifest, "commit": commit, "pushed_ref": ref}
    if warnings:
        result["warnings"] = warnings
    return result


def _host_of(db_path: Path) -> str:
    """The store's origin host: the capability-probe meta key carries it
    (the segment between the prefix and the next colon); the slug-keyed
    store path (<root>/<host>/<owner>/<repo>/) is the fallback; a bare
    --db path outside that layout derives 'unknown'."""
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT key FROM meta WHERE key LIKE 'capability_probe:%'"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        row = None
    if row:
        parts = row[0].split(":")
        if len(parts) >= 2 and parts[1]:
            return parts[1]
    try:
        host_dir = Path(db_path).resolve().parent.parent.parent
        if "." in host_dir.name and host_dir.name not in ("", ".", ".."):
            return host_dir.name
    except OSError:
        pass
    return "unknown"


def _git_publish(tmp: Path, target: str, publisher: str,
                 parts: list[dict], manifest: dict, gzip_path: Path, *,
                 allow_revision_loss: bool) -> tuple[str, str, list[str]]:
    """Publish one orphan commit, protecting the observed destination ref."""
    wd = tmp / "work"
    wd.mkdir()
    _run_git(["init", "-b", "main"], wd)
    (wd / "manifest.json").write_bytes(
        json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8"))
    with gzip_path.open("rb") as compressed:
        for part in parts:
            remaining = part["bytes"]
            with (wd / part["name"]).open("wb") as output:
                while remaining:
                    chunk = compressed.read(min(PULL_STREAM_CHUNK_BYTES, remaining))
                    if not chunk:
                        raise SnapshotError("snapshot_corrupt", "staged gzip ended during part creation")
                    output.write(chunk)
                    remaining -= len(chunk)
    _run_git(["add", "-A"], wd)
    tree = _run_git(["write-tree"], wd).stdout.decode().strip()
    ident = ["-c", "user.name=" + publisher,
             "-c", "user.email=publisher@snapshot.invalid"]
    commit = _run_git([*ident, "commit-tree", tree, "-m", "zaxbygraph snapshot"], wd).stdout.decode().strip()
    candidates = _snapshot_candidates(wd, target, publishing=True)
    selected = _newest_ref(candidates) if candidates else None
    counts = {}
    warnings = []
    for name, (_, _, payload) in candidates.items():
        prior = _decode_manifest(payload)
        counts[name] = _prior_revision_count(prior, allow_revision_loss=allow_revision_loss)
        if "revision_count" not in prior:
            warnings.append(f"{name} has no revision_count. History loss cannot be ruled out.")
        elif counts[name] is None:
            warnings.append(f"{name} has an invalid revision_count. History loss cannot be ruled out.")

    for ref in (SNAPSHOT_REF, "refs/heads/" + SNAPSHOT_BRANCH):
        # Guard the ref a reader would select as well as the one being
        # overwritten. They can differ after a namespace refusal.
        if not allow_revision_loss:
            for name in (selected, ref):
                count = counts.get(name)
                if count is not None and count > manifest["revision_count"]:
                    raise SnapshotError(
                        "revision_loss",
                        f"{name} has {count} revisions, the local snapshot has"
                        f" {manifest['revision_count']}",
                        hint="restore the previous snapshot first or explicitly"
                             " accept the loss with --allow-revision-loss",
                    )
        expected = candidates[ref][1] if ref in candidates else ""
        # An empty expectation protects creation, too.
        push = _run_git(
            ["push", "--porcelain", f"--force-with-lease={ref}:{expected}",
             target, commit + ":" + ref], wd, check=False,
        )
        if push.returncode == 0:
            return commit, ref, warnings
        if not _can_try_branch(wd, target, commit, ref, expected, push.stdout):
            break
    raise SnapshotError(
        "push_refused", f"target refused the snapshot at {ref}",
        hint=_tail(push.stderr),
    )


def _prior_manifest_error(ref: str) -> SnapshotError:
    return SnapshotError(
        "bad_manifest", f"cannot inspect the prior snapshot manifest at {ref}",
        hint="preserve the prior evidence, then repair or remove the unusable ref",
    )


def _prior_revision_count(manifest: dict, *, allow_revision_loss: bool) -> int | None:
    if "revision_count" not in manifest:
        return None
    count = manifest["revision_count"]
    if type(count) is int and count >= 0:
        return count
    if allow_revision_loss:
        return None
    raise SnapshotError(
        "bad_manifest", "snapshot revision_count must be a non-negative integer",
        hint="republish from a verified store",
    )


def _push_status(output: bytes, ref: str) -> tuple[bytes, bytes]:
    """Read only Git's porcelain status for the requested destination."""
    for line in output.splitlines():
        fields = line.split(b"\t", 2)
        if len(fields) == 3 and fields[1].partition(b":")[2] == ref.encode("ascii"):
            return fields[0], fields[2]
    return b"", b""


def _can_try_branch(wd: Path, target: str, commit: str, ref: str,
                    expected: str, output: bytes) -> bool:
    """Do not mask a writer race as a custom-namespace refusal."""
    flag, reason = _push_status(output, ref)
    if flag != b"!":
        return False
    # A move can happen before the advertisement or during receive-pack.
    # Check both, including deletion and concurrent creation.
    fetch = _run_git(["fetch", target, ref], wd, check=False)
    if fetch.returncode:
        failure = _fetch_failure(fetch.stderr, ref, target)
        if failure is not None:
            raise failure
        actual = ""
    else:
        actual = _run_git(["rev-parse", "FETCH_HEAD"], wd).stdout.decode().strip()
    if actual == expected:
        if not reason.startswith(b"[rejected] (stale info)"):
            return ref == SNAPSHOT_REF and reason.startswith(b"[remote rejected]")
        if ref == SNAPSHOT_REF and expected:
            # receive.hideRefs may hide an existing ref from push while
            # fetch still sees it. An empty lease must then predict creation.
            probe = _run_git(
                ["push", "--dry-run", "--porcelain", f"--force-with-lease={ref}:",
                 target, commit + ":" + ref], wd, check=False,
            )
            if probe.returncode == 0 and _push_status(probe.stdout, ref)[0] == b"*":
                return True
    raise SnapshotError(
        "snapshot_changed", f"the remote snapshot at {ref} changed during publication",
        hint="pull the current snapshot before publishing again",
    )


def _has_revisions(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'revisions'"
    ).fetchone() is not None


def _revision_keys(conn: sqlite3.Connection):
    """Stream typed payload identities, ignoring only the local surrogate id."""
    if not _has_revisions(conn):
        return  # a database from before history tracking
    for row in conn.execute(
        "SELECT repo, number, entity, entity_id, kind, origin, content,"
        " valid_from, valid_to FROM revisions"
    ):
        # SQLite returns built-in scalar types. Tuple repr distinguishes NULL
        # from the strings 'None' and '', quotes text, and also handles BLOBs.
        yield hashlib.sha256(repr(tuple(row)).encode("utf-8")).digest()


def _local_revision_keys(destination: Path):
    """Keep local inspection errors distinct from temporary storage failures."""
    try:
        with closing(_open_readonly(destination)) as local:
            try:
                if not _has_revisions(local):
                    return
            except sqlite3.Error as exc:
                # Keep the existing recovery for a readable non-store.
                _reject_unless_not_a_store(exc, destination)
                return
            yield from _revision_keys(local)
    except sqlite3.Error as exc:
        raise _dest_uninspectable(destination) from exc


def _revisions_dropped(destination: Path, staged: Path) -> int:
    """Count local versions absent from the incoming store, including repeats."""
    try:
        if not stat.S_ISREG(destination.stat().st_mode):
            return 0
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as exc:
        raise _dest_uninspectable(destination) from exc
    with closing(_local_revision_keys(destination)) as keys:
        first = next(keys, None)
        if first is None:
            return 0
        # Unlike the downloaded snapshot, local history has no transport
        # ceiling. Spill the multiset beside the staging file. Only digests
        # and multiplicities leave the two read-only input connections.
        try:
            with tempfile.TemporaryDirectory(dir=staged.parent) as scratch, closing(
                sqlite3.connect(Path(scratch) / "counts.db")
            ) as counts:
                counts.execute("PRAGMA cache_size = -1024")
                counts.execute(
                    "CREATE TABLE copies (digest BLOB PRIMARY KEY, n INTEGER NOT NULL)"
                    " WITHOUT ROWID"
                )
                counts.executemany(
                    "INSERT INTO copies VALUES (?, 1)"
                    " ON CONFLICT(digest) DO UPDATE SET n = n + 1",
                    ((key,) for key in chain((first,), keys)),
                )
                # Each upsert counts one local version, including duplicates.
                remaining = counts.total_changes
                with closing(_open_readonly(staged)) as incoming:
                    for key in _revision_keys(incoming):
                        remaining -= counts.execute(
                            "UPDATE copies SET n = n - 1 WHERE digest = ? AND n > 0",
                            (key,),
                        ).rowcount
                        if remaining == 0:
                            break
                return remaining
        except (sqlite3.Error, OSError) as exc:
            raise SnapshotError(
                "revision_comparison_failed",
                "could not compare revision histories before installation",
                hint="check available temporary storage before pulling again",
            ) from exc


def pull(db_path: Path, source: str, force: bool = False,
         verify_sample: int = 0, source_factory=None,
         expected_repo: str | None = None,
         expected_host: str | None = None) -> dict:
    """snapshot pull (issue #34 AC3-AC5): verify-then-install. Staged
    verification happens first (part shas, gzip stream, db sha, quick_check,
    schema version); the destination identity is bound to the manifest
    BEFORE the lock is taken; provenance lands in the staged db; the sync
    lock is held for the authoritative re-check and the install; one atomic
    replace replaces the store; post-install the corpus digest is re-verified."""
    db_path = Path(db_path).resolve()
    # the lock file needs its directory; the store FILE itself is never
    # created here (a schema-less file at the canonical path would shadow
    # the real store in resolve_db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    from .sync import acquire_sync_lock

    tmp = Path(tempfile.mkdtemp(prefix="zaxbygraph-pull-"))
    try:
        manifest, gz_path = _fetch_and_verify_parts(tmp, source)
        _bind_destination(manifest, expected_repo, expected_host)
        staged = tmp / "staged.db"
        _verify_staged(staged, gz_path, manifest)

        _check_staged_digest(staged, manifest)

        lock = acquire_sync_lock(db_path, wait=True)
        try:
            local_newer = _local_watermark(db_path, manifest["repo"])
            _check_destination_shape(db_path, manifest, force)
            if (local_newer is not None
                    and local_newer > manifest["watermark"] and not force):
                raise SnapshotError(
                    "local_newer",
                    f"local store is newer ({local_newer}) than the snapshot"
                    f" ({manifest['watermark']}); pass --force to overwrite",
                    hint="pull keeps a newer local store (issue #34 AC4)",
                )
            # Sample verification runs on the STAGED store, BEFORE the
            # replace (cubic second-round finding): a gh/source fault must
            # refuse while the destination is still intact, because the
            # refusal envelope is a promise that nothing was replaced. A
            # drift REPORT is not a fault - the manifest digest already
            # proves store == snapshot, so the install proceeds and the
            # counts ride along in the result.
            sample = None
            if verify_sample > 0:
                # Only the caller's resolved destination may direct live
                # requests. A snapshot's manifest is never route authority.
                try:
                    with github_host(expected_host):
                        sample = _verify_sample(
                            staged, manifest["repo"], verify_sample, source_factory)
                except RepoError as exc:
                    raise SnapshotError("verify_failed", str(exc)) from exc
            dropped = _revisions_dropped(db_path, staged)
            _write_provenance(staged, manifest)
            installed_digest = _reset_staged_change_identity(staged, manifest)
            _install(staged, db_path)
            result = _post_install_check(
                db_path, {**manifest, "corpus_sha256": installed_digest})
            if sample is not None:
                result["verify_sample"] = sample
            result["manifest"] = manifest
            result["revisions_dropped"] = dropped
            if "revision_count" not in manifest:
                result["warnings"] = ["Legacy snapshot has no revision_count."]
            return result
        finally:
            lock.release_owned()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _snapshot_candidates(
    wd: Path, source: str, *, publishing: bool,
) -> dict[str, tuple[str, str, bytes]]:
    """Return watermark, commit and bounded manifest bytes for each ref.

    Pull may use a readable sibling. A writer must account for both refs
    before replacing either one, including a valid but stale primary.
    """
    candidates = {}
    fetch_failures: list[SnapshotError | None] = []
    any_fetch_ok = False
    for ref in (SNAPSHOT_REF, "refs/heads/" + SNAPSHOT_BRANCH):
        f = _run_git(["fetch", source, ref], wd, check=False)
        if f.returncode != 0:
            failure = _fetch_failure(f.stderr, ref, source)
            if publishing and failure is not None:
                raise failure
            fetch_failures.append(failure)
            continue
        any_fetch_ok = True
        commit = _run_git(["rev-parse", "FETCH_HEAD"], wd).stdout.decode().strip()
        manifest_object = commit + ":manifest.json"
        manifest_size = _run_git(["cat-file", "-s", manifest_object], wd,
                                 check=False)
        if manifest_size.returncode != 0:
            if publishing:
                raise _prior_manifest_error(ref)
            continue
        try:
            manifest_bytes = int(manifest_size.stdout.decode("ascii").strip())
        except (UnicodeDecodeError, ValueError):
            manifest_bytes = -1
        if manifest_bytes < 0:
            candidates[ref] = ("", commit, b"")
            continue
        if manifest_bytes > PULL_MAX_MANIFEST_BYTES:
            raise SnapshotError(
                "bad_manifest",
                f"snapshot manifest exceeds the {PULL_MAX_MANIFEST_BYTES}-byte"
                " pull ceiling",
                hint="re-publish with a manifest this build can inspect",
            )
        mbytes = _run_git(["cat-file", "blob", manifest_object], wd,
                          check=False)
        if mbytes.returncode != 0:
            if publishing:
                raise _prior_manifest_error(ref)
            continue
        try:
            cand = json.loads(mbytes.stdout.decode("utf-8"))
        except (ValueError, RecursionError):
            # unparseable: keep the candidate so the downstream decoder
            # produces the coded bad_manifest refusal
            cand = None
        if (isinstance(cand, dict) and isinstance(cand.get("watermark"), str)
                and cand["watermark"]):
            wm = cand["watermark"]
        else:
            # malformed/absent watermark sorts lowest but is still served,
            # so the manifest validation below refuses it with its code
            wm = ""
        candidates[ref] = (wm, commit, mbytes.stdout)
    if not candidates and not publishing:
        # No ref answered. Which failure that IS depends on git's own words
        # (issue #72 C16): every fetch failing with the absent-ref signature
        # is a REACHED source holding no snapshot (snapshot_absent, exit 2);
        # any other nonzero fetch is source_unreachable (exit 1) carrying
        # git's message -- an unreachable source must not masquerade as
        # "nothing published here". source_unreachable only speaks when NO
        # fetch reached the source: a succeeded fetch with an unusable
        # manifest is the reachable-source case (its refusal is the
        # manifest-validation codes below or snapshot_absent).
        if not any_fetch_ok:
            for failure in fetch_failures:
                if failure is not None:
                    raise failure
        raise SnapshotError(
            "snapshot_absent",
            f"source has neither {SNAPSHOT_REF} nor the fallback branch",
            hint="publish first, or point pull at the right repo",
        )
    return candidates


def _newest_ref(candidates: dict[str, tuple[str, str, bytes]]) -> str:
    # Ties prefer the custom namespace, as in the original pull path.
    return max(candidates, key=lambda ref: (candidates[ref][0], ref == SNAPSHOT_REF))


def _decode_manifest(mbytes: bytes) -> dict:
    try:
        manifest = json.loads(mbytes.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise SnapshotError(
            "bad_manifest",
            f"snapshot manifest is not valid JSON: {exc}",
            hint="re-publish and re-pull",
        ) from exc
    if not isinstance(manifest, dict):
        # a remote manifest that decodes to null/scalar/list must refuse as
        # bad_manifest, not raise TypeError on the membership test below
        raise SnapshotError(
            "bad_manifest",
            f"snapshot manifest must be a JSON object, got"
            f" {type(manifest).__name__}",
            hint="re-publish and re-pull",
        )
    missing = [k for k in ("format", "repo", "user_version", "watermark",
                           "db_sha256", "gz_sha256", "corpus_sha256",
                           "parts") if k not in manifest]
    if missing:
        raise SnapshotError(
            "bad_manifest",
            f"snapshot manifest is missing required keys: {missing}",
            hint="re-publish and re-pull",
        )
    if not isinstance(manifest.get("watermark"), str) or not manifest["watermark"]:
        # a null-valued watermark must not bypass AC4's newer-local guard
        raise SnapshotError(
            "bad_manifest",
            "snapshot manifest watermark must be a non-empty string",
            hint="re-publish and re-pull",
        )
    parts = manifest.get("parts")
    shape_bad = (
        not isinstance(parts, list)
        or any(not isinstance(p, dict)
               or not all(k in p for k in ("name", "sha256", "bytes"))
               for p in parts)
    )
    if shape_bad:
        raise SnapshotError(
            "bad_manifest",
            "snapshot manifest parts must be a list of dicts with "
            "name/sha256/bytes",
            hint="re-publish and re-pull",
        )
    if len(parts) > PULL_MAX_PARTS:
        raise SnapshotError(
            "bad_manifest",
            f"snapshot manifest has more than {PULL_MAX_PARTS} parts",
            hint="re-publish and re-pull",
        )
    # v1 manifests published before issue #108 have no db_bytes. Keep them
    # readable, but verify this stronger producer-side declaration whenever it
    # is available.
    declared_db_bytes = manifest.get("db_bytes")
    if declared_db_bytes is not None and (
            not isinstance(declared_db_bytes, int)
            or isinstance(declared_db_bytes, bool)
            or declared_db_bytes < 0
            or declared_db_bytes > PULL_MAX_DB_BYTES):
        raise SnapshotError(
            "bad_manifest",
            f"snapshot manifest db_bytes must be an int from 0 through"
            f" {PULL_MAX_DB_BYTES}",
            hint="re-publish and re-pull",
        )
    declared_gz_bytes = 0
    for part in parts:
        # part names reach a git object path and local paths: require a
        # plain non-empty string without separators or NUL
        name = part["name"]
        if (not isinstance(name, str) or not name
                or "\x00" in name or "/" in name or "\\" in name
                or name in (".", "..")):
            raise SnapshotError(
                "bad_manifest",
                f"snapshot part name {name!r} is not a plain file name",
                hint="re-publish and re-pull",
            )
        if not isinstance(part["bytes"], int) or isinstance(part["bytes"], bool) \
                or part["bytes"] < 0 or part["bytes"] > PART_MAX_BYTES:
            raise SnapshotError(
                "bad_manifest",
                f"snapshot part {name!r} bytes must be an int from 0 through"
                f" {PART_MAX_BYTES}",
                hint="re-publish and re-pull",
            )
        declared_gz_bytes += part["bytes"]
        if declared_gz_bytes > PULL_MAX_GZIP_BYTES:
            raise SnapshotError(
                "snapshot_too_large",
                f"snapshot gzip stream exceeds the {PULL_MAX_GZIP_BYTES}-byte"
                " pull ceiling",
                hint="the snapshot is too large for this build to install",
            )
    if manifest.get("format") != MANIFEST_FORMAT:
        raise SnapshotError(
            "bad_manifest",
            f"manifest format {manifest.get('format')!r} != {MANIFEST_FORMAT!r}",
            hint="not a zaxbygraph snapshot",
        )
    return manifest


def _fetch_and_verify_parts(tmp: Path, source: str) -> tuple[dict, Path]:
    """Fetch the snapshot ref (branch fallback), read the manifest, verify
    every part sha, stream the gzip payload to a temporary file, and return
    (manifest, gzip_path). Refusal = the specific
    verification step's refusal."""
    wd = tmp / "work"
    wd.mkdir()
    _run_git(["init", "-b", "main"], wd)
    candidates = _snapshot_candidates(wd, source, publishing=False)
    _, commit, mbytes = candidates[_newest_ref(candidates)]
    manifest = _decode_manifest(mbytes)
    _prior_revision_count(manifest, allow_revision_loss=False)
    parts = manifest["parts"]
    gz_path = tmp / "snapshot.gz"
    with _staged_writer(gz_path) as gz_out:
        for part in parts:
            size_probe = _run_git(
                ["cat-file", "-s", commit + ":" + part["name"]], wd,
                check=False,
            )
            try:
                object_bytes = int(size_probe.stdout.decode("ascii").strip())
            except (UnicodeDecodeError, ValueError):
                object_bytes = -1
            if size_probe.returncode != 0 or object_bytes != part["bytes"]:
                raise SnapshotError(
                    "part_size_mismatch",
                    f"part {part['name']} is {object_bytes} bytes, manifest says"
                    f" {part['bytes']}",
                    hint="the snapshot content changed or was tampered with",
                )
            blob = _run_git(
                ["cat-file", "blob", commit + ":" + part["name"]], wd
            ).stdout
            if len(blob) != part["bytes"]:
                # the descriptor must match the bytes actually received
                raise SnapshotError(
                    "part_size_mismatch",
                    f"part {part['name']} is {len(blob)} bytes, manifest says"
                    f" {part['bytes']}",
                    hint="the snapshot content changed or was tampered with",
                )
            got = hashlib.sha256(blob).hexdigest()
            if got != part["sha256"]:
                raise SnapshotError(
                    "part_sha_mismatch",
                    f"part {part['name']} sha256 mismatch",
                    hint="the snapshot content changed or was tampered with",
                )
            gz_out.write(blob)
    return manifest, gz_path


def _stream_sha256(path: Path) -> str:
    """Hash a snapshot artifact with the same bounded chunk as its restore."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(PULL_STREAM_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def _staged_writer(staged: Path):
    """Keep local write failures distinct from invalid gzip input."""
    class Writer:
        def __init__(self, output):
            self.output = output

        def write(self, data):
            try:
                return self.output.write(data)
            except OSError as exc:
                raise SnapshotError("stage_write_failed", f"cannot write staged database: {exc}") from exc

    try:
        output = staged.open("wb")
    except OSError as exc:
        raise SnapshotError("stage_write_failed", f"cannot create staged file: {exc}") from exc
    try:
        yield Writer(output)
    finally:
        prior_error = sys.exc_info()[0] is not None
        try:
            output.close()
        except OSError as exc:
            if not prior_error:
                raise SnapshotError("stage_write_failed", f"cannot close staged file: {exc}") from exc


@contextmanager
def _local_gzip_reader(path: Path):
    """Distinguish temporary-file I/O failures from gzip format errors."""
    class Reader:
        def __init__(self, stream):
            self.stream = stream

        def read(self, size=-1):
            try:
                return self.stream.read(size)
            except OSError as exc:
                raise SnapshotError("stage_read_failed", f"cannot read staged gzip: {exc}") from exc

        def __getattr__(self, name):
            return getattr(self.stream, name)

    try:
        stream = path.open("rb")
    except OSError as exc:
        raise SnapshotError("stage_read_failed", f"cannot open staged gzip: {exc}") from exc
    try:
        yield Reader(stream)
    finally:
        prior_error = sys.exc_info()[0] is not None
        try:
            stream.close()
        except OSError as exc:
            if not prior_error:
                raise SnapshotError("stage_read_failed", f"cannot close staged gzip: {exc}") from exc


def _discard_staged(staged: Path) -> None:
    """Best-effort cleanup must never hide the refusal that triggered it."""
    try:
        staged.unlink(missing_ok=True)
    except OSError:
        pass


def _verify_staged(staged: Path, gz_source: bytes | Path, manifest: dict) -> None:
    """gunzip -> db sha -> quick_check -> schema version. The staged file is
    the ONLY thing verified here; the local store is untouched on failure."""
    # ``bytes`` remains accepted for the direct corruption fixtures. Pull
    # itself always supplies a temporary path, so no production restore keeps
    # the aggregate compressed payload in memory.
    if isinstance(gz_source, bytes):
        gz_sha = hashlib.sha256(gz_source).hexdigest()
    else:
        try:
            gz_sha = _stream_sha256(gz_source)
        except OSError as exc:
            raise SnapshotError("stage_read_failed", f"cannot hash staged gzip: {exc}") from exc
    if manifest.get("gz_sha256") and gz_sha != manifest["gz_sha256"]:
        raise SnapshotError("gz_sha_mismatch", "gzip stream sha mismatch",
                            hint="re-publish or re-pull")

    source = (io.BytesIO(gz_source) if isinstance(gz_source, bytes)
              else _local_gzip_reader(gz_source))
    stage_started = False
    try:
        # A gzip member is streamed directly into the staged DB. The extra
        # byte in each read makes an over-ceiling stream observable without
        # allocating more than one bounded chunk. Hash only the bytes written:
        # the db digest therefore proves the exact staged artifact.
        with source as gz_input, gzip.GzipFile(fileobj=gz_input) as gunzip, \
                _staged_writer(staged) as db_out:
            stage_started = True
            db_digest = hashlib.sha256()
            db_bytes = 0
            while True:
                remaining = PULL_MAX_DB_BYTES - db_bytes
                chunk = gunzip.read(min(PULL_STREAM_CHUNK_BYTES, remaining + 1))
                if not chunk:
                    break
                db_bytes += len(chunk)
                if db_bytes > PULL_MAX_DB_BYTES:
                    raise SnapshotError(
                        "snapshot_too_large",
                        f"snapshot expands beyond the {PULL_MAX_DB_BYTES}-byte"
                        " pull ceiling",
                        hint="the snapshot is too large for this build to install",
                    )
                db_digest.update(chunk)
                db_out.write(chunk)
    except SnapshotError:
        if stage_started:
            _discard_staged(staged)
        raise
    except (OSError, EOFError, zlib.error, MemoryError) as exc:
        # zlib.error is the corrupt-DEFLATE-stream case: the gzip header, the
        # CRC32 trailer and the ISIZE trailer are all intact, so gzip raises
        # zlib.error rather than OSError/EOFError and the tuple below it used
        # to let it escape as a traceback (issue #55 AC5). It derives from
        # Exception, not OSError, so it has to be named explicitly.
        #
        # MemoryError is the resource-exhaustion sibling: the read is bounded
        # at ceiling+1 bytes, but on a machine with less than that free the
        # allocation can still fail, and MemoryError is not an OSError. The
        # AGENTS.md contract is that a storage fault is a result object, never
        # a traceback (PR #57 swarm review, reliability-performance lane).
        if isinstance(exc, MemoryError):
            if stage_started:
                _discard_staged(staged)
            raise SnapshotError(
                "snapshot_too_large",
                "snapshot could not be decompressed within available memory",
                hint="the snapshot expands beyond what this machine can hold",
            ) from exc
        if stage_started:
            _discard_staged(staged)
        raise SnapshotError(
            "gz_bad",
            f"snapshot payload is not a readable gzip stream: {exc}",
            hint="the snapshot content is corrupt or tampered with",
        ) from exc
    if db_digest.hexdigest() != manifest["db_sha256"]:
        raise SnapshotError("db_sha_mismatch", "db sha mismatch",
                            hint="re-publish or re-pull")
    expected_db_bytes = manifest.get("db_bytes")
    if expected_db_bytes is not None and db_bytes != expected_db_bytes:
        _discard_staged(staged)
        raise SnapshotError("db_size_mismatch", "db size mismatch",
                            hint="re-publish or re-pull")
    sc = sqlite3.connect(str(staged))
    try:
        try:
            (check,) = sc.execute("PRAGMA quick_check").fetchone()
            uv = int(sc.execute("PRAGMA user_version").fetchone()[0])
        except sqlite3.DatabaseError as exc:
            raise SnapshotError(
                "quick_check_failed",
                f"staged db is not a readable sqlite database: {exc}",
                hint="the snapshot content is corrupt or tampered with",
            ) from exc
        if check != "ok":
            raise SnapshotError("quick_check_failed", f"quick_check: {check}",
                                hint="the staged db is corrupt")
    finally:
        sc.close()
    if uv > CURRENT_USER_VERSION:
        raise SnapshotError(
            "store_too_new",
            f"snapshot schema v{uv} newer than this build (v{CURRENT_USER_VERSION})",
            hint="upgrade zaxbygraph and re-pull",
        )
    if uv < MIN_EXPORT_VERSION:
        # the corpus digest below needs the v10 tables; refuse with the
        # same coded floor export-corpus already applies
        raise SnapshotError(
            "store_too_old",
            f"snapshot schema v{uv} is below the export floor"
            f" (v{MIN_EXPORT_VERSION}); re-run sync once against this"
            " database to migrate",
            hint="snapshot transport needs a v10+ store",
        )


def _check_staged_digest(staged: Path, manifest: dict) -> None:
    """Staged-first corpus digest check (plan v4 round-2 finding 5): a
    manifest/bytes disagreement refuses BEFORE anything is replaced."""
    staged_digest = _corpus_digest(staged, manifest["repo"])
    if staged_digest != manifest["corpus_sha256"]:
        raise SnapshotError(
            "corpus_mismatch",
            "staged corpus digest differs from the manifest",
            hint="re-publish and re-pull; local store untouched",
        )


def _bind_destination(manifest: dict, expected_repo: str | None,
                      expected_host: str | None) -> None:
    """Bind the snapshot to the destination BEFORE anything is replaced
    (swarm-pr-review PRR-C): a snapshot for another repo must never install
    into this store, and a manifest whose host namespace differs from the
    destination's is refused too. The manifest repo/host are written by
    publish; this is the read side that was missing."""
    snap_repo = manifest.get("repo")
    if not isinstance(snap_repo, str) or not snap_repo:
        raise SnapshotError(
            "bad_manifest",
            "snapshot manifest repo must be a non-empty string",
            hint="re-publish and re-pull",
        )
    if expected_repo is not None and snap_repo.lower() != expected_repo.lower():
        raise SnapshotError(
            "repo_mismatch",
            f"snapshot holds {snap_repo!r} but the destination is"
            f" {expected_repo!r}",
            hint="pull the snapshot into the matching repo's store, or"
                 " pass --repo for the snapshot's repo",
        )
    if expected_host is not None:
        snap_host = manifest.get("host")
        if snap_host not in (None, "unknown") and snap_host != expected_host:
            raise SnapshotError(
                "host_mismatch",
                f"snapshot was taken on host {snap_host!r} but the"
                f" destination is {expected_host!r}",
                hint="snapshots do not move between origin hosts",
            )


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    """Open a store read-only WITHOUT ever writing to it. The URI must be
    built by `db._readonly_uri`, which percent-encodes the path: a raw
    f-string leaves a literal '?', '#' or '%' in the path to terminate or
    corrupt the URI, sqlite3.connect then raises, and the caller's except
    branch would silently skip the guard it is protecting (cubic run 3 - a
    fail-open on the multi-repo and newer-local checks). The helper also
    guarantees an absolute path, which the URI form requires, and keeps the
    backslash spelling SQLite accepts for a UNC destination (issue #55).
    `pull` resolves its destination first, so the relative branch is
    unreachable here.

    The import is at module scope: `snapshot` already imports `.db` for
    `CURRENT_USER_VERSION` and `connect`, and `db` imports nothing from
    `snapshot`, so there is no cycle for a deferred import to break."""
    return sqlite3.connect(_readonly_uri(db_path), uri=True)


def _check_destination_shape(db_path: Path, manifest: dict,
                             force: bool) -> None:
    """A whole-file replace destroys every other repo in the destination,
    so a multi-repo destination is refused unless --force is passed. The
    publish side already refuses a multi-repo SOURCE (multi_repo_store);
    this is the symmetric destination guard (PRR-C).

    The guard's own worst case is a destination it cannot inspect, so the
    existence question is answered by ``stat`` and only ``FileNotFoundError``
    means "absent". ``is_file()`` is not a stable oracle: on 3.14 it delegates
    to ``os.path.isfile``, which swallows every ``OSError``, and on 3.11-3.13
    it re-raises only outside pathlib's own swallow set. Either way an
    uninspectable destination read as an absent one, and the early return that
    exists for the absent case then skipped the guard immediately before
    ``_install``'s whole-file ``os.replace`` (issue #61).

    ``ValueError`` is caught alongside ``OSError`` because ``stat`` raises it
    for a path carrying an embedded null character, and this guard's contract
    is a coded refusal rather than a traceback -- the same pair the sibling
    guard in ``export._reject_database_alias`` catches."""
    try:
        st = db_path.stat()
    except FileNotFoundError:
        return                       # genuinely absent: nothing to refuse
    except (OSError, ValueError) as exc:
        raise _dest_uninspectable(db_path) from exc
    if not stat.S_ISREG(st.st_mode):
        # Legacy behaviour preserved, NOT a safety claim: a directory fails
        # later at `os.replace` (Windows -> PermissionError -> dest_open;
        # POSIX rename -> EISDIR), and POSIX rename atomically replaces an
        # existing non-directory node, including FIFO and device nodes.
        # Recorded as a boundary in the PR body rather than given a new
        # refusal here.
        return
    try:
        conn = _open_readonly(db_path)
    except sqlite3.Error as exc:
        _reject_unless_not_a_store(exc, db_path)
        return
    try:
        try:
            # Issue #91: ownership is every PRESENT repo-bearing table,
            # compared canonically. A destination that is genuinely not a
            # store keeps its documented replaceable recovery; a store whose
            # ownership scan faults must REFUSE (fail closed) — an
            # unreadable table cannot certify that no foreign corpus exists.
            owners = _repo_owners(conn)
        except ValueError as exc:
            raise _dest_uninspectable(db_path) from exc
    except sqlite3.Error as exc:
        if not _is_not_a_store(exc):
            raise _dest_uninspectable(db_path) from exc
        # `_is_not_a_store` treats SQLITE_ERROR/NOTADB/CORRUPT as "readable
        # but not a usable store", which the base pull replaces. That
        # recovery applies ONLY when the store-identity table itself is what
        # cannot be read (a schema-less file, a foreign `sync_state` layout,
        # a page-corrupt or FTS5-broken store). A USABLE sync_state whose
        # SIBLING ownership scan failed is a store whose contents cannot be
        # certified — it must refuse, not be replaced (issue #91).
        try:
            conn.execute("SELECT repo FROM sync_state LIMIT 1")
        except sqlite3.Error:
            return
        raise _dest_uninspectable(db_path) from exc
    finally:
        conn.close()
    wanted = manifest["repo"].lower()
    others = sorted(
        spelling
        for key, spellings in owners.items()
        if key != wanted
        for spelling in spellings
    )
    if others and not force:
        raise SnapshotError(
            "multi_repo_destination",
            f"destination store also holds {', '.join(others)};"
            " replacing it would drop those corpora",
            hint="pull into a single-repo store, or pass --force to"
                 " overwrite the whole store",
        )


def _local_watermark(db_path: Path, repo: str) -> str | None:
    """The destination's watermark FOR THE SNAPSHOT'S REPO.

    An ABSENT store reads as None (no local corpus) and must never be created
    just to ask -- connect() would leave a schema-less file that resolve_db
    prefers over the real store (PRR-F3). An UNINSPECTABLE store is a
    different thing and raises: reading it as None silently overwrote a newer
    local store, because the `local_newer` refusal it feeds never fired
    (issue #61, frozen AC4). ``ValueError`` is caught with ``OSError`` for the
    same reason as in ``_check_destination_shape``: a null-byte path is
    "cannot inspect", not "absent"."""
    try:
        st = db_path.stat()
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise _dest_uninspectable(db_path) from exc
    if not stat.S_ISREG(st.st_mode):
        return None
    try:
        conn = _open_readonly(db_path)
        try:
            # Issue #91 AC5: canonical identity, and the NEWEST matching
            # watermark — an exact-spelling lookup could miss a case-variant
            # newer local state and bypass the `local_newer` refusal.
            row = conn.execute(
                "SELECT MAX(issues_since) FROM sync_state"
                " WHERE lower(repo) = ?",
                (repo.lower(),)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        _reject_unless_not_a_store(exc, db_path)
        return None
    return row[0] if row else None


def _write_provenance(staged: Path, manifest: dict) -> None:
    """Provenance lands in the STAGED db before install (critic round-1
    finding 5): provenance and corpus arrive together."""
    conn = sqlite3.connect(str(staged))
    try:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('snapshot.publisher', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (manifest.get("publisher", "unknown"),))
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('snapshot.manifest_sha256', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (hashlib.sha256(json.dumps(manifest, indent=2, sort_keys=True)
                            .encode("utf-8")).hexdigest(),))
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('snapshot.pulled_at', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_now_iso(),))
        conn.commit()
    finally:
        conn.close()


def _reset_staged_change_identity(staged: Path, manifest: dict) -> str:
    """Migrate and rotate every imported repo's journal before installation.

    The source's journal describes a different store identity. Corpus
    verification is repeated after migration and rotation, while the original
    destination is still untouched. Older schema migrations may legitimately
    change corpus evidence, so their resulting digest becomes the expected
    installed digest after the source digest has already been verified.
    """
    conn = sqlite3.connect(str(staged))
    conn.row_factory = sqlite3.Row
    try:
        source_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        # Journal tables are untrusted transport data, never corpus. Drop
        # them before any migration can insert into a pre-created table and
        # fire an attached trigger. SQLite DROP TABLE does not fire SQL
        # triggers; disabling foreign keys also prevents implicit FK actions.
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DROP TABLE IF EXISTS change_events")
            conn.execute("DROP TABLE IF EXISTS change_repos")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        init_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            # A current-version snapshot skips the v13 migration, so create
            # and seed the fresh tables explicitly for all stored repos too.
            changes.migrate_v13(conn)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        check = conn.execute("PRAGMA quick_check").fetchone()[0]
        if check != "ok":
            raise SnapshotError("quick_check_failed", f"quick_check: {check}",
                                hint="the staged db is corrupt")
    finally:
        conn.close()
    digest = _corpus_digest(staged, manifest["repo"])
    if source_version == CURRENT_USER_VERSION and digest != manifest["corpus_sha256"]:
        raise SnapshotError(
            "corpus_mismatch", "staged corpus changed while rotating its journal",
            hint="the destination was not replaced",
        )
    return digest


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _install(staged: Path, db_path: Path) -> None:
    """Quiesce the destination, ONE os.replace, then drop the OLD sidecars.
    Order matters (swarm-pr-review PRR-F1): the sidecars are only deleted
    AFTER a successful replace, so a failed replace can never discard
    committed WAL frames — the pre-replace file and its sidecars survive
    untouched. The quiesce is best-effort and unguarded-by-verdict (any
    failure falls through — pull is the recovery path for a corrupt
    destination); the COMMITTED refusals are the guarded replace below,
    classified by cause: a busy reader, a cross-volume move, or a storage
    fault each get their own code and hint.

    Once the replace has committed, dropping the OLD sidecars is best-effort
    housekeeping: a failure there must NOT claim the store was not replaced
    (issue #56, AC6 — the pre-fix code folded the cleanup's OSError into the
    replace's refusal, so the envelope lied about a committed mutation and
    the post-install check never ran). `pull` always reaches
    `_post_install_check` after this returns, and that check's corpus-digest
    verdict is the truthful outcome: a stale sidecar that reverts the pulled
    corpus is exactly what `corpus_mismatch` exists to catch, and its hint
    already discloses that the store was already replaced.
    """
    # best-effort WAL quiesce: back-fill pending frames into the main db so
    # the replaced file never coexists with stale sidecar data. Skipped
    # when the destination does not exist yet — sqlite3.connect CREATES a
    # missing file, and a pull that then refuses would leave a 0-byte store
    # behind that `resolve_db` prefers over a legacy in-repo DB holding the
    # corpus (swarm-pr-review N-08).
    if db_path.exists():
        try:
            dest = sqlite3.connect(str(db_path))
            try:
                dest.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                dest.close()
        except (OSError, sqlite3.Error):
            # pull is the recovery path for a corrupt destination (README
            # recipes): a quiesce failure on unreadable bytes falls through
            # to the guarded install, which replaces them
            pass
    # ONE guarded replace: a same-file open reader, a cross-volume move, and
    # a storage fault are different faults with different remedies.
    try:
        os.replace(staged, db_path)
    except OSError as exc:
        winerr = getattr(exc, "winerror", None)
        if winerr == 17 or exc.errno == errno.EXDEV:
            raise SnapshotError(
                "dest_cross_volume",
                "destination store is on a different volume than the"
                " staging area; set TMPDIR onto the store's volume",
                hint="os.replace cannot move a file across volumes",
            ) from exc
        if winerr in (5, 32) or exc.errno in (errno.EACCES, errno.EBUSY,
                                              errno.EPERM, errno.ETXTBSY):
            # EACCES and EPERM are ambiguous: a reader holding the file open,
            # or a permissions problem on the destination. Name the cause so
            # the user is not told to close readers when the real fix is a
            # permission change (cubic review, PR #58).
            cause = (f"{exc.__class__.__name__}: {exc}"
                     if exc.errno in (errno.EACCES, errno.EPERM) else "")
            raise SnapshotError(
                "dest_open",
                "destination store could not be replaced: held open by"
                " another process, or not writable"
                + (f" ({cause})" if cause else ""),
                hint="close readers holding the store open, or check the"
                " destination path's permissions, and re-pull",
            ) from exc
        raise SnapshotError(
            "dest_open",
            f"destination store could not be replaced: {exc}",
            hint="check the destination path and its permissions",
        ) from exc
    # The replace has COMMITTED. Only now are the OLD sidecars stale, and
    # dropping them is best-effort: a failure here (a locked or read-only
    # sidecar) leaves the store REPLACED, so it is swallowed rather than
    # reported as a failed replace. The post-install check that follows is
    # the verdict on what the destination now serves.
    for sidecar in (Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm"),
                    Path(str(db_path) + "-journal")):
        # Each unlink gets its own guard: one locked sidecar must not stop
        # the others being dropped (cubic review, PR #58).
        try:
            if sidecar.exists():
                sidecar.unlink()
        except OSError:
            pass


def _post_install_check(db_path: Path, manifest: dict) -> dict:
    """Reopen dest, recompute the corpus digest, assert the manifest value
    (AC5). Returns the result dict.

    The reopen is READ-ONLY (issue #56, AC6): a read-write open of a
    destination whose stale sidecar survived the install's best-effort
    cleanup would recover that sidecar into the replaced main on close, so
    the check's own close would bake the very revert it exists to report —
    and the replaced bytes would no longer be provable. A read-only reopen
    observes exactly what the destination now serves (the stale sidecar's
    content, when one survived) without mutating it: the digest verdict is
    the truth, and the install's evidence survives the check.

    A surviving `-wal` with anything in it beyond its 32-byte header is
    refused BEFORE the digest (swarm-pr-review N-07): the corpus digest
    covers items, their children, releases and orphan edges, so a stale WAL
    whose frames touch only `revisions`, `sync_state`, `fetch_log` or
    `actors` leaves the digest matching while the destination serves the OLD
    watermark, the OLD edit history and the OLD actor URLs — and every later
    read-write open recovers those frames into the replaced main, so the
    corruption outlives the pull. After `os.replace` any surviving WAL
    belongs to the pre-replace main by construction, so its presence beyond
    the header SQLite itself writes on any open is itself the defect. The
    header alone (exactly 32 bytes) carries no frames and is inert, so it is
    NOT refused; a surviving `-shm` without a `-wal` is likewise inert.
    A sidecar that CANNOT be inspected is refused too, never assumed empty:
    an OSError on `stat` would otherwise fail open and let the digest be the
    only verdict, which is the exact hole this guard closes (cubic review,
    PR #58). `stat` is called FIRST and only `FileNotFoundError` means
    "absent", because `Path.exists()` is not a stable oracle: on 3.14 it
    delegates to `os.path.exists`, which swallows EACCES and answers False,
    so an exists()-first shape would fail open on exactly the interpreters
    this repo supports (final-critic round 3).
    """
    stale_wal = Path(str(db_path) + "-wal")
    try:
        wal_size = stale_wal.stat().st_size
    except FileNotFoundError:
        wal_size = 0  # no sidecar survived the install: nothing to refuse
    except OSError as exc:
        # Fail CLOSED: an unreadable sidecar is not evidence of an absent
        # one. The digest covers only part of the store, so "cannot inspect"
        # must refuse rather than defer to a verdict that cannot see this
        # class of corruption.
        raise SnapshotError(
            "dest_sidecar_stale",
            "the destination's -wal could not be inspected after the install,"
            " so whether it carries pre-replace frames is unknown",
            hint="the store was already replaced; close every reader of it and"
                 " re-pull, or restore a known-good store",
        ) from exc
    stale_frames = wal_size > _WAL_HEADER_BYTES
    if stale_frames:
        raise SnapshotError(
            "dest_sidecar_stale",
            "a stale -wal survived the install beside the replaced store, so"
            " the destination can serve pre-replace frames on its next open",
            hint="the store was already replaced; close every reader of it and"
                 " re-pull, or restore a known-good store",
        )
    conn = _open_readonly(db_path)
    conn.row_factory = sqlite3.Row
    try:
        digest = _corpus_digest_conn(conn, manifest["repo"])
    finally:
        conn.close()
    if digest != manifest["corpus_sha256"]:
        raise SnapshotError(
            "corpus_mismatch",
            "post-install corpus digest differs from the manifest",
            hint="the store was already replaced; re-pull or restore a"
                 " known-good store",
        )
    return {"corpus_sha256": digest, "installed": True}


def _payload_projection(payload: dict) -> bytes:
    """The comparable core of one issue-list payload: exactly the fields
    the REST listing endpoint (the same family the watermark contract
    documents as identity-preserving) faithfully carries — title, body,
    state, timestamps, author, label names, and the pull_request marker.
    Children and GraphQL-only sections are deliberately excluded: a
    re-fetch cannot faithfully reproduce them, so they never enter the
    comparison (they can never false-drift)."""
    core = {
        "title": payload.get("title"),
        "body": payload.get("body"),
        "state": payload.get("state"),
        "created_at": payload.get("created_at"),
        "updated_at": payload.get("updated_at"),
        "user": (payload.get("user") or {}).get("login"),
        "labels": sorted(l.get("name") for l in payload.get("labels") or []),
        "is_pr": bool(payload.get("pull_request")),
    }
    return canonical(core)


def _store_projection(conn: sqlite3.Connection, repo: str, number: int) -> bytes:
    """The same projection read from the installed store's row + labels.

    Canonical (issue #91): a case-variant stored spelling belongs to the
    same repo, and a mixed-spelling store could carry the number twice, so
    the read is deterministic (`ORDER BY repo LIMIT 1`) and labels are
    deduplicated across spellings."""
    row = conn.execute(
        "SELECT title, body, state, created_at, updated_at, author"
        " FROM items WHERE lower(repo) = ? AND number = ?"
        " ORDER BY repo LIMIT 1",
        (repo.lower(), number)).fetchone()
    labels = sorted(r[0] for r in conn.execute(
        "SELECT DISTINCT name FROM labels WHERE lower(repo) = ? AND number = ?"
        " ORDER BY name",
        (repo.lower(), number)))
    core = {
        "title": row["title"],
        "body": row["body"],
        "state": row["state"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "user": row["author"],
        "labels": labels,
        "is_pr": bool(conn.execute(
            "SELECT 1 FROM items WHERE lower(repo) = ? AND number = ?"
            " AND kind = 'pr' LIMIT 1", (repo.lower(), number)).fetchone()),
    }
    return canonical(core)


def _verify_sample(db_path: Path, repo: str, n: int, source_factory=None) -> dict:
    """Issue #34's --verify-sample N: re-fetch N random items from the
    live source and compare the payload-level projection (title, body,
    state, timestamps, author, labels, pull marker) against the store at
    db_path - the STAGED copy, so a source fault refuses before the
    destination is replaced. A mismatch means GitHub moved on after the snapshot was taken
    (drift, reported - not corruption: the manifest digest already proves
    store == snapshot). Payload-level only: children and GraphQL-only
    sections are never sampled (a re-fetch cannot faithfully reproduce
    them, so they can never false-drift). Uses the real ``gh`` REST
    source unless ``source_factory`` injects one (tests). Source faults
    raise the coded ``verify_failed``, never a raw traceback."""
    import random

    try:
        if source_factory is None:
            from zaxbygraph.github import GhApiSource

            owner, _, name = repo.rpartition("/")
            if not owner:
                raise SnapshotError(
                    "verify_failed",
                    f"cannot derive owner/name from repo {repo!r}",
                    hint="sample verification needs an owner/repo slug",
                )
            src = GhApiSource(owner, name)
        else:
            src = source_factory()
        conn = connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            # Canonical (issue #91): a case-variant stored corpus is still
            # this repo, so the sample must see its items instead of
            # silently sampling zero rows.
            numbers = sorted({r["number"] for r in conn.execute(
                "SELECT number FROM items WHERE lower(repo) = ?",
                (repo.lower(),))})
            if not numbers:
                return {"requested": n, "checked": 0, "matched": 0,
                        "changed": 0, "skipped": 0}
            sample = random.sample(numbers, min(n, len(numbers)))
            try:
                payloads = src.get_issues(sample)
            except SnapshotError:
                raise
            except Exception as exc:
                raise SnapshotError(
                    "verify_failed",
                    f"sample re-fetch failed: {exc}",
                    hint="gh must be authenticated for --verify-sample",
                ) from exc
            checked = matched = changed = skipped = 0
            for number in sample:
                payload, _status = payloads.get(number, (None, None))
                if payload is None:
                    skipped += 1
                    continue
                try:
                    live = _payload_projection(payload)
                    local = _store_projection(conn, repo, number)
                except Exception as exc:
                    raise SnapshotError(
                        "verify_failed",
                        f"sample comparison failed for #{number}: {exc}",
                        hint="report this as a bug",
                    ) from exc
                checked += 1
                if live == local:
                    matched += 1
                else:
                    changed += 1
            return {"requested": n, "checked": checked, "matched": matched,
                    "changed": changed, "skipped": skipped}
        finally:
            conn.close()
    except SnapshotError:
        raise
    except Exception as exc:
        raise SnapshotError(
            "verify_failed",
            f"sample verification failed: {exc}",
            hint="gh must be authenticated for --verify-sample",
        ) from exc


def _corpus_digest_conn(conn: sqlite3.Connection, repo: str) -> str:
    """Corpus digest from an open connection (the post-install check).

    Covers every stored spelling of the canonical repo in sorted order
    (issue #91): a single-spelling store keeps the old byte stream exactly.
    """
    hasher = hashlib.sha256()
    for spelling in _digest_repo_spellings(conn, repo):
        for piece in iter_corpus_content_lines(conn, spelling, set()):
            hasher.update(piece)
    return hasher.hexdigest()
