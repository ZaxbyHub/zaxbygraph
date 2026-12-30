"""Issue #2: discovery and consolidation for scattered legacy DBs.

`doctor` reports every legacy per-checkout DB holding the resolved slug;
`doctor --consolidate` copies the freshest COMPLETE corpus into the
user-level store. Originals are never modified or deleted: inspection and
adoption always work on temp copies (a mode=ro open of a WAL-mode DB would
still materialize -shm/-wal beside the original, so even inspection goes
through a copy).

Report payload (the CLI wraps it in the issue-#3 envelope; these keys live
under `data`, with `ok`/`db`/`repo`/`freshness` on the envelope root):
    {"adopted": <path|null>,
     "revisions_adopted": <int>, "revisions_preserved": <int>,
     "tables_preserved": [<table>, ...],
     "sqlite": {"library_version", "wal_reset_advisory"},
     "scanned": [{"path", "items", "garbled", "complete", "issues_since",
                   "journal_mode", "journal_mode_scope", "adopted", "unreadable",
                   "unreadable_reason"}, ...],
     "skill_copies": {"skill", "packaged_version", "packaged_present",
                      "packaged_body_sha256", "scanned_dirs",
                      "stale_copies", "copies", ["error" on scan failure]}}

`tables_preserved` names the repo-keyed tables the adopted candidate's
VERSION never had (issue #56): the migration recreates them empty, so the
store's rows for them are preserved rather than deleted-and-not-recopied,
and the report says which instead of implying a clean replace.

Pinned semantics:
  complete = last_full_sync_at IS NOT NULL and, when the columns exist,
             full_sync_pending = 0 and listing_floor_active = 0.
  freshest = greatest sync_state.issues_since among complete candidates.
  fallback = only when no complete candidate and the destination is
             incomplete: greatest non-empty candidate with
             listing_floor_active = 1 (never generic incomplete state).
  garbled  = slug rows whose title/body/labels_text contain mojibake
             OUTSIDE matched inline-code spans (GFM code spans are quoted
             examples — detector vocabulary, not damage; unmatched
             backtick runs are literal content and their text still
             counts)
             signatures (e.g. "Ã" or "â€").
"""
from __future__ import annotations

import re
import shutil
import sqlite3
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from zaxbygraph import changes
from zaxbygraph.change_bulk import capture_bulk
from zaxbygraph.db import (
    CURRENT_USER_VERSION,
    _FOLD_TABLES,
    _TABLE_INTRODUCED_VERSION,
    _quote_ident,
    _table_exists,
    connect,
    current_column_rules,
    current_table_columns,
    fold_repo_casings,
    init_schema,
    open_existing,
)
from zaxbygraph.sync import acquire_sync_lock
from zaxbygraph.paths import legacy_db_inventory, legacy_db_paths
from zaxbygraph.repo import GitDiscoveryTimeout
from zaxbygraph.skill import scan_skill_copies
from zaxbygraph.store import recount


_WAL_RESET_ADVISORY_URL = "https://sqlite.org/wal.html#the_wal_reset_bug"
_WAL_RESET_FIXED_RELEASES = ("3.44.6", "3.50.7", "3.51.3")
_GRAPHIFY_JSON_MAX_BYTES = 32 * 1024 * 1024
_GRAPHIFY_REPORT_MAX_BYTES = 1024 * 1024
_GRAPHIFY_COMMIT_RE = re.compile(
    r"(?m)^[ \t]*-[ \t]*Built from commit: `([0-9a-fA-F]{7,12}|"
    r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64})`[ \t]*$"
)
_GRAPHIFY_COMMIT_VALUE_RE = re.compile(
    r"^(?:[0-9a-fA-F]{7,12}|[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$"
)


def _sqlite_version_tuple(value: str) -> tuple[int, int, int] | None:
    """Parse SQLite's numeric prefix without guessing at vendor suffixes."""
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:\D.*)?$", value)
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())


def _wal_reset_advisory(version: str) -> dict[str, object]:
    """Describe the upstream WAL-reset advisory without diagnosing damage.

    SQLite documents the affected upstream releases as 3.7.0 through 3.51.2,
    with fixes in 3.44.6, 3.50.7, and 3.51.3. A vendor can backport a fix
    without changing this visible version, so this classification is a
    recovery-planning hint only, never proof that a local database is corrupt.
    """
    parsed = _sqlite_version_tuple(version)
    status = "unknown"
    if parsed is not None:
        if parsed < (3, 7, 0):
            status = "not_affected"
        elif (parsed >= (3, 51, 3)
              or ((3, 50, 7) <= parsed < (3, 51, 0))
              or ((3, 44, 6) <= parsed < (3, 45, 0))):
            status = "upstream_fixed"
        else:
            status = "potentially_affected"
    return {
        "status": status,
        "source": _WAL_RESET_ADVISORY_URL,
        "upstream_fixed_releases": list(_WAL_RESET_FIXED_RELEASES),
        "note": (
            "The reported library version and journal mode do not establish "
            "database damage; vendor backports may not change the version."
        ),
    }


def sqlite_recovery_diagnostics() -> dict[str, object]:
    """Return read-only runtime facts for doctor and its machine consumers."""
    version = sqlite3.sqlite_version
    return {
        "library_version": version,
        "wal_reset_advisory": _wal_reset_advisory(version),
    }

_MOJIBAKE_LIKE = (
    "title LIKE '%Ã%'",
    "title LIKE '%â€%'",
    "IFNULL(body, '') LIKE '%Ã%'",
    "IFNULL(body, '') LIKE '%â€%'",
    "IFNULL(labels_text, '') LIKE '%Ã%'",
    "IFNULL(labels_text, '') LIKE '%â€%'",
)

#: The byte sequences the garbled census looks for, as Python strings.
#: Kept in lockstep with _MOJIBAKE_LIKE (same two signatures).
_MOJIBAKE_BYTES = ("Ã", "â€")


def _at_fence_position(text: str, i: int) -> bool:
    """True when the backtick run starting at ``i`` sits at a GFM
    fenced-code delimiter position: at most 3 leading spaces on its line
    (fences may be indented up to 3 spaces) and preceded on that line
    only by whitespace."""
    line_start = text.rfind("\n", 0, i) + 1
    return text[line_start:i].strip() == ""


def _strip_inline_code(text: str) -> str:
    """Split out GFM fenced-code blocks and strip inline code spans
    from the unfenced remainder.

    GitHub-authored issues quote the garbled detector's own byte patterns
    inside inline code (issues #1/#2 quote ``\u00c3`` / ``\u00e2\u20ac`` verbatim), and a
    quoted example is detector vocabulary, not mojibake content \u2014 so the
    garbled census must not count it (epic #8 gate). Fenced-code blocks
    are BLOCK-level constructs, NOT inline spans: their contents stay in
    the census (the base raw-LIKE census counted fenced text, and the
    pinned semantics strip only matched inline-code spans). Unfenced
    segments are stripped by _strip_spans; segments are rejoined with the
    NUL region boundary so a removed span can never synthesize a
    signature across a segment edge."""
    n = len(text)
    if "`" not in text:
        return text if "\\" not in text else _render_escapes(text)
    # GFM fenced-code blocks (a run of 3+ backticks starting a line,
    # indented at most 3 spaces) are BLOCK-level constructs, not inline
    # spans: their contents stay in the census (the pinned semantics strip
    # only matched inline-code spans, and the base raw-LIKE census counted
    # fenced text). Pre-split the field into fenced and unfenced segments;
    # strip inline spans only from unfenced segments; rejoin with the NUL
    # region boundary so a removed inline span can never synthesize a
    # signature across a segment edge.
    segments: list[tuple[str, bool]] = []  # (segment, is_fenced)
    seg_start = 0
    i = 0
    in_fence = False
    while i < n:
        ch = text[i]
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            length = j - i
            if length >= 3 and _at_fence_position(text, i):
                if not in_fence:
                    if i > seg_start:
                        segments.append((text[seg_start:i], False))
                    segments.append((text[i:j], True))
                    seg_start = j
                    in_fence = True
                else:
                    # A run of 3+ backticks inside a fence is content
                    # unless it closes the fence (a fence is closed by a
                    # run at least as long as the opener at line start).
                    if _at_fence_position(text, i):
                        segments.append((text[seg_start:i], True))
                        segments.append((text[i:j], True))
                        seg_start = j
                        in_fence = False
                i = j
                continue
            i = j
            continue
        i += 1
    if seg_start < n:
        segments.append((text[seg_start:], in_fence))
    out_parts: list[str] = []
    for segment, fenced in segments:
        if fenced:
            out_parts.append(segment)
        else:
            out_parts.append(_strip_spans(segment))
    # Rejoin with NUL region boundaries: distinct segments (fenced vs
    # stripped) must never become adjacent, or the census could synthesize
    # a signature across the edge.
    return "\x00".join(out_parts)

def _strip_spans(text: str) -> str:
    """Strip GFM inline code spans (matched backtick runs) from
    ``text`` \u2014 the caller has already split out fenced-code blocks.

    Semantics (GFM \u00a7code-spans and \u00a7backslash-escapes):
    - OUTSIDE a code span, a backslash escapes exactly one following
      punctuation character. An escaped backtick (`` \\` ``) is a literal
      backtick \u2014 it can neither open nor close a span, and the rendered
      form keeps the backtick without the backslash (example 361); a
      backslash before anything else is literal. A run of 2k backslashes
      followed by a backtick escapes k of them and leaves k literal
      backslashes before a DELIMITER backtick (parity); a backslash run
      not followed by a backtick is literal.
    - A span opens at a backtick RUN of length N and closes at the next
      run of the same length N; the delimiters and the contents between
      them (including line endings) are removed.
    - INSIDE a code span, backslash escapes DO NOT operate (example 310:
      contents are literal, including backslashes), so every backtick run
      inside closes the span when its length matches the opener.
    - An unmatched run emits ONLY that run as literal text and scanning
      continues after it \u2014 later runs remain eligible to form spans
      (example 359); runs of unequal length never pair with each other.

    Construction (linear): pass 1 tokenizes backslash runs and backtick
    runs in one sweep, recording the slash count before each backtick
    run; a reverse pass precomputes every run's next equal-length run
    (and next one-shorter run, for escaped openers); one forward emit
    walks ALL runs with span state. An ODD slash count immediately before
    a run escapes only that run's FIRST backtick \u2014 the escaped backtick
    renders as a bare backtick, and the run's REMAINDER (length - 1) is
    still a real delimiter candidate; an even slash count leaves the
    whole run eligible. Inside a pairing, escapes never operate: any
    equal-length run closes. Every character is touched O(1) times: O(n)
    time, O(n) output + O(runs) auxiliary memory."""
    n = len(text)
    if "`" not in text:
        return text if "\\" not in text else _render_escapes(text)
    # Pass 1: tokenize backslash runs and backtick runs; record the slash
    # count immediately before each backtick run.
    runs: list[tuple[int, int, int]] = []  # (start, end, length)
    slashes_before: dict[int, int] = {}
    i = 0
    while i < n:
        ch = text[i]
        if ch == "\\":
            j = i
            while j < n and text[j] == "\\":
                j += 1
            if j < n and text[j] == "`":
                slashes_before[j] = j - i
            i = j
            continue
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            runs.append((i, j, j - i))
            i = j
            continue
        i += 1
    # next_equal[i]: index of the first later run of the same RAW length,
    # -1 (one reverse pass, over ALL runs). For an odd-escaped opener the
    # span's length is length-1, so a second reverse index maps each run
    # to the first later run of one-fewer backticks.
    count = len(runs)
    next_equal = [-1] * count
    next_shorter = [-1] * count
    nearest: dict[int, int] = {}
    for i in range(count - 1, -1, -1):
        length = runs[i][2]
        next_equal[i] = nearest.get(length, -1)
        next_shorter[i] = nearest.get(length - 1, -1)
        nearest[length] = i
    # Emit: walk ALL runs in order. An odd slash count before a run
    # escapes its FIRST backtick only: the run emits one bare backtick
    # and its remainder (length - 1) stays a delimiter candidate. An
    # even slash count leaves the whole run eligible. Inside a pairing,
    # escapes never operate (any equal-length run closes).
    out: list[str] = []
    pos = 0
    idx = 0
    dropped = False  # a span (or span-equivalent) was removed since pos
    while idx < count:
        start, end, length = runs[idx]
        if start > pos:
            if dropped:
                # Region boundary: the removed span must not let the text
                # before it and after it become adjacent, or the census
                # could synthesize a signature that never existed outside
                # the span (review round 5: "â" + removed span + "€"
                # would join into "â€"). NUL cannot appear in a UTF-8
                # signature and cannot bridge a Python `in` match.
                out.append("\x00")
            out.append(text[pos:start])
        dropped = False
        odd = slashes_before.get(start, 0) % 2 == 1
        # Candidate length after possibly escaping the first backtick.
        eff_start = start + 1 if odd else start
        eff_length = length - 1 if odd else length
        if eff_length <= 0:
            # The whole run was one escaped backtick: a bare backtick.
            out.append("`")
            pos = end
            idx += 1
            continue
        # The remainder is a run of eff_length backticks starting at
        # eff_start. Its closer is the next run of RAW length eff_length
        # (inside a pairing escapes never operate, so the closer's raw
        # length is what matters).
        j = next_shorter[idx] if odd else next_equal[idx]
        if j == -1:
            # Unmatched opener: emit the escaped backtick (if any) and
            # the remainder literally; the next run is a fresh candidate.
            if odd:
                out.append("`")
            out.append(text[eff_start:end])
            pos = end
            idx += 1
        else:
            # Paired: drop effective opener..closer inclusive. The
            # escaped first backtick renders as a bare backtick before
            # the removed region (it is real output on the left side).
            if odd:
                out.append("`")
            dropped = True
            pos = runs[j][1]
            idx = j + 1
    if pos < n:
        if dropped:
            out.append("\x00")
        out.append(text[pos:])
        dropped = False
    return _render_escapes("".join(out))

