from __future__ import annotations

import sqlite3
from datetime import datetime, timezone


_BATCH_SIZE = 400
_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name IN ('items', 'edges', 'reviews')"
        )
    }


def _review_instant(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def _local_item_number(value: object) -> int | None:
    if (
        not isinstance(value, str) or not 1 <= len(value) <= 19
        or value[0] == "0" or not value.isascii() or not value.isdecimal()
    ):
        return None
    number = int(value)
    return number if number <= 2**63 - 1 else None


def _review_record(
    author: str | None,
    state: object,
    submitted_at: object,
    instant: datetime | None,
) -> dict:
    return {
        "author": author,
        "state": state,
        "submitted_at": submitted_at if instant is not None else None,
    }


def _latest_reviews(conn: sqlite3.Connection, repo: str, numbers: list[int]) -> dict[int, list[dict]]:
    latest_by_number: dict[int, list[dict]] = {number: [] for number in numbers}
    named: dict[int, dict[str, tuple[tuple[bool, datetime, int], dict]]] = {
        number: {} for number in numbers
    }
    unnamed: dict[int, list[tuple[int, dict]]] = {number: [] for number in numbers}

    for start in range(0, len(numbers), _BATCH_SIZE):
        chunk = numbers[start : start + _BATCH_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        for row in conn.execute(
            "SELECT number, id, author, state, submitted_at FROM reviews "
            f"WHERE repo = ? AND number IN ({placeholders})",
            [repo, *chunk],
        ):
            number = row["number"]
            review_id = row["id"]
            author_value = row["author"]
            author = author_value if isinstance(author_value, str) and author_value.strip() else None
            instant = _review_instant(row["submitted_at"])
            order = (instant is not None, instant or _MIN_UTC, review_id)
            record = _review_record(author, row["state"], row["submitted_at"], instant)

            if author is None:
                unnamed[number].append((review_id, record))
                continue

            login = author.casefold()
            previous = named[number].get(login)
            if previous is None or order > previous[0]:
                named[number][login] = (order, record)

    for number in numbers:
        records = [
            named[number][login][1]
            for login in sorted(named[number])
        ]
        records.extend(record for _, record in sorted(unnamed[number], key=lambda pair: pair[0]))
        latest_by_number[number] = records
    return latest_by_number


def enrich_open_prs(
    conn: sqlite3.Connection,
    repo: str,
    rows: dict[int, dict],
) -> None:
    """Add stored PR metadata, closure IDs, and latest review summaries to page rows.

    Unnamed reviews remain separate records because there is no reliable reviewer
    identity by which to collapse them.
    """
    numbers = sorted(
        number
        for number in rows
        if isinstance(number, int) and not isinstance(number, bool)
    )
    if not numbers:
        return

    for number in numbers:
        row = rows[number]
        row["draft"] = None
        row["created_at"] = None
        row["closes"] = []
        row["closes_keyword"] = []
        row["latest_reviews"] = []

    tables = _existing_tables(conn)
    if "items" in tables:
        columns = {c[0] for c in conn.execute("SELECT * FROM items LIMIT 0").description}
        draft_col = "draft" if "draft" in columns else "NULL"
        created_col = "created_at" if "created_at" in columns else "NULL"
        for start in range(0, len(numbers), _BATCH_SIZE):
            chunk = numbers[start : start + _BATCH_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            for item in conn.execute(
                f"SELECT number, {draft_col} AS draft, {created_col} AS created_at FROM items "
                f"WHERE repo = ? AND kind = 'pr' AND number IN ({placeholders})",
                [repo, *chunk],
            ):
                number = item["number"]
                draft = item["draft"]
                rows[number]["draft"] = (
                    bool(draft) if isinstance(draft, int) and draft in (0, 1) else None
                )
                created_at = item["created_at"]
                rows[number]["created_at"] = created_at if isinstance(created_at, str) else None

    edge_columns = (
        {c[0] for c in conn.execute("SELECT * FROM edges LIMIT 0").description}
        if "edges" in tables
        else set()
    )
    if "source" in edge_columns:
        closes_by_number: dict[int, set[int]] = {number: set() for number in numbers}
        keyword_by_number: dict[int, set[int]] = {number: set() for number in numbers}
        for start in range(0, len(numbers), _BATCH_SIZE):
            chunk = numbers[start : start + _BATCH_SIZE]
            source_ids = [str(number) for number in chunk]
            placeholders = ",".join("?" for _ in source_ids)
            for edge in conn.execute(
                "SELECT src_id, rel, dst_id, source FROM edges "
                "WHERE repo = ? AND src_type = 'item' AND dst_type = 'item' "
                f"AND src_id IN ({placeholders}) "
                "AND ((rel = 'closes' AND source IN ('timeline', 'closing_ref')) "
                "OR (rel = 'closes_keyword' AND source = 'keyword'))",
                [repo, *source_ids],
            ):
                source_number = int(edge["src_id"])
                target_number = _local_item_number(edge["dst_id"])
                if target_number is None:
                    continue
                if edge["rel"] == "closes":
                    closes_by_number[source_number].add(target_number)
                elif edge["rel"] == "closes_keyword":
                    keyword_by_number[source_number].add(target_number)

        for number in numbers:
            rows[number]["closes"] = sorted(closes_by_number[number])
            rows[number]["closes_keyword"] = sorted(keyword_by_number[number])

    if "reviews" in tables:
        latest = _latest_reviews(conn, repo, numbers)
        for number in numbers:
            rows[number]["latest_reviews"] = latest[number]
