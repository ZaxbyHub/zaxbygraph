"""Connection observations recorded alongside item ingestion.

Old fetch notes describe incidents, not whether a later fetch repaired them.
The versioned records below preserve that distinction without migrating stores.
"""
from __future__ import annotations

import json
import sqlite3

from zaxbygraph.extract import LINK_CONNECTIONS

RESOURCE = "connection-observation-v1"
CONNECTIONS = (*LINK_CONNECTIONS, "timeline", "pr_commits")


def coverage(conn: sqlite3.Connection, repo: str | None) -> dict:
    """Summarize observations for existing items, retaining unknown legacy rows."""
    params = (repo,) if repo else ()
    item_filter = " WHERE repo = ?" if repo else ""
    totals = dict(conn.execute(
        "SELECT kind, COUNT(*) FROM items" + item_filter + " GROUP BY kind", params
    ))
    all_items = sum(totals.values())
    result = {
        name: {
            "complete_items": 0,
            "unknown_items": totals.get("pr", 0) if name == "pr_commits" else all_items,
            "unresolved_items": 0,
            "retained_items": 0,
            "historical_notes": 0,
            "historical_items": 0,
            "last_complete_at": None,
        }
        for name in CONNECTIONS
    }

    # Walk the append-only log backwards. The first observation for each item is
    # its latest record, and the first complete record for each connection is
    # its latest successful fetch. The primary-key order avoids sorting history.
    rows = conn.execute(
        "SELECT f.repo, i.number, i.kind, f.resource, f.note, f.fetched_at "
        "FROM fetch_log f JOIN items i ON i.repo = f.repo "
        "AND i.number = CAST(f.resource_id AS INTEGER) "
        "AND CAST(i.number AS TEXT) = f.resource_id "
        "WHERE f.resource IN ('item', ?)" + (" AND f.repo = ?" if repo else "") +
        " ORDER BY f.id DESC",
        (RESOURCE, *params),
    )
    latest_items: set[tuple[str, int]] = set()
    historical_items: dict[str, set[tuple[str, int]]] = {
        name: set() for name in CONNECTIONS
    }
    pending_complete = {
        name
        for name in CONNECTIONS if name != "pr_commits" or totals.get("pr", 0) > 0
    }

    for row in rows:
        key = (row[0], row[1])
        kind, resource, note, fetched_at = row[2], row[3], row[4], row[5]
        if resource == "item":
            if not isinstance(note, str):
                continue
            incident = None
            for name in LINK_CONNECTIONS:
                if note.startswith(f"links connection overflowed ({name}):"):
                    incident = name
                    break
            if note.startswith("timeline truncated:"):
                incident = "timeline"
            elif note.startswith("commits truncated:"):
                incident = "pr_commits"
            if incident is not None and (incident != "pr_commits" or kind == "pr"):
                result[incident]["historical_notes"] += 1
                historical_items[incident].add(key)
            continue

        is_latest = key not in latest_items
        if is_latest:
            latest_items.add(key)
        if not is_latest and not pending_complete:
            continue
        try:
            payload = json.loads(note) if isinstance(note, str) and len(note) <= 8192 else None
        except (ValueError, TypeError, RecursionError):
            payload = None
        if not isinstance(payload, dict):
            continue
        for name in CONNECTIONS:
            if name == "pr_commits" and kind != "pr":
                continue
            value = payload.get(name)
            if not isinstance(value, dict) or value.get("state") not in (
                "complete", "partial", "unobserved", "replay"
            ):
                continue
            if is_latest:
                row_result = result[name]
                state = value.get("state")
                if state == "complete":
                    row_result["unknown_items"] -= 1
                    row_result["complete_items"] += 1
                elif state == "partial":
                    row_result["unknown_items"] -= 1
                    row_result["unresolved_items"] += 1
                if value.get("retained") is True:
                    row_result["retained_items"] += 1
            if (
                name in pending_complete
                and value.get("state") == "complete"
                and isinstance(fetched_at, str)
            ):
                pending_complete.remove(name)
                result[name]["last_complete_at"] = fetched_at

    for name, keys in historical_items.items():
        result[name]["historical_items"] = len(keys)
    return result
