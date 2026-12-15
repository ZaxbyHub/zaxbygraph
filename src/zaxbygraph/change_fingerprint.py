"""Bounded logical fingerprints for a single item's stored evidence.

No payload values are retained in a fingerprint. The caller must capture before
and after in the same write transaction and persist/discard the resulting
fingerprints with the same savepoint lifetime as the evidence mutation. Edges
and global actors are intentionally handled by separate trackers.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import sqlite3
import struct

JSON_LIMIT = 256 * 1024
CHUNK_SIZE = 32 * 1024
MAX_ROWS = 20000
MAX_CELLS = 200000

# (facet, table, logical identity columns, evidence columns, JSON columns).
# All are fixed identifiers, never caller-supplied SQL. IDs in comments and
# reviews are GitHub identities; generated comments.pk/revisions.id are absent.
_TABLES = (
    ("item", "items", (), ("id", "kind", "node_id", "title", "body", "labels_text",
        "state", "state_reason", "author", "created_at", "updated_at", "closed_at",
        "merged_at", "merge_commit", "draft", "locked", "base_ref", "head_ref",
        "additions", "deletions", "changed_files", "commits", "html_url", "api_url",
        "reactions_total", "milestone", "item_type", "sub_issues_total", "sub_issues_completed",
        "dependencies_blocked_by", "dependencies_blocking", "dependencies_total_blocked_by",
        "dependencies_total_blocking", "author_association", "merged_by", "comment_count", "paths_text", "raw_json", "branch_token"), ("raw_json",)),
    ("labels", "labels", ("name",), ("name", "color"), ()),
    ("assignees", "assignees", ("login",), ("login",), ()),
    ("issue_fields", "issue_field_values", ("field_name",), ("field_name", "value"), ()),
    ("comments", "comments", ("kind", "github_id"), ("github_id", "kind", "author",
        "author_association", "created_at", "updated_at", "body", "html_url", "in_reply_to", "raw_json"), ("raw_json",)),
    ("reviews", "reviews", ("id",), ("id", "author", "state", "submitted_at", "body", "html_url", "raw_json"), ("raw_json",)),
    ("files", "pr_files", ("path",), ("path", "status", "additions", "deletions", "changes", "sha", "patch",
        "previous_path", "previous_path_retained", "file_observation_retained"), ()),
    ("paths", "item_path_refs", ("origin", "path"), ("origin", "path", "backticked"), ()),
    ("signatures", "item_signatures", ("exception", "error_line"), ("exception", "error_line", "frame_function"), ()),
    ("events", "item_events", ("type", "created_at"), ("type", "created_at"), ()),
    ("commits", "pr_commits", ("sha",), ("sha", "message"), ()),
    # Full logical content defines revision multiset identity. This includes
    # both window endpoints and preserves #117's revised window semantics.
    ("revisions", "revisions", None, ("entity", "entity_id", "kind", "origin", "content", "valid_from", "valid_to"), ()),
)


@dataclass(frozen=True)
class CellDigest:
    raw: bytes
    canonical: bytes | None
    is_json: bool


@dataclass(frozen=True)
class ItemFingerprint:
    repo: str
    number: int
    cells: dict[tuple[str, bytes, str], CellDigest]
    revisions: Counter[bytes]
    facets: dict[str, bytes]
    overflowed: bool
    kind: str | None
    state: str | None


@dataclass(frozen=True)
class FacetComparison:
    changed_facets: frozenset[str]
    uncertain: bool


def _digest(parts) -> bytes:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    return digest.digest()


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _bad_constant(_value):
    raise ValueError("non-finite JSON number")


def _unsupported_float(_value):
    # Binary float decoding can collapse distinct JSON values. An unchanged
    # raw payload stays a no-op; a changed one is conservatively uncertain.
    raise ValueError("JSON floating-point number requires exact comparison")


def _cell(conn: sqlite3.Connection, table: str, rowid: int, column: str,
          kind: str, value, is_json: bool) -> CellDigest:
    # TEXT and BLOB are read via SQLite's incremental blob API, which avoids
    # fetching a whole body or raw payload into Python. blobopen also retains
    # embedded NUL bytes that SQL length(TEXT) would silently ignore.
    if kind in ("text", "blob"):
        digest = hashlib.sha256()
        digest.update(kind.encode("ascii") + b"\0")
        collected = bytearray() if is_json else None
        with conn.blobopen(table, column, rowid, readonly=True) as blob:
            size = len(blob)
            digest.update(size.to_bytes(8, "big"))
            if is_json and size > JSON_LIMIT:
                collected = None
            while True:
                chunk = blob.read(CHUNK_SIZE)
                if not chunk:
                    break
                digest.update(chunk)
                if collected is not None:
                    collected.extend(chunk)
        raw = digest.digest()
        canonical = None
        if is_json and kind == "text" and collected is not None:
            try:
                obj = json.loads(collected.decode("utf-8"), object_pairs_hook=_unique_pairs,
                                 parse_constant=_bad_constant, parse_float=_unsupported_float)
                encoded = json.dumps(obj, ensure_ascii=True, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode("ascii")
                canonical = _digest((b"json", encoded))
            except (ValueError, UnicodeError, RecursionError, OverflowError):
                pass
        return CellDigest(raw, canonical, is_json)
    if kind == "null":
        content = b""
    elif kind == "integer":
        content = str(value).encode("ascii")
    elif kind == "real":
        content = struct.pack("!d", value)
    else:
        raise sqlite3.DatabaseError("unsupported SQLite value type in change fingerprint")
    return CellDigest(_digest((kind.encode("ascii"), content)), None, is_json)


class _MultisetDigest:
    """Order-independent, constant-space digest of a multiset of projections.

    Equality relies on SHA-256 and independent domain-separated 256-bit
    additive accumulators resisting collisions. Counts retain multiplicity.
    This is a cryptographic fingerprint, not a mathematical proof of equality.
    """

    def __init__(self, facet: str):
        self.domain = facet.encode("utf-8")
        self.count = 0
        self.first = 0
        self.second = 0

    def add(self, projection: bytes) -> None:
        first = _digest((b"facet-multiset-v1-a", self.domain, projection))
        second = _digest((b"facet-multiset-v1-b", self.domain, projection))
        mask = (1 << 256) - 1
        self.first = (self.first + int.from_bytes(first, "big")) & mask
        self.second = (self.second + int.from_bytes(second, "big")) & mask
        self.count += 1

    def finish(self) -> bytes:
        return _digest((b"facet-multiset-v1", self.domain,
                        str(self.count).encode("ascii"), self.first.to_bytes(32, "big"),
                        self.second.to_bytes(32, "big")))


def capture_item(conn: sqlite3.Connection, repo: str, number: int) -> ItemFingerprint:
    """Stream a fingerprint, retaining detailed cells only within the budget.

    A large item still contributes every logical cell to its facet digest.
    Comparison of an overflowed snapshot can establish a no-op; a changed
    facet is conservative and must invalidate the repository epoch. Each JSON
    value above JSON_LIMIT is hashed without decoding. The caller owns the
    stable SQLite transaction and any savepoint lifetime.
    """
    cells: dict[tuple[str, bytes, str], CellDigest] = {}
    revisions: Counter[bytes] = Counter()
    accumulators = {facet: _MultisetDigest(facet) for facet, *_ in _TABLES}
    row_count = cell_count = 0
    overflowed = False
    for facet, table, key_columns, columns, json_columns in _TABLES:
        # Read SQLite types and non-payload scalar values in one table scan.
        # TEXT/BLOB values are deliberately replaced with NULL in the result;
        # their bytes remain streamed below through blobopen, so large bodies
        # and raw JSON are never materialized by this query.
        metadata = []
        for column in columns:
            quoted = f'"{column}"'
            metadata.extend((f'typeof({quoted})',
                             f'CASE WHEN typeof({quoted}) IN (\'text\', \'blob\') '
                             f'THEN NULL ELSE {quoted} END'))
        select = ", ".join(("rowid", *metadata))
        for row in conn.execute(
            f'SELECT {select} FROM "{table}" WHERE repo = ? AND number = ?',
            (repo, number),
        ):
            rowid = row[0]
            row_count += 1
            cell_count += len(columns)
            if not overflowed and (row_count > MAX_ROWS or cell_count > MAX_CELLS):
                overflowed = True
                cells.clear()
                revisions.clear()
            values = {
                column: _cell(conn, table, rowid, column, row[1 + index * 2],
                              row[2 + index * 2], column in json_columns)
                for index, column in enumerate(columns)
            }
            if key_columns is None:
                row_digest = _digest(values[column].raw for column in columns)
                accumulators[facet].add(_digest((b"revision", row_digest)))
                if not overflowed:
                    revisions[row_digest] += 1
                continue
            identity = _digest(values[column].raw for column in key_columns)
            for column, cell in values.items():
                key = (facet, identity, column)
                # Each contribution includes logical identity and field, so
                # moving a value between rows or columns changes the digest.
                projection = _digest((b"cell", identity, column.encode("utf-8"),
                                      cell.canonical if cell.canonical is not None else cell.raw))
                accumulators[facet].add(projection)
                if not overflowed:
                    if key in cells:
                        raise sqlite3.DatabaseError("duplicate logical key in change fingerprint")
                    cells[key] = cell
    facets = {facet: accumulator.finish() for facet, accumulator in accumulators.items()}
    meta = conn.execute("SELECT kind, state FROM items WHERE repo = ? AND number = ?", (repo, number)).fetchone()
    return ItemFingerprint(repo, number, cells, revisions, facets, overflowed,
                           meta[0] if meta else None, meta[1] if meta else None)


def compare_items(before: ItemFingerprint, after: ItemFingerprint) -> FacetComparison:
    """Compare stored evidence; uncertainty requires a conservative reset.

    Differing malformed/oversized JSON is uncertain, while byte-identical JSON
    never causes uncertainty. Valid bounded JSON ignores object key order.
    """
    if (before.repo, before.number) != (after.repo, after.number):
        raise ValueError("cannot compare fingerprints of different subjects")
    if before.overflowed or after.overflowed:
        changed = frozenset(facet for facet in before.facets
                            if before.facets[facet] != after.facets[facet])
        # Detailed per-cell JSON status was deliberately discarded. Different
        # projections may be material or uncertain, so never publish a partial
        # assertion after budget overflow.
        return FacetComparison(changed, bool(changed))
    changed: set[str] = set()
    uncertain = False
    for key in before.cells.keys() | after.cells.keys():
        old, new = before.cells.get(key), after.cells.get(key)
        if old is not None and new is not None and old.raw == new.raw:
            continue
        if old is not None and new is not None and old.is_json and new.is_json:
            if old.canonical is not None and new.canonical is not None:
                if old.canonical == new.canonical:
                    continue
            else:
                uncertain = True
        elif (old is not None and old.is_json and old.canonical is None) or (new is not None and new.is_json and new.canonical is None):
            uncertain = True
        changed.add(key[0])
    if before.revisions != after.revisions:
        changed.add("revisions")
    return FacetComparison(frozenset(changed), uncertain)
