"""Evaluation harness (issue #29): measure the derived tier against
GitHub's own ground truth, under leakage controls — rebuilt for issues
#68/#69 around the per-fix-PR backtest.

Ground truth enumeration (issue #68 AC2) unions two provenance streams per
MERGED PR: the GitHub-reported ``closes`` edges, and the admissible
``closes_keyword`` edges (source='keyword', evidence prefixed ``body@`` or
``commit `` — never a comment origin). Eligibility is mode-specific:
bundle needs >= 2 closed issues per fix PR (pairs need partners), triage
and localize admit >= 1. Per-case provenance is 'closes' when the
GitHub-reported stream alone meets the mode's threshold, else 'keyword';
the top-level ``ground_truth`` label is exclusive and threshold-relative:
'github' / 'keyword' / 'mixed'.

The bundle and triage modes replay HISTORY (issue #68 AC1/AC4): one
as-of snapshot per fix PR at that PR's ``created_at``, with the fix PR
itself excluded, built by :func:`prepare_snapshot` as connection-local
TEMP tables that shadow the real ones. The FULL production
``derive.bundle``/``derive.triage`` then runs on the prepared connection
WITHOUT ``as_of`` — the prepared view owns the snapshot (the user-facing
``--as-of`` flag rides the same prepare chain with ``exclude_pr=None``).
Headline metrics are MICRO aggregates over per-case numerators and
denominators (never unions), with macro per-fix-PR averages reported
alongside; every mode carries a baseline (issue #68 AC3) computed on the
same geometry.

A mode whose controls leave zero eligible ground truth raises
:class:`NoGroundTruthError` (a ValueError carrying ``code =
'no_ground_truth'``) instead of reporting empty metrics — the honest
refusal the CLI translates to exit 2.

Metrics and ``corpus_sha256`` are computed inside ONE read snapshot, so a
hash always identifies the corpus the metrics were computed on. The
snapshot view itself never writes the store: temp objects live on the
read-only connection (issue #29 C8's never-write pin).
"""

from __future__ import annotations

import hashlib
import json
import random
import sqlite3
import threading
import time
from datetime import datetime, timezone

from zaxbygraph import derive, export, extract
from zaxbygraph.derive import _parse_instant, load_weights

# Public module aliases retained as patch seams for the eval harness.
derive_triage = derive.triage
derive_bundle = derive.bundle
derive_similar = derive.similar
localize_files = derive.localize_files

#: Modes and their contract metrics: similar -> recall@5 + MRR; localize ->
#: Acc@5 + precision@5; bundle -> pair recall/precision (per-fix-PR
#: backtest); triage -> top1/top3 next-fix rates (per-fix-PR backtest).
EVAL_MODES = ("similar", "localize", "bundle", "triage")

#: Baseline RNG seed (issue #68 AC3): the random baselines are part of the
#: measured contract, so they must be reproducible run over run.
_BASELINE_SEED = 0
_POOL_CAP = 1000
_PAIRED_REPLAY_LOCK = derive._SCORING_LOCK


class NoGroundTruthError(ValueError):
    """Zero eligible ground truth after controls (issue #68 AC6).

    Carries ``code = 'no_ground_truth'`` so the CLI can translate it to a
    coded exit-2 envelope instead of the generic bad_request a plain
    ValueError would get."""

    def __init__(self, message: str, payload: dict | None = None) -> None:
        super().__init__(message)
        self.code = "no_ground_truth"
        self.payload = payload or {}


class PairReplayDivergenceError(ValueError):
    """The paired scoring routes produced different candidate structures."""

    def __init__(self, message: str, payload: dict | None = None) -> None:
        super().__init__(message)
        self.code = "pair_replay_divergence"
        self.payload = payload or {}


