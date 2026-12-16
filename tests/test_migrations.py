from __future__ import annotations

import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

from zaxbygraph.db import (
    CURRENT_USER_VERSION,
    SCHEMA_VERSION,
    _FOLD_TABLES,
    _LOSER_CHILD_TABLES,
    _schema_sql,
    connect,
    init_schema,
)
from zaxbygraph.query import status, search

#: The schema as it stood at base e2ef892 (v1): no `PRAGMA user_version`, no
#: `full_sync_pending`. Frozen verbatim from that commit so this suite can
#: build genuine v1 databases; it must never track later schema edits.
V1_SCHEMA_SQL = r"""-- zaxbygraph schema v1
-- Raw GitHub issue/PR corpus + EXTRACTED graph edges.
-- Derived/interpreted tables are NEVER written by the fetcher.

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS actors (
    login    TEXT PRIMARY KEY,
    html_url TEXT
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
    raw_json      TEXT NOT NULL,
    UNIQUE (repo, number)
);

CREATE INDEX IF NOT EXISTS idx_items_kind_state ON items(kind, state);
CREATE INDEX IF NOT EXISTS idx_items_updated ON items(updated_at);
CREATE INDEX IF NOT EXISTS idx_items_author ON items(author);
CREATE INDEX IF NOT EXISTS idx_items_repo_number ON items(repo, number);

CREATE TABLE IF NOT EXISTS labels (
    repo   TEXT NOT NULL,
    number INTEGER NOT NULL,
    name   TEXT NOT NULL,
    color  TEXT,
    PRIMARY KEY (repo, number, name)
);

CREATE TABLE IF NOT EXISTS comments (
    pk          INTEGER PRIMARY KEY AUTOINCREMENT,
    github_id   INTEGER NOT NULL,
    repo        TEXT NOT NULL,
    number      INTEGER NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('issue_comment', 'review_comment')),
    author      TEXT,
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
    UNIQUE (repo, src_type, src_id, rel, dst_type, dst_id)
);

CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(repo, src_type, src_id);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(repo, dst_type, dst_id);
CREATE INDEX IF NOT EXISTS idx_edges_rel ON edges(rel);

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
    repo               TEXT PRIMARY KEY,
    issues_since       TEXT,
    last_full_sync_at  TEXT,
    last_incr_sync_at  TEXT,
    last_error         TEXT,
    item_count         INTEGER NOT NULL DEFAULT 0,
    comment_count      INTEGER NOT NULL DEFAULT 0,
    edge_count         INTEGER NOT NULL DEFAULT 0,
    include_patches    INTEGER NOT NULL DEFAULT 0
);

CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
    title,
    body,
    labels_text,
    content='items',
    content_rowid='id'
);

CREATE VIRTUAL TABLE IF NOT EXISTS comments_fts USING fts5(
    body,
    content='comments',
    content_rowid='pk'
);

CREATE TRIGGER IF NOT EXISTS items_ai AFTER INSERT ON items BEGIN
    INSERT INTO items_fts(rowid, title, body, labels_text)
    VALUES (new.id, new.title, new.body, new.labels_text);
END;

CREATE TRIGGER IF NOT EXISTS items_ad AFTER DELETE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, title, body, labels_text)
    VALUES ('delete', old.id, old.title, old.body, old.labels_text);
END;

CREATE TRIGGER IF NOT EXISTS items_au AFTER UPDATE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, title, body, labels_text)
    VALUES ('delete', old.id, old.title, old.body, old.labels_text);
    INSERT INTO items_fts(rowid, title, body, labels_text)
    VALUES (new.id, new.title, new.body, new.labels_text);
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
"""


#: The schema as it stood at base 4789858 (v2): `full_sync_pending` present,
#: FTS tables still on the default unicode61 tokenizer (no porter). Frozen
#: verbatim from that commit's src/zaxbygraph/schema.sql so this suite can
#: build genuine v2 databases; it must never track later schema edits. The
#: v2 schema.sql does not itself stamp `PRAGMA user_version` -- a seeder
#: must set `PRAGMA user_version = 2` explicitly after executing it.
V2_SCHEMA_SQL = r"""-- zaxbygraph schema v2 (`PRAGMA user_version` = 2; see db.py MIGRATIONS)
-- Raw GitHub issue/PR corpus + EXTRACTED graph edges.
-- Derived/interpreted tables are NEVER written by the fetcher.

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS actors (
    login    TEXT PRIMARY KEY,
    html_url TEXT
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
    raw_json      TEXT NOT NULL,
    UNIQUE (repo, number)
);

CREATE INDEX IF NOT EXISTS idx_items_kind_state ON items(kind, state);
CREATE INDEX IF NOT EXISTS idx_items_updated ON items(updated_at);
CREATE INDEX IF NOT EXISTS idx_items_author ON items(author);
CREATE INDEX IF NOT EXISTS idx_items_repo_number ON items(repo, number);

CREATE TABLE IF NOT EXISTS labels (
    repo   TEXT NOT NULL,
    number INTEGER NOT NULL,
    name   TEXT NOT NULL,
    color  TEXT,
    PRIMARY KEY (repo, number, name)
);

CREATE TABLE IF NOT EXISTS comments (
    pk          INTEGER PRIMARY KEY AUTOINCREMENT,
    github_id   INTEGER NOT NULL,
    repo        TEXT NOT NULL,
    number      INTEGER NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('issue_comment', 'review_comment')),
    author      TEXT,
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
    UNIQUE (repo, src_type, src_id, rel, dst_type, dst_id)
);

CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(repo, src_type, src_id);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(repo, dst_type, dst_id);
CREATE INDEX IF NOT EXISTS idx_edges_rel ON edges(rel);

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
    repo               TEXT PRIMARY KEY,
    issues_since       TEXT,
    last_full_sync_at  TEXT,
    last_incr_sync_at  TEXT,
    last_error         TEXT,
    item_count         INTEGER NOT NULL DEFAULT 0,
    comment_count      INTEGER NOT NULL DEFAULT 0,
    edge_count         INTEGER NOT NULL DEFAULT 0,
    include_patches    INTEGER NOT NULL DEFAULT 0,
    full_sync_pending  INTEGER NOT NULL DEFAULT 0
);

CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
    title,
    body,
    labels_text,
    content='items',
    content_rowid='id'
);

CREATE VIRTUAL TABLE IF NOT EXISTS comments_fts USING fts5(
    body,
    content='comments',
    content_rowid='pk'
);

CREATE TRIGGER IF NOT EXISTS items_ai AFTER INSERT ON items BEGIN
    INSERT INTO items_fts(rowid, title, body, labels_text)
    VALUES (new.id, new.title, new.body, new.labels_text);
END;

CREATE TRIGGER IF NOT EXISTS items_ad AFTER DELETE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, title, body, labels_text)
    VALUES ('delete', old.id, old.title, old.body, old.labels_text);
END;

CREATE TRIGGER IF NOT EXISTS items_au AFTER UPDATE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, title, body, labels_text)
    VALUES ('delete', old.id, old.title, old.body, old.labels_text);
    INSERT INTO items_fts(rowid, title, body, labels_text)
    VALUES (new.id, new.title, new.body, new.labels_text);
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
"""


