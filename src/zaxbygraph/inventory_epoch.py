"""Schema support for transactional inventory observation identities."""

import sqlite3


# Ordinary tables read by the MCP inventory queries. FTS indexes are derived
# from these rows; sync_state is freshness metadata, not inventory content.
INVENTORY_SOURCE_TABLES = (
    "actors", "items", "labels", "assignees", "comments", "reviews",
    "pr_files", "edges",
)


def ensure_inventory_epoch(conn: sqlite3.Connection) -> None:
    """Seed once and install triggers after legacy table rebuilds."""
    conn.execute("INSERT OR IGNORE INTO inventory_epoch(id, token) VALUES (1, randomblob(16))")
    for table in INVENTORY_SOURCE_TABLES:
        for event in ("INSERT", "UPDATE", "DELETE"):
            conn.execute(
                f"CREATE TRIGGER IF NOT EXISTS inventory_epoch_{table}_{event.lower()} "
                f"AFTER {event} ON {table} BEGIN "
                "UPDATE inventory_epoch SET token = randomblob(16) WHERE id = 1; END"
            )