class StoreTooOldError(ValueError):
    """The store predates the snapshot floor (swarm feedback FB-005/ASM-2).

    ``prepare_snapshot`` (and therefore every ``--as-of`` read and every
    backtest replay) needs the v10+ floor tables; on an older store the
    shadow builds used to die mid-flight on the first missing table with
    a bare OperationalError. Carries ``code = 'store_too_old'`` — the same
    code export-corpus and the snapshot transport raise — and the message
    names sync as the remedy, so a caller keyed on the code gets the same
    verdict and the same fix everywhere."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.code = "store_too_old"


# ==== as-of snapshot view (issue #68 AC7) ====================================
#
# prepare_snapshot builds connection-local TEMP tables that SHADOW the real
# ones for every reader on the connection (SQLite resolves unqualified
# names temp-first). The store file is never written: mode=ro connections
# host temp objects in the temp database. drop_snapshot tears them down
# explicitly (never rollback-reliant — rollback does not clean temp views).

_SNAPSHOT_TABLES = (
    "items",
    "comments",
    "reviews",
    "edges",
    "pr_files",
    "labels",
    "assignees",
    "issue_field_values",
    "item_events",
    "item_path_refs",
    "item_signatures",
    "sync_state",
)


def drop_snapshot(conn: sqlite3.Connection) -> None:
    """Drop the temp snapshot objects (idempotent)."""
    for name in _SNAPSHOT_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS temp.{name}")
    conn.execute("DROP TABLE IF EXISTS temp.asof_meta")


def _asof_text(
    revisions: list[sqlite3.Row], live_text: str | None, live_stamp: str | None,
    at: datetime,
) -> str | None:
    """As-of text for one entity slot (the query.py _versioned_text
    semantics): the covering revision (valid_from <= T < valid_to, highest
    id first), else the live text when its validity window started at or
    before T, else None — the slot cannot be certified at T."""
    best: sqlite3.Row | None = None
    for row in revisions:
        start = _parse_instant(row["valid_from"])
        end = _parse_instant(row["valid_to"])
        if start is None or end is None:
            continue
        if start <= at < end and (best is None or row["id"] > best["id"]):
            best = row
    if best is not None:
        return best["content"]
    ends = [
        instant
        for instant in (_parse_instant(row["valid_to"]) for row in revisions)
        if instant is not None
    ]
    start = max(ends) if ends else _parse_instant(live_stamp)
    if start is not None and at >= start:
        return live_text
    return None


def prepare_snapshot(
    conn: sqlite3.Connection,
    repo: str,
    as_of: str,
    exclude_pr: int | None = None,
    reopen: bool | set | frozenset | None = None,
) -> sqlite3.Connection:
    """Build the as-of snapshot view on ``conn`` and return the prepared
    connection (the same object — the temp shadows do the work).

    Per-table temporal rules (issue #68 AC7):

    - ``items``: created_at <= T; the excluded fix PR absent; issues closed
      after T (or by the excluded PR, or named in ``reopen``) re-opened
      (state 'open', closed_at/merged_at NULL); PRs created <= T but merged
      after T stay open with merged_at NULL. Title/body carry the AS-OF
      text (revision pre-image chain, else live text under its own start);
      a slot that cannot be certified at T is NULLed and disclosed
      (``text_as_of_unknown``). raw_json's undatable payload fields
      (reactions, milestone) stop contributing once updated_at > T.
    - ``comments``/``reviews``: created/submitted <= T.
    - ``edges``: both item endpoints visible; edges touching the excluded
      PR absent; origin resolved by ``edges.source`` (keyword evidence by
      its comment/commit/body origin, closes by the source PR's merge,
      current-state 'link' edges suppressed wholesale and disclosed).
    - ``pr_files``: only PRs merged at/before T (an open-at-T PR
      contributes no files — origin unknown, disclosed).
    - ``labels``/``assignees``/``issue_field_values``: EMPTY (undated
      current-state rows; disclosed as ``current_state_tables``) — a row
      whose arrival time the store cannot express must never change the
      as-of answer. The extracted items columns
      (``sub_issues_total``/``sub_issues_completed``/
      ``dependencies_blocked_by``/``dependencies_blocking``) are current-
      state extractions too: NULLed per item once ``updated_at > T`` (the
      same undatable rule as the raw_json payload fields) and disclosed
      under the same key.
    - ``item_events``: occurred <= T.
    - ``item_path_refs``/``item_signatures``: comment/review-origin rows
      keep their visible origins; body-origin rows are RE-DERIVED from the
      selected text (the stored rows are current-state).
    - ``sync_state``: copied with BOTH sync stamps set to T — the hotspot
      clock anchor (``hotspot_asof`` echoes it).
    """
    at = _parse_instant(as_of)
    if at is None:
        raise ValueError(f"bad_request: unparseable as_of value: {as_of!r}")
    # Schema floor (FB-005/ASM-2): the snapshot shadows name v10+ tables
    # (item_events first); without them the build died mid-flight on a
    # bare OperationalError. Refuse up front with the store_too_old code
    # (the export/snapshot floor shape) naming sync as the remedy.
    has_events_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view')"
        " AND name = 'item_events'"
    ).fetchone() is not None
    if not has_events_table:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        raise StoreTooOldError(
            f"store_too_old: store schema is v{version}; as-of snapshots"
            " need the v10+ floor tables (item_events is absent);"
            " re-run sync once against this database to migrate"
        )
    stamp = as_of
    disclosures: dict[str, list] = {}
    unparseable: set[int] = set()
    reopen_set: set[int] = set()
    if reopen is not None and not isinstance(reopen, bool):
        reopen_set = {int(n) for n in reopen}

    drop_snapshot(conn)

    # ---- real-table reads (before any shadow exists) ----------------------
    item_rows = conn.execute(
        "SELECT * FROM items WHERE repo = ? ORDER BY number", (repo,)
    ).fetchall()
    real_merged_at = {
        int(r["number"]): r["merged_at"] for r in item_rows if r["merged_at"]
    }
    # closes edges BY the excluded PR (their target issues reopen even when
    # the stored closed_at predates T — the closure is the PR's act).
    closed_by_excluded: set[int] = set()
    if exclude_pr is not None:
        for row in conn.execute(
            "SELECT dst_id FROM edges WHERE repo = ? AND src_type = 'item'"
            " AND dst_type = 'item' AND src_id = ?"
            " AND rel IN ('closes', 'closes_keyword')",
            (repo, str(exclude_pr)),
        ):
            try:
                closed_by_excluded.add(int(row["dst_id"]))
            except (TypeError, ValueError):
                continue

    revisions_by_item: dict[int, dict[str, list[sqlite3.Row]]] = {}
    try:
        for row in conn.execute(
            "SELECT id, number, entity, content, valid_from, valid_to"
            " FROM revisions WHERE repo = ?"
            " AND entity IN ('item_title', 'item_body') ORDER BY id",
            (repo,),
        ):
            revisions_by_item.setdefault(int(row["number"]), {}).setdefault(
                row["entity"], []
            ).append(row)
    except sqlite3.OperationalError:
        revisions_by_item = {}

    # ---- items shadow -------------------------------------------------------
    # The shadow carries one EXTRA column, asof_real_merged_at: the store's
    # real merge stamp for PRs whose merge postdates T (merged_at itself is
    # nulled per the temporal rules). The linked_pr keyword gate keys on
    # whether a closure ever MATERIALIZED — a PR the store knows merged
    # never gates again, in any view — so the replay must be able to see
    # it (C1's leak leg: the fix PR's own closes edges anchor its truth
    # pair unless EXCLUDED; they must not gate the pair out of the pool
    # first).
    cols = [d[0] for d in conn.execute("SELECT * FROM items LIMIT 0").description]
    conn.execute(
        f"CREATE TEMP TABLE items ({', '.join(_quote_ident(c) for c in cols)},"
        " asof_real_merged_at TEXT)"
    )
    visible: set[int] = set()
    text_unknown: set[int] = set()
    asof_bodies: dict[int, str] = {}
    insert_cols = ", ".join(_quote_ident(c) for c in cols)
    placeholders = ", ".join("?" for _ in cols) + ", ?"
    insert_sql = (
        f"INSERT INTO items ({insert_cols}, asof_real_merged_at)"
        f" VALUES ({placeholders})"
    )
    for row in item_rows:
        rec = dict(row)
        number = int(rec["number"])
        if number == exclude_pr:
            continue
        created = rec.get("created_at")
        created_dt = _parse_instant(created)
        if created and created_dt is None:
            # CS-1: a present-but-unparseable created_at is disclosed and
            # the row is discarded (invisible at T, like a post-T row) —
            # never a None-comparison TypeError.
            unparseable.add(number)
            continue
        if not created or created_dt > at:
            continue
        real_merge = rec.get("merged_at")
        visible.add(number)
        slots = revisions_by_item.get(number, {})
        title = _asof_text(
            slots.get("item_title", []), rec.get("title"), rec.get("updated_at"), at
        )
        body = _asof_text(
            slots.get("item_body", []), rec.get("body"), rec.get("updated_at"), at
        )
        if title is None or body is None:
            # A slot _asof_text cannot certify (no covering revision and
            # the live window starts after T) is disclosed and NULLed in
            # the shadow — regardless of whether revision rows exist:
            # the stored live title/body are post-T and must never reach
            # derive's lexical/title tokenizers (store text is never NULL,
            # so a None return is always the uncertifiable case).
            text_unknown.add(number)
        if title is None:
            rec["title"] = None
        else:
            rec["title"] = title
        if body is None:
            rec["body"] = None
        else:
            rec["body"] = body
            asof_bodies[number] = body
        # Temporal state: reopen issues closed after T / by the excluded
        # PR / by the forced reopen set; un-merge PRs merged after T.
        closed_at = rec.get("closed_at")
        closed_after = bool(
            closed_at
            and _parse_instant(closed_at)
            and _parse_instant(closed_at) > at
        )
        merged_at = rec.get("merged_at")
        merged_after = bool(
            merged_at
            and _parse_instant(merged_at)
            and _parse_instant(merged_at) > at
        )
        if rec.get("kind") == "pr":
            if merged_after or (not merged_at and closed_after):
                rec["state"] = "open"
                rec["merged_at"] = None
                rec["closed_at"] = None
        else:
            forced = (
                number in reopen_set
                or number in closed_by_excluded
                or closed_after
                or not closed_at
            )
            if rec.get("state") == "closed" and forced:
                rec["state"] = "open"
                rec["closed_at"] = None
                rec["merged_at"] = None
        # Undatable payload fields stop contributing once the item was
        # updated after T (reactions/sub-issue completion would otherwise
        # leak post-T state through raw_json).
        updated = rec.get("updated_at")
        updated_dt = _parse_instant(updated) if updated else None
        strip_payload = updated_dt is not None and updated_dt > at
        if updated and updated_dt is None:
            # CS-1: an unparseable updated_at is unknowable — fail closed
            # (treat it as post-T: the payload fields stop contributing)
            # and disclose the row instead of raising TypeError.
            unparseable.add(number)
            strip_payload = True
        if strip_payload:
            # The EXTRACTED columns are just as undatable (FB-002/CS-2):
            # sub_issues_* and dependencies_* are current-state extractions
            # whose only timestamp is the item's updated_at — a container
            # that completed AFTER T must not gate 'tracking' inside the
            # as-of view at T. NULL them (missing-feature downstream) and
            # disclose the class once, below, via current_state_tables.
            for col in (
                "sub_issues_total",
                "sub_issues_completed",
                "dependencies_blocked_by",
                "dependencies_blocking",
            ):
                if col in rec:
                    rec[col] = None
        # GitHub status is undated even on an item whose updated_at did
        # not advance. Strip it from the temporary snapshot in either case.
        if rec.get("raw_json") and (strip_payload or rec.get("kind") == "issue"):
            try:
                raw = json.loads(rec["raw_json"])
            except (TypeError, ValueError, RecursionError):
                raw = None
            if isinstance(raw, dict):
                if strip_payload:
                    for key in ("reactions", "milestone", "sub_issues_summary"):
                        raw.pop(key, None)
                if strip_payload or "status" in raw:
                    raw.pop("status", None)
                    rec["raw_json"] = json.dumps(raw)
        conn.execute(insert_sql, (*tuple(rec[c] for c in cols), real_merge))

    if text_unknown:
        disclosures["text_as_of_unknown"] = sorted(text_unknown)
    if unparseable:
        # CS-1: rows whose stored stamps could not be parsed (created_at,
        # updated_at) — each was handled fail-closed and disclosed here,
        # never a TypeError.
        disclosures["unparseable_timestamps"] = sorted(unparseable)

    # ---- comments / reviews -------------------------------------------------
    for table, timestamp in (("comments", "created_at"), ("reviews", "submitted_at")):
        conn.execute(f"CREATE TEMP TABLE {table} AS SELECT * FROM main.{table} WHERE 0")
        rows = conn.execute(
            f"SELECT * FROM main.{table} WHERE repo = ? AND {timestamp} IS NOT NULL",
            (repo,),
        )
        placeholders = ", ".join("?" for _ in rows.description)
        conn.executemany(
            f"INSERT INTO {table} VALUES ({placeholders})",
            (row for row in rows if (seen := _parse_instant(row[timestamp])) is not None and seen <= at),
        )
    comment_ids = {
        (row["number"], row["kind"], row["github_id"])
        for row in conn.execute(
            "SELECT number, kind, github_id FROM comments WHERE repo = ?", (repo,)
        )
    }
    review_ids = {
        (row["number"], row["id"])
        for row in conn.execute(
            "SELECT number, id FROM reviews WHERE repo = ?", (repo,)
        )
    }
    comment_created = {
        row["github_id"]: row["created_at"]
        for row in conn.execute(
            "SELECT github_id, created_at FROM comments WHERE repo = ?", (repo,)
        )
    }

    # ---- edges: endpoint visibility + origin resolution --------------------
    conn.execute("CREATE TEMP TABLE edges AS SELECT * FROM main.edges WHERE 0")
    edge_insert_sql = (
        "INSERT INTO edges (repo, src_type, src_id, rel, dst_type, dst_id,"
        " confidence, evidence, source) VALUES (?,?,?,?,?,?,?,?,?)"
    )
    suppressed_by_source: dict[str, int] = {}
    item_updated = {
        int(r["number"]): r["updated_at"] for r in item_rows if r["updated_at"]
    }
    item_kind = {int(r["number"]): r["kind"] for r in item_rows}
    for row in conn.execute(
        "SELECT * FROM main.edges WHERE repo = ? AND src_type = 'item'"
        " AND dst_type = 'item'",
        (repo,),
    ):
        try:
            src = int(row["src_id"])
            dst = int(row["dst_id"])
        except (TypeError, ValueError):
            # Non-numeric item ids (cross-repo references) never resolve to
            # a local endpoint; keep the row only if BOTH endpoints are the
            # only kinds it can have — item-item numeric. Drop otherwise.
            continue
        if src not in visible or dst not in visible:
            continue
        if exclude_pr is not None and exclude_pr in (src, dst):
            continue
        source = row["source"] or ""
        rel = row["rel"]
        evidence = row["evidence"] or ""
        keep = True
        if source == "keyword":
            if evidence.startswith("comment:"):
                digits = evidence[len("comment:"):].split("@", 1)[0]
                digits = "".join(ch for ch in digits if ch.isdigit())
                ts = comment_created.get(int(digits)) if digits else None
                ts_dt = _parse_instant(ts)
                keep = ts_dt is not None and ts_dt <= at
            elif evidence.startswith("commit "):
                merged = real_merged_at.get(src)
                merged_dt = _parse_instant(merged)
                keep = merged_dt is not None and merged_dt <= at
            else:
                # body@/title origin: the src item's text state at T
                # governs — the stored text (updated_at <= T) or a covering
                # pre-image keeps the reference; an unresolvable state
                # suppresses it.
                updated = item_updated.get(src)
                updated_dt = _parse_instant(updated) if updated else None
                if updated and updated_dt is None:
                    # CS-1: unparseable updated_at — the text state cannot
                    # be proven pre-T, so the stricter revision-covered
                    # branch decides; disclose the row, never TypeError.
                    unparseable.add(src)
                if updated_dt is not None and updated_dt <= at:
                    keep = src not in text_unknown
                else:
                    keep = bool(
                        revisions_by_item.get(src, {}).get("item_body")
                    ) and src not in text_unknown
        elif source == "closing_ref":
            # closingIssuesReferences ride the PR itself: the closure
            # DECLARATION exists from the PR's creation (the endpoint
            # visibility rule above already dropped PRs created after T).
            # This is the stream the fix-PR exclusion removes — without it
            # the excluded PR's own closes edges would leak its truth pair
            # into the replay (C1's leak leg).
            keep = True
        elif source == "timeline":
            if rel in ("closes", "closed_by_commit", "reverts"):
                # The event streams are merge-gated: the merge IS the
                # origin of a timeline closure/revert.
                merged = real_merged_at.get(src)
                merged_dt = _parse_instant(merged)
                keep = merged_dt is not None and merged_dt <= at
            else:
                # Event-stream origins we cannot date (cross-reference
                # mentions and the like): suppressed + disclosed.
                keep = False
        elif source == "link":
            # Current-state facts with no recorded history: suppressed in
            # as-of views + disclosed (the tracking gate's child_of branch
            # therefore cannot fire inside a replay — a disclosed
            # limitation).
            keep = False
        else:
            keep = False
        if keep:
            conn.execute(
                edge_insert_sql,
                (
                    row["repo"], row["src_type"], row["src_id"], row["rel"],
                    row["dst_type"], row["dst_id"], row["confidence"],
                    row["evidence"], row["source"],
                ),
            )
        else:
            suppressed_by_source[source] = suppressed_by_source.get(source, 0) + 1
    if suppressed_by_source:
        disclosures["suppressed_evidence"] = [
            f"edges_by_source.{name}:{count}"
            for name, count in sorted(suppressed_by_source.items())
        ]
    disclosures["current_state_tables"] = [
        "labels", "assignees", "issue_field_values",
        # FB-002/CS-2: the four EXTRACTED items columns are current-state
        # too — a row whose arrival time the store cannot express. They are
        # NULLed per item once updated_at > T (not emptied wholesale like
        # the tables above, because per-item updated_at DOES date them),
        # and the class is disclosed here so the as-of payload never claims
        # they were as-of-certifiable.
        "sub_issues_total", "sub_issues_completed",
        "dependencies_blocked_by", "dependencies_blocking",
    ]

    # comment_count is a derived current-state column: the as-of view
    # recomputes it from the VISIBLE comments, so post-T discussion cannot
    # leak into a replay's demand signal (the stored column counts every
    # comment ever, most of which postdate early snapshots).
    conn.execute(
        "UPDATE items SET comment_count = ("
        " SELECT COUNT(*) FROM comments c WHERE c.repo = items.repo"
        " AND c.number = items.number AND c.kind = 'issue_comment')"
        " WHERE repo = ?",
        (repo,),
    )

    # ---- pr_files: merged-at-T PRs only -------------------------------------
    conn.execute("CREATE TEMP TABLE pr_files AS SELECT * FROM main.pr_files WHERE 0")
    conn.execute(
        "INSERT INTO pr_files SELECT pf.* FROM main.pr_files pf"
        " JOIN items i ON i.repo = pf.repo AND i.number = pf.number"
        " WHERE pf.repo = ? AND i.merged_at IS NOT NULL",
        (repo,),
    )

    # ---- undated current-state tables: empty shadows ------------------------
    for name in ("labels", "assignees", "issue_field_values"):
        conn.execute(f"CREATE TEMP TABLE {name} AS SELECT * FROM main.{name} WHERE 0")

    # ---- item_events ---------------------------------------------------------
    conn.execute("CREATE TEMP TABLE item_events AS SELECT * FROM main.item_events WHERE 0")
    conn.execute(
        "INSERT INTO item_events SELECT * FROM main.item_events"
        " WHERE repo = ? AND created_at <= ?",
        (repo, stamp),
    )

    # ---- text-derived tables: re-derive the body half ------------------------
    conn.execute(
        "CREATE TEMP TABLE item_path_refs AS SELECT * FROM main.item_path_refs WHERE 0"
    )
    ref_insert_sql = (
        "INSERT INTO item_path_refs (repo, number, origin, path, backticked)"
        " VALUES (?,?,?,?,?)"
    )
    for row in conn.execute(
        "SELECT * FROM main.item_path_refs WHERE repo = ?", (repo,)
    ):
        number = int(row["number"])
        if number not in visible:
            continue
        origin = row["origin"] or ""
        if origin.startswith("issue_comment:") or origin.startswith("review_comment:"):
            digits = origin.split(":", 1)[1]
            digits = "".join(ch for ch in digits if ch.isdigit())
            if not digits or (number, "issue_comment" if origin.startswith("issue") else "review_comment", int(digits)) not in comment_ids:
                continue
        elif origin.startswith("review:"):
            digits = origin.split(":", 1)[1]
            digits = "".join(ch for ch in digits if ch.isdigit())
            if not digits or (number, int(digits)) not in review_ids:
                continue
        elif origin == "body":
            # Replaced by the re-derived rows below.
            continue
        else:
            continue
        conn.execute(
            ref_insert_sql,
            (repo, number, origin, row["path"], row["backticked"]),
        )
    for number, body in asof_bodies.items():
        for path, backticked in extract.parse_path_refs(body, repo):
            conn.execute(
                ref_insert_sql,
                (repo, number, "body", path, 1 if backticked else 0),
            )

    conn.execute(
        "CREATE TEMP TABLE item_signatures AS SELECT * FROM main.item_signatures WHERE 0"
    )
    sig_insert_sql = (
        "INSERT INTO item_signatures (repo, number, exception, error_line,"
        " frame_function) VALUES (?,?,?,?,?)"
    )
    sig_done: set[tuple] = set()

    def _signatures(number: int, text: str | None) -> None:
        if not text:
            return
        for exception, error_line, frame_function in extract.parse_error_signatures(
            text
        ):
            key = (number, exception, error_line)
            if key in sig_done:
                continue
            sig_done.add(key)
            conn.execute(
                sig_insert_sql,
                (repo, number, exception, error_line, frame_function),
            )

    for number in sorted(visible):
        if number in asof_bodies:
            _signatures(number, asof_bodies[number])
        elif number in text_unknown:
            continue
    for row in conn.execute(
        "SELECT number, kind, body FROM comments WHERE repo = ?", (repo,)
    ):
        _signatures(int(row["number"]), row["body"])
    for row in conn.execute(
        "SELECT number, body FROM reviews WHERE repo = ?", (repo,)
    ):
        _signatures(int(row["number"]), row["body"])

    # ---- sync_state: the hotspot clock anchors at T ---------------------------
    conn.execute("CREATE TEMP TABLE sync_state AS SELECT * FROM main.sync_state WHERE 0")
    conn.execute(
        "INSERT INTO sync_state SELECT * FROM main.sync_state WHERE repo = ?",
        (repo,),
    )
    conn.execute(
        "UPDATE sync_state SET last_incr_sync_at = ?, last_full_sync_at = ?,"
        " issues_since = ? WHERE repo = ?",
        (stamp, stamp, stamp, repo),
    )

    # ---- disclosures ----------------------------------------------------------
    conn.execute(
        "CREATE TEMP TABLE asof_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    meta = {
        "as_of": stamp,
        "exclude_pr": exclude_pr,
        "repo": repo,
        "text_as_of_unknown": sorted(text_unknown),
        "disclosures": disclosures,
    }
    conn.executemany(
        "INSERT INTO asof_meta (key, value) VALUES (?, ?)",
        [(k, json.dumps(v)) for k, v in meta.items()],
    )
    return conn


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _text_chain_reaches_before(
    conn: sqlite3.Connection, repo: str, number: int, at: datetime
) -> bool:
    """Whether the item's text at ``at`` is certifiable from the store: a
    recorded item_title/item_body pre-image chain reaching before the
    stamp, or a live text whose own validity window started before it (the
    never-edited item case)."""
    try:
        rows = conn.execute(
            "SELECT valid_from, valid_to FROM revisions WHERE repo = ?"
            " AND number = ? AND entity IN ('item_title', 'item_body')",
            (repo, number),
        ).fetchall()
    except sqlite3.OperationalError:
        # Pre-v8 store: no recorded history — only the live-start rule can
        # certify the text.
        rows = []
    if rows:
        for row in rows:
            start = _parse_instant(row["valid_from"])
            end = _parse_instant(row["valid_to"])
            if start is not None and start <= at:
                if end is None or end > at:
                    return True
        ends = [
            e for e in (_parse_instant(r["valid_to"]) for r in rows) if e is not None
        ]
        if ends and max(ends) <= at:
            return True
        return False
    row = conn.execute(
        "SELECT updated_at, created_at FROM items WHERE repo = ? AND number = ?",
        (repo, number),
    ).fetchone()
    if row is None:
        return False
    live_start = _parse_instant(row["updated_at"]) or _parse_instant(row["created_at"])
    return live_start is not None and live_start <= at


# ==== ground-truth enumeration (issue #68 AC2) =================================


def _has_edge_provenance(conn: sqlite3.Connection) -> bool:
    return any(column[1] == "source" for column in conn.execute("PRAGMA table_info(edges)"))


def _fix_pr_cases(
    conn: sqlite3.Connection, repo: str, threshold: int
) -> list[dict]:
    """Merged fix PRs and their closed-issue sets under closes UNION
    admissible closes_keyword, with per-case provenance ('closes' when the
    GitHub-reported stream alone meets ``threshold``)."""
    if not _has_edge_provenance(conn):
        # Before v5, closes also represented keyword links. The old rows
        # cannot identify GitHub-reported fix cases without migration.
        return []
    gh: dict[int, set[int]] = {}
    for row in conn.execute(
        "SELECT CAST(e.src_id AS INTEGER) AS pr, CAST(e.dst_id AS INTEGER) AS n"
        " FROM edges e JOIN items i ON i.repo = e.repo"
        " AND i.number = CAST(e.src_id AS INTEGER)"
        " WHERE e.repo = ? AND e.src_type = 'item' AND e.dst_type = 'item'"
        " AND e.rel = 'closes' AND i.kind = 'pr' AND i.merged_at IS NOT NULL",
        (repo,),
    ):
        if row["pr"] is None or row["n"] is None:
            continue
        gh.setdefault(int(row["pr"]), set()).add(int(row["n"]))
    kw: dict[int, set[int]] = {}
    for row in conn.execute(
        "SELECT CAST(e.src_id AS INTEGER) AS pr, CAST(e.dst_id AS INTEGER) AS n"
        " FROM edges e JOIN items i ON i.repo = e.repo"
        " AND i.number = CAST(e.src_id AS INTEGER)"
        " WHERE e.repo = ? AND e.src_type = 'item' AND e.dst_type = 'item'"
        " AND e.rel = 'closes_keyword' AND e.source = 'keyword'"
        " AND i.kind = 'pr' AND i.merged_at IS NOT NULL"
        " AND (e.evidence LIKE 'body@%' OR e.evidence LIKE 'commit %')",
        (repo,),
    ):
        if row["pr"] is None or row["n"] is None:
            continue
        kw.setdefault(int(row["pr"]), set()).add(int(row["n"]))
    cases: list[dict] = []
    for pr in sorted(set(gh) | set(kw)):
        gh_set = gh.get(pr, set())
        closed = gh_set | kw.get(pr, set())
        if len(closed) < threshold:
            continue
        row = conn.execute(
            "SELECT created_at FROM items WHERE repo = ? AND number = ?",
            (repo, pr),
        ).fetchone()
        cases.append(
            {
                "pr": pr,
                "created_at": row["created_at"] if row else None,
                "gh": gh_set,
                "kw": kw.get(pr, set()),
                "closed": closed,
                "ground_truth": (
                    "closes" if len(gh_set) >= threshold else "keyword"
                ),
            }
        )
    return cases


def _top_level_ground_truth(cases: list[dict]) -> str:
    """Exclusive, threshold-relative label: 'github' when every case's
    GitHub-reported stream alone suffices, 'keyword' when every case needs
    the keyword stream, 'mixed' when both kinds occur."""
    kinds = {case["ground_truth"] for case in cases}
    if kinds == {"closes"}:
        return "github"
    if kinds == {"keyword"}:
        return "keyword"
    return "mixed"


def _pairs_of(numbers: set[int]) -> set[tuple[int, int]]:
    ordered = sorted(numbers)
    return {
        (a, b)
        for i, a in enumerate(ordered)
        for b in ordered[i + 1:]
    }


def _bundle_pair_numbers(snapshot: dict) -> set[tuple[int, int]]:
    """Every co-member pair of the snapshot's bundles (audit view)."""
    out: set[tuple[int, int]] = set()
    for b in snapshot.get("bundles", []):
        members = [
            int(m["number"]) if isinstance(m, dict) else int(m)
            for m in b["members"]
        ]
        out |= _pairs_of(set(members))
    return out


def _closing_prs(conn: sqlite3.Connection, repo: str, number: int) -> list[int]:
    """PRs that closed ``number`` (GitHub-reported ``closes`` edges, with the
    closer as the source endpoint and the closed item as the destination)."""
    rows = conn.execute(
        "SELECT e.src_id FROM edges e"
        " JOIN items i ON i.repo = e.repo AND i.number = e.src_id"
        " WHERE e.repo = ? AND e.src_type = 'item' AND e.dst_type = 'item'"
        " AND e.dst_id = ? AND e.rel = 'closes'"
        " AND i.kind = 'pr' AND i.merged_at IS NOT NULL",
        (repo, str(number)),
    ).fetchall()
    out = []
    for row in rows:
        try:
            out.append(int(row["src_id"]))
        except (TypeError, ValueError):
            continue
    return sorted(set(out))


def _merged_pr_files(
    conn: sqlite3.Connection, repo: str, pr_number: int
) -> set[str]:
    rows = conn.execute(
        "SELECT pf.path, pf.status FROM pr_files pf"
        " JOIN items i ON i.repo = pf.repo AND i.number = pf.number"
        " WHERE pf.repo = ? AND pf.number = ? AND i.merged_at IS NOT NULL",
        (repo, pr_number),
    ).fetchall()
    out = set()
    for row in rows:
        if row["status"] and row["status"] == "removed":
            continue
        out.add(row["path"].replace("\\", "/"))
    return out


def _item_created(
    conn: sqlite3.Connection, repo: str, number: int
) -> str | None:
    row = conn.execute(
        "SELECT created_at FROM items WHERE repo = ? AND number = ?",
        (repo, number),
    ).fetchone()
    return row["created_at"] if row else None


def _revised_after(
    conn: sqlite3.Connection, repo: str, number: int, cutoff_dt: datetime | None
) -> tuple[bool, bool]:
    """``(revised_after_cutoff, control_applicable)``.

    Item revisions are stored per slot — ``entity='item_title'`` or
    ``'item_body'``, with ``kind`` NULL — and ``valid_from`` marks when a
    revision became current. The revisions table is v8+; on older stores
    the control cannot be applied and the caller discloses
    ``revisions_unavailable`` rather than silently passing.
    """
    if cutoff_dt is None:
        return False, False
    try:
        rows = conn.execute(
            "SELECT valid_from FROM revisions WHERE repo = ?"
            " AND number = ? AND entity IN ('item_title', 'item_body')",
            (repo, number),
        ).fetchall()
    except sqlite3.OperationalError:
        return False, False
    for row in rows:
        ts = _parse_instant(row["valid_from"])
        if ts is not None and ts > cutoff_dt:
            return True, True
    return False, True


def _comment_cutoff(
    conn: sqlite3.Connection, repo: str, closing: list[int], fallback: str | None
) -> str | None:
    """The #44 comment-scoping anchor for one eval target: the EARLIEST
    closing PR's creation when closers exist, else the target's own
    ``created_at`` (documented fallback — with no fix PR there is no later
    anchor to scoping the target's evidence)."""
    rows = [
        row
        for row in (
            conn.execute(
                "SELECT created_at FROM items WHERE repo = ? AND number = ?",
                (repo, pr),
            ).fetchone()
            for pr in closing
        )
    ]
    if len(rows) != len(closing) or any(
        row is None or not row["created_at"] for row in rows
    ):
        return fallback
    stamps = [row["created_at"] for row in rows]
    return min(stamps) if stamps else fallback


def _duplicate_pairs(conn: sqlite3.Connection, repo: str) -> dict[int, set[int]]:
    """Reciprocal duplicate_of edges folded into unordered target->partners."""
    pairs: dict[int, set[int]] = {}
    for row in conn.execute(
        "SELECT src_id, dst_id FROM edges WHERE repo = ?"
        " AND src_type = 'item' AND dst_type = 'item' AND rel = 'duplicate_of'",
        (repo,),
    ):
        try:
            src, dst = int(row["src_id"]), int(row["dst_id"])
        except (TypeError, ValueError):
            continue
        pairs.setdefault(src, set()).add(dst)
        pairs.setdefault(dst, set()).add(src)
    return pairs


def _snapshot_sha(conn: sqlite3.Connection, repo: str) -> tuple[str | None, list[str]]:
    """Corpus sha for the store's default include set, or None + label when
    the store predates the v10 export floor (``store_too_old``) or postdates
    this build's schema (``store_too_new``)."""
    labels = []
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version < export.MIN_EXPORT_VERSION:
        labels.append("store_too_old")
        return None, labels
    if version > export.CURRENT_USER_VERSION:
        labels.append("store_too_new")
        return None, labels
    pieces = export.iter_corpus_content_lines(conn, repo, frozenset())
    return export.corpus_sha256_from_lines(pieces), labels


_ATTRIBUTION_STAGES = ("hit", "missing", "gated", "anchorless", "ranked_out", "unassigned")


def _truth_adapters(
    conn: sqlite3.Connection, repo: str, *,
    fix_cases: list[dict] | None = None, include_bundle: bool = True,
) -> dict[str, list[tuple]]:
    """Enumerate native store-truth identities for reconciliation."""
    if fix_cases is None:
        fix_cases = _fix_pr_cases(conn, repo, 1)
    triage = [(case["pr"], issue) for case in fix_cases for issue in sorted(case["closed"])]
    bundle = [
        (case["pr"], first, second)
        for case in fix_cases
        for first, second in sorted(_pairs_of(case["closed"]))
    ] if include_bundle else []
    similar = []
    for target, partners in sorted(_duplicate_pairs(conn, repo).items()):
        cutoff = _parse_instant(_item_created(conn, repo, target))
        if cutoff is None:
            continue
        for partner in sorted(partners):
            partner_at = _parse_instant(_item_created(conn, repo, partner))
            if partner_at is not None and partner_at <= cutoff:
                similar.append((target, partner))
    localize = []
    for case in fix_cases:
        for path in sorted(_merged_pr_files(conn, repo, case["pr"])):
            localize.append((case["pr"], path))
    return {"triage": triage, "similar": similar, "localize": localize, "bundle": bundle}


def _truth_control_counts(
    conn: sqlite3.Connection, repo: str, fix_cases: list[dict], localize_prs: set[int],
) -> dict[str, dict]:
    """Count and identify native truth instances excluded by timestamps."""
    duplicate_pairs = _duplicate_pairs(conn, repo)
    targets_without_created_at: list[str] = []
    partners_excluded: list[str] = []
    for target, partners in sorted(duplicate_pairs.items()):
        cutoff = _parse_instant(_item_created(conn, repo, target))
        if cutoff is None:
            targets_without_created_at.extend(
                f"{target}:{partner}" for partner in sorted(partners)
            )
            continue
        for partner in sorted(partners):
            partner_at = _parse_instant(_item_created(conn, repo, partner))
            if partner_at is None or partner_at > cutoff:
                partners_excluded.append(f"{target}:{partner}")
    return {
        **({} if _has_edge_provenance(conn) else {
            "fix_pr_provenance": {
                "available": False,
                "reason": "store_missing_edge_source",
                "minimum_schema": 5,
            },
        }),
        "similar": {
            "targets_without_parseable_created_at": len(targets_without_created_at),
            "partners_after_target_cutoff_or_unparseable": len(partners_excluded),
            "excluded_pairs": {
                "targets_without_parseable_created_at": targets_without_created_at,
                "partners_after_target_cutoff_or_unparseable": partners_excluded,
            },
        },
        "triage": {
            "cases_without_parseable_created_at": sum(
                1 for case in fix_cases if _parse_instant(case.get("created_at")) is None
            )
        },
        "localize": {
            "cases_without_parseable_created_at": sum(
                1 for case in fix_cases
                if case["pr"] in localize_prs
                and _parse_instant(case.get("created_at")) is None
            )
        },
        "bundle": {
            "cases_without_parseable_created_at": sum(
                1 for case in fix_cases
                if len(case["closed"]) >= 2 and _parse_instant(case.get("created_at")) is None
            )
        },
    }


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
        (name,),
    ).fetchone() is not None