#: The schema as it stood at base 15948fd (v4): the sync_state rate-limit
#: columns of v3->v4, porter FTS, and the edges table still WITHOUT the
#: `source` provenance column. Frozen verbatim from that commit's
#: src/zaxbygraph/schema.sql so this suite can build genuine v4 databases; it
#: must never track later schema edits. Like v2, the v4 schema.sql does not
#: stamp `PRAGMA user_version` itself -- a seeder must set
#: `PRAGMA user_version = 4` explicitly after executing it.
V4_SCHEMA_SQL = r"""-- zaxbygraph schema v4 (`PRAGMA user_version` = 4; see db.py MIGRATIONS)
-- Raw GitHub issue/PR corpus + EXTRACTED graph edges.
-- Derived/interpreted tables are NEVER written by the fetcher.

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS actors (
    login    TEXT PRIMARY KEY,
    html_url TEXT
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
    raw_json      TEXT NOT NULL,
    UNIQUE (repo, number)
);

CREATE INDEX IF NOT EXISTS idx_items_kind_state ON items(kind, state);
CREATE INDEX IF NOT EXISTS idx_items_updated ON items(updated_at);
CREATE INDEX IF NOT EXISTS idx_items_author ON items(author);
CREATE INDEX IF NOT EXISTS idx_items_repo_number ON items(repo, number);

CREATE TABLE IF NOT EXISTS labels (
    repo   TEXT NOT NULL,
    number INTEGER NOT NULL,
    name   TEXT NOT NULL,
    color  TEXT,
    PRIMARY KEY (repo, number, name)
);

CREATE TABLE IF NOT EXISTS comments (
    pk          INTEGER PRIMARY KEY AUTOINCREMENT,
    github_id   INTEGER NOT NULL,
    repo        TEXT NOT NULL,
    number      INTEGER NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('issue_comment', 'review_comment')),
    author      TEXT,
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
    UNIQUE (repo, src_type, src_id, rel, dst_type, dst_id)
);

CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(repo, src_type, src_id);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(repo, dst_type, dst_id);
CREATE INDEX IF NOT EXISTS idx_edges_rel ON edges(rel);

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
    rate_limit_reset_at  TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
    title,
    body,
    labels_text,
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

CREATE TRIGGER IF NOT EXISTS items_ai AFTER INSERT ON items BEGIN
    INSERT INTO items_fts(rowid, title, body, labels_text)
    VALUES (new.id, new.title, new.body, new.labels_text);
END;

CREATE TRIGGER IF NOT EXISTS items_ad AFTER DELETE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, title, body, labels_text)
    VALUES ('delete', old.id, old.title, old.body, old.labels_text);
END;

CREATE TRIGGER IF NOT EXISTS items_au AFTER UPDATE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, title, body, labels_text)
    VALUES ('delete', old.id, old.title, old.body, old.labels_text);
    INSERT INTO items_fts(rowid, title, body, labels_text)
    VALUES (new.id, new.title, new.body, new.labels_text);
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
"""


class MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        self.db_path = Path(td.name) / "history.db"
        v1 = sqlite3.connect(str(self.db_path))
        v1.executescript(V1_SCHEMA_SQL)
        v1.commit()
        v1.close()

    def _open_current(self) -> sqlite3.Connection:
        conn = connect(self.db_path)
        self.addCleanup(conn.close)
        init_schema(conn)
        return conn

    def _seed_case_split(self, v1: sqlite3.Connection) -> None:
        """The R4 mixed-key shape plus a one-set/one-NULL sync_state merge."""
        v1.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at, last_error,"
            " item_count, comment_count, edge_count, include_patches)"
            " VALUES ('ZaxbyHub/TrainingApp', '2026-01-02T00:00:00Z', NULL, 'interrupted', 1, 0, 1, 0)"
        )
        v1.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at, last_error,"
            " item_count, comment_count, edge_count, include_patches)"
            " VALUES ('zaxbyhub/trainingapp', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', NULL, 1, 0, 0, 0)"
        )
        # items: id 1001 already rewritten to lowercase by ON CONFLICT(id) (the
        # R4 discovery); item 2 only ever synced under the upper casing.
        v1.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, updated_at, raw_json)"
            " VALUES (1001, 'zaxbyhub/trainingapp', 1, 'issue', 'one', 'open', '2026-01-05T00:00:00Z', '{}')"
        )
        v1.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, updated_at, raw_json)"
            " VALUES (1002, 'ZaxbyHub/TrainingApp', 2, 'issue', 'two', 'open', '2026-01-04T00:00:00Z', '{}')"
        )
        # labels for number 1 under BOTH casings (conflicting colors)
        v1.execute("INSERT INTO labels(repo, number, name, color) VALUES ('ZaxbyHub/TrainingApp', 1, 'bug', 'ff0000')")
        v1.execute("INSERT INTO labels(repo, number, name, color) VALUES ('zaxbyhub/trainingapp', 1, 'bug', '00ff00')")
        # a comment and a release under the upper casing only
        v1.execute(
            "INSERT INTO comments(github_id, repo, number, kind, author, body, raw_json)"
            " VALUES (5001, 'ZaxbyHub/TrainingApp', 2, 'issue_comment', 'bob', 'hello two', '{}')"
        )
        # releases: same tag under both casings, distinct ids (releases.id is
        # the global PK, so a real v1 sync could never hold one id twice)
        v1.execute(
            "INSERT INTO releases(id, repo, tag_name, raw_json)"
            " VALUES (7001, 'ZaxbyHub/TrainingApp', 'v1.0.0', '{}')"
        )
        v1.execute(
            "INSERT INTO releases(id, repo, tag_name, raw_json)"
            " VALUES (7002, 'zaxbyhub/trainingapp', 'v1.0.0', '{}')"
        )
        # edges under both casings
        v1.execute(
            "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, confidence, evidence)"
            " VALUES ('ZaxbyHub/TrainingApp', 'item', '2', 'mentions', 'item', '1', 'EXTRACTED', 'body #N')"
        )
        v1.execute(
            "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, confidence, evidence)"
            " VALUES ('zaxbyhub/trainingapp', 'actor', 'alice', 'authored', 'item', '1', 'EXTRACTED', 'user.login')"
        )
        # fetch_log under both casings (no unique key on repo)
        v1.execute("INSERT INTO fetch_log(repo, resource, resource_id, fetched_at) VALUES ('ZaxbyHub/TrainingApp', 'item', '2', '2026-01-04T00:00:00Z')")
        v1.execute("INSERT INTO fetch_log(repo, resource, resource_id, fetched_at) VALUES ('zaxbyhub/trainingapp', 'item', '1', '2026-01-05T00:00:00Z')")
        # an unrelated repo that must survive untouched
        v1.execute("INSERT INTO sync_state(repo, issues_since) VALUES ('other/repo', '2026-02-01T00:00:00Z')")
        v1.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, updated_at, raw_json)"
            " VALUES (2001, 'other/repo', 9, 'issue', 'nine', 'open', '2026-02-01T00:00:00Z', '{}')"
        )
        v1.commit()

    def test_v1_db_upgrades_and_merges_case_split_repos(self) -> None:
        v1 = sqlite3.connect(str(self.db_path))
        self._seed_case_split(v1)
        v1.close()

        conn = self._open_current()

        # upgraded in place, user_version stamped
        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0], CURRENT_USER_VERSION
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM sync_state WHERE repo LIKE 'zaxbyhub/%'").fetchone()[0], 1
        )
        row = conn.execute(
            "SELECT * FROM sync_state WHERE repo = 'zaxbyhub/trainingapp'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["issues_since"], "2026-01-02T00:00:00Z")  # winner by watermark
        self.assertEqual(row["last_full_sync_at"], "2026-01-01T00:00:00Z")  # MAX merge
        self.assertEqual(row["full_sync_pending"], 0)  # derived from MAX timestamp
        self.assertEqual(row["last_error"], "interrupted")  # winner's
        self.assertEqual(row["include_patches"], 0)

        # items folded: both rows survive under one lowercase casing
        self.assertEqual(
            [r[0] for r in conn.execute("SELECT DISTINCT repo FROM items WHERE repo LIKE 'zaxbyhub/%'")],
            ["zaxbyhub/trainingapp"],
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM items WHERE repo LIKE 'zaxbyhub/%'").fetchone()[0], 2
        )
        # labels: one folded row, deterministic survivor color
        label = conn.execute("SELECT color FROM labels WHERE number = 1").fetchone()
        self.assertEqual(label[0], "00ff00")  # composite-key DESC: lowercase casing first
        # comments / releases / edges / fetch_log folded
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM comments WHERE number = 2").fetchone()[0], 1)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM releases WHERE tag_name = 'v1.0.0'").fetchone()[0], 1
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM edges WHERE repo LIKE 'zaxbyhub/%'").fetchone()[0], 2
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM fetch_log WHERE repo LIKE 'zaxbyhub/%'").fetchone()[0], 2
        )
        # counts recount()ed from the folded corpus
        self.assertEqual(row["item_count"], 2)
        # the unrelated repo is untouched
        self.assertIsNotNone(
            conn.execute("SELECT 1 FROM items WHERE repo = 'other/repo' AND number = 9").fetchone()
        )
        # FTS stayed consistent through the fold (triggers fired on clear/reinsert)
        hits = search(conn, "two", repo="zaxbyhub/trainingapp")
        self.assertTrue(hits["items"], "FTS must find folded content")

    def test_legacy_null_full_sync_rows_pending(self) -> None:
        v1 = sqlite3.connect(str(self.db_path))
        v1.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at)"
            " VALUES ('solo/repo', '2026-03-01T00:00:00Z', NULL)"
        )
        v1.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, updated_at, raw_json)"
            " VALUES (31001, 'solo/repo', 1, 'issue', 'solo', 'open', '2026-03-01T00:00:00Z', '{}')"
        )
        v1.commit()
        v1.close()

        conn = self._open_current()
        # conservative seed: completeness is unprovable for a legacy row, so the
        # migration asserts nothing and leaves complete=false for a clean run to earn
        row = conn.execute("SELECT * FROM sync_state WHERE repo = 'solo/repo'").fetchone()
        self.assertEqual(row["full_sync_pending"], 1)
        self.assertEqual(status(conn, "solo/repo")["repos"][0]["complete"], False)

    def test_v1_store_holding_reviews_migrates(self) -> None:
        """A v1 store that ever synced a PR must not brick at v1->v2.

        `_schema_sql()` installs `reviews_fts` and its triggers on every
        open, so a pre-v7 store gets an EMPTY external-content index over
        `reviews` rows that already exist. The fold's
        `UPDATE reviews SET repo = lower(repo)` then fires FTS5's `'delete'`
        command for a rowid that is not in the index, which raises
        SQLITE_CORRUPT and pins `user_version` at 1 forever — every later
        `sync`, `doctor` and read on that store fails. RED at the PR head
        (executed probe: one reviews row, single casing, no distinct-id
        collision -> `sqlite3.DatabaseError: database disk image is
        malformed`)."""
        v1 = sqlite3.connect(str(self.db_path))
        v1.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, updated_at, raw_json)"
            " VALUES (7001, 'solo/repo', 7, 'pr', 'a pr', 'open', '2026-01-01T00:00:00Z', '{}')"
        )
        v1.execute(
            "INSERT INTO reviews(id, repo, number, state, body, raw_json)"
            " VALUES (8001, 'solo/repo', 7, 'COMMENTED', 'a review', '{}')"
        )
        v1.commit()
        v1.close()

        conn = self._open_current()
        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0], CURRENT_USER_VERSION
        )
        row = conn.execute(
            "SELECT repo, body FROM reviews WHERE id = 8001"
        ).fetchone()
        self.assertEqual(row["repo"], "solo/repo")
        self.assertEqual(row["body"], "a review")
        # the primed index is truthful: the review is searchable
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM reviews_fts WHERE reviews_fts MATCH 'review'"
            ).fetchone()[0],
            1,
        )

    def test_distinct_id_collision_drops_losers_children(self) -> None:
        v1 = sqlite3.connect(str(self.db_path))
        # delete-and-recreate shape: same (repo, number), distinct ids, lower fresher
        v1.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, updated_at, raw_json)"
            " VALUES (4001, 'ZaxbyHub/TrainingApp', 7, 'issue', 'old seven', 'closed', '2026-01-01T00:00:00Z', '{}')"
        )
        v1.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, updated_at, raw_json)"
            " VALUES (4002, 'zaxbyhub/trainingapp', 7, 'issue', 'new seven', 'open', '2026-01-02T00:00:00Z', '{}')"
        )
        v1.execute("INSERT INTO labels(repo, number, name, color) VALUES ('ZaxbyHub/TrainingApp', 7, 'bug', 'ff0000')")
        v1.execute("INSERT INTO labels(repo, number, name, color) VALUES ('zaxbyhub/trainingapp', 7, 'bug', '00ff00')")
        # loser's item-scoped child rows in comments/reviews/pr_files — the
        # three the reviewer named, which the original helper covered but
        # nothing pinned (issue #52, review PRR-014). The post-v2 tables are
        # covered by LosersCoverEveryTableTests below (a v1 store cannot hold
        # rows in tables that did not exist yet).
        v1.execute(
            "INSERT INTO comments(github_id, repo, number, kind, body, raw_json)"
            " VALUES (5001, 'ZaxbyHub/TrainingApp', 7, 'issue_comment', 'loser', '{}')"
        )
        v1.execute(
            "INSERT INTO comments(github_id, repo, number, kind, body, raw_json)"
            " VALUES (5002, 'zaxbyhub/trainingapp', 7, 'issue_comment', 'winner', '{}')"
        )
        v1.execute(
            "INSERT INTO reviews(id, repo, number, state, body, raw_json)"
            " VALUES (6001, 'ZaxbyHub/TrainingApp', 7, 'COMMENTED', 'loser', '{}')"
        )
        v1.execute(
            "INSERT INTO reviews(id, repo, number, state, body, raw_json)"
            " VALUES (6002, 'zaxbyhub/trainingapp', 7, 'COMMENTED', 'winner', '{}')"
        )
        v1.execute(
            "INSERT INTO pr_files(repo, number, path, status)"
            " VALUES ('ZaxbyHub/TrainingApp', 7, 'loser.py', 'modified')"
        )
        v1.execute(
            "INSERT INTO pr_files(repo, number, path, status)"
            " VALUES ('zaxbyhub/trainingapp', 7, 'winner.py', 'modified')"
        )
        # loser's outbound authored edge and an inbound mention edge at the loser casing
        v1.execute(
            "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, confidence, evidence)"
            " VALUES ('ZaxbyHub/TrainingApp', 'actor', 'old-bot', 'authored', 'item', '7', 'EXTRACTED', 'user.login')"
        )
        v1.execute(
            "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, confidence, evidence)"
            " VALUES ('ZaxbyHub/TrainingApp', 'item', '2', 'mentions', 'item', '7', 'EXTRACTED', 'body #N')"
        )
        # winner's edge at the lower casing survives
        v1.execute(
            "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id, confidence, evidence)"
            " VALUES ('zaxbyhub/trainingapp', 'actor', 'new-bot', 'authored', 'item', '7', 'EXTRACTED', 'user.login')"
        )
        v1.commit()
        v1.close()

        conn = self._open_current()
        # freshest item survives; the loser item row is gone
        row = conn.execute(
            "SELECT id, title FROM items WHERE repo = 'zaxbyhub/trainingapp' AND number = 7"
        ).fetchone()
        self.assertEqual(row["id"], 4002)
        self.assertEqual(row["title"], "new seven")
        # loser's children and number-scoped edges (outbound AND inbound) deleted
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM labels WHERE number = 7").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT color FROM labels WHERE number = 7").fetchone()[0], "00ff00")
        # the item-scoped child tables keep the WINNER's rows only, under the
        # folded casing (issue #52: the cleanup covers every repo-keyed table)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM comments WHERE number = 7").fetchone()[0], 1
        )
        self.assertEqual(
            conn.execute("SELECT body FROM comments WHERE number = 7").fetchone()[0],
            "winner",
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM reviews WHERE number = 7").fetchone()[0], 1
        )
        self.assertEqual(
            conn.execute("SELECT path FROM pr_files WHERE number = 7").fetchone()[0],
            "winner.py",
        )
        # no row anywhere still carries the loser's casing
        leftovers = []
        for table in (
            "items", "labels", "comments", "reviews", "pr_files", "sync_state",
            "fetch_log",
        ):
            n = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE repo = 'ZaxbyHub/TrainingApp'"
            ).fetchone()[0]
            if n:
                leftovers.append(f"{table}:{n}")
        self.assertEqual(leftovers, [], "loser casing survived in " + ", ".join(leftovers))
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM edges WHERE repo LIKE 'zaxbyhub/%' AND (src_id = '7' OR dst_id = '7')").fetchone()[0],
            1,
        )

    def test_tie_break_agrees_between_fold_and_collision_winner(self) -> None:
        v1 = sqlite3.connect(str(self.db_path))
        # identical updated_at, distinct ids: the higher id must win in BOTH the
        # collision cleanup and the fold ordering
        v1.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, updated_at, raw_json)"
            " VALUES (3001, 'ZaxbyHub/TrainingApp', 5, 'issue', 'lower id', 'closed', '2026-06-01T00:00:00Z', '{}')"
        )
        v1.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, updated_at, raw_json)"
            " VALUES (3002, 'zaxbyhub/trainingapp', 5, 'issue', 'higher id', 'open', '2026-06-01T00:00:00Z', '{}')"
        )
        v1.execute("INSERT INTO labels(repo, number, name, color) VALUES ('ZaxbyHub/TrainingApp', 5, 'bug', 'ff0000')")
        v1.execute("INSERT INTO labels(repo, number, name, color) VALUES ('zaxbyhub/trainingapp', 5, 'bug', '00ff00')")
        v1.commit()
        v1.close()

        conn = self._open_current()
        row = conn.execute(
            "SELECT id FROM items WHERE repo = 'zaxbyhub/trainingapp' AND number = 5"
        ).fetchone()
        self.assertEqual(row["id"], 3002)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM labels WHERE number = 5").fetchone()[0], 1)

    def test_init_schema_is_idempotent(self) -> None:
        v1 = sqlite3.connect(str(self.db_path))
        self._seed_case_split(v1)
        v1.close()

        conn = self._open_current()
        before = [
            conn.execute("SELECT COUNT(*) FROM items").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM labels").fetchone()[0],
        ]
        init_schema(conn)  # second run must be a no-op
        after = [
            conn.execute("SELECT COUNT(*) FROM items").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM labels").fetchone()[0],
        ]
        self.assertEqual(before, after)
        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0], CURRENT_USER_VERSION
        )

    def test_newer_user_version_refuses(self) -> None:
        conn = self._open_current()
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
        conn.close()
        conn2 = connect(self.db_path)
        self.addCleanup(conn2.close)
        with self.assertRaises(RuntimeError):
            init_schema(conn2)

    def test_migration_failure_rolls_back(self) -> None:
        v1 = sqlite3.connect(str(self.db_path))
        self._seed_case_split(v1)
        v1.close()

        conn = connect(self.db_path)
        self.addCleanup(conn.close)
        from unittest.mock import patch

        calls = {"n": 0}

        def explode_on_second_fold(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("fold exploded")
            return None

        with patch(
            "zaxbygraph.db._fold_dedupe_table",
            side_effect=explode_on_second_fold,
        ):
            with self.assertRaises(RuntimeError):
                init_schema(conn)
        # The mock replaces _fold_dedupe_table entirely (no wraps=), so call 1
        # is a no-op; the destructive statement that ran inside the transaction
        # is the ALTER TABLE. These assertions therefore only hold if the
        # rollback actually happened (neutered or committing rollback leaves
        # the column and stamps visible).
        self.assertEqual(calls["n"], 2)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(sync_state)")]
        self.assertNotIn("full_sync_pending", cols)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 3
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM sync_state").fetchone()[0], 3
        )
        conn.close()
        # A later clean run migrates fully.
        conn2 = connect(self.db_path)
        self.addCleanup(conn2.close)
        init_schema(conn2)
        self.assertEqual(
            conn2.execute("PRAGMA user_version").fetchone()[0], CURRENT_USER_VERSION
        )
        self.assertEqual(
            conn2.execute("SELECT COUNT(*) FROM items WHERE repo LIKE 'zaxbyhub/%'").fetchone()[0],
            2,
        )

    def test_legacy_completed_row_reports_complete(self) -> None:
        v1 = sqlite3.connect(str(self.db_path))
        v1.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at, last_error)"
            " VALUES ('done/repo', '2026-04-01T00:00:00Z', '2026-04-01T00:00:00Z', NULL)"
        )
        v1.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, updated_at, raw_json)"
            " VALUES (41001, 'done/repo', 1, 'issue', 'done', 'open', '2026-04-01T00:00:00Z', '{}')"
        )
        v1.commit()
        v1.close()

        conn = self._open_current()
        # A legacy row that completed a full sync and recorded no error is
        # complete:true after the upgrade (the dual of the pending-seeding test).
        row = conn.execute("SELECT * FROM sync_state WHERE repo = 'done/repo'").fetchone()
        self.assertEqual(row["full_sync_pending"], 0)
        self.assertEqual(status(conn, "done/repo")["repos"][0]["complete"], True)

    def test_v3_db_gains_rate_limit_columns(self) -> None:
        """Issue #5 / PR-13 review TC-07: a genuine v3 database (no rate
        columns, user_version = 3) migrates to v4 with the two new
        sync_state columns present — an ALTER that silently no-ops would
        leave upgrading users with NULL-forever columns while fresh
        databases still pass every other test."""
        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        db_path = Path(td.name) / "history.db"
        v3 = sqlite3.connect(str(db_path))
        # Build the CURRENT shape, then wind it back to the exact v3 shape:
        # v4's two columns must not exist when the migration runs.
        v3.executescript(_schema_sql())
        v3.execute("ALTER TABLE sync_state DROP COLUMN rate_limit_remaining")
        v3.execute("ALTER TABLE sync_state DROP COLUMN rate_limit_reset_at")
        v3.execute("PRAGMA user_version = 3")
        v3.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at,"
            " last_error, item_count, full_sync_pending)"
            " VALUES ('acme/forgegate', '2026-01-03T00:00:00Z', NULL, NULL, 0, 1)"
        )
        v3.commit()
        v3.close()

        conn = connect(db_path)
        self.addCleanup(conn.close)
        init_schema(conn)

        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0],
            CURRENT_USER_VERSION,
        )
        cols = {row[1] for row in conn.execute("PRAGMA table_info(sync_state)")}
        self.assertIn("rate_limit_remaining", cols)
        self.assertIn("rate_limit_reset_at", cols)
        row = conn.execute(
            "SELECT rate_limit_remaining, rate_limit_reset_at FROM sync_state"
            " WHERE repo = 'acme/forgegate'"
        ).fetchone()
        self.assertIsNone(row[0])
        self.assertIsNone(row[1])

    def test_fts_tokenizer_migration_rebuilds_in_place(self) -> None:
        """Issue #4 AC6: opening a v2 database (unicode61 FTS) migrates the
        FTS tables to the porter tokenizer in place -- no resync -- and every
        pre-migration row stays searchable."""
        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        db_path = Path(td.name) / "history.db"
        v2 = sqlite3.connect(str(db_path))
        v2.executescript(V2_SCHEMA_SQL)
        # the v2 schema.sql never stamps user_version itself; a genuine v2
        # database carries it from the migration that produced it
        v2.execute("PRAGMA user_version = 2")
        v2.execute(
            "INSERT INTO items(id, repo, number, kind, title, body, state, updated_at, raw_json)"
            " VALUES (1001, 'acme/forgegate', 1, 'issue', 'WebSocket reconnect leaks memory',"
            " 'every reconnect leaks a timer', 'open', '2026-01-03T00:00:00Z', '{}')"
        )
        v2.execute(
            "INSERT INTO items(id, repo, number, kind, title, body, state, updated_at, raw_json)"
            " VALUES (1002, 'acme/forgegate', 2, 'issue', 'Reconnection drops timers',"
            " 'reconnection and reconnecting both drop the timer', 'open', '2026-01-04T00:00:00Z', '{}')"
        )
        v2.execute(
            "INSERT INTO comments(github_id, repo, number, kind, author, body, raw_json)"
            " VALUES (5001, 'acme/forgegate', 2, 'issue_comment', 'bob', 'the watermark quokka', '{}')"
        )
        v2.commit()
        v2.close()

        conn = connect(db_path)
        self.addCleanup(conn.close)
        init_schema(conn)

        # (a) the migration framework stamped the new schema version
        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0],
            CURRENT_USER_VERSION,
            "v2 DB must migrate to the current user_version (porter FTS rebuild among them)",
        )
        # (b) the rebuilt FTS DDL carries the porter tokenizer
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'items_fts'"
        ).fetchone()[0]
        self.assertIn("porter", ddl.lower())
        # (c) a term now matching only by stemming (stored "reconnection",
        # query "reconnect") finds item 2 -- item 2 never contains the literal
        hits = search(conn, "reconnect", repo="acme/forgegate")
        self.assertIn(2, [i["number"] for i in hits["items"]])
        # (d) every pre-migration row stays searchable by a literal term
        lit1 = search(conn, "leaks", repo="acme/forgegate")
        self.assertIn(1, [i["number"] for i in lit1["items"]])
        lit2 = search(conn, "drops", repo="acme/forgegate")
        self.assertIn(2, [i["number"] for i in lit2["items"]])
        crows = conn.execute(
            "SELECT comments.number FROM comments_fts"
            " JOIN comments ON comments.pk = comments_fts.rowid"
            " WHERE comments_fts MATCH 'quokka'"
        ).fetchall()
        self.assertEqual([r[0] for r in crows], [2])
        # (e) no resync happened: the items content is unchanged
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 2)
        self.assertEqual(
            conn.execute("SELECT title FROM items WHERE number = 1").fetchone()[0],
            "WebSocket reconnect leaks memory",
        )
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0], 1)


    def test_edges_source_migration_backfills_keyword_edges(self) -> None:
        """Timeline/provenance trace: a genuine v4 database migrates to v5 by
        rebuilding the edges table with the `source` column (inside the unique
        key), renaming keyword-derived `closes` rows to `closes_keyword`, and
        stamping an exact source on every surviving row. Row count is
        preserved, the migration is idempotent, and the rebuilt table accepts
        a row that differs from an existing one only by source."""
        v4 = sqlite3.connect(str(self.db_path))
        v4.executescript(V4_SCHEMA_SQL)
        v4.execute("PRAGMA user_version = 4")
        for row in (
            # keyword-derived closes (pre-rename vocabulary)
            ("item", "3", "closes", "item", "1", "body closing keyword"),
            # keyword-derived mention
            ("item", "2", "mentions", "item", "1", "body #N"),
            # structured payload edges
            ("actor", "alice", "authored", "item", "1", "user.login"),
            ("item", "7", "touches", "file", "src/a.py", "pulls.files"),
        ):
            v4.execute(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id,"
                " confidence, evidence)"
                " VALUES ('zaxbyhub/zaxbygraph', ?, ?, ?, ?, ?, 'EXTRACTED', ?)",
                row,
            )
        v4.commit()
        v4.close()

        conn = self._open_current()

        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0],
            CURRENT_USER_VERSION,
            "v4 database must migrate to the current user_version",
        )
        self.assertEqual(
            conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()[0],
            SCHEMA_VERSION,
        )
        # exact backfill: no reliance on a column DEFAULT. Order is SQLite
        # binary collation on src_id TEXT: digits before letters.
        rows = conn.execute(
            "SELECT src_id, rel, source FROM edges ORDER BY src_id"
        ).fetchall()
        self.assertEqual(
            [tuple(r) for r in rows],
            [
                ("2", "mentions", "keyword"),
                ("3", "closes_keyword", "keyword"),
                ("7", "touches", "payload"),
                ("alice", "authored", "payload"),
            ],
        )
        # row COUNT preserved through the rebuild
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0], 4)
        # Every current edge lookup index must survive the v4->v5 table
        # rebuild.  schema.sql created the reverse commit lookup index before
        # the migration ran, so it is specifically easy to lose with the old
        # table unless the migration recreates it too.
        self.assertEqual(
            sorted(
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                    " AND tbl_name = 'edges' AND name LIKE 'idx_edges%'"
                )
            ),
            [
                "idx_edges_actor_dst_lookup",
                "idx_edges_actor_src_lookup",
                "idx_edges_dst",
                "idx_edges_item_relation_cover",
                "idx_edges_rel",
                "idx_edges_repo_rel_dst",
                "idx_edges_src",
            ],
        )
        self.assertEqual(
            [r[2] for r in conn.execute("PRAGMA index_info(idx_edges_repo_rel_dst)")],
            ["repo", "rel", "dst_type", "dst_id"],
        )
        # store.upsert_item uses this exact forced lookup while reconciling a
        # PR merge with prior timeline-derived close-by-commit evidence.
        self.assertEqual(
            conn.execute(
                "SELECT src_id FROM edges INDEXED BY idx_edges_repo_rel_dst "
                "WHERE repo = ? AND rel = 'closed_by_commit' "
                "AND dst_type = 'commit' AND dst_id = ? AND src_id != ?",
                ("zaxbyhub/zaxbygraph", "abc", "1"),
            ).fetchall(),
            [],
        )
        # idempotent: a second init_schema neither fails nor duplicates
        init_schema(conn)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0], 4)
        # source is part of the unique key: a row differing ONLY by source
        # must insert cleanly rather than trip the old 6-column uniqueness
        conn.execute(
            "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id,"
            " confidence, evidence, source)"
            " VALUES ('zaxbyhub/zaxbygraph', 'item', '3', 'closes_keyword', 'item', '1',"
            " 'EXTRACTED', 'timeline: closed', 'timeline')"
        )
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0], 5)