def _render_escapes(text: str) -> str:
    """Render outside-span backslash escapes the way the census must see
    them (GFM §backslash-escapes, left-to-right): a backslash escapes the
    following punctuation character (a backtick here — every delimiter
    and span content was already dropped, so all backticks are literal);
    backslashes pairing with each other render as one literal slash; a
    trailing unpaired backslash is literal. So a run of L slashes renders
    as ``L // 2`` literal slashes when a backtick follows, else
    ``ceil(L / 2)`` literal slashes."""
    if "\\" not in text:
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            j = i
            while j < n and text[j] == "\\":
                j += 1
            slashes = j - i
            if j < n and text[j] == "`":
                out.append("\\" * (slashes // 2))
                out.append("`")
                i = j + 1
            else:
                out.append("\\" * ((slashes + 1) // 2))
                i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _field_text(value: object) -> str:
    """Normalize one stored field for the garbled census (every SQLite
    storage class deliberate; never raises)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _count_garbled(conn: sqlite3.Connection, repo_l: str) -> int:
    """Count this repo's rows that are STILL garbled after removing
    inline-code spans (quoted detector examples stop counting; real
    mojibake keeps counting).

    The LIKE prefilter selects candidate rows exactly as the raw census
    did, with one deliberate widening: each column is CAST to TEXT before
    the LIKE so a BLOB-stored body is selected on every SQLite build
    (raw `text LIKE` on a BLOB operand is build-dependent — e.g. the
    SQLITE_LIKE_DOESNT_MATCH_BLOBS compile option — and the mismatch
    surfaced only as a CI failure on ubuntu after passing the Windows-only
    plan-time probe; CAST(BLOB AS TEXT) decodes the UTF-8 bytes
    deterministically everywhere, and TEXT/NULL values pass through CAST
    unchanged). The strip pass runs only on candidates. Rows stream in
    fixed fetchmany batches — an exact count with constant memory, no cap
    (a cap would silently undercount the report) and no fetchall().
    """
    total = 0
    cast_patterns = [
        pattern.replace("title", "CAST(title AS TEXT)", 1)
        .replace("IFNULL(body, '')", "CAST(IFNULL(body, '') AS TEXT)", 1)
        .replace("IFNULL(labels_text, '')",
                 "CAST(IFNULL(labels_text, '') AS TEXT)", 1)
        for pattern in _MOJIBAKE_LIKE
    ]
    cur = conn.execute(
        "SELECT title, body, labels_text FROM items WHERE lower(repo) = ? "
        "AND (" + " OR ".join(cast_patterns) + ")",
        (repo_l,),
    )
    while True:
        batch = cur.fetchmany(200)
        if not batch:
            break
        for title, body, labels in batch:
            for value in (title, body, labels):
                stripped = _strip_inline_code(_field_text(value))
                if any(sig in stripped for sig in _MOJIBAKE_BYTES):
                    total += 1
                    break
    return total


class _UnreadableCandidate(Exception):
    """The candidate could not be copied/recovered faithfully (issue #52):
    an active writer kept moving it, it is not a database, or its schema
    defeated the fold.

    The reason is carried, not just the path: `doctor` records
    `unreadable_reason` on the winner's scan entry so the report says WHY
    nothing was adopted instead of a bare `adopted: null` (issue #53,
    review PRR-019)."""

    def __init__(self, path: Path, reason: str) -> None:
        super().__init__(f"{path}: {reason}")
        self.path = path
        self.reason = reason


class _FallbackRejected(Exception):
    """A fallback candidate lost its destination freshness race."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _AdoptionRejected(Exception):
    """A complete candidate became unsafe before adoption could begin.

    Selection uses faithful read copies, but the destination lock is acquired
    afterwards.  The staged candidate and current destination therefore have
    to be checked again while the replacement transaction is open; otherwise
    a stale snapshot can roll a newer corpus backwards.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _DestinationRejected(Exception):
    """The live destination cannot be safely normalized for adoption."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


#: tables copied on adoption -> the autoincrement pk column to omit (None =
#: keep every column; GitHub-assigned ids in items/releases/reviews are kept).
#: Issue #25/#40: `revisions` adopt per item through the dedicated per-item
#: block in consolidate() (covered numbers replace with FRESH ids in sequence
#: order; numbers the candidate holds no revision rows for keep their stored
#: history). Consolidation is the one sanctioned rewrite of revision history
#: (append-only everywhere else).
_COPY_TABLES = (
    ("items", None),
    ("labels", None),
    ("assignees", None),
    ("issue_field_values", None),
    ("comments", "pk"),
    ("reviews", None),
    ("pr_files", None),
    ("releases", None),
    ("edges", "id"),
    ("fetch_log", "id"),
    ("revisions", "id"),
    # v9 text-derived references (issue #26) and v10 events/commits
    # (issue #27): composite-keyed item-scoped children, so consolidation
    # must copy them like the other child tables or silently drop history.
    ("item_path_refs", None),
    ("item_signatures", None),
    ("item_events", None),
    ("pr_commits", None),
    # v12 durable retry set (issue #65/#66): keyed (repo, number, reason),
    # so it leads with (repo, number) like the other children and the
    # drift guard demands it. It is copied because it carries an OBLIGATION,
    # not evidence: dropping it would let an adopted corpus forget that the
    # next sync still owes those numbers a retry.
    ("sync_pending", None),
    # v16 per-item skip memory (issue #229): keyed (repo, number, attempt,
    # occurrence), so it leads with (repo, number) like the other children and
    # the drift guard demands it. It is copied because it carries the attempt's
    # skip evidence: dropping it would let an adopted corpus re-fetch details a
    # completed attempt already had.
    ("sync_attempt_items", None),
)


#: Every table whose rows the adoption reads or writes (issue #56): the
#: copied tables plus the wholesale `actors` copy and the named
#: `sync_state` insert. The schema-wide storage-class contract covers
#: exactly these — a table the adoption never touches has no contract to
#: violate.
_ADOPTED_TABLES = frozenset(
    [t for t, _pk in _COPY_TABLES] + ["actors", "sync_state"]
)


def candidates(
    cwd: Path | None, extra_scans: list[Path], *, legacy_paths: list[Path] | None = None,
) -> list[Path]:
    """Repo-local legacy DBs plus every history.db under the --scan dirs."""
    found: list[Path] = []
    if legacy_paths is None:
        legacy_paths = legacy_db_paths(cwd)
    for path in [*legacy_paths, *extra_scans]:
        if path.is_dir():
            for hit in sorted(path.rglob("history.db")):
                if hit.is_file() and hit not in found:
                    found.append(hit)
        elif path.is_file() and path not in found:
            found.append(path)
    return found


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column for row in conn.execute(f"PRAGMA table_info({table})"))


def _sidecars(path: Path) -> list[Path] | None:
    """The candidate's recovery logs, or None when one is not a log.

    Regular files only (issue #53, review PRR-022): a symlinked or
    non-regular sidecar (FIFO/device) is not a recovery log this copy can
    faithfully take — skipping it would silently truncate the candidate,
    and copying a FIFO would block forever, so such a candidate is reported
    unusable instead.

    There is deliberately NO size bound. A size ceiling was tried first and
    removed: it refuses a legitimate crash-damaged candidate whose
    un-checkpointed `-wal` exceeds the ceiling — the exact base defect this
    module exists to fix (frozen check C1 caught the multiple-of-main-file
    form doing it; cubic PR #54 round 2 caught the absolute form doing it
    above 1 GiB). A runaway writer is already refused by the stat-stability
    check in `_faithful_copy`, which sees a growing source and refuses after
    bounded retries; a LARGE BUT STABLE log is a real crash-damaged
    candidate, not a runaway one.

    `stat` is called FIRST and only `FileNotFoundError` means "absent",
    because `is_symlink()`/`exists()`/`is_file()` are not stable oracles
    (issue #59). On 3.11-3.13 those three are pathlib's own implementation,
    which re-raises only an OSError outside `_ignore_error`'s swallow set
    (`ENOENT`, `ENOTDIR`, `EBADF`, `ELOOP`/`WSAELOOP`, plus Windows winerror
    21/123/1921) and answers `False` for the rest; on 3.14 they delegate to
    `os.path.islink`/`os.path.exists`/`os.path.isfile`, which swallow every
    `OSError`. So the old shape classified an uninspectable sidecar as absent
    on 3.14 for every fault class, and on 3.11-3.13 for the swallowed classes
    that are not a genuine absence (`ENOTDIR`, `EBADF`, `ELOOP` — `ENOENT` is
    correctly "absent" and by design indistinguishable from it). The 3.11-3.13
    row is measured per-errno on this box; the 3.14 row is read from CPython's
    `pathlib`/`genericpath` source, because 3.14's `os.path.*` are C builtins
    that bypass a patched `os.stat`. Either way an exists()-first shape drops
    an uninspectable sidecar from the copy and lets `_faithful_copy` adopt a
    truncated image — its own documented worst case. `stat` is called first
    and only `FileNotFoundError` means absent, so every other fault class
    refuses on every supported interpreter.
    Any other OSError makes the candidate unusable, exactly as
    `snapshot.py`'s `_post_install_check` already treats a destination
    sidecar it cannot inspect.
    """
    sidecars = []
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(path) + suffix)
        # `follow_symlinks=False` is `lstat`: it answers for the link
        # itself, so a symlinked sidecar — including a dangling one — is
        # refused rather than quietly dropped, and the classification
        # never follows the link to its target.
        try:
            st = sidecar.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode):
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        sidecars.append(sidecar)
    return sidecars


def _faithful_copy(path: Path, copy: Path) -> bool:
    """Copy a candidate DB — main file plus any un-checkpointed `-wal` (or
    hot `-journal`) frames — into `copy` WITHOUT opening the original
    (issue #52).

    A WAL-mode candidate whose writer was killed before a clean close keeps
    committed frames in its `-wal`; copying the main file alone (the old
    `shutil.copy2`) drops them, so the candidate is reported empty — or,
    worse, adopted as a truncated image that REPLACES the store's richer
    corpus (replace-the-slug). The recovery log is copied FIRST, then the
    main file: a checkpoint racing the copy then leaves a stale-but-
    consistent pair, never a torn one. The copy is opened read-write and
    checkpointed so recovery happens on the copy alone — the original's
    files are only ever READ (a read-only SQLite open of the original was
    rejected in planning: on this platform it still writes the `-shm`
    beside the original, violating the module's immutability contract).

    The `-shm` is deliberately NOT copied: it is a rebuildable index of the
    `-wal`, and a stale one beside a copied pair is ignored by recovery.

    Returns False when the source changed during the copy (an active
    writer — bounded retries, then refuse), when the copy cannot be
    recovered, or when the source is not a database; the caller keeps
    today's unreadable path.

    The sidecar set is re-enumerated TWICE per attempt (issue #53, review
    PRR-001) — once before the copy and once after, for the stability
    comparison. Re-enumerating only at the top of the attempt is not
    enough: a `-wal` a writer creates DURING the copy would be absent from
    the stale `sources` list, so the after-stat would not see it and a
    main-only image would be accepted as faithful. Re-enumerating for the
    comparison makes the late sidecar mismatch the attempt, and the next
    attempt's fresh top-of-loop enumeration then copies it. The same
    re-enumeration is what lets a sidecar that vanishes mid-copy be
    dropped from the retry instead of re-failing on the same stale path.
    """
    for _ in range(3):
        try:
            # Defence in depth: `_sidecars` now fails closed by returning
            # None, so this guard covers a future enumeration that raises
            # rather than today's. One unreadable candidate must never
            # abort the scan (PRR-003).
            sidecars = _sidecars(path)
        except OSError:
            continue
        if sidecars is None:
            return False
        sources = sidecars + [path]
        try:
            # A previous attempt may have left a sidecar beside the
            # destination: a stale `-wal` would replay over THIS attempt's
            # newer main file on the recovery open and revert committed
            # frames, so the copy would be adopted as a truncated image of
            # the candidate (issue #56, AC1/AC2). The copy path and its
            # sidecars are wholly owned by this call, so every attempt
            # starts from a clean copy directory; a directory that cannot
            # be cleaned takes the same retry-then-refuse path as any other
            # unusable candidate.
            try:
                for suffix in ("-wal", "-shm", "-journal"):
                    Path(str(copy) + suffix).unlink(missing_ok=True)
            except OSError:
                continue
            # No `if p.exists()` guard (issue #59): the guard swallowed a
            # stat fault into a missing dict entry on 3.14, so a source that
            # could not be stat'd dropped out of the comparison instead of
            # failing the attempt. An OSError here now reaches the
            # retry-then-refuse path below, which is where an unusable
            # candidate belongs.
            before = {
                p.name: (p.stat().st_size, p.stat().st_mtime_ns)
                for p in sources
            }
            for src in sources:
                shutil.copy2(src, Path(str(copy) + src.name[len(path.name):]))
            after_sidecars = _sidecars(path)
            if after_sidecars is None:
                continue  # a sidecar appeared that is not a log: retry
            # Same stat-first shape as `before` above (issue #59).
            after = {
                p.name: (p.stat().st_size, p.stat().st_mtime_ns)
                for p in after_sidecars + [path]
            }
        except OSError:
            # A source the OS refuses (a locked or permission-denied file) or
            # a sidecar a finishing writer removed between the enumeration and
            # the copy: not a database fault, an unusable candidate. Retry,
            # then refuse — one unreadable candidate must never abort the
            # scan (PRR-003).
            continue
        if before != after:
            continue  # an active writer moved the source: retry, then refuse
        try:
            conn = sqlite3.connect(str(copy))
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
            finally:
                conn.close()
            return True
        except sqlite3.DatabaseError:
            continue
    return False


def inspect_graphify(artifact: Path, cwd: Path, store_db: Path) -> dict:
    """Inspect one explicitly selected Graphify artifact and store.

    The graph and its sibling report are read with finite byte limits. The
    selected store is copied with its WAL and journal through
    ``_faithful_copy`` before its schema version is read, so this check never
    opens or migrates the user's database or discovers a default Graphify
    cache.
    """
    import json
    import subprocess

    from zaxbygraph import __version__
    from zaxbygraph.repo import GIT_DISCOVERY_TIMEOUT_S

    checkout = Path(cwd).resolve()
    artifact_path = Path(artifact)
    if not artifact_path.is_absolute():
        artifact_path = checkout / artifact_path
    artifact_path = artifact_path.resolve()
    database_path = Path(store_db).resolve()
    errors: list[str] = []
    result: dict[str, object] = {
        "path": str(artifact_path),
        "artifact_commit": None,
        "report_commit": None,
        "checkout_commit": None,
        "stale": None,
        "graphify_version": None,
        "db": str(database_path),
        "schema_version": None,
        "tool_version": __version__,
    }

    try:
        if not artifact_path.is_file():
            raise ValueError("explicit Graphify artifact is not a file")
        with artifact_path.open("rb") as source:
            raw = source.read(_GRAPHIFY_JSON_MAX_BYTES + 1)
        if len(raw) > _GRAPHIFY_JSON_MAX_BYTES:
            raise ValueError(
                f"explicit Graphify artifact exceeds the "
                f"{_GRAPHIFY_JSON_MAX_BYTES}-byte limit"
            )
        payload = json.loads(raw.decode("utf-8"))
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("graph"), dict)
        ):
            raise ValueError(
                "explicit Graphify artifact has no graph metadata object"
            )
        graph_meta = payload["graph"]
        version = graph_meta.get("graphify_version")
        if isinstance(version, str) and version and len(version) <= 128:
            result["graphify_version"] = version

        artifact_commit = graph_meta.get("git_commit")
        if artifact_commit is not None:
            if (
                not isinstance(artifact_commit, str)
                or not _GRAPHIFY_COMMIT_VALUE_RE.fullmatch(artifact_commit)
            ):
                raise ValueError(
                    "Graphify git_commit metadata is not a supported hexadecimal SHA"
                )
            result["artifact_commit"] = artifact_commit.lower()
        report = artifact_path.parent / "GRAPH_REPORT.md"
        try:
            try:
                report_stat = report.stat()
            except FileNotFoundError:
                report_stat = None
            if report_stat is not None:
                if not stat.S_ISREG(report_stat.st_mode):
                    raise ValueError("sibling Graphify report is not a regular file")
                with report.open("rb") as source:
                    report_raw = source.read(_GRAPHIFY_REPORT_MAX_BYTES + 1)
                if len(report_raw) > _GRAPHIFY_REPORT_MAX_BYTES:
                    raise ValueError(
                        f"sibling Graphify report exceeds the "
                        f"{_GRAPHIFY_REPORT_MAX_BYTES}-byte limit"
                    )
                commits = [
                    match[1] for line in report_raw.decode("utf-8").splitlines()
                    if (match := _GRAPHIFY_COMMIT_RE.fullmatch(line))
                ]
                if len(commits) > 1:
                    raise ValueError(
                        "sibling Graphify report has multiple build commit lines"
                    )
                if commits:
                    result["report_commit"] = commits[0].lower()
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"could not read sibling Graphify report: {exc}") from exc
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        RecursionError,
        ValueError,
    ) as exc:
        errors.append(str(exc))

    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=str(checkout),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_DISCOVERY_TIMEOUT_S,
            check=False,
        )
        if proc.returncode == 0:
            commit = proc.stdout.strip()
            if _GRAPHIFY_COMMIT_VALUE_RE.fullmatch(commit) and len(commit) in (40, 64):
                result["checkout_commit"] = commit.lower()
        if result["checkout_commit"] is None:
            detail = proc.stderr.strip()[:240]
            errors.append(
                "could not determine checkout commit"
                + (f": {detail}" if detail else f" (git exited {proc.returncode})")
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        errors.append(f"could not determine checkout commit: {exc}")

    artifact_commit = result["artifact_commit"]
    checkout_commit = result["checkout_commit"]
    if isinstance(artifact_commit, str) and isinstance(checkout_commit, str):
        if len(artifact_commit) in (7, 8, 9, 10, 11, 12):
            result["stale"] = not checkout_commit.startswith(artifact_commit)
        elif len(artifact_commit) == len(checkout_commit):
            result["stale"] = artifact_commit != checkout_commit

    try:
        with tempfile.TemporaryDirectory(prefix="zaxbygraph-graphify-db-") as td:
            copy = Path(td) / (database_path.name or "history.db")
            if not _faithful_copy(database_path, copy):
                raise ValueError("selected database could not be copied faithfully")
            conn = open_existing(copy)
            try:
                result["schema_version"] = int(
                    conn.execute("PRAGMA user_version").fetchone()[0]
                )
            finally:
                conn.close()
    except (OSError, RuntimeError, sqlite3.Error, ValueError) as exc:
        errors.append(f"could not inspect selected database schema: {exc}")

    if errors:
        result["error"] = "; ".join(errors)
    return result


def inspect(path: Path, repo: str, *, live: bool = False) -> dict | None:
    """Per-DB stats for one slug, read from a temp copy. None = unreadable."""
    repo_l = repo.lower()
    with tempfile.TemporaryDirectory() as td:
        copy = Path(td) / path.name
        if not _faithful_copy(path, copy):
            return None
        try:
            conn = open_existing(copy)
        except (FileNotFoundError, sqlite3.DatabaseError):
            return None
        try:
            try:
                # EVERY query below is inside this guard (PRR-003): a
                # partial/foreign sqlite file that happens to be named
                # history.db must be reported as unusable (None), never
                # crash the whole doctor command.
                if not _has_column(conn, "sync_state", "repo"):
                    return None
                pend = _has_column(conn, "sync_state", "full_sync_pending")
                floor = _has_column(conn, "sync_state", "listing_floor_active")
                error = _has_column(conn, "sync_state", "last_error")
                # Candidate selection must not let a malformed TEXT/INTEGER
                # state field merely look incomplete and fall out of the
                # winner set: doing so suppresses the staged preflight that
                # would report it as unreadable.  Check the columns present
                # in this (possibly legacy) shape before deriving readiness;
                # absent newer columns remain migration-compatible.
                state_columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(sync_state)")
                }
                storage_issues: list[tuple[str, int]] = []
                invalid_boolean_columns: set[str] = set()
                for column, (declared, not_null) in current_column_rules().get(
                    "sync_state", {}
                ).items():
                    if column not in state_columns or declared not in ("TEXT", "INTEGER"):
                        continue
                    allowed = (
                        ("text",) if declared == "TEXT" and not_null
                        else ("text", "null") if declared == "TEXT"
                        else ("integer",) if not_null
                        else ("integer", "null")
                    )
                    bad = conn.execute(
                        f"SELECT COUNT(*) FROM sync_state WHERE lower(repo) = ?"
                        f" AND typeof({_quote_ident(column)}) NOT IN"
                        f" ({', '.join(repr(value) for value in allowed)})",
                        (repo_l,),
                    ).fetchone()[0]
                    if bad:
                        storage_issues.append((column, int(bad)))
                for column in ("full_sync_pending", "listing_floor_active"):
                    if column not in state_columns:
                        continue
                    bad = conn.execute(
                        f"SELECT COUNT(*) FROM sync_state WHERE lower(repo) = ?"
                        f" AND typeof({_quote_ident(column)}) = 'integer'"
                        f" AND {_quote_ident(column)} NOT IN (0, 1)",
                        (repo_l,),
                    ).fetchone()[0]
                    if bad:
                        storage_issues.append((column, int(bad)))
                        invalid_boolean_columns.add(column)
                # The watermark has a deterministic freshest winner, but
                # readiness does not: a pending run or active listing floor
                # on *any* case spelling is an obligation that survives
                # `_fold_sync_state`.  Selecting only the winner's flags here
                # could rank a candidate complete and then reject its folded
                # staged copy, without trying a valid peer.  It could also
                # make an incomplete destination suppress the active-floor
                # fallback.  Inspect the same aggregate readiness that the
                # eventual fold preserves, while retaining the winner's
                # watermark for ranking.  A staged candidate is folded before
                # admission, so any non-empty completed-listing timestamp
                # survives its fold.  A live destination has not been folded,
                # however, and must have a non-empty completion timestamp on
                # every spelling before it suppresses the recovery fallback.
                # COALESCE matches the fold's (issues_since or "") ordering,
                # where NULL and empty tie.
                state_rows = conn.execute(
                    "SELECT issues_since, last_full_sync_at"
                    + (", full_sync_pending" if pend else "")
                    + (", listing_floor_active" if floor else "")
                    + (", last_error" if error else "")
                    + " FROM sync_state WHERE lower(repo) = ?"
                    " ORDER BY COALESCE(issues_since, '') DESC, rowid DESC",
                    (repo_l,),
                ).fetchall()
                state = state_rows[0] if state_rows else None
                items = conn.execute(
                    "SELECT COUNT(*) AS c FROM items WHERE lower(repo) = ?", (repo_l,)
                ).fetchone()["c"]
                garbled = _count_garbled(conn, repo_l)
                completed_rows = [
                    isinstance(row["last_full_sync_at"], str)
                    and bool(row["last_full_sync_at"])
                    for row in state_rows
                ]
                has_full_sync = bool(state_rows) and (
                    all(completed_rows) if live else any(completed_rows)
                )
                pending_sync = pend and any(
                    type(row["full_sync_pending"]) is int
                    and row["full_sync_pending"] == 1
                    for row in state_rows
                )
                active_floor = floor and any(
                    type(row["listing_floor_active"]) is int
                    and row["listing_floor_active"] == 1
                    for row in state_rows
                )
                candidate_complete = (
                    has_full_sync
                    and not pending_sync
                    and not active_floor
                )
                readiness_issue_columns = {
                    column for column, _count in storage_issues
                } & {
                    "last_full_sync_at",
                    "full_sync_pending",
                    "listing_floor_active",
                }
                complete = candidate_complete and not readiness_issue_columns
                journal_row = conn.execute("PRAGMA journal_mode").fetchone()
                journal_mode = (
                    journal_row[0].lower()
                    if journal_row is not None and isinstance(journal_row[0], str)
                    else None
                )
            except sqlite3.DatabaseError:
                return None
            result = {
                "path": str(path),
                "items": int(items),
                "garbled": int(garbled),
                "complete": complete,
                "issues_since": None if state is None else state["issues_since"],
                "listing_floor_active": bool(active_floor),
                "journal_mode": journal_mode,
                "journal_mode_scope": "inspection_copy_connection",
            }
            if storage_issues:
                bad_columns = {column for column, _count in storage_issues}
                storage_issue = "; ".join(
                    f"sync_state.{column} "
                    f"{'has an invalid boolean value' if column in invalid_boolean_columns else 'holds a divergent storage class'}"
                    f" in {count} row(s)"
                    for column, count in storage_issues
                )
                result["unreadable"] = True
                result["unreadable_reason"] = storage_issue
                # Keep a private selection class: malformed state stays
                # reported, but only a class that could compete blocks a
                # healthy peer.  A known pending/error, floor-free corpus is
                # neither complete nor fallback; a malformed full timestamp
                # or pending flag could still be complete, while a malformed
                # floor can still be fallback-only.
                if items <= 0:
                    selection_class = "none"
                # Known readiness facts constrain malformed fields: an
                # active floor can only compete as a fallback, and a known
                # pending, floor-free run cannot compete at all.  Do this
                # before treating a malformed timestamp or pending bit as an
                # unknown completed run.
                elif candidate_complete:
                    selection_class = "complete"
                elif active_floor:
                    selection_class = "fallback"
                elif pending_sync:
                    selection_class = (
                        "fallback"
                        if "listing_floor_active" in bad_columns else "none"
                    )
                elif (
                    "last_full_sync_at" in bad_columns
                    or (
                        "full_sync_pending" in bad_columns
                        and has_full_sync
                    )
                ):
                    selection_class = "complete"
                elif "listing_floor_active" in bad_columns:
                    selection_class = "fallback"
                else:
                    selection_class = "none"
                result["_selection_class"] = selection_class
                # Do not coerce arbitrary malformed SQLite values into the
                # user-visible watermark.  An INTEGER has no meaningful
                # ordering against an ISO TEXT watermark, so keep it as an
                # unreadable rejected candidate with the lowest comparison
                # key (AC13).  BLOBs and every other non-scalar selected
                # value have no safe freshness meaning and stay unknown.
                selection_key: str | None = None
                raw_issues_since = result["issues_since"]
                if type(raw_issues_since) in (int, float):
                    selection_key = ""
                result["_selection_key"] = selection_key
                result["_selection_unknown_watermark"] = (
                    "issues_since" in bad_columns
                    and raw_issues_since is not None
                    and not isinstance(raw_issues_since, str)
                    and type(raw_issues_since) not in (int, float)
                )
            return result
        finally:
            conn.close()


