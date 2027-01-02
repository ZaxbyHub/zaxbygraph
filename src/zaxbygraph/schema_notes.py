"""Per-column notes for `zaxbygraph schema` (issue #3 AC4).

The notes live next to the query surface instead of only in `docs/schema.md`
so the command and the doc cannot drift: `tests/test_schema_notes.py` asserts
the documented caveats appear here and in the doc.
"""

from __future__ import annotations

import sqlite3

# Curated, hand-written column notes. Keys are tables, then columns; values
# are the caveats a caller must know before writing SQL against this DB.
COLUMN_NOTES: dict[str, dict[str, str]] = {
    "edges": {
        "rel": "closes_keyword is keyword-derived AND only from a PR description or a retained commit message (issue #67): the same words in an issue body, comment or review record 'mentions', never a closure. 'closes' is the GitHub-reported relation (timeline events + closingIssuesReferences) and keyword regexes must never write it; duplicate_keyword and branch_ref are keyword-derived and offline-re-derivable (migration v12)",
        "src_id": "TEXT-typed even for item numbers - filter with src_id = '10', not 10; a foreign cross-referenced source is a repo-qualified id (`owner/repo#N`), never a bare number",
        "dst_id": "TEXT-typed even for item numbers - use dst_id = '10' in SQL filters; a commit endpoint carries the sha so the graph joins to `git log`",
        "evidence": "Provenance payload; never part of an edge's identity - `source` is part of the key because the same pair reported by two streams is two facts, with the closes exception: rel='closes' holds one row per pair whose evidence carries each stream that reported it - both when both streams did (schema v6)",
        "source": "Provenance stream: 'keyword' (text patterns), 'timeline' (closed/cross-referenced/reopened events), 'closing_ref' (PR closingIssuesReferences), 'link' (v10 GitHub-reported blockedBy/parent/duplicateOf/open-linked-PR connections; replaced per connection when fetched complete AND faithfully reported - a node that fails to parse, a carried plural null, or a list on a singular connection is malformed, not a removal, so it is union-only like an overflow), 'payload' (structured fields). Part of the unique key except for rel='closes', where GitHub-reported streams merge into one row (closing_ref preferred when present, each reporting stream's evidence kept)",
    },
    "actors": {
        "is_bot": "v12. 1 when the actor is a bot: a login ending in [bot], a REST payload type 'Bot', a GraphQL __typename 'Bot', or a login listed in the ZAXBYGRAPH_BOT_LOGINS environment variable (comma-separated, EXACT literal match - no patterns, no case folding; applied at sync time only, never by the v12 backfill). NEVER downgrades - a later payload that carries no bot signal keeps the stored 1, and doctor --consolidate takes MAX so adoption cannot un-mark a known bot",
    },
    "pr_files": {
        "patch": "NULL unless the sync used --include-patches",
    },
    "sync_state": {
        "full_sync_attempt": "v16 (issue #229). The attempt id whose per-item skip memory sync_attempt_items carries; rotated on a fresh start or --force, kept on resume, cleared only by a clean obligation-free finish",
    },
    "sync_pending": {
        "torn_occurrence": "v16 (issue #229). The occurrence ordinal of a torn retry so its skip row keeps its identity across a resume",
    },
    "sync_attempt_items": {
        "attempt": "v16 (issue #229). The full-sync attempt this skip row belongs to; rows of retired attempts are pruned at rotation and at clean finish",
    },
    "assignees": {
        "login": "One row per listing-payload assignee; item-scoped, replaced with the other children on every re-ingest",
    },
    "issue_field_values": {
        "field_name": "One row per listing-payload custom field entry ({name, value}); item-scoped, replaced with the other children on every re-ingest",
        "value": "Stringified payload value; NULL when the entry carried an explicit null",
    },
    "items": {
        "id": "Comes from the issues-list payload; never overwritten by the /pulls merge",
        "reactions_total": "v7, listing-owned (reactions.total_count). Re-ingest from a source without the key preserves the stored value; a key present with JSON null clears it. NULL on rows whose last payload predated v7 (see status coverage null_v7_rows)",
        "milestone": "v7, listing-owned (milestone.title); same ABSENT/present-null rule as reactions_total",
        "item_type": "v7, listing-owned (type.name); same ABSENT/present-null rule",
        "sub_issues_total": "v7, listing-owned (sub_issues_summary.total); PR rows never carry the summaries in the listing payload, so this stays NULL for them",
        "sub_issues_completed": "v7, listing-owned (sub_issues_summary.completed)",
        "dependencies_blocked_by": "v7, listing-owned (issue_dependencies_summary.blocked_by) - the OPEN count; the link relations themselves shipped in schema v10",
        "dependencies_blocking": "v7, listing-owned (issue_dependencies_summary.blocking) - the OPEN count",
        "dependencies_total_blocked_by": "v7, listing-owned (issue_dependencies_summary.total_blocked_by) - kept distinct from the open count",
        "dependencies_total_blocking": "v7, listing-owned (issue_dependencies_summary.total_blocking)",
        "author_association": "v7, listing-owned (the item row's own author_association)",
        "merged_by": "v7, pull-owned (/pulls merged_by login). A listing-only re-ingest preserves it - the AC3 COALESCE-on-absent rule reproduced on merge_commit before v7",
        "comment_count": "v7, DERIVED: the stored-row count of comments for the item, recomputed on every ingest and by the migration - not a payload field",
        "paths_text": "v7, DERIVED: space-joined pr_files paths (ORDER BY path), recomputed on every ingest - the search surface for touched paths, weighted below title/body",
        "branch_token": "v12, DERIVED from head_ref: the single numeric token a PR head_ref carries (a multi-token head_ref stores NULL). The indexed equality lookup on (repo, branch_token) is what keeps the per-issue branch_ref derivation flat in corpus size; the EDGE additionally requires the token to name a stored ISSUE other than the PR itself, and the column is authoritative over a payload that predates it",
    },
    "comments": {
        "author_association": "v7. REST supplies it natively; GraphQL maps authorAssociation when the capability probe reports the field. A probe-degraded re-ingest preserves the stored value via the pre-replacement snapshot",
    },
    "revisions": {
        "id": "v8. Sequence order for one item's displaced-text history; assigned at insert and never updated. doctor --consolidate is the one sanctioned rewrite, scoped per item (issue #40): payload-identical covered items are left untouched (same-candidate re-adoption writes and deletes nothing), differently-covered items are replaced with fresh ids in sequence order, and numbers the candidate holds no revision rows for keep their stored history (whether or not the candidate carries the item itself); within-item depth loss for a shallower candidate remains a recorded boundary",
        "content": "Exactly the displaced stored value - a pre-image, so first ingest writes nothing and unchanged re-ingests write nothing. NULL is legal and meaningful: the text was absent before this version",
        "origin": "'edit' (replaced by a newer payload) or 'deleted' (vanished from a fetch whose children_complete flag was True). A degraded fetch never writes tombstones, and a degraded absence still replaces children - so an absence first seen degraded leaves no trace for a later complete fetch to tombstone (documented boundary)",
        "valid_from": "GitHub time this version became current: updated_at else created_at (items/comments); submitted_at else the owning item's created_at (reviews)",
        "valid_to": "GitHub time it was displaced: the incoming item's updated_at, except comment edits prefer the comment's own incoming updated_at. If that payload end lags valid_from, use the ingest observation time when it is an aware instant at or after valid_from; otherwise collapse the window to valid_from. Unparseable or timezone-naive payload bounds skip the row",
    },
    "item_path_refs": {
        "origin": "v9. Which text the path came from: 'body', 'issue_comment:<github_id>', 'review_comment:<github_id>', or 'review:<id>'. Item-scoped, replaced with the other children on every re-ingest",
        "path": "v9. The RAW string as mentioned in text (frames, path:L:C tokens, same-repo blob URLs, backticked segments) - deliberately UNRESOLVED: resolution against the known file vocabulary happens at READ time (issue #29), never at ingest, so rows stay independent of sync order",
        "backticked": "v9. 1 when the path appeared inside backticks in its text",
    },
    "item_signatures": {
        "exception": "v9. The exception class name verbatim from a fenced block (e.g. TypeError)",
        "error_line": "v9. The exception line with run-varying constants masked (0x-hex -> '<hex>', digit runs -> '<n>') so the signature is stable across runs that differ only in addresses and line numbers",
        "frame_function": "v9. The nearest preceding Python frame's function name when the block carries frames; NULL otherwise",
    },
    "item_events": {
        "type": "v10. Timeline event types stored as rows (currently 'reopened'); these never become edges. Replaced only when the timeline section was fetched COMPLETE - a degraded re-ingest (REST source, 404, capability-dropped, truncation cap) leaves stored rows untouched",
        "created_at": "v10. GitHub time of the event; NOT NULL - a malformed event with no stamp is skipped rather than stored with a fabricated identity",
    },
    "pr_commits": {
        "sha": "v10. The commit oid; one row per commit of a PR. Replaced only when the commits section was fetched complete",
        "message": "v10. messageHeadline and messageBody composed; closes_keyword edges with 'commit <sha>' provenance derive from these RETAINED rows on every ingest, so a REST or overflowed re-ingest never retracts them",
    },
    "sync_pending": {
        "number": "v12. One row per number a run could NOT resolve, keyed (repo, number, reason): 'torn' for an unresolved listing/pull tear, 'deletion' for a deletion pass that did not complete. Written BEFORE the unresolved work is attempted, so any raise leaves it pending; a clean run of other items never clears it, and the advancing watermark can never seal it. Cleared when the retry resolves the number - a stored item answering 404 is marked deleted and 410 transferred, an unstored number only clears the obligation (nothing to mark), and both go through the repository-read gate first",
        "reason": "v12. 'torn' or 'deletion' - the two durable retry obligations. doctor --consolidate copies the table (it leads with (repo, number)), so an adopted corpus keeps the debts it owes",
        "computed_at": "v12. When this obligation was FIRST recorded; it never moves (ON CONFLICT DO NOTHING), so a row pending for weeks says so",
    },
    "sync_state": {
        "fetch_source": "v11. The fetch source this store's profile deliberately uses (graphql/rest), stamped at listing-sync start; NULL = unset, the documented graphql default. The --max-age refresh re-reads it under the sync lock; consolidation adopts a post-v11 candidate's value, a pre-v11 candidate leaves it NULL",
        "full_sync_pending": "1 while a full sync has been started but not completed by any clean run, AND whenever an open obligation exists - a sync_pending row (torn or deletion) or a malformed listing row: the sync skipped a listing row it could not parse (issue #88). status derives complete only when full_sync_pending = 0, last_error IS NULL, and listing_floor_active is 0 per repo",
        "listing_floor": "v12. The recovery window an ordinary non-targeted sync pins before it can commit a listing item. It remains through that run and after any ordinary-run failure or crash (including transport, child-fetch, non-quiescence, or malformed-listing faults), and is re-drained from the earlier of this and issues_since. NULL with listing_floor_active=1 is a FULL run's floor - re-drain from the beginning, which subsumes any timestamp. Cleared only by the next clean, SKIP-FREE non-targeted finish (sync --numbers never re-drains the listing, so it never clears the floor). The floor tracks LISTING completeness (quiescence plus parseable rows), so an item-level sync_pending obligation that outlives the same finish is retried through its own seam and does not keep the floor standing - and folded by doctor --consolidate (earliest of the store's and the candidate's)",
        "listing_floor_active": "v12. 1 from the start of every ordinary non-targeted sync until its clean, SKIP-FREE finish; it therefore remains 1 after any ordinary-run failure or crash (including transport, child-fetch, non-quiescence, or malformed-listing faults). The next non-targeted run raises a stale watermark to the floor (a targeted refresh never moves the watermark at all, never clears the floor, and cannot clear last_error while the flag is set); a NULL watermark is never narrowed by it (from-the-beginning already covers the floor's window), so --force still re-reads everything",
        "issues_since": "Watermark passed back verbatim and inclusive; never adjusted",
        "last_error": "Non-null means the last sync did not fully discharge its obligations - it stopped early, or a pending retry it attempted failed. Re-run sync",
        "item_count": "Finish-time snapshot: recomputed at sync finish (and by doctor --consolidate / migrations), so it can lag committed rows after an interrupted run",
        "comment_count": "Finish-time snapshot: recomputed at sync finish (and by doctor --consolidate / migrations), so it can lag committed rows after an interrupted run",
        "edge_count": "Finish-time snapshot: recomputed at sync finish (and by doctor --consolidate / migrations), so it can lag committed rows after an interrupted run",
    },
}

