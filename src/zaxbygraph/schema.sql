-- Base schema through v12; db.py migrations install v13 change-feed tables.
-- Raw GitHub issue/PR corpus + EXTRACTED graph edges.
-- All table rows are mechanically derived from fetched GitHub data:
-- the fetcher replaces item-scoped child tables on re-ingest (v10's
-- item_events/pr_commits only when their section was fetched complete),
-- appends the append-only streams, and never interprets.

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- v12 (issue #67): the bot verdict for an actor, derived from the payload
-- (a [bot] suffix, a REST type, a GraphQL __typename) or the configured
-- ZAXBYGRAPH_BOT_LOGINS list. Declared LAST so a fresh store's column
-- order matches a pre-v12 store's after the v11->v12 migration's guarded
-- ALTER appends it (the fresh/migrated shape parity the schema tests
-- assert).
CREATE TABLE IF NOT EXISTS actors (
    login    TEXT PRIMARY KEY,
    html_url TEXT,
    is_bot   INTEGER NOT NULL DEFAULT 0
);

-- Equality-only inventory observation identity, shared by all repositories.
CREATE TABLE IF NOT EXISTS inventory_epoch (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    token BLOB NOT NULL CHECK (typeof(token) = 'blob' AND length(token) = 16)
);

CREATE TABLE IF NOT EXISTS items (
    id            INTEGER PRIMARY KEY,
    repo          TEXT NOT NULL,
    number        INTEGER NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('issue', 'pr')),
    node_id       TEXT,
    title         TEXT NOT NULL,
    body          TEXT,
    labels_text   TEXT,
    state         TEXT NOT NULL,
    state_reason  TEXT,
    author        TEXT,
    created_at    TEXT,
    updated_at    TEXT,
    closed_at     TEXT,
    merged_at     TEXT,
    merge_commit  TEXT,
    draft         INTEGER NOT NULL DEFAULT 0,
    locked        INTEGER NOT NULL DEFAULT 0,
    base_ref      TEXT,
    head_ref      TEXT,
    additions     INTEGER,
    deletions     INTEGER,
    changed_files INTEGER,
    commits       INTEGER,
    html_url      TEXT,
    api_url       TEXT,
    -- v7 payload-signal columns (issue #24). Listing-owned columns are
    -- extracted from the /issues listing payload only; merged_by,
    -- merge_commit and merged_at are pull-owned. Re-ingest from a source
    -- that does not carry a column preserves the stored value (ABSENT-key
    -- semantics, store.upsert_item_row); a key present with JSON null
    -- clears it. comment_count and paths_text are derived: recomputed from
    -- the stored child rows on every ingest, never read from a payload.
    reactions_total               INTEGER,
    milestone                     TEXT,
    item_type                     TEXT,
    sub_issues_total              INTEGER,
    sub_issues_completed          INTEGER,
    dependencies_blocked_by       INTEGER,
    dependencies_blocking         INTEGER,
    dependencies_total_blocked_by INTEGER,
    dependencies_total_blocking   INTEGER,
    author_association            TEXT,
    merged_by                     TEXT,
    comment_count                 INTEGER NOT NULL DEFAULT 0,
    paths_text                    TEXT NOT NULL DEFAULT '',
    raw_json      TEXT NOT NULL,
    -- v12 (issue #67): the single numeric token a PR head_ref carries,
    -- stored whenever the head_ref has exactly one such token - the token
    -- matching a stored issue is what gates the branch_ref EDGE, not this
    -- column. Declared LAST so a fresh store's
    -- column order matches a pre-v12 store's after the v11->v12 migration's
    -- guarded ALTER appends it; idx_items_repo_branch (migration-owned, see
    -- db.py) reads it.
    branch_token TEXT,
    UNIQUE (repo, number)
);

CREATE INDEX IF NOT EXISTS idx_items_kind_state ON items(kind, state);
CREATE INDEX IF NOT EXISTS idx_items_updated ON items(updated_at);
CREATE INDEX IF NOT EXISTS idx_items_author ON items(author);
CREATE INDEX IF NOT EXISTS idx_items_repo_number ON items(repo, number);
CREATE INDEX IF NOT EXISTS idx_items_repo_merge ON items(repo, merge_commit);
-- Revert-title lookups during ingest (store.title_lookup and the reverse
-- revert pass) seek on (repo, title); without it they ride the merge index's
-- repo prefix and read every items row. Additive: init_schema re-runs this
-- script on every write-open, so existing stores gain it with no version bump.
CREATE INDEX IF NOT EXISTS idx_items_repo_title ON items(repo, title);

CREATE TABLE IF NOT EXISTS labels (
    repo   TEXT NOT NULL,
    number INTEGER NOT NULL,
    name   TEXT NOT NULL,
    color  TEXT,
    PRIMARY KEY (repo, number, name)
);

-- v7: listing-payload assignees and custom issue field values, one row per
-- payload entry, replaced with the other item-scoped children on re-ingest.
CREATE TABLE IF NOT EXISTS assignees (
    repo   TEXT NOT NULL,
    number INTEGER NOT NULL,
    login  TEXT NOT NULL,
    PRIMARY KEY (repo, number, login)
);

CREATE TABLE IF NOT EXISTS issue_field_values (
    repo       TEXT NOT NULL,
    number     INTEGER NOT NULL,
    field_name TEXT NOT NULL,
    value      TEXT,
    PRIMARY KEY (repo, number, field_name)
);

CREATE TABLE IF NOT EXISTS comments (
    pk          INTEGER PRIMARY KEY AUTOINCREMENT,
    github_id   INTEGER NOT NULL,
    repo        TEXT NOT NULL,
    number      INTEGER NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('issue_comment', 'review_comment')),
    author      TEXT,
    author_association TEXT,
    created_at  TEXT,
    updated_at  TEXT,
    body        TEXT,
    html_url    TEXT,
    in_reply_to INTEGER,
    raw_json    TEXT NOT NULL,
    UNIQUE (repo, kind, github_id)
);

CREATE INDEX IF NOT EXISTS idx_comments_item ON comments(repo, number);

CREATE TABLE IF NOT EXISTS reviews (
    id           INTEGER PRIMARY KEY,
    repo         TEXT NOT NULL,
    number       INTEGER NOT NULL,
    author       TEXT,
    state        TEXT,
    submitted_at TEXT,
    body         TEXT,
    html_url     TEXT,
    raw_json     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reviews_item ON reviews(repo, number);

CREATE TABLE IF NOT EXISTS pr_files (
    repo      TEXT NOT NULL,
    number    INTEGER NOT NULL,
    path      TEXT NOT NULL,
    status    TEXT,
    additions INTEGER,
    deletions INTEGER,
    changes   INTEGER,
    sha       TEXT,
    patch     TEXT,
    previous_path TEXT,
    previous_path_retained INTEGER NOT NULL DEFAULT 0,
    file_observation_retained INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repo, number, path)
);

CREATE INDEX IF NOT EXISTS idx_pr_files_path ON pr_files(path);

CREATE TABLE IF NOT EXISTS releases (
    id           INTEGER PRIMARY KEY,
    repo         TEXT NOT NULL,
    tag_name     TEXT NOT NULL,
    name         TEXT,
    body         TEXT,
    draft        INTEGER NOT NULL DEFAULT 0,
    prerelease   INTEGER NOT NULL DEFAULT 0,
    author       TEXT,
    created_at   TEXT,
    published_at TEXT,
    html_url     TEXT,
    raw_json     TEXT NOT NULL,
    UNIQUE (repo, tag_name)
);

CREATE TABLE IF NOT EXISTS edges (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    repo       TEXT NOT NULL,
    src_type   TEXT NOT NULL,
    src_id     TEXT NOT NULL,
    rel        TEXT NOT NULL,
    dst_type   TEXT NOT NULL,
    dst_id     TEXT NOT NULL,
    confidence TEXT NOT NULL CHECK (confidence IN ('EXTRACTED')),
    evidence   TEXT,
    source     TEXT NOT NULL,
    UNIQUE (repo, src_type, src_id, rel, dst_type, dst_id, source)
);

-- The v6 closes-pair index (at most one `closes` row per
-- (repo, src_type, src_id, dst_type, dst_id); issue #19) is created by
-- db.migrate_v5_to_v6, NOT here: init_schema runs this script BEFORE the
-- migration chain, and a UNIQUE index here would fail against a v5 store's
-- not-yet-collapsed duplicate pairs. Fresh databases get the index anyway —
-- they enter the forward chain at user_version 0.

CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(repo, src_type, src_id);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(repo, dst_type, dst_id);
CREATE INDEX IF NOT EXISTS idx_edges_rel ON edges(rel);
CREATE INDEX IF NOT EXISTS idx_edges_repo_rel_dst ON edges(repo, rel, dst_type, dst_id);

CREATE TABLE IF NOT EXISTS fetch_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    repo         TEXT NOT NULL,
    resource     TEXT NOT NULL,
    resource_id  TEXT,
    fetched_at   TEXT NOT NULL,
    http_status  INTEGER,
    note         TEXT
);


CREATE TABLE IF NOT EXISTS sync_state (
    repo                 TEXT PRIMARY KEY,
    issues_since         TEXT,
    last_full_sync_at    TEXT,
    last_incr_sync_at    TEXT,
    last_error           TEXT,
    item_count           INTEGER NOT NULL DEFAULT 0,
    comment_count        INTEGER NOT NULL DEFAULT 0,
    edge_count           INTEGER NOT NULL DEFAULT 0,
    include_patches      INTEGER NOT NULL DEFAULT 0,
    full_sync_pending    INTEGER NOT NULL DEFAULT 0,
    rate_limit_remaining INTEGER,
    rate_limit_reset_at  TEXT,
    -- v11 (issue #48): the fetch source this store's profile deliberately
    -- uses, stamped at listing-sync start. NULL (pre-v11 stores, unset)
    -- means the documented graphql default; the --max-age refresh reads it
    -- under the sync lock so a deliberately REST store never profile-drifts.
    fetch_source         TEXT,
    -- v12 (issue #65 AC1): the recovery floor of a listing that never
    -- quiesced — the window the next run re-drains (the earlier of this
    -- and the watermark). Declared LAST, in the order the v11->v12
    -- migration's guarded ALTERs append them, so a fresh store's column
    -- order matches a migrated one's. A NULL floor with the flag set is a
    -- full run's floor: re-drain from the beginning.
    listing_floor        TEXT,
    listing_floor_active INTEGER NOT NULL DEFAULT 0,
    -- v16 (issue #229): the attempt id of the full sync whose per-item skip
    -- memory sync_attempt_items carries. A resumed full sync reads it to tell
    -- "this attempt already completed item N" from "a later attempt did". NULL
    -- on a pre-v16 store or before the first full sync; rotated on --force and
    -- on a fresh full-sync start; cleared only when an obligation-free full
    -- sync finishes. Declared LAST, in the order the v15->v16 migration's
    -- guarded ALTER appends it, so a fresh store's column order matches a
    -- migrated one's.
    full_sync_attempt    TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
    title,
    body,
    labels_text,
    paths_text,
    tokenize = 'porter unicode61',
    content='items',
    content_rowid='id'
);

CREATE VIRTUAL TABLE IF NOT EXISTS comments_fts USING fts5(
    body,
    tokenize = 'porter unicode61',
    content='comments',
    content_rowid='pk'
);

-- v7: review bodies join search (issue #24 AC4). Built and repopulated by
-- migrate_v6_to_v7 for existing stores; fresh stores get the shape here.
CREATE VIRTUAL TABLE IF NOT EXISTS reviews_fts USING fts5(
    body,
    tokenize = 'porter unicode61',
    content='reviews',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS items_ai AFTER INSERT ON items BEGIN
    INSERT INTO items_fts(rowid, title, body, labels_text, paths_text)
    VALUES (new.id, new.title, new.body, new.labels_text, new.paths_text);
END;

CREATE TRIGGER IF NOT EXISTS items_ad AFTER DELETE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, title, body, labels_text, paths_text)
    VALUES ('delete', old.id, old.title, old.body, old.labels_text, old.paths_text);
END;

CREATE TRIGGER IF NOT EXISTS items_au AFTER UPDATE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, title, body, labels_text, paths_text)
    VALUES ('delete', old.id, old.title, old.body, old.labels_text, old.paths_text);
    INSERT INTO items_fts(rowid, title, body, labels_text, paths_text)
    VALUES (new.id, new.title, new.body, new.labels_text, new.paths_text);
END;

CREATE TRIGGER IF NOT EXISTS comments_ai AFTER INSERT ON comments BEGIN
    INSERT INTO comments_fts(rowid, body) VALUES (new.pk, new.body);
END;

CREATE TRIGGER IF NOT EXISTS comments_ad AFTER DELETE ON comments BEGIN
    INSERT INTO comments_fts(comments_fts, rowid, body)
    VALUES ('delete', old.pk, old.body);
END;

CREATE TRIGGER IF NOT EXISTS comments_au AFTER UPDATE ON comments BEGIN
    INSERT INTO comments_fts(comments_fts, rowid, body)
    VALUES ('delete', old.pk, old.body);
    INSERT INTO comments_fts(rowid, body) VALUES (new.pk, new.body);
END;

CREATE TRIGGER IF NOT EXISTS reviews_ai AFTER INSERT ON reviews BEGIN
    INSERT INTO reviews_fts(rowid, body) VALUES (new.id, new.body);
END;

CREATE TRIGGER IF NOT EXISTS reviews_ad AFTER DELETE ON reviews BEGIN
    INSERT INTO reviews_fts(reviews_fts, rowid, body)
    VALUES ('delete', old.id, old.body);
END;

CREATE TRIGGER IF NOT EXISTS reviews_au AFTER UPDATE ON reviews BEGIN
    INSERT INTO reviews_fts(reviews_fts, rowid, body)
    VALUES ('delete', old.id, old.body);
    INSERT INTO reviews_fts(rowid, body) VALUES (new.id, new.body);
END;

-- Evidence history (issue #25, migration v8): pre-images of displaced text.
-- Append-only at ingest — rows are never updated or deleted by the sync
-- path; doctor --consolidate is the one sanctioned rewrite, scoped per
-- item (issue #40): covered numbers replace with fresh ids (a covered
-- number whose candidate rows are payload-identical is left untouched),
-- others keep their stored history. `content` is exactly the displaced
-- stored value (NULL legal: the text was absent before). Bounds use aware
-- GitHub instants; when a payload end lags valid_from, the ingest observation
-- time is used if at or after the start, else the window collapses to
-- valid_from. Invalid or naive payload bounds skip the row. See docs/schema.md.
CREATE TABLE IF NOT EXISTS revisions (
    id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    entity TEXT NOT NULL CHECK (entity IN ('item_title','item_body','comment','review')),
    entity_id INTEGER,
    kind TEXT,
    origin TEXT NOT NULL CHECK (origin IN ('edit','deleted')),
    content TEXT,
    valid_from TEXT NOT NULL,
    valid_to TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_revisions_item ON revisions(repo, number);

-- Text-derived references (issue #26, migration v9): raw path strings and
-- error signatures mentioned in item text. Paths are stored RAW and resolved
-- against the file vocabulary at READ time (issue #29) — resolving at ingest
-- would make rows depend on sync order. Replaced with the other item-scoped
-- children on every re-ingest; doctor --consolidate is the sanctioned rewrite.
CREATE TABLE IF NOT EXISTS item_path_refs (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    origin TEXT NOT NULL,
    path TEXT NOT NULL,
    backticked INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repo, number, origin, path)
);

CREATE INDEX IF NOT EXISTS idx_item_path_refs_path ON item_path_refs(path);

CREATE TABLE IF NOT EXISTS item_signatures (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    exception TEXT NOT NULL,
    error_line TEXT NOT NULL,
    frame_function TEXT,
    PRIMARY KEY (repo, number, exception, error_line)
);

-- GitHub-reported links, events and commit messages (issue #27, migration
-- v10). item_events rows are replaced only when the timeline section was
-- fetched complete; pr_commits rows only when the commits section was — a
-- degraded re-ingest touches neither. Reopen events never become edges; commit
-- messages derive closes_keyword edges, re-derived from the RETAINED rows.
CREATE TABLE IF NOT EXISTS item_events (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (repo, number, type, created_at)
);

CREATE TABLE IF NOT EXISTS pr_commits (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    sha TEXT NOT NULL,
    message TEXT,
    PRIMARY KEY (repo, number, sha)
);

CREATE INDEX IF NOT EXISTS idx_items_repo_head ON items(repo, head_ref)
    WHERE kind = 'pr' AND head_ref IS NOT NULL;

-- The durable per-item retry set (migration v12, issue #65/#66): the numbers
-- a run could not resolve this time, keyed by reason ('torn' for an
-- unresolved listing/pull tear, 'deletion' for a deletion pass that did not
-- complete). Written BEFORE the unresolved work is attempted, so any raise
-- leaves every number pending for the next run — the advancing watermark can
-- never seal an item the run did not actually resolve. Keyed (repo, number,
-- reason), so doctor's consolidation copies it like the other item-scoped
-- children: dropping it would let an adopted corpus forget the retry it owes.
CREATE TABLE IF NOT EXISTS sync_pending (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    reason TEXT NOT NULL,
    -- When this obligation was first recorded (issue #66): a pending row's
    -- age is the diagnostic for "how long has this retry been owed".
    computed_at TEXT,
    -- v16 (issue #229): for a 'torn' obligation, the delivery ordinal the
    -- observation tore at. The torn retry upserts its sync_attempt_items row
    -- at THIS ordinal, so a later tear never overwrites an earlier
    -- observation's row and the next walk's matching delivery skips it. NULL
    -- means "ordinal unknown" (a pre-v16 pending row or a tear that predated
    -- the column): the retry then records at occurrence 0, a reserved ordinal
    -- no listing delivery consults, so the item is re-fetched rather than
    -- wrongly skipped. Declared after computed_at to match the guarded-ALTER
    -- append order.
    torn_occurrence INTEGER,
    PRIMARY KEY (repo, number, reason)
);


-- The durable per-item skip memory of a full sync (migration v16, issue
-- #229): one row per observation OCCURRENCE, scoped to the ATTEMPT that
-- produced it. A resumed full sync (full_sync_pending=1, numbers=None) reads
-- it to skip the detail fetch of an item the SAME attempt already completed
-- with complete details, while the deletion oracle still sees the complete
-- listing. Keyed (repo, number, attempt, occurrence): occurrence is the
-- delivery ordinal of that observation within the attempt, so two
-- observations of one number (same updated_at, different children) are
-- judged by their OWN row. details_complete=1 means the attempt fetched the
-- item's details completely; bulk_children / include_patches record the
-- producing profile so a changed-profile resume re-fetches. A pre-v16 store
-- has no table and keeps current behavior (no skip).
CREATE TABLE IF NOT EXISTS sync_attempt_items (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    attempt TEXT NOT NULL,
    occurrence INTEGER NOT NULL,
    updated_at TEXT,
    details_complete INTEGER NOT NULL DEFAULT 0,
    bulk_children INTEGER NOT NULL DEFAULT 0,
    include_patches INTEGER NOT NULL DEFAULT 0,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (repo, number, attempt, occurrence)
);


-- Feed tables have no dependencies on newer evidence columns, so the
-- idempotent schema pass may create them on an old store. Migration v13
-- initializes each existing repository's random genesis atomically with the
-- version stamp; merely creating these tables never claims history or coverage.
CREATE TABLE IF NOT EXISTS change_repos (
    repo TEXT PRIMARY KEY,
    epoch TEXT NOT NULL,
    head_seq INTEGER NOT NULL,
    head_digest TEXT NOT NULL,
    horizon_seq INTEGER NOT NULL,
    horizon_digest TEXT NOT NULL,
    comparison_digest BLOB
);

CREATE TABLE IF NOT EXISTS change_events (
    repo TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    batch_id TEXT NOT NULL,
    batch_complete INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    number INTEGER NOT NULL,
    kind TEXT,
    open_before INTEGER NOT NULL,
    open_after INTEGER NOT NULL,
    facets TEXT NOT NULL,
    invalidation INTEGER NOT NULL,
    chain_digest TEXT NOT NULL,
    PRIMARY KEY (repo, sequence)
);

-- Actor reference lookups for bounded change-feed fanout.
CREATE INDEX IF NOT EXISTS idx_items_repo_author ON items(repo, author, number);
CREATE INDEX IF NOT EXISTS idx_items_author_repo_number ON items(author, repo, number);

CREATE INDEX IF NOT EXISTS idx_comments_repo_author ON comments(repo, author, number);
CREATE INDEX IF NOT EXISTS idx_comments_author_repo_number ON comments(author, repo, number);
CREATE INDEX IF NOT EXISTS idx_reviews_repo_author ON reviews(repo, author, number);
CREATE INDEX IF NOT EXISTS idx_reviews_author_repo_number ON reviews(author, repo, number);
CREATE INDEX IF NOT EXISTS idx_assignees_repo_login ON assignees(repo, login, number);
CREATE INDEX IF NOT EXISTS idx_assignees_login_repo_number ON assignees(login, repo, number);
CREATE INDEX IF NOT EXISTS idx_edges_actor_src_lookup ON edges(src_type, src_id, dst_type, repo, dst_id);
CREATE INDEX IF NOT EXISTS idx_edges_actor_dst_lookup ON edges(dst_type, dst_id, src_type, repo, src_id);