def _normalized_timestamp(value: object) -> str | None:
    parsed = _parse_instant(value) if isinstance(value, str) else None
    if parsed is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _timeline_timestamp(evidence: object) -> str | None:
    if not isinstance(evidence, str):
        return None
    prefix = "timeline closed event "
    for part in evidence.split(extract.EVIDENCE_SEP):
        if part.startswith(prefix):
            candidate = part[len(prefix):]
            if _parse_instant(candidate) is not None:
                return candidate
    return None


def _closure_arrival(
    conn: sqlite3.Connection, repo: str, source_pr: int, source: str | None,
    evidence: str | None,
) -> tuple[str | None, str]:
    evidence_stamp = _timeline_timestamp(evidence)
    if evidence_stamp is not None:
        return evidence_stamp, "timeline_event_created_at"
    if source == "closing_ref":
        row = conn.execute(
            "SELECT merged_at FROM items WHERE repo = ? AND number = ?",
            (repo, source_pr),
        ).fetchone()
        return (row["merged_at"], "pr_merged_at") if row is not None else (None, "pr_merge_unavailable")
    if source == "timeline":
        return None, "timeline_event_timestamp_unavailable"
    if source == "keyword":
        return None, "keyword_observation_timestamp_unavailable"
    return None, "provenance_timestamp_unavailable"


