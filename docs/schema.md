# Schema reference (schema version 16, `PRAGMA user_version` = 16)

Canonical column reference for `zaxbygraph sql`. Everything here was read from a
live database with `PRAGMA table_info`; if you change `src/zaxbygraph/schema.sql`,
re-dump rather than editing this from memory.

`zaxbygraph sql` is read-only. See [SQL access](#sql-access) at the end for what
the guard accepts and rejects.

Tip: `zaxbygraph schema [TABLE]` prints this same shape (DDL plus per-column
notes) from the live database you are querying, so an installed copy of the
skill never needs a file path to this document. Every command's JSON output is
the self-describing envelope documented in the README ("Output and error
contract"): `{ok, db, repo, freshness, data, truncated, version}`, plus
`error: {code, message, hint?}` on failures.

When a CLI `--max-age` refresh was attempted and fails, the envelope keeps
the freshness captured before that refresh and adds
`freshness.observation: "pre_refresh"`. This distinguishes that snapshot from
the partial writes the failed sync may already have committed. MCP declares
the same optional freshness field in every tool output schema; its stale-read
refresh is asynchronous and isolated, so a normal MCP read reports current
data rather than this CLI error-envelope case; while that ordinary listing is
in progress, its durable recovery floor makes `freshness.complete` false until
it finishes cleanly.

## Conventions

- All timestamps are GitHub's ISO-8601 UTC strings (`2026-01-03T05:40:10Z`),
  stored verbatim as `TEXT`. They sort lexicographically, so `ORDER BY
  updated_at` and `WHERE updated_at > '2026-01-01'` both behave.
- Booleans are `INTEGER` `0`/`1` (SQLite has no boolean type).
- `repo` is always `OWNER/REPO`, lowercase as GitHub returns it. Every
  repo-scoped table carries it, so one database can hold several repos and
  **every query should filter on it** unless you deliberately want all repos.
- `number` is the GitHub issue/PR number. Issues and PRs share one number space
  per repo, so `number` alone identifies an item within a repo.
- `kind` is `'issue'` or `'pr'`.
- `raw_json` holds the original GitHub payload. Use it with SQLite's JSON
  functions (`json_extract(raw_json, '$.field')`) to reach a field this schema
  does not project into a column.

## items

One row per issue or pull request. The central table.

| Column | Type | Notes |
| --- | --- | --- |
| `id` | INTEGER | Primary key. GitHub's **issues-list** id. Never overwritten by the `/pulls/{n}` payload's id — see [identity](#identity-and-the-watermark). |
| `repo` | TEXT | `OWNER/REPO`. |
| `number` | INTEGER | Issue/PR number. `UNIQUE (repo, number)`. |
| `kind` | TEXT | `'issue'` or `'pr'`. |
| `node_id` | TEXT | GraphQL node id. |
| `title` | TEXT | |
| `body` | TEXT | May be `NULL` or empty. |
| `labels_text` | TEXT | Space-joined label names, denormalized for FTS. Use the `labels` table for structured access. |
| `state` | TEXT | `'open'` or `'closed'`. A sync may also mark a stored item `'deleted'` or `'transferred'` when the source reports it gone. An exact-item read that confirms HTTP 404 or 410 marks it `'deleted'`. If a retry after a torn exact-number read returns HTTP 410, it marks the item `'transferred'`. An exact-number response confirmed to belong to a different repository also marks it `'transferred'`. After a full listing drains, the deletion check can mark stored items missing from the listing. The shipped GraphQL source reports only `'deleted'` for that check, including items that may have transferred. Marked rows are kept (edges pointing at them survive) and the marking leaves a `fetch_log` trail. |
| `state_reason` | TEXT | GitHub's `state_reason` (e.g. `completed`, `not_planned`). Overwritten with `marked <verdict>: <note>` when a deletion verdict marks the row. |
| `author` | TEXT | Login. Joins `actors.login`. |
| `created_at` | TEXT | |
| `updated_at` | TEXT | Drives the incremental watermark. |
| `closed_at` | TEXT | `NULL` while open. |
| `merged_at` | TEXT | PRs only. `NULL` means not merged. |
| `merge_commit` | TEXT | PRs only. |
| `draft` | INTEGER | PRs only, `0`/`1`. |
| `locked` | INTEGER | `0`/`1`. |
| `base_ref` | TEXT | PRs only, e.g. `main`. |
| `head_ref` | TEXT | PRs only. |
| `branch_token` | TEXT | v12, derived from `head_ref`: the single numeric token a PR head_ref carries (`fix/12-thing` → `12`); a multi-token head_ref (`fix/12-34`) stores `NULL`. The indexed equality lookup on `(repo, branch_token)` is what keeps the `branch_ref` derivation flat in corpus size, and the edge itself additionally requires the token to name a stored **issue** other than the PR. Authoritative over a payload that predates it. |
| `additions` | INTEGER | PRs only. From `/pulls/{n}`. |
| `deletions` | INTEGER | PRs only. |
| `changed_files` | INTEGER | PRs only. `0` means the files GET was skipped. |
| `commits` | INTEGER | PRs only. |
| `html_url` | TEXT | Browser URL. |
| `api_url` | TEXT | REST URL. |
| `reactions_total` | INTEGER | v7, listing-owned (`reactions.total_count`). A re-ingest from a source that does not carry the key preserves the stored value; a key present with JSON null clears it. `NULL` on rows whose last payload predated v7. |
| `milestone` | TEXT | v7, listing-owned (`milestone.title`); same ABSENT/present-null rule. |
| `item_type` | TEXT | v7, listing-owned (`type.name`); same rule. |
| `sub_issues_total` | INTEGER | v7, listing-owned (`sub_issues_summary.total`). PR rows never carry the summaries in the listing payload, so this stays `NULL` for them. |
| `sub_issues_completed` | INTEGER | v7, listing-owned (`sub_issues_summary.completed`). |
| `dependencies_blocked_by` | INTEGER | v7, listing-owned (`issue_dependencies_summary.blocked_by`) — the **open** count. The link relations themselves are issue #27's scope. |
| `dependencies_blocking` | INTEGER | v7, listing-owned (`issue_dependencies_summary.blocking`) — the **open** count. |
| `dependencies_total_blocked_by` | INTEGER | v7, listing-owned (`issue_dependencies_summary.total_blocked_by`) — kept distinct from the open count. |
| `dependencies_total_blocking` | INTEGER | v7, listing-owned (`issue_dependencies_summary.total_blocking`). |
| `author_association` | TEXT | v7, listing-owned (the item row's own actor association). |
| `merged_by` | TEXT | v7, **pull-owned** (`/pulls/{n}` `merged_by` login). A listing-only re-ingest preserves it — the AC3 rule reproduced on `merge_commit` before v7. |
| `comment_count` | INTEGER | v7, **derived**: the stored-row count of `comments` for the item, recomputed on every ingest and by the migration — not a payload field. |
| `paths_text` | TEXT | v7, **derived**: space-joined `pr_files` paths (`ORDER BY path`), recomputed on every ingest. Indexed in `items_fts` as the search surface for touched paths, weighted below title/body. An emptied files section empties it too. |
| `raw_json` | TEXT | Merged list + pull payload. |

A closed PR that was merged has both `state='closed'` and a non-null
`merged_at`; a closed PR that was rejected has `state='closed'` and
`merged_at IS NULL`. There is no separate `'merged'` state.

Items indexes: items carries twelve non-unique indexes. `idx_items_repo_number
(repo, number)` and `idx_items_repo_merge (repo, merge_commit)` (merge-commit
lookups during ingest) are joined by `idx_items_repo_title (repo, title)` for
the revert-title lookups; `idx_items_kind_state`, `idx_items_updated` and
`idx_items_author` serve their name-sake filters. `idx_items_repo_head`
(repo, head_ref) serves PR branch lookups; `idx_items_repo_author` and
`idx_items_author_repo_number` serve actor discovery, with the latter's
actor-first shape. `idx_items_repo_branch` is the partial branch-token index,
and `idx_items_repo_merged_by` plus `idx_items_merged_by_repo_number` serve
merged-by lookups. The title index is added by
a plain `CREATE INDEX IF NOT EXISTS` in the schema script, which runs on
every write-open — any store that opens for a write gains it, including a
`sync`, an MCP-triggered sync, or `doctor --consolidate` — with no
`user_version` bump, and read-only opens never create it (so can a
hand-built store that never opens for writing).
`idx_items_repo_merge` keeps merge-commit lookups on a seek; dropping it
would be a performance change, not a correctness one. The finish-time
`PRAGMA optimize` (below, [sync_state](#sync_state)) can also create a
`sqlite_stat1` table inside the store; it is planner bookkeeping, hidden
from `zaxbygraph schema`, and safe to delete.

## assignees

v7. Listing-payload assignees, one row per entry.

| Column | Type | Notes |
| --- | --- | --- |
| `repo` | TEXT | |
| `number` | INTEGER | The item this assignee belongs to. |
| `login` | TEXT | `PRIMARY KEY (repo, number, login)` — duplicate payload entries upsert idempotently. |

Item-scoped: replaced with the other children on every re-ingest.

## issue_field_values

v7. Listing-payload custom issue field values, one row per entry.

| Column | Type | Notes |
| --- | --- | --- |
| `repo` | TEXT | |
| `number` | INTEGER | The item this value belongs to. |
| `field_name` | TEXT | The payload entry's `name`. `PRIMARY KEY (repo, number, field_name)`. |
| `value` | TEXT | Stringified payload value; `NULL` when the entry carried an explicit null. |

Item-scoped: replaced with the other children on every re-ingest.

## comments

Issue comments and PR review comments.

| Column | Type | Notes |
| --- | --- | --- |
| `pk` | INTEGER | Synthetic primary key. |
| `github_id` | INTEGER | GitHub's comment id. `UNIQUE (repo, kind, github_id)`. |
| `repo` | TEXT | |
| `number` | INTEGER | The item this comment belongs to. |
| `kind` | TEXT | `'issue_comment'` or `'review_comment'` (CHECK-constrained). Issue and review comments have separate id spaces, so `github_id` alone is not unique. |
| `author` | TEXT | |
| `author_association` | TEXT | v7. REST supplies it natively; GraphQL maps `authorAssociation` when the capability probe reports the field. A probe-degraded re-ingest preserves the stored value via the pre-replacement snapshot. |
| `created_at` | TEXT | |
| `updated_at` | TEXT | |
| `body` | TEXT | |
| `html_url` | TEXT | |
| `in_reply_to` | INTEGER | Parent comment id for threaded review comments, else `NULL`. |
| `raw_json` | TEXT | |

Re-syncing an item replaces its comments. A duplicate row from paginated
fetching upserts on `(repo, kind, github_id)` rather than failing.

## reviews

PR reviews (the approve/request-changes records, not review comments).

| Column | Type | Notes |
| --- | --- | --- |
| `id` | INTEGER | GitHub review id, primary key. |
| `repo` | TEXT | |
| `number` | INTEGER | |
| `author` | TEXT | |
| `state` | TEXT | `APPROVED`, `CHANGES_REQUESTED`, `COMMENTED`, `DISMISSED`. |
| `submitted_at` | TEXT | |
| `body` | TEXT | Scanned for `closes`/`mentions` like any other body. |
| `html_url` | TEXT | |
| `raw_json` | TEXT | |

## pr_files

Files touched by a pull request. Source of `touches` edges and of `churn`.

| Column | Type | Notes |
| --- | --- | --- |
| `repo` | TEXT | Part of `PRIMARY KEY (repo, number, path)`. |
| `number` | INTEGER | |
| `path` | TEXT | Repo-relative path. The join key to a code graph. |
| `status` | TEXT | `added`, `modified`, `removed`, `renamed`. |
| `additions` | INTEGER | |
| `deletions` | INTEGER | |
| `changes` | INTEGER | `additions + deletions` as GitHub reports it. |
| `sha` | TEXT | Blob sha. |
| `patch` | TEXT | Unified diff — **only** when synced with `--include-patches`, else `NULL`. |
| `previous_path` | TEXT | v15. The GitHub REST former path for a witnessed rename. NULL when unknown. |
| `previous_path_retained` | INTEGER | v15. 1 when the former path comes from retained evidence. Defaults to 0. |
| `file_observation_retained` | INTEGER | v15. 1 when this file observation is retained or cannot be bound to the current revision. Defaults to 0. |

## labels

| Column | Type | Notes |
| --- | --- | --- |
| `repo` | TEXT | Part of `PRIMARY KEY (repo, number, name)`. |
| `number` | INTEGER | |
| `name` | TEXT | |
| `color` | TEXT | Hex, no leading `#`. |

Labels are replaced wholesale on each ingest of that item.

## edges

The graph itself. One row per relationship.

| Column | Type | Notes |
| --- | --- | --- |
| `id` | INTEGER | Primary key. |
| `repo` | TEXT | |
| `src_type` | TEXT | `actor`, `item`, `label`, `file`, or `commit`. |
| `src_id` | TEXT | Login, item **number as text**, label name, or file path. A foreign cross-referenced source is a repo-qualified id (`owner/repo#N`), never a bare number. |
| `rel` | TEXT | See the relationship table below. |
| `dst_type` | TEXT | Same domain as `src_type`. |
| `dst_id` | TEXT | A commit endpoint carries the sha, so the graph joins to `git log`. |
| `confidence` | TEXT | Always `'EXTRACTED'`, enforced by a CHECK constraint. |
| `evidence` | TEXT | Provenance payload, never part of an edge's identity — e.g. `pulls.files`, `body closing keyword`, `body #N`. Deliberately **not** part of the unique key; `source` **is** — with the `closes` exception below. |
| `source` | TEXT | Provenance stream: `'keyword'` (text patterns), `'timeline'` (closed/cross-referenced events), `'closing_ref'` (PR closingIssuesReferences), `'link'` (v10 GitHub-reported blockedBy/parent/duplicateOf/open-linked-PR connections), `'payload'` (structured fields). Part of the unique key: the same pair reported by two streams is two facts — with the `closes` exception below. `link` edges are exempt from the delete-on-re-ingest rule like `timeline`/`closing_ref`, and are replaced per connection only when that connection was fetched complete. A connection the payload could not faithfully report — an unparseable node (null/non-int number, non-dict, self-reference), a carried plural null, a list on a singular connection — is treated like an overflowed one: union-only, no retraction, so a GitHub-reported link fact is never silently dropped. An explicitly cleared singular value (`parent: null`) is not malformed and still retracts. |

Unique key: `(repo, src_type, src_id, rel, dst_type, dst_id, source)`.

**`closes` holds at most one row per `(repo, src_type, src_id, dst_type,
dst_id)` pair** (schema v6, issue #19): the `closing_ref` and `timeline`
streams corroborate ONE GitHub-reported closure, so ingest merges them
instead of storing both — the `closing_ref` source survives when present,
and `evidence` carries both provenance strings (`'; '`-joined, capped at
512 chars: over the cap the arriving stream's marker and the
closing-ref string are protected while older details trim first, and a
lone over-cap part is truncated, never dropped — merged evidence never
becomes NULL). Ingest-time merge lives in `store.insert_edge`;
the physical backstop is the partial unique index `ux_edges_closes_pair`
`ON edges(repo, src_type, src_id, rel, dst_type, dst_id) WHERE rel='closes'`,
created by migration v6 — deliberately **not** in `schema.sql`, because
`init_schema` runs the script before the migration chain and a UNIQUE index
there would fail against a v5 store's not-yet-collapsed duplicates (fresh
databases get the index when the forward chain runs). Every other relation
keeps two-rows-are-two-facts.

`src_id` and `dst_id` are `TEXT` even for item numbers, so compare with
`dst_id = '10'` or `CAST(dst_id AS INTEGER) = 10` — not `dst_id = 10`.

Foreign timeline endpoints remain repo-qualified `owner/repo#N` identifiers;
they are not localized to same-numbered items in the source repo. The
`resolve-ref` CLI / `resolve_ref` MCP resolver parses that identity, consults
only its canonical host/owner/repo store (and a guarded checkout-local legacy
store), and reports destination cache state and per-store freshness. It is a
read-only, no-network, one-hop lookup; `--list` enumerates bounded foreign
references without resolving them. Both modes cap provenance/reference rows at
200 (default 50) and disclose `truncated` plus the real `total_distinct`; the
cap is the pagination boundary (no offset/cursor). Destination state is a
bounded column projection, not the full item row.

### Relationships

| `rel` | From → To | Meaning |
| --- | --- | --- |
| `authored` | actor → item | Opened the issue/PR. |
| `commented` | actor → item | Commented at least once. **Collapsed**: one edge per actor×item regardless of comment count. Counts live in `comments`. |
| `reviewed` | actor → item | Reviewed at least once. Also collapsed. |
| `has_label` | item → label | |
| `touches` | item → file | A PR changed this path. The join key to a code graph. |
| `closes_keyword` | item → item | A closing keyword plus a same-repo reference in a **PR description** or a **retained commit message** (`commit <sha>` evidence) — the two surfaces GitHub actually honours (issue #67). The same words in an issue body, a comment, or a review body record a `mentions` edge instead, never a closure. Keyword-derived only — see the caveat below. |
| `mentions` | item → item | A same-repo reference in a title, body, comment, or review body — including a *closing* keyword in one of those non-PR surfaces, which records a mention and never a closure (issue #67). |
| `closes` | item → item | GitHub-reported closing link: a `closed` timeline event (closer is a PR or a known merge commit) or a PR's `closingIssuesReferences`. Never written by keyword regexes. |
| `cross_referenced` | item → item | Stored as carried on each item's timeline: source → owner. GitHub reports every reference on **both** items' timelines, so a linkage can appear in either direction (`related`/`path` are direction-agnostic). Foreign sources are repo-qualified (`owner/repo#N`). |
| `closed_by_commit` | item → commit | The item's `closed` timeline event carries this commit sha. |
| `merged_by` | item → actor | Who merged the PR. |
| `merged_commit` | item → commit | The PR's merge commit sha — joins the graph to `git log`. |
| `reverts` | item → commit, or item → item | A `This reverts commit <sha>` body line targets the commit; a title-only revert (`Revert "…"`) targets the item whose exact quoted title matches, when exactly one does. |
| `branch_ref` | item → item | v9: the PR's `head_ref` carries exactly one issue number that names one stored issue. Multi-token branches (`fix/12-34`) and ghosts name nothing. Keyword-derived (rebuilt on re-ingest). |
| `blocked_by` | item → item | v10: GitHub-reported `blockedBy` connection. `source='link'`. |
| `child_of` | item → item | v10: GitHub-reported sub-issue `parent`. `source='link'`. |
| `duplicate_of` | item → item | v10: GitHub-reported `duplicateOf`. `source='link'`. Text saying "duplicate of #N" produces `duplicate_keyword` instead — never this relation. |
| `linked_pr` | item → item | v10: the issue's open linked PRs from GitHub's `closedByPullRequestsReferences` (`includeClosedPrs: false`). `source='link'`. |
| `duplicate_keyword` | item → item | v10: "duplicate of #N" text in a title, body, comment, or review body. Keyword-derived only; foreign references dropped. |

`closes_keyword` and `mentions` are mutually exclusive within a single text
payload — a title, body, one comment, or one review body: a number that is closed by
keyword in a payload is not also emitted as a mention from that payload.
Across payloads one pair can carry both.

Node types are only ever `actor`, `item`, `label`, `file`, `commit`. Never
`issue`, `pr`, `comment`, or `review` — an issue and a PR are both `item`,
distinguished by `items.kind`. A commit endpoint's id is the sha.

### What `closes_keyword` and `closes` do and do not mean

`closes_keyword` (source='keyword') is derived from **closing keywords
in a PR's description and in retained commit messages** (issue #67
narrowed the surface: GitHub honours a closing keyword only there) —
`close`/`closes`/`closed`, `fix`/`fixes`/`fixed`,
`resolve`/`resolves`/`resolved` — followed by `#N`, `owner/repo#N`, or a
same-repo GitHub URL. The same words in an issue body, a comment, or a
review body record `mentions` instead. It means *a keyword said so*;
nothing more is claimed. Every `source='keyword'` relation's derivation
is bounded (reference digits are capped, so an oversized token matches
nothing rather than wedging `int()`) and is offline-derivable:
migration v12 re-derives them all from the stored payloads.

`closes` (source='timeline' or 'closing_ref') is what **GitHub reported**:
`closed` timeline events — including auto-close from merge-commit messages,
which lands as a closed event with a commit closer — and a PR's
`closingIssuesReferences`. Keyword regexes never write it. A commit closer
always yields a `closed_by_commit` edge; it yields `closes` only when the
closer itself is a PR, or the sha resolves to a stored PR's merge commit — a
direct-push closer that matches no stored PR leaves `closed_by_commit` alone.
Edges mirror the timeline events as reported, so after reopen/re-close cycles
**multiple closers coexist**; evidence timestamps order them, and
`items.state` is authoritative for current open/closed. `cross_referenced` is
likewise stored as carried: GitHub reports every reference on both items'
timelines, so the same linkage can appear in both directions.

What remains absent is anything beyond GitHub's own reports — no edge claims
a link GitHub did not report, with one deliberate exception: a title-only
revert (`Revert "…"`) links `item → item` by exact quoted-title match
against stored items, `source='keyword'` — a locally-derived lookup, not a
GitHub report. Cross-repo keyword references are dropped entirely rather
than attached to a same-numbered local item; foreign
`closingIssuesReferences` entries are discarded outright — never stored,
never repo-qualified — unlike timeline cross-references from other repos,
which are kept as repo-qualified ids (`owner/repo#N`) that never attach to a
same-numbered local item. A two-segment `word/word #N` after a space is
dropped **even when it might be a same-repo path** (`src/app #5`): the shape
is textually indistinguishable from a foreign slug, and never fabricating an
edge is the conservative direction (AC18 only requires the foreign shape to
be dropped; this is that rule applied to the whole shape).

Two boundaries:

- **REST syncs see no timeline.** `--source rest` captures no timeline events
  and no closing references — both ride the GraphQL page query only — so a
  REST-only sync writes no `closes`/`cross_referenced` edges (keyword edges
  still derive from text). A degraded re-ingest preserves GitHub-reported
  facts. The ordinary delete-owned pass excludes `timeline`, `closing_ref`
  and `link` on every re-ingest, including `--force`. A complete, well-formed
  connection refresh can retract its own stale `link` rows. An incomplete
  connection can only add evidence. Timeline and closing-reference facts
  survive re-ingest and refresh by upsert. Recovery for a
  genuinely stale row is manual SQL against the database file (e.g. the
  `sqlite3` CLI); the `sql` **subcommand** is read-only by design and is
  never a write path.
- **Timeline retention is bounded.** The page query carries
  `timelineItems(first: 50, CLOSED_EVENT, CROSS_REFERENCED_EVENT, REOPENED_EVENT)` (the itemTypes list is capability-degraded per host) and a
  continuation drains up to 500 events per item; beyond 500 the retained set
  is the contiguous **newest** 500 and sync logs a `fetch_log` note
  (`timeline truncated: retained newest 500 events`) — `fetch_log` is the
  durable, queryable truncation record. `closingIssuesReferences(first:
  100)` notes truncation the same way.

## actors

| Column | Type | Notes |
| --- | --- | --- |
| `login` | TEXT | Primary key. |
| `html_url` | TEXT | |
| `is_bot` | INTEGER | v12. `1` when the actor is a bot: a login ending in `[bot]`, a REST payload `type: "Bot"`, a GraphQL `__typename: "Bot"`, or a login listed in the `ZAXBYGRAPH_BOT_LOGINS` environment variable (comma-separated, **exact literal match** — no patterns, no case folding; applied at sync time only, never by the v12 backfill). **Never downgrades**: a later payload carrying no bot signal keeps the stored `1`, and `doctor --consolidate` takes `MAX` so adoption cannot un-mark a known bot. |

## releases

| Column | Type | Notes |
| --- | --- | --- |
| `id` | INTEGER | Primary key. |
| `repo` | TEXT | |
| `tag_name` | TEXT | `UNIQUE (repo, tag_name)`. |
| `name` | TEXT | |
| `body` | TEXT | Release notes. |
| `draft` | INTEGER | `0`/`1`. |
| `prerelease` | INTEGER | `0`/`1`. |
| `author` | TEXT | |
| `created_at` | TEXT | |
| `published_at` | TEXT | |
| `html_url` | TEXT | |
| `raw_json` | TEXT | |

Releases are not graph nodes in v0.1 — they are a table only.

## Migrations 9 and 10

v9 (issue #26) adds `item_path_refs` and `item_signatures` and backfills both
from the stored `raw_json` text of items, comments and reviews. v10 (issue
#27) adds `item_events` and `pr_commits`; no backfill is possible (reopen
events and commit messages were never fetched before v10), so migrated stores
start with both empty and fill as items refresh.

## Migration 11

v11 (issue #48) adds one nullable `sync_state.fetch_source` column — the
fetch source this store's profile deliberately uses. No backfill is
possible (the requested source was never recorded before this slot), so a
migrated store's column is `NULL`, which every reader treats as the
documented graphql default. Fresh stores get the column at the same
last position; the migration is a guarded `ALTER TABLE ... ADD COLUMN`.

## Migration 12

v12 (issues #65, #66, #67) is the largest single-slot migration:

- **columns** — `items.branch_token`, `actors.is_bot` (both `ALTER`
  guarded, so a fresh store and a migrated one converge on the same
  column order), `sync_state.listing_floor`/
  `listing_floor_active`, and the new `sync_pending` table (also
  declared in `schema.sql`, so a fresh store is born with it);
- **`actors.is_bot` backfill** — every stored payload (items,
  comments, reviews, releases `raw_json`) is re-read for the payload bot
  signals: the `[bot]` suffix on the login, and `type: "Bot"` on the
  payload's user — REST carries that key natively, GraphQL's
  `__typename: "Bot"` is mapped into it at ingest. The configured list
  is deliberately NOT read
  here: `ZAXBYGRAPH_BOT_LOGINS` is not reconstructible from stored JSON,
  so its entries are applied at sync time only (an exact, literal match —
  no case folding) and a login added to it later needs a re-sync of an
  item authored by it;
- **`items.branch_token` backfill** — from each stored PR's
  `head_ref` under the exactly-one-token rule;
- **keyword-edge re-derivation** — every `source='keyword'`
  relation is recomputed from the stored payloads under the issue
  #67 rules: closing keywords only from PR descriptions and
  retained commit messages (`pr_commits.messages`, both revert
  shapes included), the noise shapes (code spans, fenced blocks,
  diff hunks, quotes, `comment #id`, spaced foreign-repo
  references) emitting nothing, reference digits capped, and
  `branch_ref` re-derived from the head_ref column. The
  **malformed-row policy**: a row whose `raw_json` cannot be parsed
  (or carries no identity key) derives from its structured
  columns, and a row with nothing derivable **keeps** its prior
  keyword edges — a parse failure never discards evidence.
  Timeline, `closing_ref` and `link` edges are untouched.

## Listing completeness, the pass cap and the recovery floor (issue #65)

GitHub's issues listing is served `sort=updated&direction=asc` by
fixed page offsets over a **mutable** order: an already-delivered
item that is updated (it moves to the tail) or deleted shifts every
later item up one, so the next page's window silently skips a live
item at the boundary. No per-boundary probe closes that class — a
keyset cursor does not terminate when more than a page shares one
timestamp, and intra-pass re-delivery detection cannot see a
deletion. The mechanism that does close it:

- **every run that drains the listing walks its window at least twice**
  (a targeted `--numbers` refresh never drains it — it fetches exactly the
  numbers named). After a pass
  completes, the loop runs again unless the pass delivered *exactly*
  the same set of item numbers as its predecessor (set equality, not
  subset membership — a subset rule stops on a pass that lost an item
  the store still lacks).
- **each full page is re-read once** for boundary verification: the
  page just served is the offset the next page is measured from, so
  it is requested again and its number set compared. A mismatch ends
  the pass early (`ListingShiftedError`) and the next pass
  re-walks. A short page ends the walk and is never re-read.
- **a churn that never quiesces fails the run honestly.** The cap
  is 4 passes; reaching it with unequal sets raises
  `listing_not_quiescent`, persists the recovery floor
  (`listing_floor`/`listing_floor_active`), keeps
  `full_sync_pending`, and suppresses the clean finish — so, when the
  cap trips, the run never claims coverage it did not achieve.
- **a transport failure while streaming the listing pins the same floor
  (issue #107).** Rows delivered before the failure are durable, but the
  remainder of the window is unknown. The run records its error and retains
  the run-start floor (or an earlier active floor), so `status` continues to
  report incomplete and `export-corpus --require-complete` refuses the
  corpus. An exact-number `sync --numbers` refresh may update the requested
  item, but it cannot clear this obligation or its error because it never
  re-drains the listing. Only a clean ordinary listing clears the floor and
  returns the corpus to complete. This applies to an MCP stale-read refresh
  too: its background wrapper still isolates an injected failure that made no
  sync writes, but it must retain the floor and error from a real ordinary
  listing failure rather than restore a false-complete snapshot.
- **a listing row that cannot be parsed pins the same floor (issue #88).**
  A row the sync cannot ingest — a non-dict element, a missing or
  non-integer `number`, a missing or invalid `id` — is skipped AND
  recorded, pins the recovery floor at the row's own `updated_at` (else the
  run's starting floor — the watermark the run started from, or from the
  beginning on a full or forced run — when the row has no usable stamp; an
  earlier active floor is never replaced by a later one), and keeps
  `last_error` set as
  `malformed_listing_row: …`. It is never counted as ingested and never
  bundled into the JSONL sidecar, and the run answers incomplete. The floor
  clears only on a clean, SKIP-FREE finish; a targeted `sync --numbers` run
  can never clear it or its `last_error`. A malformed row with a parseable
  number still counts as a delivered row for the deletion oracle's absence
  derivation, and a run that saw any malformed row derives no NEW deletion
  candidates (absence needs complete listing evidence). On a pre-v12 store
  the floor cannot be persisted, so the run aborts after recording rather
  than letting the advancing watermark seal the skip.
- **when `full_sync_pending` is clear, the next ordinary listing re-drains
  from the earlier of the floor and watermark**, and a clean, skip-free finish
  clears the floor. When `full_sync_pending` is set, the listing starts from
  the beginning regardless of the floor, including for debt left by incremental
  work. A `NULL` floor with `listing_floor_active = 1` means a full run.
  A `NULL` watermark is never raised to a non-`NULL` floor. A full run
  already covers that window, which keeps `--force` a from-scratch read.
- **a per-item skip is retried from `sync_pending`, never from the
  watermark**: a torn row is skipped (never stored as a mixture),
  and a later healthy item's watermark advance cannot seal it,
  because the durable pending set is refreshed first on every
  following run.

**Disclosed residual (a condition of this completeness claim).**
The guarantee is *coverage of the window this run walked*,
established by the re-walk, and it is bounded by the pass cap: a
listing that keeps shifting for four consecutive passes fails
rather than guessing. What no bounded-pass rule can close is the
**double-churn residual** — the same live item skipped by boundary
churn in two consecutive passes in a row, which then terminate
equal. The store never *loses* an item it already holds (every
pass's deliveries accumulate), but such an item can be absent from
a run that reports complete until a later run re-lists it. The
cost of the guarantee is one extra full listing walk per sync;
children fetches, not listing pages, dominate a full sync.

## revisions

v8. Evidence history: the pre-image of every displaced text version — item
title, item body, comment body, review body — written inside the same
transaction that replaces it (issue #25).

| Column | Type | Notes |
| --- | --- | --- |
| `id` | INTEGER | Primary key; the sequence order for the item's history. Assigned at insert, never updated. |
| `repo` | TEXT | Owning item's repo. |
| `number` | INTEGER | Owning item's number. |
| `entity` | TEXT | `item_title`, `item_body`, `comment`, or `review`. |
| `entity_id` | INTEGER | GitHub id for `comment`/`review` entities; `NULL` for item entities. |
| `kind` | TEXT | `issue_comment` / `review_comment` for comments; `NULL` otherwise. |
| `origin` | TEXT | `edit` (displaced by a newer payload) or `deleted` (vanished from a fetch whose section's `children_complete` flag was exactly `True`). |
| `content` | TEXT | Exactly the displaced stored value — a pre-image, so a first ingest writes nothing and an unchanged re-ingest writes nothing (growth tracks real edit volume). `NULL` is legal: the text was absent before this version began. |
| `valid_from` | TEXT | GitHub time this version became current: `updated_at` else `created_at` (items, comments); `submitted_at` else the owning item's `created_at` when `NULL` (reviews). Never the sync wall clock. |
| `valid_to` | TEXT | GitHub time it was displaced: the incoming item's `updated_at`, except comment edits prefer the comment's own incoming `updated_at`. Payload bounds must parse as timezone-aware instants; malformed or naive `valid_from` or payload end skips the revision. An end at or after `valid_from` is stored verbatim. If the payload end lags `valid_from`, the ingest observation time is used when it parses as an aware instant at or after the start; otherwise the window collapses to `valid_from`. Thus a window never ends before it begins, even when GitHub's payload timestamp lags the observation.

Write rules:

- **Append-only at ingest.** Nothing in the sync path updates or deletes a
  revision — not child replacement, not the deletion oracle, not migrations.
  `doctor --consolidate` is the one sanctioned rewrite, scoped per item
  (issue #40): a covered item (the adopted candidate has revision rows for
  it) whose candidate rows are payload-identical to the stored rows is left
  untouched; a covered item with different rows is replaced with fresh ids,
  ordered so the item's sequence survives; an item the candidate never
  observed keeps its stored history (a pre-v8 candidate's empty revisions
  table is a schema artifact, not an observation — deleting unobserved
  history would destroy evidence that cannot be re-derived). "Covered"
  means the candidate holds revision ROWS for the number, whether or not
  it carries the item itself. The same preservation rule covers every OTHER
  repo-keyed table the adopted candidate's version never had (issue #56): a
  pre-v10 candidate's `item_events`, `pr_commits` and `issue_field_values`
  are recreated by the migration — EMPTY for item_events and pr_commits (v10 has no backfill), and BACKFILLED from the candidate's own payload for assignees and issue_field_values (v6->v7) and item_path_refs/item_signatures (v8->v9) — so replace-the-slug would delete
  the store's rows and copy zero back — a truncated image. The adoption
  records the candidate's own table set before migrating and preserves the
  store's rows for any table outside it, naming them in the report's
  `tables_preserved`. "Outside its own table set" is a schema fact, not an
  emptiness one: a BACKFILLED table is IN the candidate's post-migration
  table set even though the candidate's version never had it, so its
  backfilled rows are the candidate's own observation and they REPLACE the
  store's (a genuine v1 candidate's six `item_path_refs` rows land in the
  store). Only a table the migration recreates EMPTY is preserved. Two
  recorded consequences of that scoping:
  within-item depth loss (a shallower candidate for a covered number still
  replaces its deeper history, because the candidate's rows are a real
  observation), and preserved rows can outlive their item rows when the
  candidate lacked the item — the adoption replaces the slug's `items`
  rows wholesale, so a preserved number's `items` row may be gone while
  its revision history survives: `item --history` reports not found until
  a re-sync restores the item, `status` counts the rows, and
  `export-corpus --include revisions` emits them (review PRR-012).
- **No content key.** A row exists only when the stored value and the
  incoming value differ (exact, NULL-aware). An edit reverted A→B→A therefore
  yields two rows and can never wedge a sync. A displacement whose
  GitHub-time window cannot be established (both bounding stamps NULL on
  the payload and stored row) is not recorded rather than written with an
  unusable window.
- **Tombstones are complete-fetch facts.** An `origin='deleted'` row means
  the entity was present in the stored children and absent from a fetch the
  source flagged complete for that section. A degraded fetch (flag missing,
  `False`, or otherwise not exactly `True`) writes no `deleted` rows —
  `edit` pre-images are still written whenever content changed. Boundary:
  a degraded fetch still replaces children, so an absence first seen
  degraded destroys the stored row and a later complete fetch has nothing
  to tombstone — that evidence gap is a deliberate property of the shipped
  replace-on-ingest contract, not a bug.
- **Backfill: none.** Text displaced before v8 was never stored, so a
  migrated database starts with an empty `revisions` table. `status`
  coverage reports `revision_rows`/`revision_bytes` as `NULL` on pre-v8
  stores and honest zeros on an empty v8 store; `item --history` /
  `--as-of` degrade with an explicit note rather than fabricating history.
- **State at T.** Item reads undo later dated closures and merges. A merge
  after T also clears the displayed merge actor and commit. The answer's
  `as_of_basis` names current-only fields and explains why a reopening that
  erased the earlier closure cannot be reconstructed from the dates.
- **Filtered history.** With `--no-bots`, an edited child must match a
  retained live comment (kind and GitHub ID) or review (ID). A live row
  whose author is null is retained. Missing live children contribute no
  text. `deleted_histories_omitted` counts their distinct identities across
  history, or only those with a matching window at T. This is independent
  of `bots_omitted`, which counts filtered live rows.


## item_path_refs

v9 (issue #26). Raw path strings mentioned in item text — Python frames
(`File "<path>", line N`), `path:L:C` tokens, same-repo `blob/<ref>/<path>`
URLs, and backticked `seg/seg.ext` segments. Item-scoped children: replaced
on every re-ingest.

| Column | Type | Notes |
| --- | --- | --- |
| `origin` | TEXT | `'body'`, `'issue_comment:<id>'`, `'review_comment:<id>'`, or `'review:<id>'`. |
| `path` | TEXT | The raw string, deliberately UNRESOLVED — resolution against the stored file vocabulary happens at read time (issue #29), never at ingest, so rows stay independent of sync order. |
| `backticked` | INTEGER | 1 when the path appeared inside backticks. |

## item_signatures

v9 (issue #26). Error signatures from fenced blocks: the exception name, the
exception line with run-varying constants masked (`0x…` → `<hex>`, digit runs
→ `<n>`), and the nearest frame function when the block carries Python
frames. Item-scoped, replaced on re-ingest.

## item_events

v10 (issue #27). GitHub-reported timeline events stored as rows (currently
`reopened`); events never become edges. Replaced only when the timeline
section was fetched **complete** — a degraded re-ingest (REST source, 404,
capability-dropped field, truncation cap) leaves stored rows untouched, and a
plain-REST sync answers no timeline at all (presence `None`), which touches
nothing.

## pr_commits

v10 (issue #27). A PR's commit messages (`sha`, headline+body composed).
Replaced only when the commits section was fetched complete. The derived
`closes_keyword` edges (a commit message saying `fixes #N`, evidence
`commit <sha> closing keyword`) re-derive from these RETAINED rows on every
ingest, so a REST or overflowed re-ingest never retracts them.

`meta` may also hold commit-bound JSONL sidecar tokens. Keys beginning with
`sidecar_` embed the resolved sidecar directory path and stay local to the
store: corpus exports and published snapshots omit them. If
`events.jsonl.recovery` exists, settlement and replay refuse the sidecar until
an operator repairs the recording and deletes that marker file. Sidecar appends
are flushed but not `fsync`ed: the recording survives a process exit but not an
OS power loss, and the SQLite database is the authoritative record.

## sync_state

One row per repo. What `zaxbygraph status` reads.

| Column | Type | Notes |
| --- | --- | --- |
| `repo` | TEXT | Primary key. |
| `issues_since` | TEXT | The watermark. Passed back to GitHub verbatim. |
| `last_full_sync_at` | TEXT | |
| `last_incr_sync_at` | TEXT | |
| `last_error` | TEXT | Last failure message, or `NULL`. Non-null means the last sync did not fully discharge its obligations — it stopped early, or a pending retry it attempted failed — and re-running `sync` retries the work. When `full_sync_pending = 1`, the next ordinary listing starts at the beginning, including for debt from incremental work. Otherwise, an active listing floor re-drains from the earlier of that floor and `issues_since`. |
| `item_count` | INTEGER | |
| `comment_count` | INTEGER | |
| `edge_count` | INTEGER | |
| `include_patches` | INTEGER | `1` if patches were stored, so a later run can tell a genuine no-patch state from a not-yet-backfilled one. |
| `fetch_source` | TEXT | v11. The fetch source this store's profile deliberately uses — `graphql` or `rest` — stamped at listing-sync start whenever a run EXPLICITLY stated a source (`--source`, or the `--max-age` refresh honoring the stored value); a run that did not state one (a plain `sync`, a targeted `--numbers` run without `--source`, the MCP surface) never rewrites the stamp, so a store deliberately kept on `--source rest` stays rest until the operator says otherwise. `NULL` on pre-v11 stores or where never recorded, which every reader treats as the documented graphql default. The `--max-age` refresh re-reads it under the sync lock and re-stamps the concrete value it honored; a mid-run GraphQL→REST degradation is a transient fact of one run and never rewrites the stamp. Consolidation adopts a post-v11 candidate's value with its sync_state row; a pre-v11 candidate leaves the column NULL. |
| `full_sync_pending` | INTEGER | `1` while a full sync has been started but not completed by any clean run, AND whenever any open obligation exists — a `sync_pending` row (torn or deletion, including a torn debt from an incremental run) or a malformed listing row: the sync skipped a listing row it could not parse (issue #88); also set by a targeted `sync --numbers` run against a store that has never completed a full sync, so a numbers-only corpus reads incomplete. `status` derives `complete` only when `full_sync_pending = 0`, `last_error IS NULL`, **and** `listing_floor_active = 0` (when that v12 column exists) per repo. When `full_sync_pending` is `1`, the next ordinary listing starts at the beginning, including when the obligation came from incremental work. |
| `rate_limit_remaining` | INTEGER | `0` when the last clean run observed its budget at the floor (it slept a window through, or proceeded with the floor already reached); `NULL` when the run saw no rate limit. The reset instant is in `rate_limit_reset_at`. |
| `rate_limit_reset_at` | TEXT | When that window resets (verbatim from the source); `NULL` when the run saw no rate limit. |
| `listing_floor` | TEXT | v12. The window an ordinary listing must re-drain: it is activated atomically **before** its iterator can commit an item, then remains after any ordinary-run failure or crash (including transport, child-fetch, non-quiescence, or malformed-listing faults). When `full_sync_pending` is `0`, the next ordinary listing uses the earlier of this and `issues_since`. When `full_sync_pending` is `1`, it starts from the beginning regardless of this floor. This run-start floor deliberately takes precedence over a later malformed-row timestamp, so recovery may replay a broader window. `NULL` **with** `listing_floor_active = 1` is a full run's floor — re-drain from the beginning, which subsumes any timestamp. While active, the store is incomplete even if `last_error` has not yet been recorded; strict export and snapshot publishing refuse it. Cleared only by the next clean, SKIP-FREE **non-targeted** finish (`sync --numbers` never re-drains the listing, so it never clears the floor). The floor tracks LISTING completeness (quiescence plus parseable rows), so an item-level `sync_pending` obligation that outlives the same finish is retried through its own seam and does not keep the floor standing — and folded by `doctor --consolidate` (earliest of the store's and the candidate's). |
| `listing_floor_active` | INTEGER | v12. `1` from the start of every ordinary non-targeted sync until its clean, SKIP-FREE finish; it therefore remains `1` after any ordinary-run failure or crash (including transport, child-fetch, non-quiescence, or malformed-listing faults). When `full_sync_pending` is `0`, the next non-targeted run starts at the earlier of the active floor and `issues_since`. When `full_sync_pending` is `1`, it starts from the beginning regardless of the floor. A targeted refresh never moves the watermark, never clears the floor, and cannot clear `last_error` while the floor is active. A `NULL` watermark is never narrowed by the floor because from-the-beginning already covers its window, so `--force` still re-reads everything. |
| `full_sync_attempt` | TEXT | v16 (issue #229). The attempt id whose per-item skip memory `sync_attempt_items` carries. Rotated to a fresh id on a fresh full-sync start and on `--force`; a resumed full sync KEEPS it (generating one if absent) so its skip memory keeps its identity. Cleared only by a clean, obligation-free finish. `NULL` on a pre-v16 store or before the first full sync; a run with no attempt writes no skip rows and never skips. |

The three counts are recomputed when a sync run finishes (and by
`doctor --consolidate` and the schema migrations), not per ingested item:
values are exact after every completed run, and may lag inside a run or
after an interrupted one until the next such refresh. Two visible
consequences: the stderr identity line's `items=N` reads the stored
`item_count` while `where`'s `items` payload is a live `COUNT(*)`, so the
two can disagree after an interrupted run; and `status`'s `repos[]` counts
can disagree with its live `counts[]` for the same reason.

### Schema versions and migrations

`PRAGMA user_version` is the authoritative schema state (currently `16`). The
`meta.schema_version` row is informational only. `init_schema` (which runs
the migration chain) executes only on a WRITABLE open: a `sync`, an
MCP-triggered sync, or `doctor --consolidate` (adoption migrates its temp
copy first). Read commands open the database read-only and never migrate,
so healing of an old cache happens on the next writable open, not on
reads. `init_schema` then:

- refuses loudly when `user_version` is newer than the build (a database from
  a future zaxbygraph),
- creates missing objects at the current shape (idempotent `IF NOT EXISTS`),
- applies each pending migration in its own transaction that ends by stamping
  `user_version` — an interrupted migration rolls back whole and re-runs.

After the migration chain, writable initialization ensures
`idx_edges_item_relation_cover` for item-to-item relation lookups and
`idx_pr_files_repo_path_cover` for distinct path reads. This ordering keeps
the covering indexes available on the first write after a table rebuild.
Snapshot pull runs writable initialization on the staged database before
replacing the local store. Existing stores missing the indexes acquire them
on their next successful writable initialization. The initial build can take
longer than the five-second busy timeout used by competing writers.

The ordinary MCP read opener optionally applies a connection-local
`main.mmap_size` limit and `main.cache_size` setting. See the README for
their environment variables. Read commands continue to use a read-only
database connection and close it when the operation ends.

Migration 3→4 adds `sync_state.rate_limit_remaining` / `rate_limit_reset_at`
(issue #5: the sync layer sleeps out an exhausted core rate limit until the
reported reset and reports the window instead of aborting).

Migration 4→5 rebuilds `edges` for timeline provenance (issue #6): a
`source TEXT NOT NULL` column after `evidence`, the unique key widened to
`(repo, src_type, src_id, rel, dst_type, dst_id, source)` — the same pair
reported by two provenance streams is two facts (amended by v6 for
`rel='closes'`, below) — keyword `closes` rows
renamed to `closes_keyword`, and a mechanism-honest backfill (legacy `closes`
→ `closes_keyword` + 'keyword', legacy `mentions` → 'keyword', everything
else → 'payload'). Ids and row counts are preserved and the migration is
idempotent; older builds refuse a v5 database.

Migration 5→6 collapses duplicate `closes` pairs and installs
`ux_edges_closes_pair` (issue #19): since #6 shipped, a PR that closed an
issue was stored once per provenance stream — `closing_ref` from the PR's
`closingIssuesReferences` and `timeline` from the closed event — so joins
and `what-closed` double-counted the pair. The migration keeps the
`closing_ref` row (the structured declaration) with both evidence strings
merged and deletes the other; existing caches heal on the next writable
open (sync / `doctor --consolidate` / MCP sync — reads never migrate). The
index then makes the invariant physical; see the `edges` section above.

Migration 1→2 adds `sync_state.full_sync_pending` and folds repo slugs to
lowercase across every repo-keyed table, merging case-split duplicates
(freshest row per folded key; `sync_state` timestamps take MAX; distinct-id
`(repo, number)` collisions keep the freshest item and delete the losers'
number-scoped rows under their own casing). For a legacy row whose
`last_full_sync_at` is NULL the migration sets `full_sync_pending = 1`: a
complete-but-unprovable corpus reports `complete: false` until the next clean
run drains the listing and stamps the timestamp — truthful because each item
commits with its own watermark bump, so a clean run from the watermark has
covered everything at or below it. The `sync_state` merge is driven by the
live column list (not a hardcoded snapshot), so a folded store keeps every
column its schema carries — including the v4 rate-limit columns and the v11
`fetch_source`. `doctor --consolidate` applies the same fold to its migrated
temp copy for EVERY candidate version (a v11 candidate never migrates, so
without the explicit fold its dual-cased rows would still collide the
adoption copy): crash-damaged candidates are copied with their un-checkpointed
`-wal` frames included (the original is never opened by SQLite), the
collision cleanup and the `closes` survivor/evidence rules run before the
row copy, and a case-split candidate is adopted with one row per folded key
instead of aborting on a raw UNIQUE error.

Before any store write, the adoption validates everything it reads from the
candidate it reaches (the freshest complete one, under `--consolidate`) in
one structural preflight (issue #56): every copied table exists (including
`actors` with the `login`/`html_url` columns its wholesale copy names), the
`sync_state` columns the fold and the adoption read exist, the NOT NULL flag
columns hold only integers (NULL, TEXT and other storage classes are
fabricated states), and the TEXT columns hold only text or NULL (a
divergent storage class would raise an uncaught TypeError at the fold's
aggregation or at the scan's winner ranking). The storage-class rule is
schema-wide: every column the current schema declares TEXT, in every table
the adoption reads, must hold text or NULL — SQLite's dynamic typing stores
anything a divergent schema allows, and the adoption copies the value
verbatim, so a BLOB `comments.body` would be adopted as a fabricated value.
The migration's own Python reads (`comments.body`, `reviews.body`,
`items.head_ref` in the v8→v9 text backfill) are checked on the RAW
candidate before `init_schema` runs, because that migration aborts with an
uncaught `TypeError` before any post-migration preflight can. A candidate
failing the preflight is refused as an unreadable candidate — recorded on
its scan entry with the reason, the scan continues, the store is untouched
— so a divergent schema can never be adopted as a truncated image and can
never abort the command with an uncaught `IndexError`/`OperationalError`/
`TypeError`. The same fail-closed rule guards the migration-time fold for
case-split groups: a fabricated flag value or a divergent storage class in
a case-split `sync_state` refuses the store instead of advancing it, and
every attempt of the candidate copy starts from a clean copy directory, so
a sidecar an earlier attempt wrote can never revert committed frames on
recovery. (A single-cased store never reaches the fold's group body; its
fabricated flag value is preserved by the migration and refused later, if
that store is ever a consolidation candidate, by the preflight's
storage-class check.) A candidate that cannot be inspected at all is
likewise reported (`unreadable: true` with a reason) rather than silently
dropped — "no candidates" and "one unreadable candidate" never look the
same in the report. Every candidate is inspected (its `sync_state` is read to
rank it), but only the adoption winner gets the full schema preflight; a
divergent candidate that is not the winner is not schema-probed — it is
simply not adopted. A refused winner leaves nothing adopted and the next
candidate is not tried.

`complete` for a migrated legacy row means "no unresolved full sync since the
last recorded one": v1 recorded nothing when a run crashed outside its caught
exception types, so a database whose last full sync completed and whose later
`--force` refresh crashed pre-upgrade migrates to `complete: true` even though
that refresh never finished. The state is self-healing — the next clean sync
drains the listing from the watermark and everything at or below it is
covered — and `sync --force` re-establishes ground truth. v1 data cannot
distinguish this shape from ordinary incrementals, so the migration keeps the
recorded timestamp rather than forcing a full resync of healthy databases.

Two operational notes: `sync` is the one command that can open a legacy
database writable and perform the one-time migration write in place. Read
commands open the file `mode=ro` and never migrate, and plain `doctor`
never writes a legacy file either — it reads legacy databases through
migrated temp copies, and `doctor --consolidate` migrates the destination
store it adopts into (creating it if needed, whether that store is new or a
pre-existing v2 store), never the source. A v2 database therefore keeps the
old FTS tokenizer until its next in-place `sync` (`search` reports
`index_stale: true` meanwhile). The forward-only version check runs in
`init_schema`: older builds refuse a v3 database on those write paths, while
their read commands (which never call `init_schema`) still open a v3 file —
the FTS queries simply run against porter stemming they may not expect.

`doctor` also emits read-only SQLite recovery diagnostics: the current
library version at `data.sqlite.library_version`, the observed `journal_mode`
for each inspected candidate, and a WAL-reset advisory with the upstream source
and fixed-release matrix. These fields are operational evidence, not a damage
verdict: a database does not record which SQLite library wrote it, and a vendor
may backport a fix without changing the reported version.

Migration 2→3 rebuilds both FTS tables in place with the porter tokenizer:
the six sync triggers and both virtual tables are dropped and recreated with
`tokenize = 'porter unicode61'`, then `INSERT INTO <fts>(<fts>)
VALUES('rebuild')` repopulates each index from its content table — no resync
of `items`/`comments` happens. The migration runs per-statement (never
`executescript`, which would commit the migration transaction) inside its
own `BEGIN IMMEDIATE`, so an interrupted rebuild rolls back whole and
re-runs. Stemming is why this matters: `reconnect` matches
`reconnection`/`reconnecting` only after the rebuild.

Migration 12→13 adds the tracked change-notification feed (issue #110). It
creates `change_repos`, which stores one epoch, head, and retention anchor per
repository, and `change_events`, which stores compact invalidations keyed by
repository and sequence. Existing repositories receive a fresh epoch and a
genesis head/horizon anchor; the migration does not fabricate historical
events. The migration is transactional and idempotent, and a reset rotates
the affected repository's epoch while pruning its journal.

Migration 13→14 adds `inventory_epoch`, a store-wide singleton with `id = 1`
and a non-null 16-byte BLOB `token`. The token is an equality-only observation
identity, not a counter or timestamp. Insert, update, and delete triggers on
`actors`, `items`, `labels`, `assignees`, `comments`, `reviews`, `pr_files`,
and `edges` replace the token in the same transaction as each write. Rollback
restores the previous token. FTS indexes derive from these source rows; sync
freshness metadata is outside the inventory identity. A re-ingest can change
the token even if the resulting inventory is unchanged.

Migration 14→15 adds `pr_files.previous_path`. Existing rows start with
`NULL`. A subsequent sync can populate a path from GitHub REST. GraphQL
reports rename destinations and uses a targeted PR-file lookup for missing
origins. A degraded refresh retains prior rename evidence; a complete file
inventory can prove that a row disappeared. `previous_path_retained`
distinguishes retained from newly confirmed origins on each file. A retained
value remains available as evidence and cannot extend a current rename chain.
Current and retained rename lookups use the partial `idx_pr_files_renames`
index when present. A store without it uses SQLite's unhinted plan, which can
visit ordinary file rows.
Both columns participate in the change feed’s `files` facet. `path` and the primary key stay
unchanged. `previous_path` records a fact from a particular PR and does not
create inferred `edges` rows.

The v13 feed tables are deliberately omitted from snapshots and exports: an
adopted copy reinitializes its feed identity rather than presenting imported
events as locally tracked history. Their columns are:

`change_repos` — one row per repository:

| Column | Type | Notes |
| --- | --- | --- |
| `repo` | TEXT | Lowercase `OWNER/REPO`; primary key. |
| `epoch` | TEXT | Opaque repository-feed generation identifier. |
| `head_seq` | INTEGER | Latest committed event sequence for this epoch. |
| `head_digest` | TEXT | Chain digest at `head_seq`. |
| `horizon_seq` | INTEGER | Last pruned/deleted sequence; retained events begin at `horizon_seq + 1`. |
| `horizon_digest` | TEXT | Chain digest at the last pruned sequence (`horizon_seq`). |
| `comparison_digest` | BLOB | Internal comparison fingerprint; may be `NULL`. |

`change_events` — one row per committed feed event:

| Column | Type | Notes |
| --- | --- | --- |
| `repo` | TEXT | Lowercase repository slug; part of the primary key. |
| `sequence` | INTEGER | Monotonic sequence within the repository epoch; part of the primary key. |
| `batch_id` | TEXT | Transaction-batch identifier. |
| `batch_complete` | INTEGER | `0` for events before the batch-closing event; `1` only on the event that closes the batch. |
| `observed_at` | TEXT | UTC observation timestamp. |
| `number` | INTEGER | Affected issue/PR number. |
| `kind` | TEXT | Item kind, or `NULL` when unavailable. |
| `open_before` | INTEGER | Whether the item was open before the mutation (`0`/`1`). |
| `open_after` | INTEGER | Whether the item was open after the mutation (`0`/`1`). |
| `facets` | TEXT | Bounded JSON list of affected evidence facets. |
| `invalidation` | INTEGER | Whether the event invalidates the item’s cached evidence (`0`/`1`). |
| `chain_digest` | TEXT | Digest chaining this event into the repository feed. |

### Identity and the watermark

Two rules that queries and any future ingest code must respect:

- `items.id` comes from the **issues-list** payload. Merging the `/pulls/{n}`
  payload must not overwrite `id` or `updated_at`, because the list row's
  `updated_at` is what the watermark is built from.
- `issues_since` is a list row's `updated_at` passed back to GitHub **verbatim
  and inclusive**. Nothing is subtracted from it. This re-fetches the boundary
  item on the next run, which is harmless because ingest is idempotent — and it
  is the reason no update can fall into a one-second gap.

In a listing sync, each ingested item and its own watermark update commit
together in one `BEGIN IMMEDIATE` transaction. A later item can advance the
watermark past a skipped item. The next ordinary sync retries numbers recorded
in `sync_pending`. Targeted `sync --numbers` never advances the watermark.

If `full_sync_pending` is set, the next ordinary listing starts from the
beginning, even for debt from incremental work. Otherwise, an active listing
floor makes the listing start at the earlier of the floor and watermark.

## sync_pending

One row per number a run could **not** resolve (v12, issue #65/#66):
the durable retry set, keyed `(repo, number, reason)`.

| Column | Type | Notes |
| --- | --- | --- |
| `repo` | TEXT | Folded slug, like every other table. |
| `number` | INTEGER | The unresolved item. |
| `reason` | TEXT | `torn` — the listing row stayed older than the
 pull payload after the bounded refresh; `deletion` — a deletion
 pass that did not complete. |
| `computed_at` | TEXT | When this obligation was FIRST recorded
 (issue #66); it never moves (`ON CONFLICT DO NOTHING`), so a row pending
 for weeks says so. NULL only on a row written by an intermediate build of
 this unreleased slot — `init_schema` converges that shape on open. |
| `torn_occurrence` | INTEGER | v16 (issue #229). For a `torn` obligation,
 the delivery ordinal the observation tore at. The torn retry upserts its
 `sync_attempt_items` row at THIS ordinal, so a later tear never overwrites
 an earlier observation's row and the next walk's matching delivery skips
 it. NULL means "ordinal unknown" (a pre-v16 pending row or a tear that
 predated the column): the retry then records at occurrence 0, a reserved
 ordinal no listing delivery consults, so the item is re-fetched rather than
 wrongly skipped. |

Written **before** the unresolved work is attempted, so any raise
leaves every number pending for the next run; a clean run of *other*
items never clears it, and the advancing per-item watermark can
never seal it. The retry runs at the START of every sync that
DRAINS THE LISTING — full or incremental — through the exact-number
seam (a targeted `--numbers` run fetches exactly the numbers named and
never runs it, which is its documented contract): a row that caught up
ingests and leaves the set, one still skipped stays, and a number the
source now answers 404/410 goes through the repository-read gate first —
a STORED item is marked `deleted` (404) or `transferred` (410) with the
sidecar bundle every other deletion writes, while an UNSTORED number
only clears the obligation and records a fetch_log note (there is
nothing to mark). This narrows the plan's "every sync run (full, incremental,
targeted)" — the shipped behaviour keeps targeted runs' one-job contract
and is the defensible reading; recorded in 02-reproduction.md. `sync_state.last_error` and `full_sync_pending` are held by
an open `sync_pending` row of ANY reason (`torn` or `deletion`) — neither
the non-targeted nor the `--numbers`
finalizer may launder it, and a torn debt that used to finish clean now
keeps the incomplete marker too (PR #76 review). `doctor --consolidate`
keeps the store's open rows (unioning the candidate's in) and re-imposes
the marker, so an adopted corpus keeps the
debts it owes.

On an exact-number read, a different repository name can mean a rename or
a transferred issue. The GitHub sources resolve the repository's current
`full_name` on a mismatch. Failure to resolve it stops the refresh. Offline
sources without this lookup use an unchanged number and matching stored
issues-list ID as a rename signal. This fallback cannot distinguish a
transfer that preserves both. A confirmed transfer retains the local row,
children and edges, records a gone bundle when the local payload exists,
and clears only the matching `torn` retry. It does not set a recovery floor.
A wrong number from the same repository is still a malformed observation.
An exact-number item read that still disagrees with the repository lookup is
reread once after that lookup; an unclear reread fails without changing the
stored row or clearing a pending retry.

## sync_attempt_items

One row per observation OCCURRENCE of a full sync's per-item skip memory
(v16, issue #229), keyed `(repo, number, attempt, occurrence)`. A resumed
full sync (`full_sync_pending = 1`, `numbers = None`) reads it to skip the
detail fetch of an item the SAME attempt already completed with complete
details, while the deletion oracle still sees the complete listing.

| Column | Type | Notes |
| --- | --- | --- |
| `repo` | TEXT | Folded slug, like every other table. |
| `number` | INTEGER | The item. |
| `attempt` | TEXT | The `sync_state.full_sync_attempt` id that produced the observation. |
| `occurrence` | INTEGER | The delivery ordinal of that observation within the attempt, so two observations of one number (same `updated_at`, different children) are judged by their OWN row. Out-of-band targeted (`--numbers`) ingests write the reserved occurrence 0, which no listing delivery consults. |
| `updated_at` | TEXT | The listing row's `updated_at` the details were fetched at; a changed value forces a re-fetch. |
| `details_complete` | INTEGER | `1` when the attempt fetched the item's details completely. A plain-REST item's per-item-fetch provenance counts complete; only a genuine source-flagged truncation, partial observation, or non-REST degradation keeps it `0` (never skipped). |
| `bulk_children` | INTEGER | `1` when the observation's children came from the bulk children call; a changed profile re-fetches. |
| `include_patches` | INTEGER | The producing run's patch profile; a changed profile re-fetches. |
| `fetched_at` | TEXT | When the row was written. |

A NULL `full_sync_attempt` writes no row (so nothing is ever skipped). The
table is a collision-loser child and a fold table like `sync_pending`, so
`doctor --consolidate` adopts and folds it with the rest of the corpus. A
pre-v16 store has no table and keeps current behavior (no skip).

## fetch_log

Audit trail of HTTP fetches.

| Column | Type | Notes |
| --- | --- | --- |
| `id` | INTEGER | Primary key. |
| `repo` | TEXT | |
| `resource` | TEXT | `item` (one row per ingested item, and per deletion verdict), `pr_files`, `graphql_probe` (capability-probe omissions and failures), or `connection-observation-v1` (item-scoped evidence coverage). |
| `resource_id` | TEXT | |
| `fetched_at` | TEXT | |
| `http_status` | INTEGER | |
| `note` | TEXT | |

`connection-observation-v1` is a versioned `resource` recorded in the item
transaction. Its resource ID is the item number, and its note records the
outcome for each supported connection. Status uses the latest observation per
repository and item, ordered by `fetch_log.id`. A prior complete observation
can supply `last_complete_at` even when the current outcome is unresolved or
unknown. Historical note counts include repeat rows, with a separate count of
distinct affected items.

Retained counts use the evidence surviving a degraded connection. For timeline
and commits, the count describes `item_events` and `pr_commits`. Protected closure
edges keep their existing retention rules. Legacy stores and offline replay
can leave completeness unknown. Connection observations are independent of the
listing watermark and the last successful sync time. Older readers can ignore
the new resource.

## meta

| Column | Type | Notes |
| --- | --- | --- |
| `key` | TEXT | Primary key. Includes `schema_version` and the capability-cache namespace `capability_probe:<host>:<gh-version>` (value: JSON `{"Issue": [...field names], "PullRequest": [...]}`, rewritten by every successful probe). |
| `value` | TEXT | Also carries `snapshot.publisher`, `snapshot.manifest_sha256`, `snapshot.pulled_at` — provenance written by `snapshot pull` (issue #34); dropped by `doctor consolidate` (the merged corpus is not the pulled snapshot). |

## Full-text search

`items_fts` and `comments_fts` are FTS5 **external-content** tables
(`content='items'` / `content='comments'`), kept in sync by triggers. They store
no copy of the text; they index the base table in place.

Query them by joining back on the rowid:

```sql
SELECT i.number, i.title
FROM items_fts f
JOIN items i ON i.id = f.rowid
WHERE items_fts MATCH 'watermark'
ORDER BY rank;
```

`items_fts` indexes `title`, `body`, `labels_text`, and (v7)
`paths_text`, with `content_rowid='id'` — so join it on `items.id`.
`comments_fts` indexes comment `body` with `content_rowid='pk'` — join that
one on `comments.pk`, not `comments.github_id`. `reviews_fts` (v7) indexes
review `body` with `content_rowid='id'` — join it on `reviews.id`. All three
tokenize with `porter unicode61` (schema v3; the v2→v3 migration rebuilds
older databases in place, and the v6→v7 migration rebuilds `items_fts` and
`reviews_fts` in place — creating an external-content FTS never indexes rows
the store already holds). For hand-written SQL, FTS5 MATCH syntax applies:
`"exact phrase"`, `a AND b`, `a OR b`, `NOT`, and `pref*` prefix matching — a
bare multi-word string is an implicit AND, and a porter-stemmed term matches
its morphological variants.

Note that `zaxbygraph search` already wraps all three tables with stemmed,
bm25-ranked, OR-fallback matching and merged comment/review hits (path text
weighted below title and body), so prefer it over hand-written FTS SQL unless
you need a shape it does not produce. On a pre-v7 store (reads never
migrate), `search` degrades to the legacy items+comments arms and reports
`index_stale: true`; `status`'s `coverage.null_v7_rows` is `null` there for
the same reason.

The CLI's report intent applies `items.kind = 'issue'` to each matching arm
before grouping by owning item. Literal identifier matching reads the raw
`items.title`, `items.body`, `comments.body`, and supported `reviews.body`
fields, using the same repository, item-kind, and author filters. It does
not use FTS stemming or infer matches from labels or paths.

## status coverage

`status`'s `coverage` block (v7) distinguishes "absent upstream" from "not
fetched": `truncation_notes` maps `fetch_log.resource` to the count of that
resource's notes containing `truncated`; `dropped_fields` counts
capability-probe `omitted <field>` notes; `probe_failures` (v12) counts
`meta` keys of the form `capability_probe_failed:<host>:<gh-version>`
holding a non-empty value — the latest failure PER HOST (a successful
probe clears that host's keys only, so a run that recovered by
re-probing reads `0` for its host while another host's active failure,
or a still-failing probe, reads `1` and a multi-host store reads the
sum of its hosts' active failures) (issue #65 AC9: the failure is
reported, not only logged);
`null_v7_rows` counts items rows
where `reactions_total` or `author_association` is `NULL` — the two listing
keys GitHub always carries with a non-null value, so their `NULL`
unambiguously marks a payload that predated v7 or one the v6→v7 backfill
could not use (unparseable or non-object `raw_json` skips that row's
backfill, so its PAYLOAD-derived v7 columns stay at their ALTER defaults
while the pre-existing `merge_commit`/`merged_at` keep their stored values;
the table-derived `comment_count`/`paths_text` are recomputed for every
row regardless, so a malformed row can still hold a non-default value
there; a wrong-typed FIELD — a non-scalar value or an integer outside
SQLite's signed 64-bit range — degrades that field's column alone; the
chain advances either way, and strings and floats bind as-is under
SQLite's column affinity, per the migration's payload guard). Columns whose
`NULL` is legitimate current state are deliberately excluded (unmilestoned/untyped
issues' `milestone`/`item_type`, PR rows' missing dependency summaries,
unmerged PRs' pull trio) so ordinary rows are not flagged. `null_v7_rows` is
`null` on pre-v7 stores. `store_bytes` is the database size in bytes
(`PRAGMA page_size * page_count`, database-global). The three derived counts
follow `status`'s repo scoping.

v8 adds two revision-coverage counts, repo-scoped the same way:
`revision_rows` counts stored pre-images and `revision_bytes` sums their
`content` sizes in UTF-8 bytes (`LENGTH(CAST(content AS BLOB))` — a plain
text `LENGTH` counts characters, not bytes). Both are `NULL` on pre-v8
stores and honest `0` on a v8 store with no edits yet, so "no history
recorded" is never confused with "history recorded, nothing displaced".
Feature gates pin the schema slot that introduced each capability (v7
coverage on `>= 7`, revision coverage on `>= 8`), never the build's current
version — a read-only store several slots behind keeps every feature its own
schema supports.

## SQL access

`zaxbygraph sql` enforces read-only in two independent layers. They reject
different things, and knowing which layer answered explains the error you get.

**Layer 1 — statement guard** (`assert_read_sql`). The first keyword, after
comments and any UTF-8 BOM are skipped, must be `SELECT`, `WITH`, or `EXPLAIN`.
One statement only; a trailing `;` is fine but a second statement is not. The
scanner tracks string literals and quoted identifiers, so a `--` or `;` inside a
literal is data, not syntax. Violations exit **2**.

**Layer 2 — connection authorizer** (`db.connect_readonly_query`). The
connection is opened `mode=ro` with `PRAGMA query_only=ON` and a default-deny
`sqlite3` authorizer that allows only read actions (`SELECT`, `READ`,
`RECURSIVE`) plus the `data_version` pragma that FTS5 needs internally.
Denials surface at execution and exit **1**.

Both read-open factories (`db.open_existing` and
`db.connect_readonly_query`) build their URI through `db._readonly_uri`, which
percent-encodes every character SQLite's URI parser would otherwise read as
syntax. `snapshot._open_readonly` routes through the same helper, so all three
read-open sites share one implementation. A `--db` path whose filename contains
`#`, `?` or a `%XX` escape therefore opens the *named* database: without that,
a `#` truncated the path and swallowed `mode=ro` into a URI fragment, so a read
command created a 0-byte file and answered from it, and a `%XX` decoded to a
different existing database while the envelope still reported the typed path.
A UNC destination keeps the backslash spelling, because SQLite's URI parser
rejects an authority component.

Row limits are bounded at both ends. A non-positive `--limit` is clamped to 1
rather than forwarded, because SQLite reads a negative `LIMIT` as "no limit".
A `--limit` above 2⁶³−1 is refused with `bad_request` and exit 2, because
CPython's sqlite3 binds a Python int as a signed 64-bit integer and a larger
value overflows at the bind. `sql` and `file-history`, which over-fetch by one
row to detect truncation, refuse anything at or above 2³¹−1 for the same
reason: their argument to `Cursor.fetchmany()` is converted to a C `int`, and
the tightest safe bound is 2³¹−2. Every value below each ceiling keeps working.

Verified behavior:

| Statement | Result |
| --- | --- |
| `SELECT 1` | accepted |
| `WITH x AS (SELECT 1) SELECT * FROM x` | accepted |
| `EXPLAIN QUERY PLAN SELECT 1` | accepted |
| `SELECT ';' AS x` | accepted — `;` inside a literal is data |
| `SELECT 1;` | accepted — trailing semicolon |
| `-- c⏎SELECT 1`, `/* c */ SELECT 1`, `﻿SELECT 1` | accepted — comments and BOM skipped |
| `DELETE FROM items`, `INSERT …` | rejected by layer 1 (exit 2) |
| `PRAGMA journal_mode=DELETE` | rejected by layer 1 (exit 2) |
| `ATTACH DATABASE 'x.db' AS y` | rejected by layer 1 (exit 2) |
| `SELECT 1; DELETE FROM items` | rejected by layer 1 (exit 2) |
| `SELECT '--'; DELETE FROM items` | rejected by layer 1 (exit 2) |
| `SELECT load_extension('x')` | **passes layer 1**, denied by layer 2 (exit 1) |
| `WITH x AS (SELECT 1) INSERT …` | **passes layer 1**, denied by layer 2 (exit 1) |
| `WITH x AS (SELECT 1) UPDATE …` | **passes layer 1**, denied by layer 2 (exit 1) |
| `WITH x AS (SELECT 1) DELETE …` | **passes layer 1**, denied by layer 2 (exit 1) |
| `EXPLAIN INSERT …` / `EXPLAIN QUERY PLAN INSERT …` | **passes layer 1**, denied by layer 2 (exit 1) |
| `EXPLAIN UPDATE …` / `EXPLAIN QUERY PLAN UPDATE …` | **passes layer 1**, denied by layer 2 (exit 1) |
| `EXPLAIN DELETE …` / `EXPLAIN QUERY PLAN DELETE FROM items` | **passes layer 1**, denied by layer 2 (exit 1) |

Those last rows are the reason both layers exist: `load_extension` is a
function call inside a legitimate-looking `SELECT`, and the WITH- and
EXPLAIN-prefixed DML shapes are statements whose first keyword passes the
statement guard while the authorizer still refuses the write, so no keyword
check alone can catch either class.
Do not simplify this to "the guard blocks extension loading" — it does not.

Before relying on any of this, re-derive the current layers from
`src/zaxbygraph/query.py` and `src/zaxbygraph/db.py`. The invariant is that no
path through the `sql` subcommand can write, attach, set a pragma, or load an
extension; the specific mechanisms above are how that holds today.

Results are capped (default 200 rows) and rows are fetched incrementally, so a
query that *matches* millions of rows does not materialize them all. A
non-positive `--limit` is clamped rather than passed through, because a negative
`LIMIT` means *unlimited* in SQLite.

### Zero-row vocabulary `hints` (issues #92, #93)

When a `sql` read matches **zero rows** and its filter compares a
closed-vocabulary column (`items.kind`, `items.state`, `comments.kind`) with
a literal outside the canonical set, the success envelope carries an
annotate-only `hints` array in `data`. Each entry has `column`
(`table.column`), `literal` (as written, truncated to 4,096 characters; at most 32 distinct
literals are reported per column), `stored_values` (the distinct
values actually stored) and `valid_values` (the canonical set; for
`items.state` that is `open`, `closed`, `deleted`, `transferred`). The
statement is never rewritten and the rows are unchanged; an answer with rows
or only in-vocabulary literals carries no `hints`.

The literal is found in a text scan of the statement, so only these
spellings are recognised: `col = 'x'` and `col == 'x'`, the reversed
`'x' = col`, and `col IN ('a', 'b', …)` where every member is a quoted
literal, with the column `table.col` or `alias.col`, or bare when exactly
one table in scope owns that column. Text inside a string literal is never
scanned. The scan reads the whole statement and does not tell a filter from
a projected comparison, so a zero-row read such as
`SELECT kind = 'x' FROM items WHERE 0` also hints. Any other spelling (`IS`, `LIKE`, `GLOB`, `BETWEEN`, `<>`, `!=`,
`NOT IN`, range comparisons, double-quoted strings, quoted table
qualifiers, bound parameters, subqueries, or an IN list any of whose
members contains an escaped quote) gets no hint rather than a guess. Only
tables named after `FROM` or `JOIN` are in scope, so a table that appears
only as a later member of a comma-joined `FROM` list is not attributed. The
pass shares the statement's deadline: an expiry converts to the coded
`timeout`, never a hint computed after the budget ended.

## Doctor journal diagnostics

`doctor` opens an isolated copy of each inspectable candidate before
inspecting it. `journal_mode` and `journal_mode_scope` describe that inspection,
not whether the candidate is ultimately readable: a candidate that later fails
adoption retains its observation. Candidates that disappear during identity
checks or cannot be inspected report both fields as `null`. A completed
inspection reports `journal_mode_scope: "inspection_copy_connection"`. The
observed mode must not be read as the source database's connection-local mode
(`MEMORY`, `OFF`, `PERSIST`, or `TRUNCATE`); the fields are recovery context,
not a diagnosis of source damage.

## Derived reads (issues #29, #30)

Seven commands are **derived reads**: `similar`, `explain`, `coupling`,
and `eval` (whose `localize` mode ranks files) from issue #29, joined by
the work-selection layer of issue #30 — `triage` (two-stage ranking of
open issues), `bundle` (greedy work bundles over the triage pool), and
`brief` (one issue's work packet). All seven are computed at query time
from the tables above and never stored (one exception reads past the
store: `brief --live` reads the linked PR head's combined status and
check runs and the newest 30 reviews via GraphQL `reviews(last: 30)`. A true
`pageInfo.hasPreviousPage` means older reviews were omitted and sets
`reviews_truncated: true`; `ci_incomplete: true` marks partial CI evidence. The `live_ci` object retains `sha`, `state` and `contexts`. The
probe plus N ≤ 10 PRs costs at most 1 + N × (3 + 100) calls. Each call
times out after 30 seconds and check requests share 30 seconds per PR
(1,230 seconds of timeout allowance at N = 10). No live data is stored.
The store-only claim holds for every
command run without `--live`), under the same never-written /
never-stored invariants as their #29 siblings. Every result carries
`derived: true`. The invariants:

- The derived tier opens the store through the same read-only connection
  reads use (`db.open_existing`, `mode=ro`); per-query scratch (the path
  vocabulary, suffix index, adjacency, coupling index) lives in in-memory
  Python structures, and a store file hash before/after any derived command
  is byte-identical. The `sql` subcommand keeps its own guard layers and
  never shares a connection factory with the tier.
- No new relations: derived pairs never enter `edges` (whose rows remain
  EXTRACTED, GitHub-reported facts only), and the feature needs no schema
  migration. MCP exposes `similar` as `similar_items` and provides `triage`,
  `bundle` and `brief`. The CLI also offers `explain`, `coupling` and `eval`,
  which have no dedicated MCP tool.
- Raw path strings in `item_path_refs` are resolved at read time against a
  vocabulary built from merged-PR `pr_files` paths (minus `removed`), by
  exact or unique-suffix match in either direction; unresolved mentions
  never anchor a derived pair.
- `eval` consumes this store read-only and reports `corpus_sha256` over the
  same content-line stream `export-corpus` hashes (via the exported
  `iter_corpus_content_lines` / `corpus_sha256_from_lines` helpers), inside
  one read snapshot with the metrics. Stores below the export floor or ahead
  of this build report `corpus_sha256: null` with a `store_too_old` /
  `store_too_new` label instead.
## Change notification feed

The v13 change feed stores compact notifications for evidence mutations made
through zaxbygraph's supported writer paths. It is a tracked-writer protocol,
not an SQLite trigger over arbitrary external connections. Raw writes by other
programs are unsupported and make the feed untrustworthy; rebuild or
reinitialize the affected repository before using its cursor again.

Feed events are invalidations, not claims that each named row-level
relationship changed. They identify the affected item and a bounded set of
facets, without copying bodies, comments, or raw payloads. Fetch item details
separately. A migration creates a fresh repository epoch and head/horizon
anchor but does not invent historical events. The public cursor is opaque and
bound to repository, epoch, sequence, and chain digest. Empty/null cursor
starts at the consistent current head. A foreign, expired, future, malformed,
or divergent cursor returns `reset_required`; bootstrap at the returned feed's
current head after handling that reset.

Reads pin one SQLite snapshot. A transaction batch can span pages; consumers
that require transaction-level handling should buffer events until
`batch_complete` is true. Filters advance over scanned rows, so the cursor may
progress through an empty filtered page. `has_more`, `scan_limited`,
`last_scanned_batch_id`, and `last_scanned_batch_complete` distinguish this
from exhaustion. The open filter uses the persisted pre/post eligibility bits:
an issue or PR is included when open immediately before or after the event,
including close and deletion transitions. Changing filters does not replay
rows already passed by the cursor.

Retention is per repository, defaults to 10,000 event rows, and is configured
by `ZAXBYGRAPH_CHANGE_RETENTION` (1 through 1,000,000). Only complete batch
prefixes are pruned; the horizon sequence and digest remain as an anchor.
If a batch itself exceeds the retention cap, that repository is reset instead
of retaining a partial batch. Feed coverage is reported independently from
the sync watermark and reflects sync completeness flags; it does not certify
the cursor or rewrite the watermark.

CLI: `changes --repo OWNER/REPO [--since CURSOR] [--limit N]
[--scan-budget N] [--max-bytes N] [--item NUMBER] [--open]`. Defaults are
100 events, 10,000 scanned rows, and 1 MiB serialized event bytes; bounds are
1–1000 events, 1–100,000 scanned rows, and 16 KiB–1 MiB. The MCP `changes`
tool accepts the same names (`since`, `limit`, `scan_budget`, `max_bytes`,
`item`, `open`, plus the standard repo resolution arguments) and returns the
same event/page shape and reset errors.
