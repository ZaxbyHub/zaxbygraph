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

    # The item join prevents notes belonging to a removed or foreign item from
    # contributing. Ordering by the log's sequence handles same-second fetches.
    rows = conn.execute(
        "SELECT f.repo, i.number, i.kind, f.resource, f.note, f.fetched_at, f.id "
        "FROM fetch_log f JOIN items i ON i.repo = f.repo "
        "AND i.number = CAST(f.resource_id AS INTEGER) "
        "AND CAST(i.number AS TEXT) = f.resource_id "
        "WHERE f.resource IN ('item', ?)" + (" AND f.repo = ?" if repo else "") +
        " ORDER BY f.repo, i.number, f.id",
        (RESOURCE, *params),
    )
    current = None
    latest: dict = {}
    incidents: set[str] = set()
    last_complete_ids = {name: -1 for name in CONNECTIONS}

    def finish_item() -> None:
        if current is None:
            return
        for name in incidents:
            result[name]["historical_items"] += 1
        for name, value in latest.items():
            if name == "pr_commits" and current[2] != "pr":
                continue
            row = result[name]
            state = value.get("state")
            if state == "complete":
                row["unknown_items"] -= 1
                row["complete_items"] += 1
            elif state == "partial":
                row["unknown_items"] -= 1
                row["unresolved_items"] += 1
            if value.get("retained") is True:
                row["retained_items"] += 1

    for row in rows:
        key = (row[0], row[1], row[2])
        if key != current:
            finish_item()
            current, latest, incidents = key, {}, set()
        resource, note, fetched_at = row[3], row[4], row[5]
        if resource == RESOURCE:
            try:
                payload = json.loads(note) if isinstance(note, str) and len(note) <= 8192 else None
            except (ValueError, TypeError, RecursionError):
                payload = None
            latest = {}
            if not isinstance(payload, dict):
                continue
            for name in CONNECTIONS:
                if name == "pr_commits" and key[2] != "pr":
                    continue
                value = payload.get(name)
                if not isinstance(value, dict) or value.get("state") not in (
                    "complete", "partial", "unobserved", "replay"
                ):
                    continue
                latest[name] = value
                if value["state"] == "complete" and isinstance(fetched_at, str):
                    if row[6] > last_complete_ids[name]:
                        last_complete_ids[name] = row[6]
                        result[name]["last_complete_at"] = fetched_at
            continue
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
        if incident is not None and (incident != "pr_commits" or key[2] == "pr"):
            result[incident]["historical_notes"] += 1
            incidents.add(incident)
    finish_item()
    return result