#: `sync_state` columns the fold and the adoption read (issue #56, AC4/AC5).
_REQUIRED_SYNC_STATE_COLUMNS = (
    "repo",
    "issues_since",
    "last_full_sync_at",
    "last_incr_sync_at",
    "last_error",
    "include_patches",
    "full_sync_pending",
)
#: The storage-class checks the migration-time fold needs BEFORE
#: init_schema runs (issue #56): (table, column, allowed typeof values).
#: The fold's closes-group merge reads edges.evidence as text, the per-item
#: revisions read calls int() on revisions.number, and the grouping and
#: aggregations read sync_state's key and TEXT columns — all reachable
#: from a pre-migration schema, so each check is gated on the column
#: existing. A NULL evidence is legal (no provenance recorded); a NULL
#: number is not (the DDL declares it NOT NULL).
_RAW_STORAGE_CLASS_CHECKS = (
    ("sync_state", "repo", ("text",)),
    ("sync_state", "issues_since", ("text", "null")),
    ("sync_state", "last_full_sync_at", ("text", "null")),
    ("sync_state", "last_incr_sync_at", ("text", "null")),
    ("sync_state", "last_error", ("text", "null")),
    ("sync_state", "include_patches", ("integer",)),
    ("revisions", "number", ("integer",)),
    ("edges", "evidence", ("text", "null")),
    # The migration's v8->v9 text backfill reads these three in Python
    # (db.py _backfill_text_refs: parse_path_refs / branch_number_tokens),
    # and the v6->v7 rebuild joins `pr_files.path` into `items.paths_text`
    # (db.py migrate_v6_to_v7), so a BLOB in any of them aborts the whole
    # command with an uncaught TypeError that no sqlite3.DatabaseError
    # handler converts — the round-6 reviewer's finding 2, the same class
    # as edges.evidence one column family over, and the final critic's
    # finding 1 (a v6 candidate with a BLOB pr_files.path killed the whole
    # doctor run, healthy sibling included, while its current-version twin
    # was refused cleanly). `path` is declared NOT NULL, so a NULL is a
    # fabricated state too.
    ("items", "head_ref", ("text", "null")),
    ("comments", "body", ("text", "null")),
    ("reviews", "body", ("text", "null")),
    ("pr_files", "path", ("text",)),
)