def _retained_closing_links(
    prepared: sqlite3.Connection, repo: str, targets: set[int],
) -> list[tuple[str, str, str, str]]:
    """Read only relevant closure identities from the actual scored snapshot."""
    target_ids = {str(number) for number in targets}
    return sorted(
        (row["src_id"], row["dst_id"], row["rel"], row["source"])
        for row in prepared.execute(
            "SELECT src_id, dst_id, rel, source FROM edges WHERE repo = ?"
            " AND src_type = 'item' AND dst_type = 'item'"
            " AND rel IN ('closes', 'closes_keyword')",
            (repo,),
        )
        if row["dst_id"] in target_ids
    )


def _mode_visibility_cases(
    conn: sqlite3.Connection,
    repo: str,
    mode: str,
    result: dict,
) -> list[dict]:
    """Project only cases the selected scorer actually replayed."""
    cases: list[dict] = []
    if mode in ("triage", "bundle"):
        for entry in result.get("per_fix_pr", ()):
            pr = entry.get("pr")
            if pr is None or "visible_paths" not in entry:
                continue
            targets = sorted({int(n) for n in entry.get("closed_issues", ())})
            cases.append({
                "case_id": str(pr),
                "pr": int(pr),
                "item_cutoff": entry.get("created_at"),
                "comment_cutoff": entry.get("created_at"),
                "targets": targets,
                "exclude_pr": int(pr),
                "visible_files_by_target": entry.get("visible_paths"),
                "retained_closing_links": entry.get("retained_closing_links"),
                "source": "executed_case",
            })
    elif mode == "similar":
        for entry in result.get("per_target", ()):
            target = entry.get("target")
            if target is None:
                continue
            target = int(target)
            cases.append({
                "case_id": str(target),
                "pr": target,
                "item_cutoff": entry.get("item_cutoff") or entry.get("created_at") or _item_created(conn, repo, target),
                "comment_cutoff": entry.get("comment_cutoff"),
                "targets": [target],
                "visible_files": entry.get("visible_files"),
                "source": "executed_scorer",
            })
    elif mode == "localize":
        grouped: dict[int, list[dict]] = {}
        for entry in result.get("per_fix_pr", ()):
            try:
                target = int(entry["issue"])
            except (KeyError, TypeError, ValueError):
                continue
            grouped.setdefault(target, []).append(entry)
        for target, entries in sorted(grouped.items()):
            first = entries[0]
            closing = sorted({int(entry["pr"]) for entry in entries if entry.get("pr") is not None})
            cases.append({
                "case_id": str(target),
                "pr": target,
                "item_cutoff": first.get("target_created_at") or _item_created(conn, repo, target),
                "comment_cutoff": first.get("comment_cutoff"),
                "targets": [target],
                "closing_prs": first.get("closing_prs") or closing,
                "visible_files": first.get("visible_files"),
                "source": "executed_scorer",
            })
    return cases


def _visibility_diagnostics(
    conn: sqlite3.Connection,
    repo: str,
    cases: list[dict],
    *,
    mode: str,
    result: dict,
    adapters: dict[str, list[tuple]],
    fix_cases: list[dict],
) -> dict:
    """Report mode-specific historical paths, evidence, and denominators."""
    visible_files: dict[str, list[str]] = {}
    case_cutoffs: dict[str, dict] = {}
    path_status: dict[str, dict] = {}
    held_out: list[dict] = []
    seen_held: set[tuple] = set()

    def hold(case: dict, issue: int, kind: str, identity: object,
             stamp: object, *, reason: str, path: str | None = None,
             time_basis: str | None = None) -> None:
        normalized = _normalized_timestamp(stamp)
        unverifiable = normalized is None
        key = (case["case_id"], issue, kind, str(identity), normalized, path)
        if key in seen_held:
            return
        seen_held.add(key)
        record = {
            "pr": case["pr"],
            "issue": issue,
            "kind": kind,
            "id": identity,
            "created_at": normalized,
            "unverifiable": unverifiable,
            "reason": "timestamp_unparseable" if unverifiable else reason,
        }
        if path is not None:
            record["path"] = path
        if time_basis is not None:
            record["time_basis"] = time_basis
        held_out.append(record)

    edge_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(edges)")
    }
    edge_fields = ["src_id", "dst_id", "rel"]
    edge_fields.extend(name for name in ("source", "evidence") if name in edge_columns)
    for case in cases:
        case_id = case["case_id"]
        item_cutoff = case.get("item_cutoff")
        comment_cutoff = case.get("comment_cutoff")
        item_at = _parse_instant(item_cutoff)
        comment_at = _parse_instant(comment_cutoff)
        normalized_item = _normalized_timestamp(item_cutoff)
        normalized_comment = _normalized_timestamp(comment_cutoff)
        case_cutoffs[case_id] = {
            "item_cutoff": normalized_item,
            "comment_cutoff": normalized_comment,
            "item_cutoff_unverifiable": item_at is None,
            "comment_cutoff_applied": comment_cutoff is not None,
            "comment_cutoff_unverifiable": comment_cutoff is not None and comment_at is None,
        }

        captured_by_target = case.get("visible_files_by_target")
        paths_verifiable = True
        if isinstance(captured_by_target, dict):
            paths = sorted({
                str(path).replace(chr(92), "/")
                for target_paths in captured_by_target.values()
                if target_paths is not None
                for path in target_paths
            })
            paths_verifiable = all(value is not None for value in captured_by_target.values())
            source_name = "executed_prepared_snapshot"
        elif case.get("visible_files") is not None:
            paths = sorted({str(path).replace(chr(92), "/") for path in case["visible_files"]})
            source_name = case.get("source", "executed_scorer")
        else:
            paths, source_name = None, "executed_scorer_paths_unavailable"
        visible_files[case_id] = paths or []
        path_status[case_id] = {
            "source": source_name,
            "verifiable": paths is not None and paths_verifiable,
            **({"unavailable_targets": sorted(
                int(target) for target, value in captured_by_target.items()
                if value is None
            )} if isinstance(captured_by_target, dict) and not paths_verifiable else {}),
        }

        targets = sorted({int(n) for n in case.get("targets", ())})
        captured_links = case.get("retained_closing_links")
        retained_links = {tuple(link) for link in captured_links} if captured_links is not None else None
        closing_prs = {int(n) for n in case.get("closing_prs", ())}
        if case.get("exclude_pr") is not None:
            closing_prs.add(int(case["exclude_pr"]))

        for issue in targets:
            if comment_at is not None:
                for row in conn.execute(
                    "SELECT github_id, created_at FROM comments"
                    " WHERE repo = ? AND number = ?",
                    (repo, issue),
                ):
                    stamp = row["created_at"]
                    parsed = _parse_instant(stamp)
                    if parsed is None or parsed > comment_at:
                        hold(case, issue, "comment", row["github_id"], stamp,
                             reason="after_comment_cutoff")
                for row in conn.execute(
                    "SELECT id, submitted_at FROM reviews"
                    " WHERE repo = ? AND number = ?",
                    (repo, issue),
                ):
                    stamp = row["submitted_at"]
                    parsed = _parse_instant(stamp)
                    if parsed is None or parsed > comment_at:
                        hold(case, issue, "review", row["id"], stamp,
                             reason="after_comment_cutoff")

            if item_at is not None and _table_exists(conn, "revisions"):
                for row in conn.execute(
                    "SELECT id, valid_from FROM revisions"
                    " WHERE repo = ? AND number = ?",
                    (repo, issue),
                ):
                    stamp = row["valid_from"]
                    parsed = _parse_instant(stamp)
                    if parsed is None or parsed > item_at:
                        hold(case, issue, "revision", row["id"], stamp,
                             reason="after_item_cutoff")

            if comment_at is not None and _table_exists(conn, "item_path_refs"):
                origin_stamps: dict[str, tuple[str | None, bool]] = {}
                for row in conn.execute(
                    "SELECT origin, path FROM item_path_refs"
                    " WHERE repo = ? AND number = ?",
                    (repo, issue),
                ):
                    origin = str(row["origin"] or "")
                    if origin == "body" or origin.startswith("body:"):
                        continue
                    if origin not in origin_stamps:
                        origin_stamps[origin] = derive.origin_timestamp(
                            conn, repo, issue, origin
                        )
                    stamp, resolved = origin_stamps[origin]
                    parsed = _parse_instant(stamp)
                    if parsed is None or parsed > comment_at or not resolved:
                        prefix = origin.split(":", 1)[0]
                        kind = {
                            "issue_comment": "comment_path",
                            "review_comment": "review_comment_path",
                            "review": "review_path",
                            "rename": "rename",
                        }.get(prefix, "path_ref")
                        identity = origin.split(":", 1)[-1] if ":" in origin else origin
                        hold(case, issue, kind, identity, stamp,
                             reason="after_comment_cutoff", path=row["path"])

            if item_at is not None:
                sql = (
                    "SELECT " + ", ".join(edge_fields)
                    + " FROM edges WHERE repo = ? AND dst_id = ?"
                    " AND src_type = 'item' AND dst_type = 'item'"
                    " AND rel IN ('closes', 'closes_keyword')"
                )
                for row in conn.execute(sql, (repo, str(issue))):
                    try:
                        source_pr = int(row["src_id"])
                    except (TypeError, ValueError):
                        continue
                    source = row["source"] if "source" in row.keys() else None
                    evidence = row["evidence"] if "evidence" in row.keys() else None
                    arrival, time_basis = _closure_arrival(conn, repo, source_pr, source, evidence)
                    parsed = _parse_instant(arrival)
                    withheld = parsed is None or parsed > item_at
                    if retained_links is not None:
                        withheld = (row["src_id"], row["dst_id"], row["rel"], source) not in retained_links
                    elif mode in ("triage", "bundle") and source == "closing_ref":
                        # The prepared snapshot retains declarations once their PR is visible.
                        # Keep the closure event timestamp as provenance if the link is withheld.
                        declaration_at = _parse_instant(_item_created(conn, repo, source_pr))
                        withheld = declaration_at is None or declaration_at > item_at
                    if source_pr in closing_prs or withheld:
                        hold(
                            case, issue, "closing_link",
                            f"{source_pr}:{row['dst_id']}:{row['rel']}", arrival,
                            reason=(
                                "closing_pr_excluded" if source_pr in closing_prs
                                else "closure_via_merge" if time_basis == "pr_merged_at"
                                else "after_item_cutoff"
                            ),
                            time_basis=time_basis,
                        )

        if item_at is not None:
            for row in conn.execute(
                "SELECT pf.number, pf.path, i.merged_at FROM pr_files pf"
                " JOIN items i ON i.repo = pf.repo AND i.number = pf.number"
                " WHERE pf.repo = ? AND i.kind = 'pr'"
                " AND i.merged_at IS NOT NULL"
                " AND (julianday(i.merged_at) >= julianday(?)"
                " OR julianday(i.merged_at) IS NULL)",
                (repo, normalized_item or str(item_cutoff)),
            ):
                stamp = row["merged_at"]
                merged = _parse_instant(stamp)
                if merged is None or merged > item_at:
                    hold(case, int(row["number"]), "pr_file",
                         f"{row['number']}:{row['path']}", stamp,
                         reason="after_item_cutoff", path=row["path"])

    store_truth_counts = {name: len(instances) for name, instances in adapters.items()}
    bundle_counts = {
        case["pr"]: len(case["closed"]) * (len(case["closed"]) - 1) // 2
        for case in fix_cases
    }
    store_truth_counts["bundle"] = sum(bundle_counts.values())
    per_mode_denominators = dict(store_truth_counts)
    invalid_prs = {
        case["pr"] for case in fix_cases if _parse_instant(case.get("created_at")) is None
    }
    per_mode_denominators["triage"] -= sum(
        1 for pr, _issue in adapters["triage"] if pr in invalid_prs
    )
    per_mode_denominators["bundle"] -= sum(bundle_counts[pr] for pr in invalid_prs)
    metric_name = {
        "triage": "eligible_targets",
        "similar": "eligible_targets",
        "localize": "eligible_targets",
        "bundle": "truth_case_total",
    }[mode]
    metrics = result.get("metrics") or {}
    measured = metrics.get(metric_name, 0)
    measured_case_denominators = {mode: measured if isinstance(measured, int) else 0}
    denominator_status = {
        name: {
            "kind": "post_control_estimate",
            "for_executed_mode": name == mode,
        }
        for name in EVAL_MODES
    }
    return {
        "visible_files": visible_files,
        "case_cutoffs": case_cutoffs,
        "path_status": path_status,
        "held_out_identities": held_out,
        "per_mode_denominators": per_mode_denominators,
        "store_truth_counts": store_truth_counts,
        "denominator_status": denominator_status,
        "measured_case_denominators": measured_case_denominators,
    }