_TABLE_SCOPE = (
    "SELECT name, sql FROM sqlite_master WHERE type = 'table'"
    " AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"
    " AND name NOT LIKE '%\\_fts%' ESCAPE '\\'"
    " ORDER BY name"
)


def _columns(conn: sqlite3.Connection, table: str) -> list[dict]:
    # Double any embedded quote so a hand-crafted table name cannot break
    # out of the PRAGMA identifier (mode=ro bounds the blast radius, but
    # the honest form is to quote properly).
    rows = conn.execute(f'PRAGMA table_info("{table.replace(chr(34), chr(34) * 2)}")').fetchall()
    out = []
    for row in rows:
        name, col_type, notnull = row[1], row[2], row[3]
        note = COLUMN_NOTES.get(table, {}).get(name)
        out.append(
            {
                "name": name,
                "type": col_type,
                "notnull": bool(notnull),
                "note": note,
            }
        )
    return out


def describe_schema(conn: sqlite3.Connection, table: str | None = None) -> dict:
    """Live-DB DDL plus curated notes for one table or every table.

    Raises LookupError when `table` names no known table (the CLI maps that
    to a not_found error envelope)."""
    if table is not None:
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchall()
        if not rows:
            raise LookupError(table)
    else:
        rows = conn.execute(_TABLE_SCOPE).fetchall()
    tables = []
    for row in rows:
        name = row[0]
        tables.append(
            {
                "name": name,
                "ddl": row[1],
                "columns": _columns(conn, name),
            }
        )
    return {"tables": tables}