def _require_adoptable_schema(conn: sqlite3.Connection, path: Path,
                           repo: str) -> None:
    """Refuse a candidate whose schema cannot be adopted faithfully, BEFORE
    any store write (issue #56). Every read `consolidate` performs on the
    candidate is validated here — the `_COPY_TABLES` delete/copy loops, the
    per-item revisions read, the `sync_state` reads, and the wholesale
    `actors` copy — so a divergent schema is isolated as an unreadable
    candidate (recorded on the scan entry, the scan continues) instead of
    aborting the whole command: `sqlite3.Row` raises IndexError on a missing
    key and a missing table raises OperationalError, neither of which the
    sqlite3.DatabaseError handlers convert.

    Runs after `_MigratedCopy`'s optional migration, so an ordinary older
    candidate is repaired to the current shape first; only a genuinely
    divergent candidate refuses. Raises `_UnreadableCandidate` with the
    reason carried.
    """
    for table, _autoinc_pk in _COPY_TABLES:
        if not _table_exists(conn, table):
            raise _UnreadableCandidate(
                path, f"the candidate's schema lacks the {table} table")
    if not _table_exists(conn, "actors"):
        raise _UnreadableCandidate(
            path, "the candidate's schema lacks the actors table")
    # Column parity for every copied table (issue #56): the copy loops read
    # the candidate's columns into the store's, so a candidate lacking a
    # current column would be adopted with the store's defaults for it — a
    # truncated image (a candidate whose comments table lacked
    # author_association was probe-verified to be adopted with NULLs). A
    # candidate carrying EXTRA columns in a copied table fails the copy's
    # INSERT and is already converted to a refusal; extras in the
    # non-copied tables (sync_state, actors, revisions) are named
    # column-by-column and silently ignored — a same-version extra column
    # is recorded as a considered-not-filed boundary in the PR body.
    expected = current_table_columns()
    for table in [t for t, _pk in _COPY_TABLES] + ["actors"]:
        have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        missing = expected.get(table, set()) - have
        if missing:
            raise _UnreadableCandidate(
                path,
                f"the candidate's {table} table lacks the"
                f" {', '.join(sorted(missing))} column(s)")
    # ONE schema-derived rule for every column the adoption writes into the
    # store (issue #56): the DDL declares each column's type and
    # NULLability, so a divergent storage class is refused — TEXT holding a
    # BLOB or INTEGER, INTEGER holding text (items.number,
    # sync_state.rate_limit_remaining), and a NULL in a NOT NULL column
    # (revisions.valid_from, items.title), which the store's own DDL would
    # reject at the copy with an uncaught IntegrityError that aborts the
    # whole command (swarm-pr-review N-01/N-18). One derived rule replaces
    # the enumerated per-column checks that preceded it, three of which it
    # had made unreachable (N-14).
    # The required-column presence check runs BEFORE the derived rule: the
    # rule reads `sync_state`'s columns through PRAGMA-derived names, so a
    # candidate missing one of them would otherwise be refused by the rule's
    # generic "divergent storage class" message instead of by the specific
    # "sync_state lacks the X column" one (cubic review, PR #58). Presence
    # is the cheaper and more diagnosable fact, so it is asked first.
    state_cols = {row[1] for row in conn.execute("PRAGMA table_info(sync_state)")}
    for column in _REQUIRED_SYNC_STATE_COLUMNS:
        if column not in state_cols:
            raise _UnreadableCandidate(
                path, f"the candidate's sync_state lacks the {column} column")
    rules = current_column_rules()
    for table in sorted(rules):
        if table not in _ADOPTED_TABLES:
            continue
        for column, (declared, not_null) in sorted(rules[table].items()):
            if declared == "TEXT":
                # A NOT NULL TEXT column refuses NULL; a nullable one
                # admits it. `sync_state.repo` is a TEXT PRIMARY KEY whose
                # own DDL omits NOT NULL, and it needs no special case
                # here: the scope is `lower(repo) = ?`, which a NULL repo
                # can never satisfy, so such a row is outside the count
                # this rule makes — the fold's own `_text_value`
                # fail-closed is what refuses it (see the NOTE below).
                # Probe-verified inert by the round-2 final critic: with
                # the branch deleted the full suite is green.
                allowed = ("text",) if not_null else ("text", "null")
            elif declared == "INTEGER":
                allowed = ("integer",) if not_null else ("integer", "null")
            else:
                continue  # no declared type: the column carries anything
            # Scope the count to the rows the adoption actually copies:
            # `WHERE lower(repo) = ?`, exactly `_copy_table`'s predicate. A
            # table-wide count would refuse the whole candidate for
            # corruption in a repo the user is not consolidating — a scope
            # the adoption never reads (swarm-pr-review N-09). `actors` has
            # no repo column and IS copied wholesale, so it stays
            # whole-table.
            scope = "lower(repo) = ? AND " if table != "actors" else ""
            params = (repo,) if table != "actors" else ()
            bad = conn.execute(
                f"SELECT COUNT(*) FROM {_quote_ident(table)}"
                f" WHERE {scope}typeof({_quote_ident(column)}) NOT IN"
                f" ({', '.join(repr(a) for a in allowed)})",
                params).fetchone()[0]
            if bad:
                raise _UnreadableCandidate(
                    path,
                    f"the candidate's {table}.{column} holds a divergent"
                    f" storage class in {bad} row(s): refused, not adopted")
    # NOTE: TWO of the three guards that used to sit here are subsumed by
    # the derived rule above (swarm-pr-review N-14) — the flag-column guard
    # (both flag columns are INTEGER NOT NULL) and the TEXT-column guard
    # (the TEXT branch honours `not_null` for every column). Keeping them
    # would leave two unreachable enumerations of one column family to
    # drift apart.
    # The THIRD, the repo NULL/non-text guard, is NOT subsumed and is not
    # redundant either: this rule's scope is `lower(repo) = ?`, which a
    # NULL or non-text repo can never satisfy, so those rows are outside
    # the count it makes and no column-level `allowed` set can reach them.
    # Its backstop is separate — the fold's own `_text_value` fail-closed
    # (db.py), which the winner's consolidation runs through. That is also
    # why `sync_state.repo` needs no special case in the rule: the round-2
    # final critic proved such a branch inert and it was deleted. Disclosed
    # by the final critic's round-1 finding F2, and corrected again after
    # cubic's re-review (PR #58), which caught this NOTE still claiming all
    # three were subsumed.
    # `actors.login` is the global table's key: a TEXT PRIMARY KEY on a
    # rowid table permits NULL in SQLite, and the adoption's upsert never
    # matches one, so every re-adoption of such a candidate would append
    # another NULL-login row and grow the store's global actors table
    # without bound (swarm-pr-review N-06). The table has no repo column,
    # so the count is whole-table — exactly the scope the copy reads.
    null_login = conn.execute(
        "SELECT COUNT(*) FROM actors WHERE login IS NULL"
        " OR typeof(login) <> 'text'").fetchone()[0]
    if null_login:
        raise _UnreadableCandidate(
            path,
            f"the candidate's actors table holds {null_login} row(s) with a"
            f" NULL or non-text login: a fabricated actor key is refused,"
            " not adopted")