class MigrateV5ToV6Tests(unittest.TestCase):
    """v6 heals a v5 store's duplicate closes pairs and installs the
    closes-pair index (issue #19). The v5-shape edges table is built by
    hand so the store starts exactly where pre-v6 caches are."""

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        self.db_path = Path(td.name) / "history.db"

    def _seed_v5(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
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
            """
        )
        rows = [
            # the duplicated pair: two provenance streams, one closure fact
            ("item", "14", "closes", "item", "6", "closingIssuesReferences", "closing_ref"),
            ("item", "14", "closes", "item", "6", "timeline closed event 2026-10-05T07:18:55Z", "timeline"),
            # an unduplicated pair survives untouched
            ("item", "12", "closes", "item", "4", "closingIssuesReferences", "closing_ref"),
        ]
        for src_type, src_id, rel, dst_type, dst_id, evidence, source in rows:
            conn.execute(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id,"
                " confidence, evidence, source)"
                " VALUES ('zaxbyhub/zaxbygraph', 'item', ?, ?, ?, ?, 'EXTRACTED', ?, ?)",
                (src_id, rel, dst_type, dst_id, evidence, source),
            )
        conn.commit()

    def _open(self) -> sqlite3.Connection:
        conn = connect(self.db_path)
        self.addCleanup(conn.close)
        self._seed_v5(conn)
        conn.execute("PRAGMA user_version = 5")
        init_schema(conn)
        return conn

    def test_duplicates_collapse_and_index_installs(self) -> None:
        conn = self._open()
        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0], CURRENT_USER_VERSION
        )
        rows = conn.execute(
            "SELECT source, evidence FROM edges"
            " WHERE rel = 'closes' AND src_id = '14' AND dst_id = '6'"
        ).fetchall()
        self.assertEqual(len(rows), 1, "exactly one row survives for the pair")
        self.assertEqual(rows[0][0], "closing_ref")
        self.assertIn("closingIssuesReferences", rows[0][1])
        self.assertIn("timeline closed event", rows[0][1])
        # the unduplicated pair is untouched
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM edges WHERE rel = 'closes' AND src_id = '12'"
            ).fetchone()[0],
            1,
        )
        # the closes-pair index exists and is UNIQUE over the 6-column key
        names = [
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
                " AND tbl_name = 'edges'"
            ).fetchall()
        ]
        self.assertTrue(
            any(
                name.startswith("ux_edges_closes_pair")
                for name in names
            ),
            names,
        )
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id,"
                " confidence, evidence, source)"
                " VALUES ('zaxbyhub/zaxbygraph', 'item', '12', 'closes', 'item', '4',"
                " 'EXTRACTED', 'timeline closed event 2026-01-01T00:00:00Z', 'timeline')"
            )

    def test_fresh_database_born_with_the_index(self) -> None:
        conn = connect(self.db_path)
        self.addCleanup(conn.close)
        init_schema(conn)
        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0], CURRENT_USER_VERSION
        )
        # a closes pair still inserts once from either stream...
        conn.execute(
            "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id,"
            " confidence, evidence, source)"
            " VALUES ('a/b', 'item', '1', 'closes', 'item', '2',"
            " 'EXTRACTED', 'closingIssuesReferences', 'closing_ref')"
        )
        # ...and the index rejects a second row for the same pair
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO edges(repo, src_type, src_id, rel, dst_type, dst_id,"
                " confidence, evidence, source)"
                " VALUES ('a/b', 'item', '1', 'closes', 'item', '2',"
                " 'EXTRACTED', 'timeline closed event', 'timeline')"
            )

    def test_reopen_is_idempotent(self) -> None:
        conn = self._open()
        count = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        init_schema(conn)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0], count)


class MigrateV7ToV8Tests(unittest.TestCase):
    """v8 adds the revisions evidence-history table (issue #25): additive
    only, no backfill (prior text was never stored), idempotent on re-open."""

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        self.db_path = Path(td.name) / "history.db"

    def _v7_store_with_data(self) -> sqlite3.Connection:
        """A store at the v7 shape: current objects minus the v8 additions,
        user_version pinned to 7, one item + edge of real data."""
        conn = connect(self.db_path)
        init_schema(conn)
        conn.execute(
            "INSERT INTO items(id, repo, number, kind, title, body, state,"
            " created_at, updated_at, raw_json) VALUES (10001, ?, 1, 'issue',"
            " 't', 'b', 'open', '2026-01-01T00:00:00Z',"
            " '2026-01-01T00:00:00Z', '{}')",
            ("acme/forgegate",),
        )
        conn.execute("PRAGMA user_version = 7")
        conn.execute("DROP TABLE revisions")
        conn.commit()
        return conn

    def test_v7_store_gains_empty_history_and_keeps_data(self) -> None:
        conn = self._v7_store_with_data()
        try:
            self.assertEqual(
                int(conn.execute("PRAGMA user_version").fetchone()[0]), 7
            )
            # Exercise the migration ITSELF: init_schema would recreate the
            # dropped table from schema.sql before the chain runs (PRR-007),
            # so the DDL under test is invoked directly here.
            from zaxbygraph.db import migrate_v7_to_v8

            migrate_v7_to_v8(conn)
            conn.execute("PRAGMA user_version = 8")
            conn.commit()
            self.assertEqual(
                int(conn.execute("PRAGMA user_version").fetchone()[0]), 8
            )
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(revisions)")
            }
            self.assertEqual(
                cols,
                {"id", "repo", "number", "entity", "entity_id", "kind",
                 "origin", "content", "valid_from", "valid_to"},
            )
            # Empty backfill: history starts honest (nothing recorded), and
            # the migrated store's existing data is untouched.
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0], 0
            )
            self.assertEqual(
                tuple(conn.execute(
                    "SELECT title FROM items WHERE id = 10001"
                ).fetchone()),
                ("t",),
            )
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'index' AND"
                    " name = 'idx_revisions_item'"
                ).fetchone()
            )
        finally:
            conn.close()

    def test_fresh_database_born_at_current_version(self) -> None:
        conn = connect(self.db_path)
        try:
            init_schema(conn)
            self.assertEqual(
                int(conn.execute("PRAGMA user_version").fetchone()[0]),
                CURRENT_USER_VERSION,
            )
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND"
                    " name = 'revisions'"
                ).fetchone()
            )
        finally:
            conn.close()

    def test_reopen_is_idempotent_with_revision_rows(self) -> None:
        conn = connect(self.db_path)
        try:
            init_schema(conn)
            conn.execute(
                "INSERT INTO revisions(repo, number, entity, origin, content,"
                " valid_from, valid_to) VALUES (?, 1, 'item_body', 'edit',"
                " 'old', '2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z')",
                ("acme/forgegate",),
            )
            conn.commit()
            init_schema(conn)
            init_schema(conn)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0], 1
            )
        finally:
            conn.close()


class CollisionLoserCoverageTests(unittest.TestCase):
    """Issue #52 AC4: the v1->v2 distinct-id collision cleanup must delete
    the loser's number-scoped rows in EVERY repo-keyed item-scoped table,
    including the post-v2 ones (assignees, issue_field_values, revisions,
    item_path_refs, item_signatures, item_events, pr_commits) — against
    docs/schema.md's "every repo-keyed table" contract. Base behavior:
    db.py:264-274 lists only labels/comments/reviews/pr_files/edges."""

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        self.db_path = Path(td.name) / "history.db"
        loser, winner = "ZaxbyHub/TrainingApp", "zaxbyhub/trainingapp"
        conn = connect(self.db_path)
        init_schema(conn)
        conn.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, updated_at, raw_json)"
            " VALUES (4001, ?, 7, 'issue', 'old seven', 'closed', '2026-01-01T00:00:00Z', '{}')",
            (loser,),
        )
        conn.execute(
            "INSERT INTO items(id, repo, number, kind, title, state, updated_at, raw_json)"
            " VALUES (4002, ?, 7, 'issue', 'new seven', 'open', '2026-01-02T00:00:00Z', '{}')",
            (winner,),
        )
        conn.execute(
            "INSERT INTO labels(repo, number, name, color) VALUES (?, 7, 'bug', 'ff0000')",
            (loser,),
        )
        conn.execute(
            "INSERT INTO labels(repo, number, name, color) VALUES (?, 7, 'bug', '00ff00')",
            (winner,),
        )
        conn.execute(
            "INSERT INTO assignees(repo, number, login) VALUES (?, 7, 'old-bot')",
            (loser,),
        )
        conn.execute(
            "INSERT INTO issue_field_values(repo, number, field_name, value)"
            " VALUES (?, 7, 'iteration', '17')",
            (loser,),
        )
        conn.execute(
            "INSERT INTO revisions(id, repo, number, entity, origin, content,"
            " valid_from, valid_to) VALUES (8001, ?, 7, 'item_title', 'edit',"
            " 'old seven', '2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z')",
            (loser,),
        )
        conn.execute(
            "INSERT INTO item_path_refs(repo, number, origin, path, backticked)"
            " VALUES (?, 7, 'body', 'src/dup.py', 0)",
            (loser,),
        )
        conn.execute(
            "INSERT INTO item_signatures(repo, number, exception, error_line, frame_function)"
            " VALUES (?, 7, 'ValueError', 'line 42', NULL)",
            (loser,),
        )
        conn.execute(
            "INSERT INTO item_events(repo, number, type, created_at)"
            " VALUES (?, 7, 'reopened', '2026-01-03T00:00:00Z')",
            (loser,),
        )
        conn.execute(
            "INSERT INTO pr_commits(repo, number, sha, message)"
            " VALUES (?, 7, 'abc123', 'old message')",
            (loser,),
        )
        conn.execute("PRAGMA user_version = 0")
        conn.commit()
        conn.close()

    def test_collision_losers_cover_all_repo_keyed_tables(self) -> None:
        loser = "ZaxbyHub/TrainingApp"
        conn = connect(self.db_path)
        self.addCleanup(conn.close)
        init_schema(conn)
        for table in (
            "labels", "assignees", "issue_field_values", "revisions",
            "item_path_refs", "item_signatures", "item_events", "pr_commits",
        ):
            leaked = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE repo = ?", (loser,)
            ).fetchone()[0]
            self.assertEqual(leaked, 0, f"{table} kept loser-casing rows")
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM items WHERE repo = ?", (loser,)).fetchone()[0], 0
        )
        # the winner's rows survive under the folded casing
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM assignees").fetchone()[0], 0
        )
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM labels WHERE repo = 'zaxbyhub/trainingapp'"
            ).fetchone()[0],
            1,
        )


class FoldCoverageCensusTests(unittest.TestCase):
    """The guardrail for the issue #52 coverage class.

    The case-fold's loser-delete list and dedupe-fold list are hand-written
    tuples; a future migration that adds a repo-keyed, number-scoped table
    and forgets them would silently leak loser rows (or skip the fold).
    This census derives the expected set from schema.sql so the drift fails
    here. `items` is the fold's subject and `edges` is handled explicitly,
    so both are covered without being in the loser list.
    """

    def test_loser_list_covers_every_number_scoped_repo_keyed_table(self) -> None:
        schema = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "zaxbygraph"
            / "schema.sql"
        ).read_text(encoding="utf-8")
        tables = re.findall(
            r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\)", schema, re.S
        )
        number_scoped = {
            name
            for name, body in tables
            if re.search(r"^\s*repo\s+TEXT", body, re.M)
            and re.search(r"^\s*number\s+INTEGER", body, re.M)
        }
        # change_events is a hash-chained repository journal, not an item
        # child: affected feeds reset as a whole instead of deleting one row.
        covered = set(_LOSER_CHILD_TABLES) | {"items", "edges", "change_events"}
        self.assertEqual(
            number_scoped - covered,
            set(),
            "a repo-keyed number-scoped table is missing from _LOSER_CHILD_TABLES",
        )

    def test_fold_table_list_covers_every_number_scoped_table(self) -> None:
        """Reverse coverage: every repo-keyed, number-scoped table is either
        dedupe-folded or handled by an explicit exemption with a reason
        (`reviews` is lowered by UPDATE because reviews.id is the PK; `edges`
        is folded separately with its shape-aware clause and the closes-pair
        handling; `items` is the fold's subject)."""
        schema = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "zaxbygraph"
            / "schema.sql"
        ).read_text(encoding="utf-8")
        tables = re.findall(
            r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\)", schema, re.S
        )
        number_scoped = {
            name
            for name, body in tables
            if re.search(r"^\s*repo\s+TEXT", body, re.M)
            and re.search(r"^\s*number\s+INTEGER", body, re.M)
        }
        folded = {table for table, _clause, _order in _FOLD_TABLES}
        exempt = {
            "reviews": "lowered by UPDATE; reviews.id is the PK",
            "edges": "folded separately (shape-aware clause + closes handling)",
            "items": "the fold's subject",
            "change_events": "hash-chained feed; affected identities reset as a whole",
        }
        uncovered = number_scoped - folded - set(exempt)
        self.assertEqual(uncovered, set(), f"uncovered tables: {uncovered}")

class IntermediateV12ShapeTests(unittest.TestCase):
    def test_intermediate_v12_pending_table_converges(self) -> None:
        """A store stamped 12 by the INTERMEDIATE build of this
        unreleased slot created `sync_pending` WITHOUT `computed_at`:
        `CREATE TABLE IF NOT EXISTS` is a no-op on the table it finds,
        and the migration is skipped for an already-current version, so
        without a guard the column would never arrive and every
        `write_pending` would fail with "no column named computed_at".
        `init_schema` must converge that shape on open. Killed by:
        removing the guarded ALTER in init_schema."""
        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        path = Path(td.name) / "history.db"
        conn = connect(path)
        init_schema(conn)
        # Reshape to the intermediate build's table (no computed_at) and
        # keep its version stamp, so the migration chain is skipped
        # exactly as it would be for that store.
        conn.execute("DROP TABLE sync_pending")
        conn.execute(
            "CREATE TABLE sync_pending (repo TEXT NOT NULL,"
            " number INTEGER NOT NULL, reason TEXT NOT NULL,"
            " PRIMARY KEY (repo, number, reason))"
        )
        conn.execute("PRAGMA user_version = 12")
        conn.commit()
        conn.close()

        conn = connect(path)
        self.addCleanup(conn.close)
        init_schema(conn)  # the convergence runs here
        cols = {
            row[1] for row in conn.execute(
                "PRAGMA table_info(sync_pending)"
            )
        }
        self.assertIn("computed_at", cols,
                      "the intermediate v12 shape must converge on open")
        from zaxbygraph.store import write_pending

        write_pending(conn, "acme/forgegate", [3], "torn")
        conn.commit()
        row = conn.execute(
            "SELECT number, reason, computed_at FROM sync_pending"
        ).fetchone()
        self.assertIsNotNone(
            row["computed_at"],
            "a converged row records when the obligation was written",
        )


class PreBranchTokenFallbackTests(unittest.TestCase):
    def test_upsert_item_row_without_the_branch_token_column(self) -> None:
        """A store whose items table predates `branch_token` is the
        shape `upsert_item_row`'s `has_branch=False` path claims to
        support ("a store opened before it keeps working without the
        token"): the statement drops the placeholder, so the value must
        be dropped from the bind tuple too. Supplying it
        unconditionally is a ProgrammingError — 39 binds for 38
        placeholders. Killed by: reverting to `branch_token if
        has_branch else None`."""
        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        path = Path(td.name) / "history.db"
        conn = connect(path)
        self.addCleanup(conn.close)
        init_schema(conn)
        # Reshape to the pre-v12 items table: the partial index on the
        # column must go first (SQLite refuses to drop an indexed
        # column), then the column itself.
        conn.execute("DROP INDEX IF EXISTS idx_items_repo_branch")
        conn.execute("ALTER TABLE items DROP COLUMN branch_token")
        conn.commit()
        from zaxbygraph.store import upsert_item_row

        raw = {
            "id": 10_001,
            "number": 1, "title": "t", "body": "b", "state": "open",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:01:00Z",
            "user": {"login": "alice"},
        }
        upsert_item_row(conn, "acme/forgegate", raw, "issue")
        conn.commit()
        row = conn.execute(
            "SELECT number, title FROM items WHERE repo = ? AND number = 1",
            ("acme/forgegate",),
        ).fetchone()
        self.assertIsNotNone(
            row,
            "a pre-v12 items table must still accept an upsert",
        )



if __name__ == "__main__":
    unittest.main()