def replay_reconciliation(
    conn: sqlite3.Connection,
    repo: str,
    *,
    mode: str,
    result: dict | None = None,
    leakage: dict[int, list[str]] | None = None,
    replayed_prs: set[int] | None = None,
    sample: dict | None = None,
) -> dict:
    """Reconcile native truth against evidence recorded by the executed mode."""
    result = result or {}
    sample = sample or result.get("sample") or result.get("_sample") or {}
    fix_cases = _fix_pr_cases(conn, repo, 1)
    adapters = _truth_adapters(conn, repo, fix_cases=fix_cases, include_bundle=mode == "bundle")
    stages: list[dict] = []
    not_replayed: list[dict] = []
    cases_by_pr = {case["pr"]: case for case in fix_cases}
    per_pr_entries: dict[int, list[dict]] = {}
    for entry in result.get("per_fix_pr", []):
        try:
            pr = int(entry["pr"])
        except (KeyError, TypeError, ValueError):
            continue
        per_pr_entries.setdefault(pr, []).append(entry)
    per_fix = {pr: entries[-1] for pr, entries in per_pr_entries.items()}
    per_target = {}
    for entry in result.get("per_target", []):
        try:
            per_target[int(entry["target"])] = entry
        except (KeyError, TypeError, ValueError):
            continue
    sample_exclusions = {
        entry["pr"]: entry["reason"]
        for entry in sample.get("exclusions", ())
        if entry.get("pr") is not None
    }
    for identity in adapters[mode]:
        if mode == "triage" and replayed_prs is not None and identity[0] not in replayed_prs:
            pr, issue = identity
            not_replayed.append({
                "instance": f"{pr}:{issue}",
                "pr": pr,
                "issue": issue,
                "reason": sample_exclusions.get(pr, "not_replayed (case not selected by sample)"),
            })
            continue

        reason = None
        if mode in ("triage", "bundle"):
            pr = int(identity[0])
            endpoints = [int(number) for number in identity[1:]]
            case = cases_by_pr.get(pr)
            entry = per_fix.get(pr, {})
            missing = case is None or _parse_instant(case.get("created_at")) is None
            excluded = {int(number) for number in entry.get("excluded_endpoints", ())}
            endpoint_times = [_parse_instant(_item_created(conn, repo, number)) for number in endpoints]
            post_cutoff = case is not None and _parse_instant(case.get("created_at")) is not None and any(
                stamp is None or stamp > _parse_instant(case["created_at"])
                for stamp in endpoint_times
            )
            if mode == "triage":
                ranked = list(entry.get("ranked", ()))
                candidate_pool = set(ranked)
                hit = any(number in ranked[:3] for number in endpoints)
                gated_numbers = set((entry.get("gated") or {}).get("numbers", ()))
                gated = any(number in gated_numbers for number in endpoints)
                if missing:
                    stage, reason = "missing", "case_cutoff_unavailable"
                elif any(number in excluded for number in endpoints) or post_cutoff:
                    stage, reason = "unassigned", "endpoint_excluded_or_after_cutoff"
                elif hit:
                    stage = "hit"
                elif gated:
                    stage, reason = "gated", "executed_ranker_gate"
                elif endpoints[0] in candidate_pool:
                    issue_number = endpoints[0]
                    has_analog = entry.get("analog_admissions", {}).get(issue_number)
                    resolved_paths = entry.get("visible_paths", {}).get(issue_number)
                    if has_analog is False and resolved_paths == []:
                        stage, reason = "anchorless", "no_resolved_paths_or_merged_pr_anchor"
                    else:
                        stage, reason = "ranked_out", "outside_top3"
                else:
                    stage = "unassigned"
                    reason = "rank_limit_exclusion" if entry.get("cap_bound") else "anchor_admission_not_recorded"
            else:
                pool = {int(number) for number in entry.get("pool", ())}
                proposals = {tuple(sorted(map(int, pair))) for pair in entry.get("proposed_pairs", ())}
                hit = tuple(sorted(endpoints)) in proposals
                if missing:
                    stage, reason = "missing", "case_cutoff_unavailable"
                elif any(number in excluded for number in endpoints) or post_cutoff:
                    stage, reason = "unassigned", "endpoint_excluded_or_after_cutoff"
                elif hit:
                    stage = "hit"
                elif all(number in pool for number in endpoints):
                    stage, reason = "ranked_out", "both_endpoints_admitted_pair_not_proposed"
                else:
                    stage = "unassigned"
                    missing_endpoints = set(endpoints) - pool
                    ranked_out = set(entry.get("initial_pool_ranked_out_endpoints", ()))
                    reason = (
                        "rank_limit_exclusion" if missing_endpoints <= ranked_out
                        else "endpoint_admission_not_recorded"
                    )
            issue = endpoints[0]

        elif mode == "similar":
            target, partner = map(int, identity)
            entry = per_target.get(target, {})
            cutoff = _parse_instant(entry.get("item_cutoff") or entry.get("created_at") or _item_created(conn, repo, target))
            visible = {int(number) for number in entry.get("visible", ())}
            ranked = {int(number) for number in entry.get("ranked", ())}
            present = {int(number) for number in entry.get("present", ())}
            partner_cutoff = _parse_instant(_item_created(conn, repo, partner))
            if not entry:
                stage, reason = "unassigned", "executed_case_not_recorded"
            elif cutoff is None:
                stage, reason = "missing", "target_cutoff_unavailable"
            elif partner_cutoff is None or partner_cutoff > cutoff:
                stage, reason = "unassigned", "partner_after_or_without_target_cutoff"
            elif partner in ranked:
                stage = "hit"
            elif partner in visible:
                stage, reason = "ranked_out", "outside_top5"
            elif partner in present:
                stage, reason = "anchorless", "present_in_executed_context_not_admitted"
            else:
                stage, reason = "unassigned", "partner_not_admitted_by_executed_scorer"
            pr, issue = target, partner

        elif mode == "localize":
            pr, path = identity
            entries = per_pr_entries.get(int(pr), [])
            issue_entries = [entry for entry in entries if entry.get("issue") is not None]
            ranked_any = any(path in set(entry.get("ranked", ())) for entry in issue_entries)
            pool_any = any(path in set(entry.get("pool", ())) for entry in issue_entries)
            issue_cutoffs = [
                _parse_instant(entry.get("target_created_at") or _item_created(conn, repo, int(entry["issue"])))
                for entry in issue_entries
            ]
            if not issue_entries:
                stage, reason = "missing", "executed_issue_case_not_recorded"
            elif all(cutoff is None for cutoff in issue_cutoffs):
                stage, reason = "missing", "target_cutoff_unavailable"
            elif ranked_any:
                stage = "hit"
            elif pool_any:
                stage, reason = "ranked_out", "outside_top5"
            else:
                stage, reason = "unassigned", "path_not_in_executed_path_pool"
            issue = path

        record = {"instance": f"{pr}:{issue}", "pr": pr, "issue": issue, "stage": stage}
        if reason is not None:
            record["reason"] = reason
        if mode == "similar":
            record.update(target=pr, partner=issue)
        elif mode == "localize":
            record["path"] = issue
        elif mode == "bundle":
            record["issues"] = list(identity[1:])
            record["instance"] = f"{pr}:{identity[1]}:{identity[2]}"
        stages.append(record)

    counts = {
        stage: sum(record["stage"] == stage for record in stages)
        for stage in _ATTRIBUTION_STAGES
    }
    visibility = _visibility_diagnostics(
        conn, repo, _mode_visibility_cases(conn, repo, mode, result),
        mode=mode, result=result, adapters=adapters, fix_cases=fix_cases,
    )
    store_truth_counts = visibility["store_truth_counts"]
    denominators = {
        **visibility["per_mode_denominators"],
        **visibility["measured_case_denominators"],
    }

    baselines = result.get("baselines") or {}
    baseline = baselines.get("lowest_number_first")
    baseline_disclosure = baseline if baseline is not None else {"value": None, "reason": "no replayed pool"}
    cap = result.get("pool_cap") or {}
    cap_cases = list(cap.get("cases", ()))
    if mode == "triage" and not cap_cases:
        cap_cases = [entry["pr"] for entry in result.get("per_fix_pr", ()) if entry.get("cap_bound")]
    ceilings = {"limit": _POOL_CAP, "bound": bool(cap_cases), "cases": cap_cases}
    if mode == "bundle":
        applied = {
            entry["pr"]: entry["pool_limit"]
            for entry in result.get("per_fix_pr", ())
            if isinstance(entry.get("pool_limit"), int)
        }
        limits = set(applied.values())
        cap_cases = [
            entry["pr"] for entry in result.get("per_fix_pr", ())
            if entry.get("initial_pool_bound")
        ]
        ceilings = {
            "limit": next(iter(limits)) if len(limits) == 1 else None,
            "bound": bool(cap_cases),
            "cases": cap_cases,
            "scope": "initial_ungated_pool",
            "blocker_relaxation_may_expand": True,
        }
        if len(limits) > 1:
            ceilings["per_case_limits"] = applied
    elif mode in ("similar", "localize"):
        ceilings = {"limit": None, "bound": False, "cases": [], "rank_window": 5}
    disclosed_baselines = {"lowest_number_first": baseline_disclosure}
    mode_keys = {"similar": "random_recall_at_5", "localize": "most_touched", "bundle": "random_same_size", "triage": "lowest_number_first"}
    for name, key in mode_keys.items():
        value = baselines.get(key)
        disclosed_baselines[name] = value if value is not None else {"value": None, "reason": f"no replayed pool for {name}"}
    if mode == "triage":
        disclosed_baselines["lowest_number_first"] = baseline_disclosure

    all_instances = [record["instance"] for record in stages + not_replayed]
    attribution = {
        "stages": stages,
        "counts": counts,
        "exactly_once": len(all_instances) == len(set(all_instances)) == len(adapters[mode]),
        "truth_controls": _truth_control_counts(
            conn, repo, fix_cases, {pr for pr, _path in adapters["localize"]},
        ),
        "not_replayed": not_replayed,
        "sampling": {
            "sampled": replayed_prs is not None,
            "replayed_cases": len(replayed_prs) if replayed_prs is not None else None,
            "not_replayed_instances": len(not_replayed),
        },
    }
    empty_denominators = {}
    for name, count in denominators.items():
        if count == 0:
            reason = (
                f"{name} has no eligible denominator after controls"
                if name == mode and store_truth_counts.get(name, 0) > 0
                else f"{name} has no store-derived truth"
            )
            empty_denominators[name] = {"denominator": 0, "reason": reason}
        else:
            empty_denominators[name] = count
    return {
        "attribution": attribution,
        "visibility": visibility,
        "disclosures": {
            "empty_denominators": empty_denominators,
            "baselines": disclosed_baselines,
            "candidate_ceilings": ceilings,
            "denominator_units": (
                "visibility.per_mode_denominators estimates post-control store-truth instances; "
                "visibility.measured_case_denominators counts eligible targets (similar, "
                "localize, triage) or eligible truth pairs across fix-PR cases (bundle) "
                "for the executed mode. empty_denominators uses the measured unit for the "
                "executed mode and the estimated unit for the other modes."
            ),
        },
    }


def _paired_route_replay(conn: sqlite3.Connection, repo: str, weights: dict, cases: list[dict], corpus_sha256: str | None) -> dict:
    """Run each route on fresh snapshots and compare complete rows.

    Timings are instrumented diagnostics; forward and reverse compare like
    workloads, and no quality claim is made from warm-vs-cold order.
    ``cache_state`` is ``fresh`` and ``config_digest`` binds the workload.
    The paired replay serializes module-global instrumentation process-wide.
    """

    with derive.paired_scoring_replay():
        return _paired_route_replay_locked(conn, repo, weights, cases, corpus_sha256)