class _MigratedCopy:
    """Temp copy of a legacy DB, migrated to the current schema if needed
    and then case-folded for EVERY candidate version (issue #52).

    `connect`+`init_schema` runs the MIGRATIONS framework on the copy (case
    folds, adds full_sync_pending); the original is never opened for write.
    A candidate already at the current version never migrates, so without
    the explicit fold its dual-cased rows would still collide the adoption
    copy — `fold_repo_casings` runs on every copy (idempotent: a pre-v2
    candidate already folded inside migrate_v1_to_v2 is folded again as a
    no-op). The temp directory is removed on close (PRR-006: every
    --consolidate used to leak a full DB copy into the system temp dir).
    """

    def __init__(self, path: Path, repo: str) -> None:
        self._td = tempfile.mkdtemp(prefix="zaxbygraph-doctor-")
        self.repo = repo
        try:
            self.path = Path(self._td) / path.name
            if not _faithful_copy(path, self.path):
                raise _UnreadableCandidate(path, "the candidate could not be copied faithfully")
            version = None
            try:
                probe = sqlite3.connect(str(self.path))
                try:
                    version = int(probe.execute("PRAGMA user_version").fetchone()[0])
                finally:
                    probe.close()
            except sqlite3.DatabaseError as exc:
                raise _UnreadableCandidate(
                    path, "the candidate is not a readable database"
                ) from exc
            if version > CURRENT_USER_VERSION:
                # A candidate newer than this build cannot be adopted
                # faithfully: its schema carries facts this build does not
                # know, and the adoption would silently drop them (the
                # sync_state INSERT names the store's columns, so an extra
                # column is lost; _COPY_TABLES members fail their INSERT,
                # but actors/revisions extras are ignored). Refuse it the
                # way `snapshot` refuses a newer store (store_too_new) —
                # the policy existed at one surface and not its sibling
                # (issue #56, the claim-2 prior-art reconciliation).
                raise _UnreadableCandidate(
                    path,
                    f"the candidate's schema (user_version {version}) is newer"
                    f" than this build supports ({CURRENT_USER_VERSION})")
            self.migrated = version < CURRENT_USER_VERSION
            self.version = version
            # The candidate's OWN table set, captured before any migration
            # (issue #56, round-6 reviewer finding 1): `init_schema` recreates
            # every table the candidate's version predates, so after the
            # migration the adoption can no longer tell "the candidate never
            # had item_events" from "the candidate has item_events and they
            # are empty". The delete loop must know the difference: deleting
            # the store's rows for a table the candidate never had copies
            # zero rows back, which is the truncated-image outcome AC3
            # refuses — the same class the per-item revisions scoping
            # preserves (issue #40).
            self.raw_tables: frozenset[str] = frozenset()
            if self.migrated:
                # A pre-migration storage-class check for the shapes the
                # migration-time fold reads (issue #56): the fold runs
                # inside init_schema's migrate_v1_to_v2, which the
                # post-migration preflight cannot precede, so a divergent
                # value there aborts the whole command. The raw candidate's
                # schema is pre-migration, so every check is gated on the
                # table and column existing — a genuine v1 store carries
                # none of the divergent shapes.
                raw = sqlite3.connect(str(self.path))
                try:
                    self.raw_tables = frozenset(
                        r[0] for r in raw.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                            " AND name NOT LIKE 'sqlite_%'"
                        )
                    )
                    for table, column, allowed in _RAW_STORAGE_CLASS_CHECKS:
                        if not _table_exists(raw, table):
                            continue
                        raw_cols = {
                            row[1] for row in raw.execute(
                                f"PRAGMA table_info({table})")
                        }
                        if column not in raw_cols:
                            continue
                        bad = raw.execute(
                            f"SELECT COUNT(*) FROM {table}"
                            f" WHERE typeof({column}) NOT IN"
                            f" ({', '.join(repr(a) for a in allowed)})"
                        ).fetchone()[0]
                        if bad:
                            raise _UnreadableCandidate(
                                path,
                                f"the candidate's {table}.{column} holds a"
                                f" divergent storage class in {bad} row(s):"
                                " refused, not adopted")
                finally:
                    raw.close()
            conn = connect(self.path)
            try:
                # Candidate journal state is not adopted evidence. Remove it
                # before migration can seed a pre-created table and execute an
                # attached trigger. DROP TABLE does not fire SQL triggers;
                # disabling foreign keys also prevents implicit FK actions.
                conn.execute("PRAGMA foreign_keys = OFF")
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute("DROP TABLE IF EXISTS change_events")
                    conn.execute("DROP TABLE IF EXISTS change_repos")
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
                conn.execute("PRAGMA foreign_keys = ON")
                if self.migrated:
                    init_schema(conn)
                # One structural preflight for everything the adoption reads
                # from the candidate (issue #56): an ordinary older
                # candidate was just migrated to the current shape, so this
                # refuses only genuinely divergent schemas — before any
                # store write and before the fold sees them.
                _require_adoptable_schema(conn, path, self.repo)
                # Scope the fold's `sync_state` half to the consolidated
                # identity, so a malformed row for a repo this adoption
                # never copies cannot refuse the candidate — the same
                # isolation the repo-scoped storage-class count gives
                # (swarm-pr-review N-09; cubic review, PR #58).
                fold_repo_casings(conn, self.repo)
                conn.commit()
            except sqlite3.DatabaseError as exc:
                # A candidate whose schema diverges from the tool's can still
                # defeat the fold (e.g. a missing unique index behind an ON
                # CONFLICT target). The fold runs on the temp copy only, so
                # the candidate is reported unusable — one divergent
                # candidate must never abort the whole scan (issue #53,
                # review PRR-005; base adopted such candidates).
                raise _UnreadableCandidate(
                    path, f"the candidate's schema defeated the fold: {exc}"
                ) from exc
            finally:
                conn.close()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        shutil.rmtree(self._td, ignore_errors=True)


@contextmanager
def _migrated_copy(path: Path, repo: str):
    """Context manager yielding the migrated temp copy (issue #56).

    Yields the `_MigratedCopy` itself, not just its path: the adoption
    needs the copy's pre-migration facts (`raw_tables`, `migrated`), which
    the migration itself destroys. `repo` scopes the preflight's
    storage-class counts to the rows the adoption copies."""
    copy = _MigratedCopy(path, repo)
    try:
        yield copy
    finally:
        copy.close()


def _copy_table(
    src: sqlite3.Connection,
    dst: sqlite3.Connection,
    table: str,
    autoinc_pk: str | None,
    repo_l: str,
    *,
    or_ignore: bool = False,
) -> None:
    """Copy one repo-keyed table from the candidate into the store.

    Column names come from the CANDIDATE's own `PRAGMA table_info` output,
    so they are untrusted text until quoted: a divergent name that is a
    reserved word (`order`, `index`) would otherwise parse as SQL and abort
    the whole command (issue #53, review PRR-005 — the same defect the
    fold's quoting closes, in the copy loop the fold runs after). A
    divergence the quoting cannot absorb (an extra column the store lacks)
    raises sqlite3.DatabaseError, which the caller converts to an unusable
    candidate rather than a crash.
    """
    cols = [row[1] for row in src.execute(f"PRAGMA table_info({table})")]
    if autoinc_pk is not None:
        cols = [c for c in cols if c != autoinc_pk]
    if not cols:
        return
    quoted = [_quote_ident(c) for c in cols]
    if "repo" in cols:
        select_cols = ", ".join(
            "lower(repo)" if c == "repo" else q for c, q in zip(cols, quoted)
        )
    else:
        select_cols = ", ".join(quoted)
    placeholders = ", ".join("?" for _ in cols)
    # Ordered by the omitted pk (issue #25): destination ids are fresh, so
    # insertion order is the only place the source sequence survives —
    # deterministic for the omit-pk tables.
    order_by = f" ORDER BY {_quote_ident(autoinc_pk)}" if autoinc_pk else ""
    rows = src.execute(
        f"SELECT {select_cols} FROM {_quote_ident(table)}"
        + (" WHERE lower(repo) = ?" if "repo" in cols else "")
        + order_by,
        (repo_l,) if "repo" in cols else (),
    ).fetchall()
    insert_sql = (
        f"INSERT{' OR IGNORE' if or_ignore else ''} INTO"
        f" {_quote_ident(table)} ({', '.join(quoted)}) "
        f"VALUES ({placeholders})"
    )
    dst.executemany(insert_sql, [tuple(r) for r in rows])


