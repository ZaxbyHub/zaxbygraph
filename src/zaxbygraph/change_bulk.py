"""Constant-space repository evidence digest for bulk change fallback.

Capture both sides in the same transaction as the writer. Equality permits a
no-op; inequality requires a repository epoch reset. This is a cryptographic
fingerprint, not a proof of equality.
"""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3

from .change_edges import _FIELDS as _EDGE_FIELDS
from .change_fingerprint import _TABLES, _cell, _digest

_MASK = (1 << 256) - 1


@dataclass(frozen=True)
class BulkFingerprint:
    repo: str
    digest: bytes


class _Accumulator:
    def __init__(self) -> None:
        self.count = 0
        self.total = 0
        self.xor = 0

    def add(self, row: bytes) -> None:
        value = int.from_bytes(_digest((b"bulk-row-v1", row)), "big")
        self.count += 1
        self.total = (self.total + value) & _MASK
        self.xor ^= value

    def finish(self) -> bytes:
        return _digest((b"bulk-multiset-v1", str(self.count).encode("ascii"),
                        self.total.to_bytes(32, "big"), self.xor.to_bytes(32, "big")))


def _metadata(columns: tuple[str, ...], alias: str = "") -> str:
    result = []
    for column in columns:
        field = f'{alias}."{column}"' if alias else f'"{column}"'
        result.extend((f'typeof({field})',
                       f"CASE WHEN typeof({field}) IN ('text', 'blob') "
                       f'THEN NULL ELSE {field} END'))
    return ", ".join(result)


def _row(conn: sqlite3.Connection, table: str, row: tuple,
         columns: tuple[str, ...], json_columns: tuple[str, ...]) -> bytes:
    rowid = row[0]
    values = []
    for index, column in enumerate(columns):
        cell = _cell(conn, table, rowid, column, row[1 + index * 2],
                     row[2 + index * 2], column in json_columns)
        values.append(_digest((column.encode("utf-8"),
                               cell.canonical if cell.canonical is not None else cell.raw)))
    return _digest(values)


def capture_bulk(conn: sqlite3.Connection, repo: str) -> BulkFingerprint:
    """Capture all repository evidence without sorting or retaining its rows.

    Each child table is scanned independently, including orphaned rows. JSON
    canonicalization matches the item tracker; malformed, oversized, or
    unsupported JSON is represented by its exact raw bytes. Actors contribute
    once per reference on each tracked path, with no DISTINCT or
    temporary collection. Repo selection and snapshot stability belong to the
    caller's active transaction.
    """
    if not conn.in_transaction:
        raise ValueError("bulk capture requires an active transaction")
    acc = _Accumulator()
    for facet, table, _keys, columns, json_columns in _TABLES:
        # number is the item namespace and must bind even orphaned child rows.
        selected = ("number",) + columns
        sql = f'SELECT rowid, {_metadata(selected)} FROM "{table}" WHERE repo = ?'
        for row in conn.execute(sql, (repo,)):
            acc.add(_digest((b"item-evidence", facet.encode("utf-8"),
                             _row(conn, table, row, selected, json_columns))))

    edge_columns = tuple(_EDGE_FIELDS)
    sql = f'SELECT rowid, {_metadata(edge_columns)} FROM edges WHERE repo = ?'
    for row in conn.execute(sql, (repo,)):
        acc.add(_digest((b"edge", _row(conn, "edges", row, edge_columns, ()))))

    actor_columns = ("login", "html_url", "is_bot")
    # CROSS JOIN fixes the reference table as the outer scan, then uses the
    # actors primary-key index for each lookup. It also avoids a sort/union.
    paths = (
        ("items", "author", ""),
        ("items", "merged_by", ""),
        ("comments", "author", ""),
        ("reviews", "author", ""),
        ("assignees", "login", ""),
        ("edges", "src_id", " AND r.src_type = 'actor' AND r.dst_type = 'item'"),
        ("edges", "dst_id", " AND r.dst_type = 'actor' AND r.src_type = 'item'"),
    )
    for index, (table, column, predicate) in enumerate(paths):
        sql = (f'SELECT a.rowid, {_metadata(actor_columns, "a")} '
               f'FROM "{table}" AS r CROSS JOIN actors AS a '
               f'WHERE r.repo = ? AND a.login = r."{column}"{predicate}')
        for row in conn.execute(sql, (repo,)):
            acc.add(_digest((b"actor-reference", str(index).encode("ascii"),
                             _row(conn, "actors", row, actor_columns, ()))))
    return BulkFingerprint(repo, acc.finish())


def bulk_changed(before: BulkFingerprint, after: BulkFingerprint) -> bool:
    """Whether a bulk operation requires a conservative repository reset."""
    if before.repo != after.repo:
        raise ValueError("cannot compare fingerprints of different repositories")
    return before.digest != after.digest
