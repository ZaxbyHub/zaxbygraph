"""Bounded incident-edge snapshots for one item ingest transaction.

The rebuild path changes only edges incident to the ingested item, including
reverse-owned timeline, revert and branch-reference edges. This projection is
not a substitute for tracking unrelated bulk writers.
"""
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass

from .changes import _fanout_cap
from .extract import RELATIONS

_FIELDS = ("src_type", "src_id", "rel", "dst_type", "dst_id",
           "confidence", "evidence", "source")
_CHUNK = 65536
_MASK = (1 << 256) - 1


@dataclass(frozen=True)
class EdgeSnapshot:
    repo: str
    number: int
    digest: bytes
    # Each subject carries only registered relation labels, not edge payloads.
    subjects: tuple[tuple[int, str | None, bool, tuple[str, ...]], ...]
    overflow: bool


def _hash_row(conn: sqlite3.Connection, rowid: int) -> bytes:
    """Hash each SQLite value incrementally, including its type and length."""
    row = conn.execute(
        "SELECT " + ", ".join("typeof(" + field + ")" for field in _FIELDS)
        + " FROM edges WHERE id = ?", (rowid,),
    ).fetchone()
    if row is None:
        raise sqlite3.DatabaseError("edge disappeared during capture")
    digest = hashlib.sha256(b"zaxbygraph-edge-v1\0")
    for field, value_type in zip(_FIELDS, row):
        digest.update(value_type.encode("ascii") + b"\0")
        if value_type == "null":
            continue
        if value_type not in ("text", "blob"):
            raise sqlite3.DatabaseError("edge contains a non-text value")
        with conn.blobopen("edges", field, rowid, readonly=True) as blob:
            digest.update(len(blob).to_bytes(8, "big"))
            while chunk := blob.read(_CHUNK):
                digest.update(chunk)
    return digest.digest()


def _local_number(value: str | None, length: int | None) -> int | None:
    # Match the extractor's canonical decimal form, never a qualified foreign
    # id or SQLite's permissive numeric casts (e.g. 'other/repo#5' or '05').
    if not isinstance(value, str) or length is None or not 1 <= length <= 19:
        return None
    if len(value) != length or not value.isascii() or not value.isdigit():
        return None
    number = int(value)
    if number < 1 or number > 9223372036854775807 or str(number) != value:
        return None
    return number


def capture_edges(conn: sqlite3.Connection, repo: str, number: int) -> EdgeSnapshot:
    """Capture all incident rows and bounded local subjects in the transaction.

    A commutative pair of 256-bit accumulators plus count binds the complete
    multiset without retaining or sorting unbounded edges. Every row hash
    includes source and evidence; SQLite row ids are deliberately excluded.
    """
    if not conn.in_transaction:
        raise ValueError("edge capture requires an active transaction")
    cap = _fanout_cap()
    subjects: dict[int, tuple[str | None, bool, set[str]]] = {}
    overflow = False
    total = xor = count = 0
    nid = str(number)
    columns = ("id, substr(src_type, 1, 8), substr(src_id, 1, 19), length(src_id), "
               "substr(dst_type, 1, 8), substr(dst_id, 1, 19), length(dst_id), "
               "substr(rel, 1, 81), length(rel)")
    # Separate scans avoid a repository-wide OR scan. On the source side,
    # let SQLite choose the unique key after ANALYZE; forcing idx_edges_src
    # can scan a large actor fanout. On the destination side, equal inclusive
    # bounds avoid an observed full-index scan after ANALYZE on SQLite 3.45,
    # whose equality plan can scan the forced index for a missing value.
    # `dst_id` is NOT NULL TEXT with the default BINARY collation, so the
    # identical bounds select exactly the equality set.
    # The second excludes self-edges so each row contributes exactly once.
    queries = (
        ("SELECT " + columns + " FROM edges "
         "WHERE repo = ? AND src_type = 'item' AND src_id = ?", (repo, nid)),
        ("SELECT " + columns + " FROM edges INDEXED BY idx_edges_dst "
         "WHERE repo = ? AND dst_type = 'item' AND dst_id >= ? AND dst_id <= ? "
         "AND NOT (src_type = 'item' AND src_id = ?)", (repo, nid, nid, nid)),
    )
    for sql, params in queries:
        for row in conn.execute(sql, params):
            value = int.from_bytes(_hash_row(conn, row[0]), "big")
            total = (total + value) & _MASK
            xor ^= value
            count += 1
            if overflow:
                continue
            for endpoint_type, endpoint, length in ((row[1], row[2], row[3]),
                                                     (row[4], row[5], row[6])):
                local = _local_number(endpoint, length) if endpoint_type == "item" else None
                if local is None:
                    continue
                if local not in subjects:
                    item = conn.execute(
                        "SELECT kind, state FROM items WHERE repo = ? AND number = ?",
                        (repo, local),
                    ).fetchone()
                    if item is None:
                        continue
                    if len(subjects) == cap:
                        overflow = True
                        break
                    subjects[local] = (item[0], item[1] == "open", set())
                # Only the emitter registry is public; malformed or unknown
                # relation text remains represented by the generic facet.
                if row[8] is not None and row[8] <= 80 and row[7] in RELATIONS:
                    subjects[local][2].add(row[7])
    digest = hashlib.sha256(
        b"zaxbygraph-edges-v1\0" + count.to_bytes(8, "big")
        + total.to_bytes(32, "big") + xor.to_bytes(32, "big")
    ).digest()
    packed = tuple((n, kind, is_open, tuple(sorted(relations)))
                   for n, (kind, is_open, relations) in sorted(subjects.items()))
    return EdgeSnapshot(repo, number, digest, packed, overflow)


def compare_edges(before: EdgeSnapshot, after: EdgeSnapshot) -> tuple[list[dict], bool]:
    """Return conservative invalidations and whether this repo must reset."""
    if (before.repo, before.number) != (after.repo, after.number):
        raise ValueError("edge snapshots belong to different items")
    if before.digest == after.digest:
        return [], False
    if before.overflow or after.overflow:
        return [], True
    old = {number: (kind, is_open, relations)
           for number, kind, is_open, relations in before.subjects}
    new = {number: (kind, is_open, relations)
           for number, kind, is_open, relations in after.subjects}
    numbers = old.keys() | new.keys()
    if len(numbers) > _fanout_cap():
        return [], True
    events = []
    for number in sorted(numbers):
        old_kind, old_open, old_relations = old.get(number, (None, False, ()))
        new_kind, new_open, new_relations = new.get(number, (None, False, ()))
        events.append({"number": number, "kind": new_kind or old_kind,
                       "open_before": old_open, "open_after": new_open,
                       "facets": sorted({"edges", *old_relations, *new_relations}),
                       "invalidation": True})
    return events, False