def _paired_route_replay_locked(
    conn: sqlite3.Connection,
    repo: str,
    weights: dict,
    cases: list[dict],
    corpus_sha256: str | None,
) -> dict:
    """Compare both routes before moving on to another case."""
    route_order = ("reference", "optimized")
    diagnostic_route_order = ("optimized", "reference")
    operations = ("pair_components", "_rank_candidates", "_anchor_list", "path_parts")
    operation_counts = {f"{route}.{op}": 0 for route in route_order for op in operations}
    operation_timings = {route: dict.fromkeys(operations, 0.0) for route in route_order}
    selection_timings = dict.fromkeys(route_order, 0.0)
    triage_timings = dict.fromkeys(route_order, 0.0)
    capture_timings = dict.fromkeys(route_order, 0.0)
    reverse_timings = dict.fromkeys(route_order, 0.0)
    row_counts = dict.fromkeys(route_order, 0)
    capture_ranker_calls = {route: {} for route in route_order}
    capture_candidate_counts = {route: {} for route in route_order}
    capture_candidate_list_lengths = {route: {} for route in route_order}
    capture_case_targets = {route: [] for route in route_order}
    case_count = 0
    identity_diff = []
    reverse_identity_diff = []
    config_digest = None

    def check_config(out: dict) -> None:
        nonlocal config_digest
        effective = dict(out["weights"])
        affinity = effective.pop("affinity")
        actual_digest = {
            key: hashlib.sha256(
                json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            for key, value in (
                ("derive", affinity), ("triage", effective),
                ("claims", out["claims_config"]),
            )
        }
        if config_digest is None:
            config_digest = actual_digest
        elif actual_digest != config_digest:
            raise PairReplayDivergenceError(
                "pair_replay_divergence: effective configuration changed during replay",
                {"pair_replay": {"config_digest": config_digest,
                                 "changed_config_digest": actual_digest}},
            )

    def forward(case: dict, route: str) -> tuple[list[dict], list[tuple[int, list[dict]]]]:
        prepared = prepare_snapshot(
            conn, repo, as_of=case["created_at"], exclude_pr=case["pr"], reopen=True,
        )
        candidate_lists = []
        in_triage = True
        ranker_active = False
        names = (
            ("pair_components", "_rank_candidates", "_anchor_list", "PurePosixPath")
            if route == "optimized"
            else ("_pair_components_reference", "_rank_candidates_reference",
                  "_anchor_list_reference", "PurePosixPath")
        )
        originals = {name: getattr(derive, name) for name in names}

        def wrap(op, run_operation):
            def measured(*args, **kwargs):
                nonlocal ranker_active
                if not derive.paired_scoring_replay_active() or (op == "path_parts" and not ranker_active):
                    return run_operation(*args, **kwargs)
                previous_ranker_active = ranker_active
                if op == "_rank_candidates":
                    ranker_active = True
                started = time.perf_counter()
                try:
                    result = run_operation(*args, **kwargs)
                finally:
                    elapsed = time.perf_counter() - started
                    ranker_active = previous_ranker_active
                    if op == "_rank_candidates" and not in_triage:
                        key = f"{route}.capture_ranker"
                        operation_counts[key] = operation_counts.get(key, 0) + 1
                        capture_timings[route] += elapsed
                    else:
                        operation_counts[f"{route}.{op}"] += 1
                        operation_timings[route][op] += elapsed
                        if op == "_rank_candidates":
                            selection_timings[route] += elapsed
                if op == "_rank_candidates":
                    number = args[2] if len(args) > 2 else kwargs["number"]
                    candidate_lists.append((number, result))
                    pr_key, target_key = str(case["pr"]), str(number)
                    calls = capture_ranker_calls[route].setdefault(pr_key, {})
                    calls[target_key] = calls.get(target_key, 0) + 1
                    appends = capture_candidate_counts[route].setdefault(pr_key, {})
                    appends[target_key] = appends.get(target_key, 0) + 1
                    capture_candidate_list_lengths[route][f"{pr_key}:{target_key}"] = len(result)
                return result
            return measured

        try:
            for name, op in zip(names, operations):
                setattr(derive, name, wrap(op, originals[name]))
            started = time.perf_counter()
            out = derive.triage(
                prepared, repo, limit=_POOL_CAP, include_gated=False,
                weights=weights, route=route,
            )
            triage_timings[route] += time.perf_counter() - started
            in_triage = False
            check_config(out)
            rows = out["rows"]
            row_counts[route] += len(rows)
            capabilities = derive._Capabilities(prepared)
            context = derive.build_context(prepared, repo, capabilities)
            coupling, support, population = derive._coupling_index(prepared, repo, capabilities)
            context.update(
                coupling_support=coupling, coupling_filesupport=support,
                coupling_population=population, route=route,
            )
            ranker = getattr(derive, names[1])
            captured_targets = []
            affinity = out["weights"]["affinity"]
            for target in context["items"]:
                ranker(context, affinity, target, None, frozenset(), False)
                captured_targets.append(target)
            capture_case_targets[route].append({
                "pr": case["pr"], "eligible_targets": sorted(captured_targets),
            })
            return rows, candidate_lists
        finally:
            for name, function in originals.items():
                setattr(derive, name, function)
            drop_snapshot(prepared)

    def first_difference(reference: list, optimized: list) -> int:
        return next(
            (index for index, (a, b) in enumerate(zip(reference, optimized)) if a != b),
            min(len(reference), len(optimized)),
        )

    def compare_case(case: dict) -> None:
        pr = case["pr"]
        reference, reference_candidates = forward(case, "reference")
        optimized, optimized_candidates = forward(case, "optimized")
        differences = {}
        if reference != optimized:
            index = first_difference(reference, optimized)
            differences["triage"] = {
                "reference_rows": len(reference),
                "optimized_rows": len(optimized),
                "reference_number": reference[index].get("number") if index < len(reference) else None,
                "optimized_number": optimized[index].get("number") if index < len(optimized) else None,
            }
        if reference_candidates != optimized_candidates:
            mismatch = first_difference(reference_candidates, optimized_candidates)
            differences["candidates"] = {
                "call_index": mismatch,
                "reference_target": (
                    reference_candidates[mismatch][0] if mismatch < len(reference_candidates) else None
                ),
                "optimized_target": (
                    optimized_candidates[mismatch][0] if mismatch < len(optimized_candidates) else None
                ),
            }
        if differences:
            identity_diff.append({"pr": pr, **differences})
        del reference_candidates, optimized_candidates
        for route, expected in (("optimized", optimized), ("reference", reference)):
            prepared = prepare_snapshot(
                conn, repo, as_of=case["created_at"], exclude_pr=pr, reopen=True,
            )
            try:
                reverse_started = time.perf_counter()
                replayed = derive.triage(
                    prepared, repo, limit=_POOL_CAP, include_gated=False,
                    weights=weights, route=route,
                )
                reverse_timings[route] += time.perf_counter() - reverse_started
                check_config(replayed)
                if replayed["rows"] != expected:
                    reverse_identity_diff.append({"pr": pr, "route": route})
            finally:
                drop_snapshot(prepared)

    for case in cases:
        if _parse_instant(case.get("created_at")) is not None:
            compare_case(case)
            case_count += 1

    for route in route_order:
        total = operation_counts[f"{route}._rank_candidates"] + operation_counts.get(
            f"{route}.capture_ranker", 0,
        )
        if total:
            operation_counts[f"{route}.rank_candidates_total"] = total
        targets = sum(len(counts) for counts in capture_candidate_counts[route].values())
        if targets:
            operation_counts[f"{route}.capture_candidate_targets"] = targets
    equivalent = not identity_diff
    reverse_equivalent = not reverse_identity_diff
    enrichment_timings = {
        route: max(0.0, triage_timings[route] - selection_timings[route])
        for route in route_order
    }
    instrumentation_overhead = {
        route: max(0.0, triage_timings[route] - reverse_timings[route])
        for route in route_order
    }
    out = {
        "identity_diff": identity_diff,
        "reverse_identity_diff": reverse_identity_diff,
        "operation_counts": operation_counts,
        "selection_cost": {
            "reference_cases": case_count,
            "optimized_cases": case_count,
            "reverse_cases": dict.fromkeys(route_order, case_count),
            "route_timings": selection_timings,
            "operation_timings": operation_timings,
            "ranker_total_seconds": selection_timings,
            "seconds": selection_timings,
            "selection_seconds": selection_timings,
            "triage_total_seconds": triage_timings,
            "capture_seconds": capture_timings,
            "reverse_seconds": reverse_timings,
            "instrumented": True,
            "reverse_instrumented": False,
            "instrumentation_overhead_estimate": instrumentation_overhead,
            "instrumentation_overhead_disclosure": (
                "difference between instrumented forward and uninstrumented"
                " reverse triage loops; estimate, not isolated measurement"
            ),
            "definitions": {
                "selection": "cumulative time inside the _rank_candidates wrapper",
                "capture": (
                    "ranker time inside the all-items candidate-capture loop; "
                    "path_parts counts PurePosixPath constructions during ranker calls only"
                ),
                "reverse": "same per-case triage workload in optimized-first order",
                "enrichment": "derived triage total minus measured selection",
            },
        },
        "enrichment_cost": {
            "reference_rows": row_counts["reference"],
            "optimized_rows": row_counts["optimized"],
            "units": "rows",
            "timed": False,
            "derived": True,
            "method": "triage total minus measured selection (includes gates, stage-2 analog, vocab, serialization)",
            "seconds": enrichment_timings,
        },
        "diagnostic_route_order": list(diagnostic_route_order),
        "reverse_equivalence": reverse_equivalent,
        "equivalence": equivalent and reverse_equivalent,
        "route_order": list(route_order),
        "order_scope": "per_case",
        "cache_state": "fresh",
        "config_digest": config_digest,
        "config_scope": "paired comparisons only. Headline metrics use a separate scoring pass.",
        "corpus_sha256": corpus_sha256,
        "capture_ranker_calls": capture_ranker_calls,
        "capture_candidate_counts": capture_candidate_counts,
        "capture_candidate_list_lengths": capture_candidate_list_lengths,
        "capture_case_targets": capture_case_targets,
        "envelope_version": "0.3",
    }
    if not out["equivalence"]:
        raise PairReplayDivergenceError(
            "pair_replay_divergence: forward or reverse replay results differ",
            {"pair_replay": out},
        )
    return out


def run_eval(
    conn: sqlite3.Connection,
    repo: str,
    mode: str,
    weights: dict | None = None,
    sample: int | None = None,
    pair_replay: bool = False,
) -> dict:
    """Run one eval mode under its leakage controls.

    ``weights=None`` resolves the effective defaults here, so a direct
    caller's envelope carries the same weights the derivation scored with.
    Metrics and ``corpus_sha256`` share one read snapshot so the hash
    always identifies the corpus the metrics were computed on. Every
    result is ``derived: true`` and carries the weights used, so a metric
    is always tied to the ``[derive]`` configuration that produced it. A
    mode with zero eligible ground truth after controls RAISES
    :class:`NoGroundTruthError` (issue #68 AC6) instead of reporting
    empty metrics.
    """
    if mode not in EVAL_MODES:
        raise ValueError(f"unknown eval mode: {mode} (expected one of {EVAL_MODES})")
    if sample is not None and mode != "triage":
        raise ValueError("bad_request: --sample is triage-only")
    if pair_replay and mode != "triage":
        raise ValueError("bad_request: --pair-replay is triage-only")
    if sample is not None and (not isinstance(sample, int) or sample < 1):
        raise ValueError("bad_request: --sample must be a positive integer")
    if not repo:
        raise ValueError("repo_required: eval needs a resolved repository")

    leakage: dict[int, list[str]] = {}
    if weights is None:
        weights = load_weights()
    conn.execute("BEGIN DEFERRED")
    try:
        sha, labels = _snapshot_sha(conn, repo)
        try:
            if mode == "similar":
                result = _eval_similar(conn, repo, weights, leakage)
            elif mode == "localize":
                result = _eval_localize(conn, repo, weights, leakage)
            elif mode == "triage":
                result = _eval_triage(
                    conn, repo, weights, leakage, sample=sample,
                    pair_replay=pair_replay, corpus_sha256=sha,
                )
            else:
                result = _eval_bundle(conn, repo, weights, leakage)
        except NoGroundTruthError as exc:
            prior_payload = getattr(exc, "payload", None) or {}
            diagnostics = replay_reconciliation(
                conn, repo, mode=mode, result=prior_payload,
                leakage=leakage,
                replayed_prs=(set(prior_payload["sample"]["ids"])
                              if mode == "triage" and prior_payload.get("sample") is not None
                              else None),
                sample=prior_payload.get("sample"),
            )
            exc.payload = {**prior_payload, **diagnostics}
            if prior_payload.get("disclosures"):
                exc.payload["disclosures"] = prior_payload["disclosures"]
            raise
        result.update(replay_reconciliation(
            conn, repo, mode=mode, result=result, leakage=leakage,
            sample=result.get("_sample"),
            replayed_prs=(
                {entry["pr"] for entry in result.get("per_fix_pr", [])}
                if sample is not None and mode == "triage" else None
            ),
        ))
        if sample is not None and mode == "triage":
            result["sample"] = result.pop("_sample", None)
            result["sample_size"] = result["sample"]["sample_size"]
        if pair_replay and mode == "triage":
            result["pair_replay"] = _paired_route_replay(
                conn, repo, weights, result.get("per_fix_pr", []), sha
            )
    finally:
        drop_snapshot(conn)
        conn.rollback()

    result.update(
        {
            "mode": mode,
            "repo": repo,
            "corpus_sha256": sha,
            "with_leakage": {str(k): v for k, v in sorted(leakage.items())},
            "labels": labels,
            "weights": weights,
            "derived": True,
        }
    )
    return result


def _eval_similar(
    conn: sqlite3.Connection,
    repo: str,
    weights: dict | None,
    leakage: dict[int, list[str]],
) -> dict:
    """Duplicate detection: for each duplicate_of target, does the planted
    partner rank in the top 5 (recall@5) and at what reciprocal rank (MRR)?
    The candidate pool is untruncated before the visibility filter so a
    post-cutoff leader can never crowd a pre-cutoff partner out of the
    ranking; recall/MRR denominators count only partners visible at the
    cutoff. The ``random_recall_at_5`` baseline draws 5 random visible
    candidates per target (fixed seed) on the same geometry."""
    pairs = _duplicate_pairs(conn, repo)
    recalls: list[float] = []
    rr: list[float] = []
    eligible = 0
    baseline_recalls: list[float] = []
    baseline_rr: list[float] = []
    per_target: list[dict] = []
    for target, partners in sorted(pairs.items()):
        cutoff = _item_created(conn, repo, target)
        if cutoff is None:
            leakage.setdefault(target, []).append("missing_created_at")
            continue
        cutoff_dt = _parse_instant(cutoff)
        if cutoff_dt is None:
            leakage.setdefault(target, []).append("created_at_unparseable")
            continue
        revised, revisions_ok = _revised_after(conn, repo, target, cutoff_dt)
        if not revisions_ok:
            leakage.setdefault(target, []).append("revisions_unavailable")
        elif revised:
            leakage.setdefault(target, []).append("item_revised_after_cutoff")
        closing = _closing_prs(conn, repo, target)
        leakage.setdefault(target, []).append("signature_origin_unknown")
        excluded_adjacency = {
            frozenset((target, partner)) for partner in partners
        } | {frozenset((target, pr)) for pr in closing}
        comment_cutoff = _comment_cutoff(conn, repo, closing, cutoff)
        target_paths: set[str] = set()
        present_numbers: set[int] = set(partners)
        try:
            out = derive_similar(
                conn,
                repo,
                target,
                limit=None,
                weights=weights,
                exclude_adjacency=excluded_adjacency,
                filtered_sources={"keyword"},
                suppress_signals={"signature"},
                item_cutoff=cutoff,
                comment_cutoff=comment_cutoff,
                _target_paths=target_paths,
                _present_numbers=present_numbers,
            )
        except LookupError:
            leakage.setdefault(target, []).append("target_missing")
            continue
        visible, unknown = _visible_candidates(out, cutoff)
        if unknown:
            leakage.setdefault(target, []).append("candidate_created_at_unknown")
        visible_numbers = [c["number"] for c in visible]
        in_scope = [p for p in partners if p in set(visible_numbers)]
        per_target.append({
            "target": target, "created_at": cutoff, "item_cutoff": cutoff,
            "comment_cutoff": comment_cutoff, "closing_prs": closing,
            "visible_files": sorted(target_paths),
            "present": sorted(present_numbers),
            "visible": visible_numbers, "truth": in_scope,
            "ranked": visible_numbers[:5],
        })
        if not in_scope:
            continue
        ranked = visible_numbers[:5]
        eligible += 1
        recalls.append(sum(1 for p in in_scope if p in ranked) / len(in_scope))
        best = 0.0
        for partner in in_scope:
            if partner in ranked:
                best = max(best, 1.0 / (ranked.index(partner) + 1))
        rr.append(best)
        rng = random.Random(_BASELINE_SEED)
        # FB-004/CUB-9678: the random baseline draws from the FULL visible
        # candidate set — the same geometry the real ranking ranks. The old
        # pool excluded the partners, so a draw could never hit one and
        # random_recall_at_5 was identically 0.0 — a baseline that cannot
        # fire is not a floor, it is a vanity metric.
        pool = [c["number"] for c in visible]
        draws = pool[:5] if len(pool) <= 5 else rng.sample(pool, 5)
        baseline_recalls.append(
            sum(1 for p in in_scope if p in draws) / len(in_scope)
        )
        best = 0.0
        for partner in in_scope:
            if partner in draws:
                best = max(best, 1.0 / (draws.index(partner) + 1))
        baseline_rr.append(best)
    if not recalls:
        raise NoGroundTruthError(
            "no_ground_truth: no duplicate_of ground truth with a visible"
            " partner after controls in this store",
            {"per_target": per_target},
        )
    return {
        "metrics": {
            "recall_at_5": sum(recalls) / len(recalls),
            "mrr": sum(rr) / len(rr),
            "eligible_targets": eligible,
            "targets_total": len(pairs),
        },
        "per_target": per_target,
        "baselines": {
            "random_recall_at_5": {
                "recall_at_5": (
                    sum(baseline_recalls) / len(baseline_recalls)
                    if baseline_recalls
                    else None
                ),
                "mrr": (
                    sum(baseline_rr) / len(baseline_rr) if baseline_rr else None
                ),
                **({} if baseline_recalls else {"reason": "no visible candidate pool"}),
            }
        },
    }


def _eval_localize(
    conn: sqlite3.Connection,
    repo: str,
    weights: dict | None,
    leakage: dict[int, list[str]],
) -> dict:
    """Localization: for each issue a merged PR closed (closes UNION
    admissible keyword evidence — issue #68 AC2), is one of the fix's files
    in the top 5 ranked by :func:`localize_files` (acc@5), and what share
    of the top 5 the truth files fill (precision@5)? The fix PR is excluded
    from the candidate pool and comment-derived references cut at its
    creation. The ``most_touched`` baseline ranks files by raw pr_files
    frequency over the same visible merged PRs."""
    closers_by_issue: dict[int, set[int]] = {}
    for case in _fix_pr_cases(conn, repo, 1):
        for n in case["closed"]:
            closers_by_issue.setdefault(n, set()).add(case["pr"])
    hits: list[float] = []
    precisions: list[float] = []
    base_hits: list[float] = []
    base_precisions: list[float] = []
    per_fix: list[dict] = []
    eligible = 0
    for target in sorted(closers_by_issue):
        closing = sorted(closers_by_issue[target])
        truth_files: set[str] = set()
        for pr in closing:
            truth_files |= _merged_pr_files(conn, repo, pr)
        if not truth_files:
            continue
        cutoff = _item_created(conn, repo, target)
        if cutoff is None:
            leakage.setdefault(target, []).append("missing_created_at")
            continue
        cutoff_dt = _parse_instant(cutoff)
        if cutoff_dt is None:
            leakage.setdefault(target, []).append("created_at_unparseable")
            continue
        revised, revisions_ok = _revised_after(conn, repo, target, cutoff_dt)
        if not revisions_ok:
            leakage.setdefault(target, []).append("revisions_unavailable")
        elif revised:
            leakage.setdefault(target, []).append("item_revised_after_cutoff")
        fix_created = [
            conn.execute(
                "SELECT created_at FROM items WHERE repo = ? AND number = ?",
                (repo, pr),
            ).fetchone()["created_at"]
            for pr in closing
        ]
        comment_cutoff = min((t for t in fix_created if t), default=None)
        if comment_cutoff is None:
            leakage.setdefault(target, []).append("fix_pr_created_at_unknown")
        target_paths: set[str] = set()
        out = localize_files(
            conn,
            repo,
            target,
            weights=weights,
            cutoff=cutoff,
            top=5,
            excluded_prs=set(closing),
            comment_cutoff=comment_cutoff,
            _target_paths=target_paths,
        )
        for note in out.get("leakage_notes", []):
            leakage.setdefault(target, []).append(note)
        pool = _eval_pool(conn, repo, target, cutoff, closing)
        reachable_truth = truth_files & pool
        for pr in closing:
            truth_for_pr = _merged_pr_files(conn, repo, pr)
            per_fix.append({
                "pr": pr, "issue": target,
                "created_at": conn.execute("SELECT created_at FROM items WHERE repo = ? AND number = ?", (repo, pr)).fetchone()["created_at"],
                "target_created_at": cutoff, "comment_cutoff": comment_cutoff,
                "closing_prs": closing,
                "visible_files": sorted(target_paths) if pr == closing[0] else None,
                "pool": sorted(pool),
                "ranked": [f["path"] for f in out["files"][:5]],
                "truth_files": sorted(truth_for_pr),
            })

        if not reachable_truth:
            continue
        eligible += 1
        top_paths = [f["path"] for f in out["files"][:5]]
        hits.append(1.0 if set(top_paths) & reachable_truth else 0.0)
        precisions.append(len(set(top_paths) & reachable_truth) / 5.0)
        # most_touched baseline: raw pr_files frequency over the same pool.
        freq: dict[str, int] = {}
        rows = conn.execute(
            "SELECT pf.number, pf.path, pf.status FROM pr_files pf"
            " JOIN items i ON i.repo = pf.repo AND i.number = pf.number"
            " WHERE pf.repo = ? AND i.merged_at IS NOT NULL",
            (repo,),
        ).fetchall()
        cutoff_dt_pool = _parse_instant(cutoff)
        for row in rows:
            if row["number"] in set(closing):
                continue
            if row["status"] and row["status"] == "removed":
                continue
            merged_dt = _parse_instant(
                conn.execute(
                    "SELECT merged_at FROM items WHERE repo = ? AND number = ?",
                    (repo, row["number"]),
                ).fetchone()["merged_at"]
            )
            if cutoff_dt_pool is not None and (
                merged_dt is None or merged_dt > cutoff_dt_pool
            ):
                continue
            path = row["path"].replace("\\", "/")
            if path in pool:
                freq[path] = freq.get(path, 0) + 1
        top_touched = [
            p
            for p, _ in sorted(freq.items(), key=lambda e: (-e[1], e[0]))[:5]
        ]
        base_hits.append(1.0 if set(top_touched) & reachable_truth else 0.0)
        base_precisions.append(len(set(top_touched) & reachable_truth) / 5.0)
    if not hits:
        raise NoGroundTruthError(
            "no_ground_truth: no issue closed by a merged PR (closes or"
            " admissible closes_keyword evidence) with reachable truth"
            " files after controls in this store",
            {"per_fix_pr": per_fix},
        )
    provenance = [
        case["ground_truth"] for case in _fix_pr_cases(conn, repo, 1)
    ]
    return {
        "metrics": {
            "acc_at_5": sum(hits) / len(hits),
            "precision_at_5": sum(precisions) / len(precisions),
            "eligible_targets": eligible,
            "targets_total": len(closers_by_issue),
        },
        "per_fix_pr": per_fix,
        "ground_truth": _top_level_ground_truth(
            [{"ground_truth": p} for p in provenance]
        ),
        "per_fix_pr": per_fix,
        "baselines": {
            "most_touched": {
                "acc_at_5": (
                    sum(base_hits) / len(base_hits) if base_hits else None
                ),
                "precision_at_5": (
                    sum(base_precisions) / len(base_precisions)
                    if base_precisions
                    else None
                ),
                **(
                    {} if base_hits else {"reason": "no visible merged-PR pool"}
                ),
            }
        },
    }


def _eval_pool(
    conn: sqlite3.Connection,
    repo: str,
    target: int,
    cutoff: str,
    excluded_prs: list[int],
) -> set[str]:
    """The reachable candidate pool for one localize target (vocabulary from
    merged PRs at/before the cutoff, minus the excluded PRs)."""
    rows = conn.execute(
        "SELECT pf.number, pf.path, pf.status, i.merged_at FROM pr_files pf"
        " JOIN items i ON i.repo = pf.repo AND i.number = pf.number"
        " WHERE pf.repo = ? AND i.merged_at IS NOT NULL",
        (repo,),
    ).fetchall()
    cutoff_dt = _parse_instant(cutoff)
    pool: set[str] = set()
    for row in rows:
        if row["number"] in excluded_prs:
            continue
        if row["status"] and row["status"] == "removed":
            continue
        merged_dt = _parse_instant(row["merged_at"])
        if cutoff_dt is not None and (merged_dt is None or merged_dt > cutoff_dt):
            continue
        pool.add(row["path"].replace("\\", "/"))
    return pool


def _visible_candidates(
    out: dict, cutoff: str | None, kind: str | None = None
) -> tuple[list[dict], bool]:
    """Candidates visible at the target's item-visibility cutoff.

    Returns (visible, any_unknown_created_at): a candidate whose created_at
    cannot be parsed cannot be proven pre-cutoff, which flags leakage rather
    than silently counting it. ``kind`` optionally restricts the pool
    (bundles pair issues with issues).
    """
    cutoff_dt = _parse_instant(cutoff)
    visible: list[dict] = []
    unknown = False
    for c in out["candidates"]:
        if kind is not None and c.get("kind") != kind:
            continue
        ts = _parse_instant(c.get("created_at"))
        if ts is None:
            unknown = True
            continue
        if cutoff_dt is not None and ts > cutoff_dt:
            continue
        visible.append(c)
    return visible, unknown


# ==== per-fix-PR backtests (issues #68 AC1/AC4) ================================


def _scoreable_case(
    conn: sqlite3.Connection,
    repo: str,
    case: dict,
    leakage: dict[int, list[str]] | None = None,
) -> dict:
    """Visibility-filtered truth for one fix-PR case: pairs whose endpoints
    are visible at the case's stamp, with the suppressed endpoints
    disclosed. Per-endpoint control notes (missing/unparseable created_at,
    revised-after-stamp, revisions unavailable) ride ``leakage`` — the same
    disclosure surface the per-target modes carry."""
    stamp = case["created_at"]
    at = _parse_instant(stamp)
    excluded_endpoints: list[int] = []
    if at is None:
        excluded_endpoints = sorted(case["closed"])
    else:
        for n in case["closed"]:
            created = _item_created(conn, repo, n)
            if created is None:
                if leakage is not None:
                    leakage.setdefault(n, []).append("missing_created_at")
                excluded_endpoints.append(n)
                continue
            created_dt = _parse_instant(created)
            if created_dt is None:
                if leakage is not None:
                    leakage.setdefault(n, []).append("created_at_unparseable")
                excluded_endpoints.append(n)
                continue
            if created_dt > at:
                excluded_endpoints.append(n)
                continue
            if leakage is not None:
                revised, revisions_ok = _revised_after(conn, repo, n, at)
                if not revisions_ok:
                    leakage.setdefault(n, []).append("revisions_unavailable")
                elif revised:
                    leakage.setdefault(n, []).append("item_revised_after_cutoff")
    scoreable = case["closed"] - set(excluded_endpoints)
    return {
        "scoreable": scoreable,
        "excluded_endpoints": sorted(excluded_endpoints),
        "at": at,
    }


def _eval_bundle(
    conn: sqlite3.Connection,
    repo: str,
    weights: dict | None,
    leakage: dict[int, list[str]],
) -> dict:
    """Per-fix-PR bundle backtest (issue #68 AC1): replay the FULL
    production bundler on one prepared as-of snapshot per merged
    multi-issue fix PR (at the PR's created_at, the PR itself excluded) and
    score its proposed co-member pairs against the PR's closed-issue pairs.
    Headline metrics are MICRO aggregates (per-case numerators and
    denominators summed, never unioned); ``truth_pairs`` stays the AUDIT
    count of distinct closed-by-one-PR pairs."""
    cases = _fix_pr_cases(conn, repo, 2)
    if not cases:
        raise NoGroundTruthError(
            "no_ground_truth: no merged PR closes >= 2 issues (closes or"
            " admissible closes_keyword evidence) in this store"
        )
    per_fix: list[dict] = []
    proposed_union: set[tuple[int, int]] = set()
    truth_pairs_audit: set[tuple[int, int]] = set()
    hits_total = 0
    proposed_total = 0
    truth_total = 0
    eligible_endpoints: set[int] = set()
    precisions: list[float] = []
    recalls: list[float] = []
    base_hits_total = 0
    base_proposed_total = 0
    base_truth_total = 0
    base_precisions: list[float] = []
    base_recalls: list[float] = []
    base_exact: list[float] = []
    exact_sets: list[float] = []
    scoreable_cases = 0
    for case in cases:
        stamp = case["created_at"]
        # CUB-9686: a case whose fix PR carries no parseable created_at is
        # SKIPPED with the _eval_similar disclosure discipline — there is no
        # instant to replay, and prepare_snapshot would abort the whole eval
        # with a bad_request ValueError.
        if stamp is None:
            leakage.setdefault(case["pr"], []).append("missing_created_at")
            continue
        if _parse_instant(stamp) is None:
            leakage.setdefault(case["pr"], []).append("created_at_unparseable")
            continue
        info = _scoreable_case(conn, repo, case, leakage)
        truth = _pairs_of(info["scoreable"])
        truth_pairs_audit |= _pairs_of(case["closed"])
        disclosures: list[str] = []
        for n in info["excluded_endpoints"]:
            disclosures.append(f"excluded_endpoint:{n}")
        if info["at"] is not None:
            for n in sorted(case["closed"]):
                if not _text_chain_reaches_before(conn, repo, n, info["at"]):
                    disclosures.append("text_as_of_unknown")
                    break
        entry = {
            "pr": case["pr"],
            "created_at": stamp,
            "ground_truth": case["ground_truth"],
            "closed_issues": sorted(case["closed"]),
            "truth_pairs": len(truth),
            "excluded_endpoints": info["excluded_endpoints"],
            "disclosures": disclosures,
        }
        if not truth:
            entry.update(
                {
                    "proposed_pairs": [],
                    "hits": 0,
                    "precision": None,
                    "recall": None,
                    "exact_set": 0,
                    "scoreable": False,
                }
            )
            per_fix.append(entry)
            continue
        scoreable_cases += 1
        prepared = prepare_snapshot(
            conn, repo, as_of=stamp, exclude_pr=case["pr"], reopen=True
        )
        visible_paths = dict.fromkeys(case["closed"])
        initial_pool_stats = {"endpoints": set(case["closed"])}
        pool_bound = False
        try:
            snapshot = derive_bundle(
                prepared, repo, weights=weights, _visible_paths=visible_paths,
                _initial_pool_stats=initial_pool_stats,
            )
            # Blocker relaxation can expand the pool after this initial cut.
            top_k_echo = initial_pool_stats.get("limit")
            if top_k_echo is not None:
                ungated_count = initial_pool_stats["ungated"]
                pool_bound = ungated_count > top_k_echo
                if pool_bound:
                    disclosures.append(
                        f"eval_triage_pool_cap: the replayed bundler's"
                        f" initial pool was the top-k ungated ranking cut"
                        f" at [triage] top_k={top_k_echo}"
                        f" ({ungated_count} ungated rows); the bundler's"
                        f" blocker-relaxation path may still admit"
                        f" blocked-only rows beyond that cut;"
                        f" a relaxed row needs all open prerequisites earlier"
                        f" in its bundle to be emitted"
                    )
            entry["retained_closing_links"] = _retained_closing_links(prepared, repo, case["closed"])
        finally:
            drop_snapshot(prepared)
        entry["visible_paths"] = visible_paths
        proposed = _bundle_pair_numbers(snapshot)
        entry["pool"] = list(snapshot.get("pool", []))
        entry["pool_limit"] = top_k_echo
        entry["initial_pool_bound"] = pool_bound
        entry["initial_pool_ranked_out_endpoints"] = initial_pool_stats.get("ranked_out_endpoints", [])
        entry["proposed_pairs"] = [list(p) for p in sorted(proposed)]
        entry["bundles"] = snapshot.get("bundles", [])
        hits = len(proposed & truth)
        entry["hits"] = hits
        entry["precision"] = hits / len(proposed) if proposed else None
        entry["recall"] = hits / len(truth)
        entry["scoreable"] = True
        members_sets = [
            {
                int(m["number"]) if isinstance(m, dict) else int(m)
                for m in b["members"]
            }
            for b in snapshot.get("bundles", [])
        ]
        entry["exact_set"] = 1 if any(
            ms == info["scoreable"] for ms in members_sets
        ) else 0
        per_fix.append(entry)
        proposed_union |= proposed
        hits_total += hits
        proposed_total += len(proposed)
        truth_total += len(truth)
        eligible_endpoints |= info["scoreable"]
        if proposed:
            precisions.append(hits / len(proposed))
        recalls.append(hits / len(truth))
        exact_sets.append(float(entry["exact_set"]))
        # random_same_size baseline on the same geometry (fixed seed).
        rng = random.Random(_BASELINE_SEED)
        pool = list(snapshot.get("pool", []))
        rng.shuffle(pool)
        sizes = [len(b["members"]) for b in snapshot.get("bundles", [])]
        base_groups: list[set[int]] = []
        index = 0
        for size in sizes:
            base_groups.append(set(pool[index : index + size]))
            index += size
        base_proposed: set[tuple[int, int]] = set()
        for group in base_groups:
            base_proposed |= _pairs_of(group)
        base_hits = len(base_proposed & truth)
        base_hits_total += base_hits
        base_proposed_total += len(base_proposed)
        base_truth_total += len(truth)
        if base_proposed:
            base_precisions.append(base_hits / len(base_proposed))
        base_recalls.append(base_hits / len(truth))
        base_exact.append(
            1.0 if any(g == info["scoreable"] for g in base_groups) else 0.0
        )
    if not scoreable_cases or not truth_total:
        raise NoGroundTruthError(
            "no_ground_truth: every fix PR's truth pairs lost their endpoints"
            " to the as-of controls in this store",
            {"per_fix_pr": per_fix},
        )
    random_baseline = {
        "pair_precision": (
            base_hits_total / base_proposed_total if base_proposed_total else None
        ),
        "pair_recall": (
            base_hits_total / base_truth_total if base_truth_total else None
        ),
        "exact_set_rate": (
            sum(base_exact) / len(base_exact) if base_exact else None
        ),
    }
    if random_baseline["pair_precision"] is None:
        random_baseline["reason"] = "no baseline proposals on this geometry"
    return {
        "metrics": {
            "pair_recall": hits_total / truth_total,
            "pair_precision": (
                hits_total / proposed_total if proposed_total else None
            ),
            "proposed_case_total": proposed_total,
            "truth_case_total": truth_total,
            "truth_pairs": len(truth_pairs_audit),
            "eligible_targets": len(eligible_endpoints),
            "targets_total": len({n for c in cases for n in c["closed"]}),
            "exact_set_rate": (
                sum(exact_sets) / len(exact_sets) if exact_sets else None
            ),
        },
        "macro_precision": (
            sum(precisions) / len(precisions) if precisions else None
        ),
        "macro_recall": sum(recalls) / len(recalls) if recalls else None,
        "ground_truth": _top_level_ground_truth(cases),
        "per_fix_pr": per_fix,
        "proposed_pairs": [list(p) for p in sorted(proposed_union)],
        "baselines": {"random_same_size": random_baseline},
    }


def _eval_triage(
    conn: sqlite3.Connection,
    repo: str,
    weights: dict | None,
    leakage: dict[int, list[str]],
    sample: int | None = None,
    pair_replay: bool = False,
    corpus_sha256: str | None = None,
    route: str = "optimized",
) -> dict:
    """Per-fix-PR triage backtest (issue #68 AC4): for each merged fix PR
    closing >= 1 issue (mode-specific eligibility), prepare the snapshot at
    the PR's created_at with the PR excluded, run the FULL production
    triage on the prepared connection (never with as_of — the prepared
    view owns the snapshot), and measure how often the next issues to be
    fixed (the PR's closed issues, reopened at T) sit at the top of the
    ranking. ``lowest_number_first`` is the baseline over the same pool."""
    cases = _fix_pr_cases(conn, repo, 1)
    population = len(cases)
    sample_exclusions = [
        {"pr": case["pr"], "reason": "missing_created_at" if case.get("created_at") is None else "created_at_unparseable"}
        for case in cases if _parse_instant(case.get("created_at")) is None
    ]
    eligible_cases = [case for case in cases if _parse_instant(case.get("created_at")) is not None]
    if sample is not None:
        eligible_cases.sort(key=lambda case: (
            hashlib.sha256(f"{repo}|{corpus_sha256}|sample|{case['pr']}".encode("utf-8")).hexdigest(),
            case["pr"],
        ))
        selected_cases = eligible_cases[:sample]
        sample_block = {
            "ids": [case["pr"] for case in selected_cases],
            "sample_size": len(selected_cases),
            "population": len(eligible_cases),
            "cutoff": f"{repo}|{corpus_sha256}|sample" if corpus_sha256 is not None else None,
            "note": "cutoff is the deterministic hash-ranking seed namespace",
            "exclusions": sample_exclusions + ([{"pr": None, "reason": f"shortfall: requested {sample}, eligible population {len(eligible_cases)}"}] if len(eligible_cases) < sample else []),
        }
        cases = selected_cases
    else:
        sample_block = None
    if population == 0:
        raise NoGroundTruthError(
            "no_ground_truth: no merged PR closes >= 1 issue (closes or"
            " admissible closes_keyword evidence) in this store",
            {"sample": sample_block} if sample_block is not None else None,
        )
    top1: list[float] = []
    top3: list[float] = []
    base_top1: list[float] = []
    base_top3: list[float] = []
    per_fix: list[dict] = []
    # Pool cap (final-critic F3): each case's replayed ranking is cut at
    # ``pool_cap`` (1000) ranked rows — a bounded read, not the full pool
    # (paging the cursor is out of scope for this fix round). Two biases
    # follow and are disclosed, never hidden: a case whose truth target sits
    # past the cut leaves the pool intersection and reads scoreable: False
    # (it DROPS FROM THE DENOMINATOR rather than counting as a miss, biasing
    # hit rates upward), and the lowest_number_first baseline ranks the same
    # truncated pool. Per case the cap rides entry["disclosures"]
    # ("eval_triage_pool_cap"); the payload's top-level pool_cap block fires
    # whenever the cap bound at least one run.
    pool_cap = _POOL_CAP
    cap_hit_cases: list[int] = []
    for case in cases:
        stamp = case["created_at"]
        # CUB-9686: same skip discipline as _eval_bundle — a fix PR without
        # a parseable created_at cannot be replayed; disclose and skip the
        # case instead of aborting the eval.
        if stamp is None:
            leakage.setdefault(case["pr"], []).append("missing_created_at")
            continue
        if _parse_instant(stamp) is None:
            leakage.setdefault(case["pr"], []).append("created_at_unparseable")
            continue
        info = _scoreable_case(conn, repo, case, leakage)
        prepared = prepare_snapshot(
            conn, repo, as_of=stamp, exclude_pr=case["pr"], reopen=True
        )
        visible_paths = dict.fromkeys(case["closed"])
        analog_admissions = dict.fromkeys(case["closed"])
        try:
            out = derive_triage(
                prepared, repo, limit=pool_cap, include_gated=False,
                weights=weights,
                route=route,
                _visible_paths=visible_paths,
                _analog_admissions=analog_admissions,
            )
            retained_closing_links = _retained_closing_links(prepared, repo, case["closed"])
        finally:
            drop_snapshot(prepared)
        pool = [r["number"] for r in out["rows"] if r.get("ranked")]
        truth = {n for n in info["scoreable"] if n in set(pool)}
        disclosures = [
            f"excluded_endpoint:{n}" for n in info["excluded_endpoints"]
        ]
        disclosures.append(
            "ranked_all is a compatibility alias of ranked; pool is the same bounded candidate list"
        )
        # IA-6 (disclosure vocabulary parity): the bundle mode discloses
        # text_as_of_unknown when a truth endpoint's as-of text cannot be
        # certified from the store; the triage mode replays the same
        # snapshots over the same text, so it fires under the same rule.
        if info["at"] is not None:
            for n in sorted(case["closed"]):
                if not _text_chain_reaches_before(conn, repo, n, info["at"]):
                    disclosures.append("text_as_of_unknown")
                    break
        if out.get("truncated"):
            cap_hit_cases.append(case["pr"])
            disclosures.append(
                f"eval_triage_pool_cap: the ranked pool was truncated at"
                f" {pool_cap} rows; a truth target past the cut reads"
                f" scoreable: False and leaves the denominator"
            )
        entry = {
            "pr": case["pr"],
            "created_at": stamp,
            "ground_truth": case["ground_truth"],
            "closed_issues": sorted(case["closed"]),
            "excluded_endpoints": info["excluded_endpoints"],
            "visible_paths": visible_paths,
            "retained_closing_links": retained_closing_links,
            "analog_admissions": analog_admissions,
            "disclosures": disclosures,
            "ranked": pool,
            "ranked_all": pool,
            "gated": out.get("gated", {}),
            "pool": pool,
            "cap_bound": bool(out.get("truncated")),
        }
        if not truth:
            entry.update({"top1": None, "top3": None, "scoreable": False})
            per_fix.append(entry)
            continue
        ranked = pool
        entry["top1"] = 1 if ranked and ranked[0] in truth else 0
        entry["top3"] = 1 if any(n in truth for n in ranked[:3]) else 0
        entry["scoreable"] = True
        per_fix.append(entry)
        top1.append(float(entry["top1"]))
        top3.append(float(entry["top3"]))
        lowest_first = sorted(pool)
        base_top1.append(1.0 if lowest_first and lowest_first[0] in truth else 0.0)
        base_top3.append(
            1.0 if any(n in truth for n in lowest_first[:3]) else 0.0
        )
    if not top1:
        raise NoGroundTruthError(
            "no_ground_truth: no fix PR whose closed issues sit in the"
            " replayed pool after controls in this store",
            {"per_fix_pr": per_fix, **({"sample": sample_block} if sample_block is not None else {})},
        )
    payload = {
        "metrics": {
            "top1_next_fix_rate": sum(top1) / len(top1),
            "top3_next_fix_rate": sum(top3) / len(top3),
            "eligible_targets": len(top1),
            "targets_total": len(cases),
        },
        "ground_truth": _top_level_ground_truth(cases),
        "per_fix_pr": per_fix,
        "baselines": {
            "lowest_number_first": {
                "top1_next_fix_rate": (
                    sum(base_top1) / len(base_top1) if base_top1 else None
                ),
                "top3_next_fix_rate": (
                    sum(base_top3) / len(base_top3) if base_top3 else None
                ),
                **({} if base_top1 else {"reason": "no replayed pool"}),
            }
        },
    }
    if sample is not None:
        payload["_sample"] = sample_block
    if cap_hit_cases:
        # The cap actually bound at least one run — disclose it once at the
        # top level too, not only per case (final-critic F3).
        payload["pool_cap"] = {
            "limit": pool_cap,
            "cases": cap_hit_cases,
            "note": "the replayed ranked pool was truncated at the limit for"
                    " the listed cases; a truth target past the cut reads"
                    " scoreable: False and leaves the denominator (hit rates"
                    " bias upward), and lowest_number_first ranks the same"
                    " truncated pool",
        }
    return payload