def _rechecked_sync_state(
    conn: sqlite3.Connection, repo_l: str
) -> tuple[str, bool, bool]:
    """Return freshest watermark, aggregate completeness, and active floor.

    This is deliberately stricter than reading one ordered row.  A legacy DB
    may contain case-variant sync_state rows; while the destination is live we
    must not let a fresh clean spelling hide an older spelling's error,
    pending marker, or recovery floor.  `_MigratedCopy` folds its staged
    source before this is called, but the same aggregate rule keeps the race
    check faithful for both sides.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(sync_state)")}
    if "repo" not in columns:
        return "", False, False
    states = conn.execute(
        "SELECT issues_since, last_full_sync_at, "
        + ("full_sync_pending" if "full_sync_pending" in columns else "0")
        + " AS full_sync_pending, "
        + ("listing_floor_active" if "listing_floor_active" in columns else "0")
        + " AS listing_floor_active FROM sync_state WHERE lower(repo) = ?"
        " ORDER BY COALESCE(issues_since, '') DESC, rowid DESC",
        (repo_l,),
    ).fetchall()
    if not states:
        return "", False, False
    freshest = states[0]["issues_since"]
    watermark = freshest if isinstance(freshest, str) else ""
    complete = all(
        isinstance(row["last_full_sync_at"], str)
        and bool(row["last_full_sync_at"])
        and row["full_sync_pending"] == 0
        and row["listing_floor_active"] == 0
        for row in states
    )
    has_active_floor = any(row["listing_floor_active"] == 1 for row in states)
    return watermark, complete, has_active_floor


def _staged_item_count(conn: sqlite3.Connection, repo_l: str) -> int:
    """Return the live item count for one folded repo spelling."""
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM items WHERE lower(repo) = ?", (repo_l,)
        ).fetchone()[0]
    )


def _destination_admission_snapshot(
    conn: sqlite3.Connection, repo_l: str
) -> tuple[str, bool, int]:
    """Capture the readiness facts that a legacy migration may rewrite."""
    issues_since, complete, _has_active_floor = _rechecked_sync_state(conn, repo_l)
    return issues_since, complete, _staged_item_count(conn, repo_l)


def _validate_staged_admission(
    src: sqlite3.Connection,
    dst: sqlite3.Connection,
    repo_l: str,
    *,
    fallback: bool,
    validate_winner: bool,
    destination_snapshot: tuple[str, bool, int] | None = None,
) -> None:
    """Revalidate a staged candidate against the destination under its lock.

    The scanner's state and item count are only an initial observation.  A
    candidate may lose either before its staged copy is admitted, and legacy
    destinations must be refused before a schema migration folds case variants
    into a misleadingly complete row.
    """
    candidate_since, candidate_complete, candidate_has_floor = _rechecked_sync_state(
        src, repo_l
    )
    if destination_snapshot is None:
        destination_snapshot = _destination_admission_snapshot(dst, repo_l)
    destination_since, destination_complete, destination_items = destination_snapshot
    candidate_items = _staged_item_count(src, repo_l)
    if fallback:
        if validate_winner and not candidate_has_floor:
            raise _FallbackRejected(
                "fallback candidate no longer has an active listing floor"
            )
        if validate_winner and candidate_items <= 0:
            raise _FallbackRejected(
                "fallback candidate no longer contains items for this repository"
            )
        if destination_complete or (
            destination_items > 0 and destination_since >= candidate_since
        ):
            raise _FallbackRejected(
                "fallback candidate is not strictly fresher than the destination"
            )
        return
    if validate_winner and not candidate_complete:
        raise _AdoptionRejected(
            "candidate is no longer a complete, floor-free corpus"
        )
    if validate_winner and candidate_items <= 0:
        raise _AdoptionRejected(
            "candidate no longer contains items for this repository"
        )
    if (
        validate_winner
        and destination_complete
        and destination_since > candidate_since
    ):
        raise _AdoptionRejected(
            "complete candidate is not strictly fresher than the destination"
        )


def _reset_case_fold_identities(conn: sqlite3.Connection) -> None:
    """Invalidate initialized identities whose evidence the fold may change.

    Keep candidates in SQLite, rather than accumulating an unbounded repo list
    in Python. Case variants cover collision-loser deletion, folded-key
    deduplication, and closes provenance merges. The fold also deduplicates
    revisions and closes pairs even without a case variant.
    """
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS zc_doctor_fold_repos "
                 "(repo TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM zc_doctor_fold_repos")
    tables = [table for table, _clause, _order in _FOLD_TABLES
              if table != "sync_pending"] + ["edges", "reviews"]
    for table in tables:
        if not _table_exists(conn, table):
            continue
        conn.execute(
            "INSERT OR IGNORE INTO zc_doctor_fold_repos(repo) "
            "SELECT c.repo FROM change_repos AS c WHERE EXISTS ("
            f"SELECT 1 FROM {_quote_ident(table)} AS evidence "
            "WHERE lower(evidence.repo) = lower(c.repo) "
            "AND evidence.repo <> lower(evidence.repo))"
        )
    conn.execute(
        "INSERT OR IGNORE INTO zc_doctor_fold_repos(repo) "
        "SELECT c.repo FROM change_repos AS c WHERE EXISTS ("
        "SELECT 1 FROM revisions AS r WHERE lower(r.repo) = lower(c.repo) "
        "GROUP BY r.repo, r.number, r.entity, r.entity_id, r.kind, r.origin, "
        "r.content, r.valid_from, r.valid_to HAVING COUNT(*) > 1)"
    )
    conn.execute(
        "INSERT OR IGNORE INTO zc_doctor_fold_repos(repo) "
        "SELECT c.repo FROM change_repos AS c WHERE EXISTS ("
        "SELECT 1 FROM edges AS e WHERE lower(e.repo) = lower(c.repo) "
        "AND e.rel = 'closes' GROUP BY lower(e.repo), e.src_type, e.src_id, "
        "e.dst_type, e.dst_id HAVING COUNT(*) > 1)"
    )
    for (repo,) in conn.execute("SELECT repo FROM zc_doctor_fold_repos"):
        if conn.execute(
            "SELECT 1 FROM sync_state WHERE repo = ? "
            "UNION ALL SELECT 1 FROM items WHERE repo = ? LIMIT 1", (repo, repo)
        ).fetchone():
            changes.reset_repo(conn, repo)
        else:
            # A legacy alias may have a journal but no exact-spelling corpus.
            # Remove its identity so it cannot later revive an old cursor.
            conn.execute("DELETE FROM change_events WHERE repo = ?", (repo,))
            conn.execute("DELETE FROM change_repos WHERE repo = ?", (repo,))


def _seed_case_fold_identities(conn: sqlite3.Connection) -> None:
    """Establish folded identities for affected item-only repositories."""
    for (repo,) in conn.execute("SELECT repo FROM zc_doctor_fold_repos"):
        folded = conn.execute("SELECT lower(?)", (repo,)).fetchone()[0]
        if conn.execute(
            "SELECT 1 FROM sync_state WHERE repo = ? "
            "UNION ALL SELECT 1 FROM items WHERE repo = ? LIMIT 1", (folded, folded)
        ).fetchone():
            changes.ensure_repo(conn, folded)
        if repo != folded and not conn.execute(
            "SELECT 1 FROM sync_state WHERE repo = ? "
            "UNION ALL SELECT 1 FROM items WHERE repo = ? LIMIT 1", (repo, repo)
        ).fetchone():
            conn.execute("DELETE FROM change_events WHERE repo = ?", (repo,))
            conn.execute("DELETE FROM change_repos WHERE repo = ?", (repo,))


def consolidate(
    store_db: Path,
    path: Path,
    repo: str,
    *,
    fallback: bool = False,
    validate_winner: bool = False,
) -> tuple[int, int, list[str]]:
    """Adopt one candidate into the store: REPLACE-THE-SLUG, revisions scoped per item.

    One transaction: delete every store row whose repo is the folded slug,
    then insert the candidate's rows with repo lowered - omitting
    synthetic-pk columns (comments.pk with its AUTOINCREMENT, edges.id,
    fetch_log.id, revisions.id) so they re-assign, keeping GitHub-assigned
    ids (items.id, releases.id, reviews.id). sync_state is replaced and counts recomputed. Plain
    INSERTs only: post-delete there is nothing to conflict with, and
    INSERT OR REPLACE's double-unique semantics could silently drop rows.

    Snapshot provenance (issue #34) is dropped by consolidation on
    purpose: the merged corpus is not the pulled snapshot, so
    `snapshot.*` meta keys are deleted from the target and `status`
    reports no snapshot provenance afterward. (Disclosure per plan v4,
    critic round 1 finding 6.)

    Revisions (issue #40) are the exception to replace-the-slug: the
    candidate's `revisions` table is an OBSERVATION, not the truth —
    a pre-v8 candidate migrated in by _MigratedCopy carries an empty,
    backfill-impossible table, so deleting the store's history for items
    the candidate never observed destroys evidence that cannot be
    re-derived (edit history is unobservable after the fact; ingest is
    append-only and this loop is the only revisions DELETE in the tree).
    The delete is therefore scoped per item: covered items (the candidate
    has rows for them) whose candidate rows are payload-identical to the
    stored rows are left untouched (a same-candidate re-adoption writes
    no rows and deletes none); covered items with different rows are
    replaced (within-item depth loss for a shallower candidate remains a
    recorded boundary — the candidate's rows are a real observation for
    that item); uncovered numbers' history is preserved. Returns
    (adopted_rows, preserved_rows, preserved_tables): adopted = rows copied
    from the candidate; preserved = stored rows for numbers the candidate
    holds no revision rows for (a payload-identical covered number is a
    no-op — its rows are neither adopted nor preserved); preserved_tables =
    the repo-keyed tables the candidate's version never had, whose store
    rows are kept rather than replaced.

    The same preservation rule covers every other table the candidate's
    VERSION never had (issue #56, round-6 reviewer finding 1):
    `_MigratedCopy` migrates a legacy candidate, which recreates the
    tables that version predates — and BACKFILLS some of them from the
    candidate's own payload (v6→v7 `assignees`/`issue_field_values` from
    `raw_json`, v8→v9 `item_path_refs`/`item_signatures` from text) — so
    the post-migration preflight cannot see the absence and the
    unconditional delete would remove the store's rows for them while the
    copy brought the backfilled rows back: the truncated-image outcome
    AC3 refuses, on the tool's primary input class (legacy DBs).
    `_MigratedCopy.raw_tables` records the candidate's own table set before
    the migration; a table outside it is preserved — neither deleted nor
    copied (round-7 reviewer finding 1: the migration's backfill populates
    it, so copying it would collide with the store's preserved rows and
    refuse a genuine candidate) — and named in the envelope's
    `tables_preserved`, so the report says what happened instead of claiming
    a clean replace.

    `validate_winner` is doctor-only admission control.  The public folding
    primitive remains usable for historical/snapshot maintenance callers that
    intentionally consolidate an equal watermark or a minimal fixture; doctor
    passes it after its scan so the staged candidate is checked again under
    the destination lock before a user-visible adoption.
    """
    repo_l = repo.lower()
    preserved_tables: list[str] = []
    with _migrated_copy(path, repo_l) as copy:
        src = open_existing(copy.path)
        dst = connect(store_db)
        try:
            # `init_schema` migrates legacy stores and its v1 migration folds
            # case variants.  Refuse a stale fallback before that write, or a
            # newer complete spelling could erase an older NULL completion and
            # leave a rejected doctor run having changed the destination.
            destination_version = int(
                dst.execute("PRAGMA user_version").fetchone()[0]
            )
            has_legacy_sync_state = dst.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = 'sync_state'"
            ).fetchone() is not None
            legacy_destination_snapshot: tuple[str, bool, int] | None = None
            if (
                destination_version < CURRENT_USER_VERSION
                and has_legacy_sync_state
                and (fallback or validate_winner)
            ):
                legacy_destination_snapshot = _destination_admission_snapshot(
                    dst, repo_l
                )
                _validate_staged_admission(
                    src,
                    dst,
                    repo_l,
                    fallback=fallback,
                    validate_winner=validate_winner,
                    destination_snapshot=legacy_destination_snapshot,
                )
            init_schema(dst)  # the store may not exist yet; doctor may create it
            dst.execute("BEGIN IMMEDIATE")
            try:
                if fallback or validate_winner:
                    # The candidate was inspected before doctor took the
                    # destination's sync lock. Read the actual staged copy
                    # here rather than trusting that earlier observation.
                    # The live destination is deliberately rechecked BEFORE
                    # folding: a newer clean casing must not hide an older
                    # casing that never completed a listing when deciding
                    # whether an active-floor fallback may replace it.
                    _validate_staged_admission(
                        src,
                        dst,
                        repo_l,
                        fallback=fallback,
                        validate_winner=validate_winner,
                        destination_snapshot=legacy_destination_snapshot,
                    )
                # The live destination is not a staged copy.  Normalize all
                # case variants inside this same transaction AFTER admission
                # and before every exact-repo preservation/delete below, so a
                # duplicate spelling cannot strand its floor, error, or retry
                # obligation during an otherwise successful adoption.  A
                # rejected winner rolls this fold back with the transaction.
                try:
                    _reset_case_fold_identities(dst)
                    fold_repo_casings(dst, repo_l)
                    _seed_case_fold_identities(dst)
                except sqlite3.DatabaseError as exc:
                    # This is the live destination, not a staged candidate:
                    # report a safe refusal rather than letting malformed
                    # case-split state escape the CLI as an internal error.
                    # The surrounding transaction rolls back every partial
                    # fold write before doctor exposes the reason.
                    raise _DestinationRejected(
                        "destination cannot be safely case-folded: " + str(exc)
                    ) from exc
                # Capture actor owners before child rows are replaced. Only
                # actors whose merged values change need tracking; the source
                # contains the entire global actor table, often mostly equal.
                src_actor_cols = {
                    row[1] for row in src.execute("PRAGMA table_info(actors)")
                }
                carries_bot = "is_bot" in src_actor_cols
                bulk_fallback = False
                dst.execute("SAVEPOINT doctor_actor_capture")
                try:
                    changes.begin_tracking(dst)
                    actor_rows = src.execute(
                        "SELECT login, html_url"
                        + (", is_bot" if carries_bot else "") + " FROM actors"
                    )
                    try:
                        for row in actor_rows:
                            current = dst.execute(
                                "SELECT html_url, is_bot FROM actors WHERE login = ?",
                                (row[0],),
                            ).fetchone()
                            bot = int(row[2]) if carries_bot else 0
                            if (current is None or current[0] != row[1]
                                    or max(current[1] or 0, bot) != (current[1] or 0)):
                                changes.capture_actor(dst, row[0])
                    finally:
                        actor_rows.close()
                except changes.TrackerCapacity:
                    dst.execute("ROLLBACK TO SAVEPOINT doctor_actor_capture")
                    bulk_fallback = True
                dst.execute("RELEASE SAVEPOINT doctor_actor_capture")
                if bulk_fallback:
                    # The target is always reset. Stream every other existing
                    # identity through fixed-size scratch in the same outer
                    # transaction, before any adoption or actor merge.
                    dst.execute("UPDATE change_repos SET comparison_digest = NULL")
                    # Select one unprocessed identity at a time so updates do
                    # not mutate a live cursor's source table.
                    while True:
                        row = dst.execute(
                            "SELECT repo FROM change_repos WHERE repo != ? "
                            "AND comparison_digest IS NULL ORDER BY repo LIMIT 1",
                            (repo_l,),
                        ).fetchone()
                        if row is None:
                            break
                        affected_repo = row[0]
                        before = capture_bulk(dst, affected_repo)
                        dst.execute(
                            "UPDATE change_repos SET comparison_digest = ? WHERE repo = ?",
                            (before.digest, affected_repo),
                        )
                # The store's own recovery floor for this repo, captured
                # BEFORE the copy loop replaces sync_state (issue #65 AC1):
                # adoption folds the EARLIEST unresolved floor of the store
                # and the candidate, because a floor is an obligation to
                # re-drain a window — dropping either side would let the next
                # sync drain from the watermark and seal a window neither run
                # quiesced.
                prior_floor = dst.execute(
                    "SELECT listing_floor, listing_floor_active FROM sync_state"
                    " WHERE repo = ?",
                    (repo_l,),
                ).fetchone()
                for table, autoinc_pk in _COPY_TABLES:
                    if table == "revisions":
                        continue  # per-item scoping below (issue #40)
                    # A version-0 stamp means "before the v1 schema", which
                    # the migration chain treats as v1 (its first target is
                    # 2); clamp so a v1-shaped store stamped 0 is not read as
                    # predating every table.
                    stamped = max(copy.version, 1)
                    never_had = (table not in copy.raw_tables and copy.migrated)
                    stamp_predates = (
                        stamped < _TABLE_INTRODUCED_VERSION.get(table, 1))
                    if never_had or stamp_predates:
                        # Either the candidate's schema never carried the
                        # table (the migration recreated it), or its version
                        # predates the table's slot while the schema DOES
                        # carry it — an interrupted-upgrade remnant, because
                        # init_schema commits the current schema DDL and only
                        # then runs the migration chain, so a crash between
                        # them leaves the newer tables present under the old
                        # stamp. Deleting the store's rows for either shape
                        # and copying nothing back is the truncated image
                        # AC19 refuses (round-9 reviewer finding 1) — BUT the
                        # migration BACKFILLS several of these tables from the
                        # candidate's own payload (v6→v7 assignees /
                        # issue_field_values from raw_json, v8→v9
                        # item_path_refs / item_signatures from the bodies),
                        # so a candidate that DID make an observation must
                        # have it adopted rather than silently dropped
                        # (swarm-pr-review N-02/N-05). Preserve the store's
                        # rows only when the candidate holds none for this
                        # repo — the interrupted-upgrade signature, since the
                        # migration that would have populated the table never
                        # ran — and otherwise adopt the candidate's rows
                        # normally.
                        cand_rows = src.execute(
                            f"SELECT COUNT(*) FROM {_quote_ident(table)}"
                            " WHERE lower(repo) = ?", (repo_l,)).fetchone()[0]
                        if cand_rows:
                            # fall through to the replace below
                            pass
                        else:
                            preserved_tables.append(table)
                            continue
                    if table == "sync_pending":
                        # Open retry obligations the STORE owes are never
                        # dropped (PR #76 review PRR-019): the copy below
                        # unions the candidate's rows in with OR IGNORE
                        # instead of replace-the-slug, so an adopted corpus
                        # keeps every number the next sync still owes a
                        # retry — and reports the debt instead of silently
                        # forgetting it.
                        continue
                    dst.execute(
                        f"DELETE FROM {_quote_ident(table)} WHERE repo = ?",
                        (repo_l,)
                    )
                # Capture the store's markers BEFORE its sync_state row is
                # replaced: open obligations below re-impose them on top of
                # the candidate's state (PR #76 review PRR-019).
                prior_state = dst.execute(
                    "SELECT full_sync_pending, last_error FROM sync_state"
                    " WHERE repo = ?",
                    (repo_l,),
                ).fetchone()
                dst.execute("DELETE FROM sync_state WHERE repo = ?", (repo_l,))

                # Snapshot provenance (issue #34) drops on consolidation:
                # the merged corpus is not the pulled snapshot, and the
                # meta table is global (not repo-scoped like the tables
                # above), so the keys are removed directly.
                dst.execute("DELETE FROM meta WHERE key LIKE 'snapshot.%'")

                # Issue #40: revisions adopt per item. A covered number
                # (the candidate has revision rows for it) whose candidate
                # rows are payload-identical to the stored rows is skipped
                # entirely (AC6: a same-candidate re-adoption is a no-op); a
                # covered number with different rows is replaced; numbers
                # with no candidate rows are never touched (AC1/AC2). One
                # indexed pass over the candidate's rows, grouped per number
                # here — the per-item lower(repo) query shape full-scans the
                # table (review PRR-006). repo = ? is exact: revisions rows
                # are only written with the folded slug (ingest via
                # validate_slug, consolidation via lower()).
                rev_payload_cols = (
                    "entity", "entity_id", "kind", "origin", "content",
                    "valid_from", "valid_to",
                )
                covered_rows: dict[int, list] = {}
                try:
                    for row in src.execute(
                        "SELECT number, " + ", ".join(rev_payload_cols)
                        + " FROM revisions WHERE repo = ? ORDER BY number, id",
                        (repo_l,),
                    ):
                        covered_rows.setdefault(int(row[0]), []).append(
                            tuple(row[1:])
                        )
                except (ValueError, TypeError) as exc:
                    # A TEXT (or NULL) revisions.number is a fabricated
                    # value the per-item read cannot take (SQLite's dynamic
                    # typing stores it despite the INTEGER declaration), and
                    # int() raises ValueError/TypeError — neither is a
                    # sqlite3.DatabaseError, so it would abort the whole
                    # command (issue #56; implementation-review round-3
                    # finding 3). Isolate the candidate instead.
                    raise _UnreadableCandidate(
                        path,
                        f"the candidate's revisions.number is not an integer:"
                        f" {exc!r}"
                    ) from exc
                store_revs_before = dst.execute(
                    "SELECT COUNT(*) FROM revisions WHERE repo = ?", (repo_l,)
                ).fetchone()[0]
                adopted_rows = 0
                covered_stored = 0
                for number in sorted(covered_rows):
                    cand_rows = covered_rows[number]
                    stored_rows = dst.execute(
                        "SELECT " + ", ".join(rev_payload_cols)
                        + " FROM revisions WHERE repo = ? AND number = ?"
                        " ORDER BY id",
                        (repo_l, number),
                    ).fetchall()
                    covered_stored += len(stored_rows)
                    if cand_rows == [tuple(r) for r in stored_rows]:
                        continue  # same observation: no-op (AC6); its rows
                        # are neither adopted nor preserved
                    dst.execute(
                        "DELETE FROM revisions WHERE repo = ? AND number = ?",
                        (repo_l, number),
                    )
                    insert_sql = (
                        f"INSERT INTO revisions ({', '.join(rev_payload_cols)}, repo, number) "
                        f"VALUES ({', '.join('?' for _ in rev_payload_cols)}, ?, ?)"
                    )
                    try:
                        dst.executemany(
                            insert_sql,
                            [tuple(r) + (repo_l, number) for r in cand_rows],
                        )
                    except sqlite3.DatabaseError as exc:
                        # The candidate's revisions rows can carry a value
                        # the STORE's DDL rejects — a NULL in a NOT NULL
                        # column such as valid_from/valid_to, which the
                        # schema-wide preflight cannot see because the
                        # candidate's own divergent DDL declares the column
                        # nullable. IntegrityError is a sqlite3.DatabaseError
                        # but NOT one the outer `except BaseException`
                        # converts: it would escape consolidate() and
                        # doctor() and lose the whole scan, healthy sibling
                        # included (swarm-pr-review N-01). The adoption is one
                        # transaction, so nothing has been written; report the
                        # candidate unusable, exactly as _copy_table does.
                        raise _UnreadableCandidate(
                            path,
                            f"the candidate's revisions rows cannot be written"
                            f" into the store: {exc}",
                        ) from exc
                    adopted_rows += len(cand_rows)
                # Preserved = stored rows for numbers the candidate holds no
                # revision rows for: store total minus EVERY covered number's
                # stored rows, counted BEFORE the skip decision (so a
                # payload-identical skip is neither adopted nor preserved).
                # Arithmetic replaces the unbounded NOT IN placeholder list,
                # which hit SQLite's host-parameter ceiling (review PRR-005).
                preserved_rows = store_revs_before - covered_stored

                for table, autoinc_pk in _COPY_TABLES:
                    if table == "revisions":
                        continue  # adopted per item above (issue #40)
                    if table in preserved_tables:
                        # The same set the delete loop preserved (issue #56,
                        # round-7 reviewer finding 1): the candidate holds no
                        # rows for this repo in a table its version never
                        # populated, so there is nothing to copy and the
                        # store's rows stand. A table the candidate DID
                        # observe — including the rows the migration
                        # backfilled from its own payload — is not in the
                        # set and is adopted here (swarm-pr-review N-02).
                        continue
                    try:
                        _copy_table(
                            src, dst, table, autoinc_pk, repo_l,
                            # The store's rows were kept above (PR #76
                            # review PRR-019): union the candidate's in,
                            # never conflicting with an obligation the
                            # store already owes.
                            or_ignore=(table == "sync_pending"),
                        )
                    except sqlite3.DatabaseError as exc:
                        # A candidate whose schema diverges from the tool's
                        # can defeat the copy as well as the fold (an extra
                        # column, a missing one, a missing unique index
                        # behind an ON CONFLICT). The whole adoption is one
                        # transaction, so nothing has been written; report
                        # the candidate unusable rather than aborting the
                        # command (issue #53, review PRR-005 — base adopted
                        # such candidates for some tables).
                        raise _UnreadableCandidate(
                            path,
                            f"the candidate's schema defeated the copy: {exc}",
                        ) from exc

                # The copy is case-folded before this point, so the folded
                # slug has exactly one sync_state row; the ordering keeps
                # the read deterministic even if that ever changes.
                state = src.execute(
                    "SELECT * FROM sync_state WHERE lower(repo) = ?"
                    " ORDER BY COALESCE(issues_since, '') DESC, rowid DESC LIMIT 1",
                    (repo_l,),
                ).fetchone()
                if state is not None:
                    dst.execute(
                        "INSERT INTO sync_state(repo, issues_since, last_full_sync_at,"
                        " last_incr_sync_at, last_error, include_patches,"
                        " full_sync_pending) VALUES (?,?,?,?,?,?,?)",
                        (
                            repo_l,
                            state["issues_since"],
                            state["last_full_sync_at"],
                            state["last_incr_sync_at"],
                            state["last_error"],
                            state["include_patches"],
                            state["full_sync_pending"],
                        ),
                    )
                    # The candidate may predate schema v4: copy the rate-limit
                    # columns only when the source actually carries them, so
                    # consolidation never silently nulls newer state. fetch_source
                    # (schema v11, issue #48) carries the same way: a pre-v11
                    # candidate leaves the column NULL (unset → the documented
                    # graphql default), a post-v11 candidate's recorded profile
                    # adopts with the row.
                    src_cols = {
                        row[1] for row in src.execute("PRAGMA table_info(sync_state)")
                    }
                    rate_cols = ("rate_limit_remaining", "rate_limit_reset_at")
                    if set(rate_cols) <= src_cols:
                        dst.execute(
                            "UPDATE sync_state SET rate_limit_remaining = ?,"
                            " rate_limit_reset_at = ? WHERE repo = ?",
                            (
                                state["rate_limit_remaining"],
                                state["rate_limit_reset_at"],
                                repo_l,
                            ),
                        )
                    if "fetch_source" in src_cols:
                        dst.execute(
                            "UPDATE sync_state SET fetch_source = ? WHERE repo = ?",
                            (state["fetch_source"], repo_l),
                        )
                    cand_floor = (
                        state["listing_floor"]
                        if "listing_floor_active" in src_cols else None
                    )
                    cand_floor_active = bool(
                        state["listing_floor_active"]
                    ) if "listing_floor_active" in src_cols else False
                else:
                    # A candidate with no sync_state row still folds the
                    # STORE's floor: the row was deleted above, and losing an
                    # active floor would let the next sync drain from the
                    # watermark and seal a window no run quiesced.
                    cand_floor, cand_floor_active = None, False
                store_floor = (
                    prior_floor["listing_floor"]
                    if prior_floor is not None else None
                )
                store_floor_active = bool(
                    prior_floor["listing_floor_active"]
                ) if prior_floor is not None else False
                active = store_floor_active or cand_floor_active
                floor: str | None = None
                if active:
                    # A NULL active floor means "from the beginning" — it
                    # subsumes any timestamp, exactly as the sync's own
                    # floor read treats it. Otherwise the earliest
                    # unresolved window wins.
                    if (store_floor_active and store_floor is None) or (
                        cand_floor_active and cand_floor is None
                    ):
                        floor = None
                    else:
                        stamps = [
                            f for f, on in (
                                (store_floor, store_floor_active),
                                (cand_floor, cand_floor_active),
                            ) if on and isinstance(f, str)
                        ]
                        floor = min(stamps) if stamps else None
                if active or prior_floor is not None:
                    # An upsert: a candidate with no sync_state row left no
                    # row to fold into, and dropping the store's floor there
                    # would be the very loss this fold exists to prevent.
                    # recount() below fills the count columns either way.
                    dst.execute(
                        "INSERT INTO sync_state(repo, listing_floor,"
                        " listing_floor_active) VALUES (?, ?, ?)"
                        " ON CONFLICT(repo) DO UPDATE SET"
                        " listing_floor = excluded.listing_floor,"
                        " listing_floor_active = excluded.listing_floor_active",
                        (repo_l, floor, 1 if active else 0),
                    )
                # Open retry obligations survive WITH their markers
                # (PR #76 review PRR-019): the candidate's clean sync_state
                # must not launder debts the store still owes. The obligation
                # rows were unioned above; status reads the marker, so an
                # adopted corpus that still owes a retry reads incomplete
                # (and keeps the store's error text when the candidate
                # carries none) until a clean sync discharges it.
                pending_cols = {
                    r[1] for r in dst.execute("PRAGMA table_info(sync_pending)")
                }
                # An interrupted full sync can leave ONLY the marker and
                # the error — a full run sets full_sync_pending before it
                # walks anything, so an early failure writes no pending row
                # at all. Those must survive a clean candidate too,
                # independently of sync_pending (PR #76 review N1), or the
                # adopted corpus reads complete and the next sync
                # tail-walks instead of re-walking the corpus it never
                # finished.
                prior_flag = (
                    int(prior_state["full_sync_pending"] or 0)
                    if prior_state is not None else 0
                )
                prior_error = (
                    prior_state["last_error"]
                    if prior_state is not None else None
                )
                open_n = 0
                if "number" in pending_cols:
                    open_n = dst.execute(
                        "SELECT COUNT(*) FROM sync_pending WHERE repo = ?",
                        (repo_l,),
                    ).fetchone()[0]
                if prior_flag or open_n or prior_error:
                    dst.execute(
                        "INSERT OR IGNORE INTO sync_state(repo) VALUES (?)",
                        (repo_l,),
                    )
                    # The incomplete marker returns only for a real
                    # incompleteness (an interrupted full or an open
                    # obligation); a lone prior error is restored as text
                    # without inventing a full-sync debt.
                    dst.execute(
                        "UPDATE sync_state SET"
                        " full_sync_pending = CASE WHEN ? = 1 THEN 1"
                        " ELSE full_sync_pending END,"
                        " last_error = COALESCE(last_error, ?)"
                        " WHERE repo = ?",
                        (
                            1 if (prior_flag or open_n) else 0,
                            prior_error,
                            repo_l,
                        ),
                    )
                # actors is a global login->url table (no repo column), so it
                # is copied wholesale despite the slug-scoped delete above.
                # is_bot (schema v12, issue #67) rides along and NEVER
                # downgrades: MAX keeps a store that already knows a login
                # as a bot from being reset by a candidate that predates the
                # column (or whose payload never carried the signal).
                for row in src.execute(
                    "SELECT login, html_url"
                    + (", is_bot" if carries_bot else "")
                    + " FROM actors"
                ):
                    bot = int(row[2]) if carries_bot else 0
                    dst.execute(
                        "INSERT INTO actors(login, html_url, is_bot) VALUES (?, ?, ?) "
                        "ON CONFLICT(login) DO UPDATE SET"
                        " html_url = excluded.html_url,"
                        " is_bot = MAX(COALESCE(actors.is_bot, 0), excluded.is_bot)",
                        (row[0], row[1], bot),
                    )
                recount(dst, repo_l)
                if bulk_fallback:
                    # Fetch one row at a time before changing the same table;
                    # SQLite does not guarantee the behavior of a live scan
                    # when its source rows are updated during iteration.
                    while True:
                        row = dst.execute(
                            "SELECT repo, comparison_digest FROM change_repos "
                            "WHERE comparison_digest IS NOT NULL ORDER BY repo LIMIT 1"
                        ).fetchone()
                        if row is None:
                            break
                        affected_repo, before_digest = row
                        if capture_bulk(dst, affected_repo).digest != before_digest:
                            changes.reset_repo(dst, affected_repo)
                        dst.execute(
                            "UPDATE change_repos SET comparison_digest = NULL WHERE repo = ?",
                            (affected_repo,),
                        )
                    changes.reset_repo(dst, repo_l)
                else:
                    actor_events, actor_resets = changes.collect_actor_changes(dst)
                    changes.reset_repo(dst, repo_l)
                    for affected_repo in sorted(actor_resets - {repo_l}):
                        changes.reset_repo(dst, affected_repo)
                    for affected_repo, events in sorted(actor_events.items()):
                        if affected_repo != repo_l and affected_repo not in actor_resets:
                            changes.append_events(dst, affected_repo, events)
                dst.commit()
            except BaseException:
                dst.rollback()
                raise
        finally:
            dst.close()
            src.close()
    return (adopted_rows, preserved_rows, preserved_tables)


def doctor(
    cwd: Path | None,
    repo: str,
    store_db: Path,
    extra_scans: list[Path] | None = None,
    consolidate_flag: bool = False,
) -> dict:
    """Report (and optionally consolidate) legacy DBs for one slug."""
    _, legacy_paths, legacy_scan_error = legacy_db_inventory(cwd)
    if consolidate_flag and legacy_scan_error:
        raise GitDiscoveryTimeout(
            f"{legacy_scan_error}; retry consolidation once Git discovery succeeds"
        )
    repo_l = repo.lower()
    scanned: list[dict] = []
    adopted: str | None = None
    best: tuple[str, dict] | None = None  # (issues_since, entry)
    fallback: tuple[str, dict] | None = None  # all-incomplete fallback
    unreadable_complete_freshest: str | None = None
    unreadable_complete_unknown = False
    unreadable_fallback_freshest: str | None = None
    unreadable_fallback_unknown = False
    destination = inspect(store_db, repo_l, live=True)
    destination_healthy = bool(
        destination is not None
        and destination["complete"]
    )
    destination_unreadable = bool(
        destination is not None
        and destination.get("unreadable")
    )
    if destination_unreadable:
        destination_report = dict(destination)
        destination_report.pop("_selection_class", None)
        destination_report.pop("_selection_key", None)
        destination_report.pop("_selection_unknown_watermark", None)
        destination_report["adopted"] = False
        destination_report["consolidation_refused"] = (
            "destination is unreadable; refusing adoption"
        )
        scanned.append(destination_report)
    destination_key = (
        destination["issues_since"]
        if destination is not None and isinstance(destination["issues_since"], str)
        else ""
    )
    destination_items = 0 if destination is None else destination["items"]
    for path in candidates(cwd, extra_scans or [], legacy_paths=legacy_paths):
        try:
            is_destination = path.samefile(store_db)
        except FileNotFoundError:
            # A new destination has no inode yet; candidates still need their
            # normal inspection. If the destination exists, the missing side
            # is the candidate and must not be treated as an alias miss.
            if store_db.exists():
                scanned.append({
                    "path": str(path), "items": 0, "garbled": 0,
                    "complete": False, "issues_since": None,
                    "journal_mode": None,
                    "journal_mode_scope": None,
                    "adopted": False, "unreadable": True,
                    "unreadable_reason": "candidate disappeared during identity check",
                })
                continue
            is_destination = False
        except OSError as exc:
            scanned.append({
                "path": str(path), "items": 0, "garbled": 0,
                "complete": False, "issues_since": None,
                "journal_mode": None,
                "journal_mode_scope": None,
                "adopted": False, "unreadable": True,
                "unreadable_reason": f"candidate identity check failed: {exc}",
            })
            continue
        if is_destination:
            continue
        entry = inspect(path, repo_l)
        if entry is None:
            # An uninspectable candidate is REPORTED, not silently dropped:
            # "no candidates exist" and "one unreadable candidate" must
            # never look the same in the report (issue #56, AC7). `inspect`'s
            # None contract is unchanged (its direct callers pin it); the
            # entry never competes for adoption (no items, not complete).
            scanned.append({
                "path": str(path),
                "items": 0,
                "garbled": 0,
                "complete": False,
                "issues_since": None,
                "journal_mode": None,
                "journal_mode_scope": None,
                "adopted": False,
                "unreadable": True,
                "unreadable_reason": "the candidate could not be read as a"
                                     " database for this repo",
            })
            continue
        selection_class = entry.pop("_selection_class", "none")
        selection_unknown_watermark = bool(
            entry.pop("_selection_unknown_watermark", False)
        )
        selection_key = entry.pop("_selection_key", None)
        entry["adopted"] = False
        scanned.append(entry)
        raw_key = entry["issues_since"]
        key = (
            selection_key
            if isinstance(selection_key, str)
            else raw_key if isinstance(raw_key, str) else ""
        )
        if entry.get("unreadable"):
            if selection_class == "complete":
                if selection_unknown_watermark:
                    unreadable_complete_unknown = True
                elif (
                    unreadable_complete_freshest is None
                    or key > unreadable_complete_freshest
                ):
                    unreadable_complete_freshest = key
            elif selection_class == "fallback":
                if selection_unknown_watermark:
                    unreadable_fallback_unknown = True
                elif (
                    unreadable_fallback_freshest is None
                    or key > unreadable_fallback_freshest
                ):
                    unreadable_fallback_freshest = key
            continue
        if entry["complete"] and entry["items"] > 0:
            # A candidate whose sync_state.issues_since lost its TEXT
            # affinity can hold an INTEGER (or other) value; comparing
            # that against a timestamp string raises an uncaught TypeError
            # that would abort the whole scan (issue #56;
            # implementation-review round-2 finding 1). Rank a non-text
            # watermark as the oldest — the candidate is still reported,
            # and the adoption's preflight refuses the divergent storage
            # class before any store write.
            raw_key = entry["issues_since"]
            key = raw_key if isinstance(raw_key, str) else ""
            if best is None or key > best[0]:
                best = (key, entry)
        elif (
            entry["items"] > 0
            and entry.get("listing_floor_active")
            and (destination_items == 0 or key > destination_key)
        ):
            raw_key = entry["issues_since"]
            key = raw_key if isinstance(raw_key, str) else ""
            if fallback is None or key > fallback[0]:
                fallback = (key, entry)
    # The destination is intentionally omitted from `scanned`: consolidating
    # a DB into itself is neither useful nor an adoption.  It still competes
    # with complete candidates, though.  Otherwise a --scan containing the
    # destination plus an older database could silently roll the watermark
    # backwards merely because the identity check skipped the destination.
    if destination_unreadable:
        winner = None
    elif unreadable_complete_unknown or (
        unreadable_complete_freshest is not None
        and (
            best is None
            or unreadable_complete_freshest >= best[0]
        )
    ):
        winner = None
    elif best is None and (
        unreadable_fallback_unknown
        or (
            unreadable_fallback_freshest is not None
            and unreadable_fallback_freshest >= (
                fallback[0] if fallback is not None else ""
            )
        )
    ):
        winner = None
    elif best is not None and destination_healthy and destination_key > best[0]:
        winner = None
    else:
        winner = (
            best[1]
            if best is not None
            else (None if destination_healthy or fallback is None else fallback[1])
        )
    if consolidate_flag and winner is not None:
        rev_adopted, rev_preserved, tables_preserved = 0, 0, []
        store_db.parent.mkdir(parents=True, exist_ok=True)
        lock = acquire_sync_lock(store_db, wait=False)
        if lock is None:
            winner["consolidation_refused"] = "sync is in progress"
        else:
            try:
                try:
                    rev_adopted, rev_preserved, tables_preserved = consolidate(
                        store_db,
                        Path(winner["path"]),
                        repo_l,
                        fallback=best is None,
                        validate_winner=True,
                    )
                except _FallbackRejected as rejected:
                    winner["fallback_rejected"] = rejected.reason
                except _AdoptionRejected as rejected:
                    winner["adoption_rejected"] = rejected.reason
                except _DestinationRejected as rejected:
                    winner["consolidation_refused"] = rejected.reason
                except _UnreadableCandidate as unreadable:
                    # The winner passed inspection but cannot be adopted (its schema
                    # defeated the fold). Report the scan without adopting — one
                    # unusable candidate must never abort the whole command (PRR-003;
                    # issue #53, review PRR-005). The store is untouched: the fold
                    # runs on the temp copy before any store write. The REASON is
                    # recorded on the winner's scan entry so the report says WHY
                    # nothing was adopted instead of a bare `adopted: null`
                    # (issue #53, review PRR-019).
                    winner["adopted"] = False
                    winner["unreadable"] = True
                    winner["unreadable_reason"] = str(unreadable)
                else:
                    winner["adopted"] = True
                    adopted = winner["path"]
            finally:
                lock.release_owned()
    else:
        rev_adopted = 0
        rev_preserved = 0
        tables_preserved = []
    # The skill-copies staleness section (issue #73 AC7): the SAME scanner
    # `skill --check` uses, over the four documented default skill homes
    # plus every --scan dir. Read-only like the rest of the report, and a
    # scanner fault must never abort the legacy-DB report above it.
    try:
        skill_copies = scan_skill_copies(extra_scans or [])
    except Exception as exc:  # reported, not fatal (AGENTS.md contract)
        # Same keys as the success payload (PR #81 review F-13) with the
        # scan-dependent ones null/empty and the error recorded, so a
        # consumer can never misread a failed scan as an empty success.
        skill_copies = {
            "skill": "zaxbygraph",
            "packaged_version": None,
            "packaged_present": None,
            "packaged_body_sha256": None,
            "scanned_dirs": [],
            "stale_copies": None,
            "copies": [],
            "error": str(exc),
        }
    return {
        "ok": True,
        "adopted": adopted,
        "revisions_adopted": rev_adopted,
        "revisions_preserved": rev_preserved,
        "tables_preserved": sorted(tables_preserved),
        "sqlite": sqlite_recovery_diagnostics(),
        "scanned": scanned,
        **({"legacy_scan_error": legacy_scan_error} if legacy_scan_error else {}),
        "skill_copies": skill_copies,
    }
