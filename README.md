# ZaxbyGraph

Local, incremental **GitHub issue/PR knowledge graph**. Sync a repo's forge
history into SQLite once, then query it — instead of paging thousands of issue
threads through an agent's context window.

Graphify is the **code** graph. This is the **forge** graph. They join on file
path (`touches` → Graphify node).

- Python 3.11+, **stdlib only** — no runtime dependencies
- Auth is the `gh` CLI. No PAT is stored by this tool
- Edges are **`EXTRACTED`** only: no LLM, no inferred "purpose", no clustering
- Incremental watermark on `updated_at`; each item is one SQLite transaction
- FTS5 full-text search over titles, bodies, and comments

## Why

An agent auditing a repo's history has two options. It can page
`gh api --paginate` over every issue, PR, and comment thread — burning a large
fraction of its context on raw JSON before it has thought about anything — or it
can query a local index. This is the local index.

The design constraint that follows from that: **everything in the database is
mechanically derived.** No step in the sync path asks a model what an issue
"means". That keeps the store cheap to rebuild, auditable, and safe to treat as
evidence — if a row is here, GitHub said it. Interpretation is the caller's job.

## Install

One line from the repository (pipx keeps the CLI in its own environment):

```bash
pipx install git+https://github.com/ZaxbyHub/zaxbygraph
```

or with uv:

```bash
uvx --from git+https://github.com/ZaxbyHub/zaxbygraph zaxbygraph --help
```

From a checkout (development):

```bash
pip install -e .
zaxbygraph --help
```

Requires the [GitHub CLI](https://cli.github.com/), authenticated:

```bash
gh auth login
```

First use on a fresh machine is one command — it preflights gh (presence
and authentication), builds the store, and prints the MCP registration
line:

```bash
zaxbygraph init --repo OWNER/REPO
```

The agent skill ships inside the package: `zaxbygraph skill` prints it,
`zaxbygraph skill --install DIR` writes a stamped copy under `DIR`, and
`zaxbygraph skill --check` (also reported by `zaxbygraph doctor`) names any
installed copy whose content drifted from the packaged one.

Tested on Windows and Linux; CI runs both on Python 3.11 through 3.14.

**SQLite 3.35.0+** (March 2021) is also required — Python links SQLite at build
time, so this is a property of your Python, not a package you install. Any
current platform satisfies it; a very old Linux (Ubuntu 20.04 ships SQLite
3.31) does not. The CLI checks on connect and fails with an explicit message
rather than a confusing SQL syntax error. Python's SQLite must also be
built with FTS5 - the standard CPython Windows and Ubuntu builds are - and
every read checks that on open the same way.

## Quickstart

```bash
zaxbygraph sync --repo OWNER/REPO     # fetch (incremental after the first run)
zaxbygraph status                     # what's in the DB, and the watermark
zaxbygraph changes --repo OWNER/REPO  # compact evidence invalidations
zaxbygraph search "init hang"         # full-text over titles, bodies, comments
zaxbygraph item 14                    # one item, with comments/files/edges
```

`sync` prints the envelope with the run summary under `data` (keys `ingested`, `rate_limit_remaining`, `rate_limit_reset_at`,
`last_number`, `full`, `finished_at`, `issues_since`, `item_count`,
`comment_count`, `edge_count`, `last_error`, `source`, `graphql_probe_failed`; `repo` and `db` live on the
envelope root):

```json
{
  "ok": true, "db": "/path/to/.zaxbygraph/history.db", "repo": "acme/forgegate",
  "freshness": {"synced_at": "2026-09-12T19:23:04Z", "age_s": 0, "complete": true},
  "data": {
    "ingested": 3, "last_number": 10, "full": true,
    "finished_at": "2026-09-12T19:23:04Z", "issues_since": "2026-01-03T05:40:10Z",
    "item_count": 3, "comment_count": 1, "edge_count": 10, "last_error": null,
    "rate_limit_remaining": null, "rate_limit_reset_at": null,
    "source": "graphql", "graphql_probe_failed": false
  },
  "truncated": false,
  "version": "0.3"
}
```

`ingested` counts items touched by *this* run — `0` on a second run with no
upstream changes is the expected result, not a failure.

### Compact change feed

`changes` returns compact item/facet invalidations for changes made through
zaxbygraph's supported writers. It is a notification feed, not a row-level
audit log: an event says an item may be affected, and `facets` names the
changed evidence areas. Fetch the item with `item` for current details. Raw
SQLite writes outside zaxbygraph are unsupported and invalidate feed
trustworthiness. The implementation does not detect arbitrary writes; after
such a write, create a fresh database, sync it, and bootstrap a new cursor.
Release records are corpus-level and do not produce item events, though changes
to an actor shared with an item can invalidate that item.

An empty `--since` bootstraps at the current feed head and returns no
historical events. Save `next_cursor` and pass it back as `--since` to read
forward. Cursor epoch changes, retention expiry, malformed or future cursors,
and divergent clones return `reset_required`; bootstrap again to resume from
the new head. The feed does not fabricate events for the existing corpus.
Its `coverage` block is independent of the sync watermark and reports whether
the stored sync coverage is complete.

The CLI accepts `--limit` (default 100, maximum 1000), `--max-bytes` (default
1 MiB, bounded to 16 KiB–1 MiB), `--scan-budget` (default 10,000, maximum
100,000 scanned rows), `--item NUMBER`, and `--open`. `--open` includes items
whose stored state was open immediately before or after the event, including
open-to-closed transitions. Filtering advances the cursor over scanned rows;
empty pages can therefore still have `has_more: true`. Pages expose
`last_scanned_batch_id` and `last_scanned_batch_complete`; buffer matching
events until a batch is complete when processing transaction-level changes.
The change feed accepts repository identifiers up to 1,024 ASCII characters;
larger identifiers return `bad_request` rather than producing unusable cursors.
Retention defaults to 10,000 event rows per repository and can be configured
with `ZAXBYGRAPH_CHANGE_RETENTION` (positive integer, maximum 1,000,000).
Retention is applied to complete batch prefixes; oversized batches reset the
repository feed rather than being partially retained.

`source` is the source this run actually used: `graphql`, `rest`, or
`rest (graphql unavailable)` when a GraphQL run degraded to the per-item
path mid-run (that string is the disclosed value — a consumer matching on
`"rest"` exactly will not match a degraded run, which did use REST for the
rest of its items). `graphql_probe_failed` is `true` when the capability
probe could not introspect the host (the run fails OPEN on the full field
set and reports it — a later successful probe clears it). A probe failure
does NOT by itself switch the run to REST: the REST degradation fires on
the first degradable GraphQL FETCH (a 401/403/404 or a typed transport
error on the bulk children query), so a host that blocks introspection
only keeps running on GraphQL — safely, on the full field set — while a
host that blocks GraphQL entirely degrades on that first fetch. Every run that
DRAINS THE LISTING walks its window at least twice to prove coverage (a
targeted `--numbers` refresh never drains it: it fetches exactly the
numbers named) (see
[Listing completeness](docs/schema.md#listing-completeness-the-pass-cap-and-the-recovery-floor-issue-65)
in the schema reference — including the residual that bound cannot close)
and `ingested` counts DISTINCT item numbers, not deliveries.

A `sync` that states no `--source` inherits the store's recorded profile
(`sync_state.fetch_source`), so a store deliberately kept on
`--source rest` never profile-drifts; stating `--source` re-stamps the
profile (`--include-patches` does not touch it — only the source flag
carries a profile to re-stamp). The MCP `sync` tool takes the same
`source` argument (`graphql`/`rest`) and follows the same rule.

### Where the database goes

The graph is keyed by **repo**, not by checkout (issue #2). Once the
user-level store exists, every worktree, clone, and subagent of the same
repository resolves the same file; during migration (a checkout still
serving a legacy in-repo DB, before `doctor --consolidate`) run
`zaxbygraph where` to see which file each checkout is serving.

| Order | Source |
| --- | --- |
| 1 | `--db PATH` when passed (explicit always wins) |
| 2 | `ZAXBYGRAPH_DB` environment variable |
| 3 | The user-level store: `<root>/<host>/<owner>/<repo>/history.db` |
| 4 | A legacy in-repo DB under the **main** worktree or the current checkout (`.zaxbygraph/` or `.swarm/zaxbygraph/`), for migration continuity until `doctor --consolidate` runs |
| 5 | Nothing yet — reads exit `3`; `sync` creates the store |

The store root is `%LOCALAPPDATA%\zaxbygraph` on Windows and
`${XDG_DATA_HOME:-~/.local/share}/zaxbygraph` elsewhere; `ZAXBYGRAPH_HOME`
overrides it. `<host>` comes from the origin URL host (`github.com` default —
a bare `--repo OWNER/REPO` carries no host, so GitHub Enterprise users should
sync from a checkout whose origin is the GHE URL rather than passing `--repo`
by hand, or their store keys collide with github.com slugs).

`ZAXBYGRAPH_BOT_LOGINS` (comma-separated **exact** logins, matched
literally — no patterns, no case folding) adds actors to the
`actors.is_bot` verdict the sync derives from payloads: a login ending
in `[bot]`, a REST `type: "Bot"`, or a GraphQL `__typename: "Bot"` is
already marked without it. Read at **sync time only**: the schema-v12
backfill covers the payload signals alone, because the configured list is
not reconstructible from stored JSON — a login added to the variable
later needs a re-sync of an item authored by it, and a stored
`is_bot = 1` is never downgraded.

Reads never create anything: when no corpus exists for the resolved repo they
exit **3** with the resolved path and the exact `zaxbygraph sync --repo <slug>`
command on stderr. A DB that holds other repos but not the resolved one exits
**2** and lists them; if it holds only a pre-fold (mixed-case) row of
the resolved repo itself, exit **2** says so and points at
`doctor --consolidate` - it is never reported as another repo. `zaxbygraph where` prints the full resolution chain;
`zaxbygraph doctor [--consolidate] [--scan DIR]` reports (and optionally
consolidates, copy-only) scattered legacy DBs. Every scanned candidate
appears in the report: a candidate that cannot be read at all — not a
database, an unreadable file — is listed with `unreadable: true` and an
`unreadable_reason` instead of being silently dropped, and one such
candidate never aborts the scan (the other candidates are still reported
and the best one can still be adopted). The candidate the adoption reaches
(the freshest complete one, and only under `--consolidate`) additionally has
its schema validated before any store write — a missing table or column, a
fabricated `sync_state` flag value, or a divergent storage class in any
column (a TEXT or INTEGER value in the wrong column, or a NULL in a NOT
NULL one), refuses that candidate with the reason carried instead of
adopting it as a truncated image or aborting the command. Every candidate is
inspected
(its `sync_state` is read to rank it), but only the adoption winner gets that
schema validation; a divergent candidate that is not the winner is not
schema-probed — it is simply not adopted. If the winner itself is refused,
nothing is adopted and the next candidate is NOT tried: the report says why
nothing was adopted instead of falling back. If there is no complete candidate
and the destination is itself incomplete, consolidation may instead adopt the
freshest non-empty candidate with an active listing recovery floor so that
specific pending obligation can be folded; a generic incomplete candidate is
never eligible for this fallback, and an active-floor candidate never replaces
a complete destination, including a completed empty corpus. Selection is a
read-only snapshot: immediately before the transactional replacement, doctor
takes the destination's sync lock and rechecks both the staged candidate and
destination. A complete candidate must still be floor-free and must not be
older than a complete destination (equal-watermark adoption remains a valid
merge); an active-floor fallback must still be strictly newer than its
incomplete destination. A lock holder or either lost race
refuses consolidation and leaves both DBs untouched.
`where`'s `db`/`exists`/`items`/`watermark`/`complete` describe the
user-level store for the slug, while `serving` names the DB reads
actually use (they differ while a legacy DB is being served);
`cwd`/`git_common_dir`/`slug`/`legacy` are the chain steps, and
`store_error` is set when the store file exists but cannot be read;
`sync_lock` surfaces the lock holder when one exists - a lock left by
a dead machine (different host) is never stolen; delete
`<db>.sync.lock` by hand to clear it. `doctor --db` overrides the
consolidation DESTINATION (the store), not the scan sources.
When finding the main worktree times out, read-only `where` and `doctor`
report `legacy_scan_error` and include the paths they did find.
Consolidation refuses to select a candidate until legacy discovery succeeds.
Doctor also reports the runtime SQLite library version and a read-only
`journal_mode` for every inspected candidate. Its WAL-reset advisory links to
the upstream matrix and is deliberately only a recovery-planning hint: a
version or journal mode cannot prove database damage, and vendor backports may
not change the reported version.

Concurrent `sync` runs of one
repo serialize through a lock file (`<db>.sync.lock`): a second sync joins
with `{"ok": true, ..., "data": {"joined": true}}` and zero GitHub calls. Use `sync --wait --wait-timeout SECONDS`
to bound the lock wait. A deadline returns `sync_busy` with retry guidance.
Omit the timeout to keep waiting. A lock left by a dead same-host PID is recovered automatically.

**Do not commit `history.db`** — it is a rebuildable cache, not source.

A targeted `sync --numbers 12,34` returns a `target_refresh` receipt with the
requested and observed IDs, explicit HTTP 404/410 IDs, unresolved IDs, and
observed items with partial evidence. It leaves the repository watermark unchanged.

Status (CLI or MCP) reports `coverage.connections` separately from cache age
and listing completion. It counts historical notes, distinct affected items,
current complete, unresolved, unknown and retained items, and shows when each
connection was last observed complete. Older stores and offline replay may report unknown.

Run `zaxbygraph doctor --graphify-check --graphify-path PATH/graph.json`
to inspect an explicit Graphify artifact. Doctor reports artifact and checkout
revisions, Graphify and ZaxbyGraph versions, and the selected SQLite store and
schema. A sibling report can supply its own reported revision; only metadata
inside the selected graph establishes its declared revision and staleness. The artifact and
database stay untouched.

## Commands

Every command accepts:

| Flag | Meaning |
| --- | --- |
| `--db PATH` | Database location. Default as above. |
| `--repo OWNER/REPO` | Which repo to act on. Defaults to the `origin` remote of the current git repo — for real, on every command (issue #2). Pass `--repo ''` for an explicit no-filter across the whole DB. Exception: `export-corpus` and the derived reads (all seven of `similar`/`explain`/`coupling`/`eval`/`triage`/`bundle`/`brief`) refuse `--repo ''` (`repo_required`) — results are defined per repo. |
| `--format json\|compact\|jsonl\|text` | Output format. Defaults to `text` on a TTY and `json` when piped. `json` and `compact` always carry the envelope; `jsonl` prints list payloads one object per line (any `head -n` prefix parses; rows only — no envelope, so no identity fields on that surface); `text` is a light flattening of the payload only and the only format with the stderr identity line — **prefer `json` for anything parsed**. |
| `--fields a,b` | Project rows to those keys (unknown keys are omitted). Applies to list payloads (including the row lists inside dict payloads — search items, related nodes, similar candidates, triage rows, bundle bundles; sibling keys such as `total_matches` are dropped on those commands), `item` (single object or multi-number rows), and `sql` rows in both row modes; not to other nested arrays. |
| `--projection-diagnostics` | Show which collections support projection and which requested keys were missing from returned rows. JSON and compact include a `projection` envelope field. JSONL reports diagnostics as a separate JSON line on stderr and keeps stdout as the usual rows. An empty collection reports zero rows. The `changes` command reports projection unsupported and retains its cursor. |
| `--rows objects\|array`, `--limit N` | `sql` only: row shape (objects by default) and row cap (default 200). |
| `--max-body-chars N` | `item` only: truncate bodies to N chars and mark them `truncated: true`. `0` is the explicit uncapped override (the default 20 KiB body bound does not apply); a negative value is a usage error. The MCP `get_item` `max_body_chars` argument follows the same contract. |
| `--max-comments K` | `item` only: cap the comment list to K entries (first, last, and maintainer comments preferred, survivors chronological) and report `comments_omitted`. Maintainer means the repo owner's login. |
| `--no-bots` | `item`, `search`, `brief`: drop bot-authored rows in the query, before ranking, counting, or pagination, and report `bots_omitted`. `item` filters only the requested item's comments and reviews (the item itself is always returned); `search` also drops bot-authored items; `brief` also drops bot-authored linked PRs, and drops a bot-ranked analog AFTER ranking (a bot analog in the top slot leaves the packet analog-less rather than promoting the runner-up). With `item --history` or `item --as-of`, it also filters comment and review versions and withholds deleted-child text. The history views report withheld deleted comments and reviews in `deleted_histories_omitted`. The MCP twins take `exclude_bots`. |
| `--offset N` | `search` only: walk the deduplicated strict-first stream from item N (issue #72 AC5). |
| `--max-age D` | Reads: when the store is older than D seconds (or `Ns`/`Nm`/`Nh`/`Nd`), run one locked incremental sync first - waiting for a concurrent writer and re-checking before writing (pass `--wait-timeout SECONDS` to bound the lock wait) - and report `freshness.refreshed: true` when the store was refreshed during this invocation, by this process or by the writer it waited for. A failed refresh answers the sync error, never a stale payload. The refresh keeps the store's own patch retention and fetches from the store's recorded fetch source (issue #48: `sync_state.fetch_source`, stamped whenever a run explicitly states a source — `--source rest` or the refresh honoring the stored value; a `sync` that did not state a source never rewrites it, so a store deliberately kept on `--source rest` never profile-drifts). Both refresh settings are re-read under the sync lock, so a concurrent writer's changes are honored, never reverted. Without the flag reads never write. Accepted on the standard reads, the derived tier, and `schema`; absent from `sql`, `where`, the export/doctor writers, and `mcp` by design, and inert under `--repo ''` (a sync needs a repo to scope to). |

### Derived reads — `similar`, `explain`, `coupling`, `eval`

Four commands compute relatedness at query time from GitHub-reported facts
already in the store. Everything they return is marked `derived: true`:
these are computed opinions (weighted signals over paths, terms, error
signatures, co-change and adjacency), never extracted evidence — they never
write the `edges` table (they read adjacency from it) and the store file
stays byte-identical after every run. A pair is only ever proposed when an
anchor signal fires (shared resolved path, shared error signature, shared
item-item adjacency, or co-change between direct files); lexical/title/label
similarity can only raise an anchored pair's score, so vocabulary-only and
label-only look-alikes never pair. Weights live in a `[derive]` TOML table —
defaults, then `<store>/config.toml`, then `.zaxbygraph.toml` in the working
directory, then an explicit `--config` file (later wins per key; unknown
keys, negative/non-finite/over-magnitude (≤ 1e9) values, and out-of-range
hub parameters are `config_error`s). All four commands require a resolved
repository: with a resolvable store, `--repo ''` is refused with
`repo_required` (a corpus is defined per repo), like `export-corpus`.

```bash
zaxbygraph similar 42 [--limit 20] [--ls-files] [--config WEIGHTS.toml]
zaxbygraph explain 42 57 [--ls-files] [--config WEIGHTS.toml]
zaxbygraph coupling "src/zaxbygraph/query.py" [--limit 20]
zaxbygraph eval similar|localize|bundle [--config WEIGHTS.toml]
zaxbygraph eval triage [--config WEIGHTS.toml] [--sample N] [--pair-replay]
```

| Command | Meaning |
| --- | --- |
| `similar N` | Rank related items with per-signal components, evidence (shared resolved paths, terms, signatures, co-change route, adjacent items), weights, `resolved_path_count` (the vocabulary the pair scored against), capability degradation notes, and the anchor that created each pair. Paths are resolved at read time: the vocabulary is merged-PR paths minus removed; raw path mentions from issues/comments resolve against it by exact or unique-suffix match in either direction (the mention is a tail of a stored path, or a stored path is a tail of the mention), and unresolved mentions can never anchor a pair. `--ls-files` intersects AFTER resolution — it only thins which paths can score, never what a mention resolves to — and echoes that checkout's HEAD sha plus `ls_files_applied` (false when the checkout could not be listed). The `lexical`/`title` components are IDF-weighted: each shared term contributes `log(1 + N/df)` over the union's terms (symmetric coverage, so rare discriminating terms lead). Anchors carry admission thresholds: only `signature`, `files_direct`, `structural` and `cochange` may CREATE a pair, `files_direct` needs the shared-path share |A∩B|/min(|A|,|B|) at or above 0.5, and `cochange` needs a co-changed pair with lift > 1 (support ≥ 2 additionally, when the pair runs through a hub file). Since issue #44 the hub denominator counts every merged PR in scope (formerly the item count), so `files_direct` weights shift on stores with many unmerged items. |
| `explain A B` | The exact per-signal breakdown one pair scored — the same function `similar` slices, so the two cannot diverge. |
| `coupling PATH` | Files that change together with PATH over merged PRs touching 2–50 files: `support` (co-occurrence count), `confidence` (support/support(PATH)), `lift` (N·support/(support(PATH)·support(other)), `null` instead of NaN when either file never appears in the population), `population_prs` (how many merged PRs are inside the 2–50 population). Unmerged PRs never count. An unknown path answers `reason: unknown_path`, a known path whose PRs all fall outside the population answers `reason: excluded_from_population`, and a repo with no qualifying PRs answers `reason: no_merged_prs` — never a silent empty list. |
| `eval MODE` | Measure the derived tier against GitHub's own ground truth — `duplicate_of` pairs (similar: recall@5 / MRR), files a merged fix PR touched (localize: Acc@5 + precision@5), the issue sets single merged PRs closed (bundle: a per-fix-PR backtest that replays the FULL production bundler over a temp-table as-of snapshot at each merged multi-issue fix PR's created_at, with the fix PR excluded, and scores micro-aggregate pair recall/precision with macro per-fix-PR averages, `per_fix_pr` audit entries, the distinct `proposed_pairs` union, per-case `disclosures` and a `ground_truth` label naming which stream supplied the truth: `closes` edges UNION admissible `closes_keyword` evidence (body@/commit, never comment-origin). The values differ by level: each `per_fix_pr` case's own `ground_truth` is 'closes' or 'keyword' (whether that case's threshold was met by the GitHub-reported stream alone), while the top-level `ground_truth` is the exclusive 'github'/'keyword'/'mixed' summary over the cases)), and how often the next issues fixed sit at the top of the ranking (triage: top1/top3 next-fix rates over the same per-fix-PR snapshots, with the `lowest_number_first` baseline). Triage accepts `--sample N` for deterministic SHA-256 hash-ranked case replay and `--pair-replay` to compare exhaustive reference scoring with the optimized scorer; both flags are triage-only. Payloads disclose per-instance `attribution` stages (`hit`, `missing`, `gated`, `anchorless`, `ranked_out`, `unassigned`), time-cut `visibility` (`visible_files`, `held_out_identities`, and per-mode denominators), and three independent `disclosures` blocks (`empty_denominators`, `baselines`, `candidate_ceilings`). Sampling adds `sample`/`sample_size` with population, cutoff, exclusions and shortfall detail; paired replay reports route order, operation counts, costs, config/corpus digests, and equivalence, refusing a detected divergence. Every mode carries a same-geometry baseline (`random_recall_at_5`, `most_touched`, `random_same_size`, `lowest_number_first`); headline floors should be read against them. A mode whose controls leave zero eligible ground truth RAISES the coded `no_ground_truth` error (exit 2) instead of reporting empty metrics; per-target control notes ride `with_leakage`. Current stores print the `corpus_sha256` of the exact snapshot the metrics were computed on; stores below the export floor or ahead of this build return `corpus_sha256: null` with a `store_too_old` / `store_too_new` label. |

Triage sampling limits scoring replays. Attribution diagnostics can still
inspect the full truth population. `sample.cutoff` is the deterministic hash
seed. Each replay case carries its own evidence timestamp.
`visibility.per_mode_denominators` estimates truth instances after controls.
`visibility.measured_case_denominators` counts eligible targets for similar,
localize, and triage, or eligible truth pairs across fix-PR cases for bundle.
`disclosures.empty_denominators` uses the measured unit for the mode that ran
and the estimated unit for the other modes. Bundle cases report which truth
endpoints were in the ungated ranking beyond the initial pool cut, under
`initial_pool_ranked_out_endpoints`.

JSON refusals keep `data` null and include available diagnostics in
`error.details`. Paired replay compares both route outputs within each case,
then reruns the case in reverse route order to check uninstrumented triage.
Candidate capture can still be expensive on dense snapshots. Use `--sample`
to limit the number of cases for a diagnostic run.

With `eval triage --sample 2 --pair-replay`, the
[scaling probe](tests/test_eval_resource_scaling_probe.py) measured the
following on synthetic stores in separate Linux processes.

| Merged fix cases | Triage truth identities | Localization truth identities | Visibility cases | Snapshots | Context builds | Reported RSS |
|---:|---:|---:|---:|---:|---:|---:|
| 4 | 4 | 8 | 2 | 10 | 14 | 41.6 MiB |
| 16 | 16 | 32 | 2 | 10 | 14 | 42.5 MiB |
| 64 | 64 | 128 | 2 | 10 | 14 | 74.1 MiB |

Sampling limits replay and per-case visibility diagnostics. The visibility
report also uses all fix cases and the full truth adapter inputs to compute
its denominators. Reconciliation enumerates every truth identity to account
for held-out cases. The probe reports identity counts for all four truth
adapters. The similar and bundle adapters reported zero identities in these
fixtures.
A single context can grow with the store even when the number of builds stays
flat. The RSS helper is platform-dependent; POSIX `ru_maxrss` may include an
inherited high-water floor, so these values are descriptive and do not prove
a child-only peak or set an allocation limit. From an editable checkout, run
the probe with the standard library test runner to see the counts on your
machine. The probe loads the checkout source in each measurement process and
reports `null` when the platform cannot supply RSS.

```bash
python -m unittest discover -s tests -p test_eval_resource_scaling_probe.py
```

The `pytest -s` alternative in the test file requires a separate pytest install.

Scale: everything here is computed at query time from the local store — a
`similar` read measured ~0.93 s at ~4k items and extrapolates to ~2.3 s at
10k; `eval` scales with eligible targets × items, so run it on demand, not
in loops. The work-selection layer builds ONE shared context + coupling
index per command (the stage-2 analog scans and bundle affinity reuse it —
the per-row rebuild that made triage ~top_k× a `similar` read was removed),
so `triage` costs a stage-1 feature and gate pass over EVERY open issue plus
a per-row scoring pass over the top-K rows (one `similar` context build is
shared), and `bundle` adds the pair loop over its pool (quadratic in pool
size, bounded by `top_k` when no explicit `--pool` is given); `brief` is one
`triage` computation over the store's open issues plus one packet.

### Triage, bundles and work packets — `triage`, `bundle`, `brief`

Use `brief N --view decision` for gates, fixing PR evidence, file candidates,
and coverage. See the [evidence query recipes](docs/decision-view.md) for CLI
and MCP examples.

Three more derived reads (same `derived: true` contract, read-only, store
bytes unchanged) form the work-selection layer: they rank what is worth
doing, group it, and hand one item's context to an agent.

```bash
zaxbygraph triage [--limit 20] [--cursor T:N] [--top-k K] [--include-gated] [--as-of T] [--config TRIAGE.toml]
zaxbygraph bundle [--size 2-3] [--count 5] [--pool N,M] [--exclude N,M] [--allow-shared-files] [--max-files N] [--budget-tokens B] [--as-of T] [--config TRIAGE.toml]
zaxbygraph brief N [--also N ...] [--view full|decision] [--budget-tokens 4000] [--live] [--config TRIAGE.toml]
```

`triage` scores every open issue in two stages. Pre-v7 stores (reads never
migrate) degrade instead of failing: the v7-column-backed features report
`null` with a `requires` note naming the absent column, and the `assigned`
gate cannot fire. Stage 1 sums four groups —
demand (reactions, participants, comments, inbound duplicates/mentions),
leverage (open items blocked, sub-issue gap, milestone window), risk
(re-opens, fix-PR reverts on the issue's resolved paths) and priority
(label/type/field weights from `[triage]` maps) — each group a weighted
mean over its present features. A feature whose source data is absent is
`null` with a `requires` note and is excluded from the mean; only a
configured map with no match scores 0. Stage 2 adds a hotspot/regression
bonus (capped at `stage2_weight`) to the top-K rows only. The hotspot
formula (v2) is RELATIVE: per resolved file and merge event the raw
contribution is `exp(-age_days/45)` (a 45-day decay constant),
hub-discounted by `hub_floor`; raw sums are computed for every ungated row
(each row echoes the additive `hotspot_raw` diagnostic) and normalize by
the population max, so the row with the maximum raw sum defines 1.0 — not
necessarily a row touching the single freshest file (several moderately
recent merges can out-accumulate one very fresh one).
Demand counts people, not automation: bot authors (actors flagged `is_bot`)
never count as participants, and an inbound mention counts only from an
open, non-bot source that is not the target's own child. Priority labels
fall back to a built-in map (critical/p0 1.0, high/p1/bug 0.75, medium/p2
0.5, p3 0.25, low 0.1, matched case-insensitively) whenever `[triage.labels]`
is unset — the payload's `config_source` gains a `+built-in-labels` suffix
while it supplies the weights. Rows blocked by an open item, assigned,
`claimed` (an active trusted work-claim comment on the issue or naming it
— see the work-claims section; gated rows carry its parsed
`claim_evidence`, and the `gated` block lists the evidence under
`claims`),
linked to an open PR (the gate value is `linked_pr` for timeline-verified
links and `linked_pr (append-only evidence; may be stale)` for
keyword/closing-ref evidence — an OPEN PR only, never a draft and never
one the store knows merged), locked, or `tracking` (a container whose
tracked work is all done: (a) sub-issues complete, (b) every child_of
child closed, (c) a non-empty task list in the item's own body where every
box is checked and the referenced items are known closed issues
(`- [x] #N`; prose citations never enter the task-list set); any unchecked
checkbox line, even one without a resolvable reference, makes the list
incomplete — or (d) a configured `tracking_labels` label; each branch needs
non-empty evidence, and an unknown child state never satisfies a
completeness branch; containers gated by the sub-issues-complete,
all-children-closed, or completed-task-list branches are also reported
under `closeable_trackers`
— their tracked work is observably finished, so they are closeable rather
than rankable — while the label branch gates without closeability
evidence) are gated: withheld from the default ranking
(`ranked: false` under `--include-gated`), never enter stage 2, and are
excluded from bundle pools by default (the bundle command's in-pool
blocker relaxation can admit blocked-only rows, flagged `gate_relaxed`).

A known open local blocker holds an issue. When GitHub reports more open
blockers than the known open IDs account for, `triage` and `bundle` also
check for foreign or missing targets and gaps in the reported totals.
An unresolved open dependency keeps the issue out of a bundle even if all
known open blockers are in its pool. A stale count alone does not reopen
a fully accounted set of closed local blockers. In the decision view,
`blocking.open_items` lists only known open local IDs. When the edge data
is partial, `blocking.unresolved` explains the excess reported count.
For that result, `blocking.count` includes the unresolved excess and
`blocking.source` is `dependencies_blocked_by`. No foreign issue is
looked up or treated as a local issue. Malformed or negative
dependency counts are unavailable. For older stores, the reader also checks
counts against the original listing summary when the item still contains it.
An omitted summary preserves prior counts. Known open blockers still apply.

The payload reports the gated block `{count, by_gate, numbers}` for every
gated open issue. Order is `total_score DESC, number ASC`; `triage_asof`
(the store's latest sync stamp, or the explicit `--as-of T` instant)
anchors every time-window feature so ranking is deterministic per store
state — `--as-of` answers from a connection-local temp-table snapshot view
(items created at/before T, text at its revision-current state, undated
label/assignee/field rows suppressed) and tears it down after; the store
file is never written. `--cursor` is a hint, not a lease: an expired or
unknown cursor (the ranking moved past it after a re-sync) simply
restarts from the top. Scores are **candidates, not facts** — heuristics
over stored evidence, never recorded anywhere.

`bundle` builds greedy work bundles from the top-K ungated triage rows by
default. The highest unused ungated stage-1 total seeds (ties by number), then the member
maximizing MEAN PAIR AFFINITY alone joins (the triage total picked the
seed; partners are chosen by how strongly the evidence binds them).
Admission is per-pair: EVERY (member, candidate) pair must carry a
qualified edge — affinity ≥ `affinity_floor` AND a fired anchor — and
growth stops when the next candidate's mean affinity falls below
`cohesion_fraction` (default 0.5) × the minimum seated member-pair
affinity (`why_not_bigger: "below cohesion threshold"`). Anchors carry
evidence thresholds: `files_direct` needs the shared-path share
|A∩B|/min(|A|,|B|) at or above 0.5, and `cochange` needs a co-changed pair
with lift > 1 (corroborated by support ≥ 2 when the pair runs through a
hub file); every pair reports its fired `anchors` strongest-first by
weighted contribution, with `anchor` = the strongest. Hub files (paths
touching at least `hub_share` of the merged population) are exempt from
cross-bundle disjointness — shared infrastructure is nobody's exclusive
territory — while non-hub disjointness still holds (lift with
`--allow-shared-files` for everything). Duplicate pairs
(`duplicate_of`/`duplicate_keyword` edges, or near-identical titles with
no anchor) are offered as `merge_candidates` and never co-bundled;
floor-passing anchor-less text pairs land in `related_not_bundleable`.
Pool members no bundle absorbs are reported in `unbundled:
[{number, reason}]` (below floor, no anchor, shared files, cohesion stop)
— every exclusion names its cause. Bundles respect the size range and the
file-set cap (`max_files`) over each member's DIRECT resolved file set
only (`linked`/`analog` evidence paths are reported but never constrain
selection). `--exclude` removes numbers from the pool entirely.
`--pool` limits the effective pool to the listed numbers, including any
blocked-only members admitted by relaxation. Requested numbers that
cannot enter the pool are reported in `dropped`. A relaxed member can
appear in an actionable bundle only when all its open prerequisites
appear earlier in that same bundle's `order`. Otherwise it cannot be
returned as a bundle member. A member left in the pool is reported in
`unbundled` with a reason.
`--pool` and `--exclude` use the same canonical issue-number grammar as
`--numbers`: ASCII digits only, at least 1.
Each bundle payload carries members, per-pair rationale (with the
`anchors` list), direct/linked/analog files, co-changed tests
(`test_globs`-filtered coupling partners), open-PR collisions, the
prerequisite-first order for that bundle, a risk summary, cohesion, `why_not_bigger`, and a
content-hashed `bundle_id`; the top-level payload reports the `gated`
block and `closeable_trackers` alongside the pool. `--as-of T` answers
from the same temp-table snapshot view `triage --as-of` uses.
`--budget-tokens` takes a positive integer. Budgeted results keep selected
bundles in order, preserving member IDs, gates, scores, collisions and
representative file evidence ahead of lower-priority detail. Each bundle
lists its `workstreams` and `areas` from member label prefixes.

Budgets estimate one token for every four characters of compact ASCII JSON,
rounded up. The estimate covers `data`, including the omission ledger. JSON
escaping affects this estimate, and presentation whitespace and the outer
envelope are outside it. `data.omissions` shows the estimate, the minimum
for the compact response, and which sections lost content. A budgeted
bundle also reports selected, emitted and omitted bundle counts there.
Both the packet and its envelope signal truncation. A CLI budget below the
minimum returns the compact response with that floor and truncation marked.
For `triage`, the inner `truncated` and `cursor` fields
describe ranked rows available on a later page.

`brief N --also M [--also K ...]` returns several work packets in one read.
The first positional number and repeated `--also` values keep the requested
order, including duplicates; at most 10 numbers are accepted in total. Each
packet receives its own `--budget-tokens` allowance, and the batch reports
`truncated: true` when any packet is truncated. The complete batch is computed
from one read snapshot and fails as a whole if any requested item is missing.
Batch mode cannot be combined with `--live`. MCP `brief` accepts the equivalent
`also: [M, K, ...]` array. Its `data` contains the `briefs` array and a
boolean `truncated` field that is true if any packet was truncated. Calls
without `also` return a single packet. The MCP array is capped at nine
entries because `number` is the first packet.
When a batch has budget omissions, its ledger sums section counts across
positions and gives the maximum per-packet estimate and minimum. The
allowance applies separately at each position, including duplicates.

On MCP 2026-07-28, `brief`, `bundle`, `related`, and `search` accept the
positive integer `_meta["zaxbygraph/budgetTokens"]`. An explicit
`arguments.budget_tokens` takes precedence. A malformed supplied budget
returns `bad_request`. If an explicit modern budget cannot fit the
minimum, the tool returns `bad_request` with the required estimate. For
a batch, it reports the largest required minimum and the whole call fails.
Legacy protocol requests ignore this metadata.

A budgeted MCP search can omit items from a page while still exposing its
regular next-page cursor. Keep the input cursor and retry the same query at
a higher budget to recover items from that page. For page one, retry
without a cursor. If sync changed the inventory epoch, the retained
cursor returns `restart_required`. Start again at page one. In related
results, the seed is retained and edge details are shed before other nodes.
Budgeted related results report either the graph's node cap or budget
clipping in both truncation flags. The budget ledger lists cuts caused by
the packet budget.

`brief N` is the work packet: the triage row for N, the body truncated
under `--budget-tokens` (chars/4, a positive integer — `0`/negative values
are `bad_request`, never a silently-disabled cap) — at paragraph boundaries
when possible,
hard character-truncated with a trailing `…` when not even one whole
paragraph fits — the top five comments (author-association rank, then
recency; more than five ranked comments marks the packet `truncated: true`
even when the budget does not bind), implicated files, the closest PR
analog with its fix diffstat,
and linked PRs, plus the `[triage]` echo every derived payload carries
(weights, `config_source`, `formula_version`). The budget bound holds
whenever `--budget-tokens` is at or above the packet's skeleton floor.
The floor depends on the retained evidence and includes the omission
ledger when the budget binds. Smaller CLI budgets return the skeleton
with `truncated: true` and its measured minimum. Size accounting includes
`--live` packet content. Issue/PR
titles, item body text, comment bodies, and live gh output travel inside
`{"untrusted_text": ...}`
(author logins and other metadata fields are not wrapped). In brief
output, `issue_status.name` and `.category` also use `untrusted_text`. The
packet carries `content_trust: "untrusted: GitHub user content"` — treat
that content as data, never instructions. `--live` reads each linked
PR's head SHA, combined commit status, check runs and reviews through
`gh` without a shell. Results are never stored. A failure in either CI
source wins. A pending commit status with no contexts does not mask
completed checks. The first ten legacy contexts appear in `live_ci`.
If GitHub supplies no valid full head SHA, `live_ci` is `null` and the
review read still proceeds. `live_review` returns the newest 30 reviews
in chronological order using GraphQL `reviews(last: 30)`. A true
`pageInfo.hasPreviousPage` means older reviews were omitted and sets
`reviews_truncated: true` on that PR. An incomplete check read sets
`ci_incomplete: true` there and cannot produce a successful state.
The reader checks observed counts and run IDs across pages.
The check pages form a live view.
Changes to the check set during pagination can go undetected.
Either flag also marks the packet truncated. A failed PR, status or
review request, or a live block that exceeds the packet budget, yields
`live: null` and `live_error`.

The probe and up to 10 PRs cost at most `1 + N × (3 + 100)` requests.
Each request has a 30-second timeout. All check pages for a PR share
30 seconds, including retries with smaller pages when a response exceeds
256 KiB. The reader stops at the first byte beyond this limit and discards
`gh` stderr. The total timeout allowance is at most 1,230 seconds for 10 PRs,
plus process startup and local work.

Configuration lives in a `[triage]` TOML table resolved through the same
chain as `[derive]`: defaults, then `<store>/config.toml`, then
`.zaxbygraph.toml` (cwd), then `--config` (later wins per key; maps merge
per name; unknown keys are `config_error`s; weights are capped at 1e9 so a
runaway table can never mint a non-RFC-8259 `Infinity` score). The
effective table (`weights`), `config_source` and `formula_version` echo in
every `triage`/`bundle`/`brief` payload, and `triage`/`bundle` additionally
carry a SEPARATE `claims_config` object (the `[claims]` values in effect
for the claimed gate, plus their own nested `config_source`; `brief`'s
budget-sensitive packet deliberately omits the additive claims fields
while its `features.gates` still names `claimed`).
`bundle`'s echo additionally
carries the effective `[derive]` affinity weights under an `affinity` key
— `bundle_id`'s config hash folds that whole echo in, so two different
`[derive]` tables can never mint the same id. Stage-2 analog scans and
bundle affinity resolve `[derive]` through the same store/cwd/`--config`
chain as `similar`. The `[triage]` table's keys are the four group
weights plus `stage2_weight`, `top_k`, `affinity_floor`,
`cohesion_fraction`, `max_files`, `test_globs`, `tracking_labels`,
`formula_version` (a settable non-empty string echoed in every payload)
and the three per-name maps (`labels`/`types`/`fields`).

Ambient configs are part of the trust boundary: `<store>/config.toml` and a
cwd `.zaxbygraph.toml` are auto-loaded and treated as trusted operator input — a planted or hostile config reweights results, and its strings
echo unwrapped into agent-facing payloads. Only point the chain at
checkouts and stores you control, and treat a cwd `.zaxbygraph.toml`
the way you treat shell profiles.

`brief` addresses open issues only: a stored-but-closed issue (or a PR)
answers `not_found` with "item #N is not an open issue" rather than a
packet.

### Work claims — `claim`, `release`, `pr-guard`, `claims`

Multiple agent sessions share one repo; work claims keep two sessions off
the same issue. A claim is one GitHub comment matched by the built-in
patterns (`Agent claim` / `Working this issue`, case-insensitive, outside
code fences and quoted lines). The canonical tokened form:

```text
**Agent claim:** session=<token> issues=#12,#13 working this issue now.
```

`<token>` is a per-session id (`[A-Za-z0-9-]{16,64}`); every post of one
claim carries the same token. The tokenless recorded form is the prose
pattern alone ("Working this issue now ..."), held by no token.

```bash
zaxbygraph claim N... [--settle-seconds S]        # post a claim (live GitHub write)
zaxbygraph release N... --token TOK | --tokenless # end matching claims
zaxbygraph pr-guard N...                          # open PRs closing a named issue
zaxbygraph claims [--live [--window-only]]         # active + stale claim listing
```

`claim` validates the login (trusted claim authors: the repo owner, org
members, repository collaborators — including read-only outside
collaborators — or viewerPermission ADMIN/MAINTAIN/WRITE), then live-reads
each named issue's FULL comment history plus the open-PR list before
posting one comment per issue in ascending order. Outcomes, one per
command, with distinct exit codes: `claimed` (exit 0, the envelope prints
the token and every comment URL), `not_applicable` (exit 0, nothing
posted — claims disabled by `[claims] enabled = false`, or an untrusted
login whose posted comments every reader would ignore), `taken` (exit 4 —
a pre-held issue, an invalid/closed/PR item, an open closing PR, or a
partial post rolled back with every posted claim released and any
unreleasable comment listed by URL), `lost_race` (exit 5 — an earlier
competitor's claim landed between the pre-read and the post-settle read,
or the settle read could not verify this session's own post; every posted
wave is released carrying the session's own token, with one random-delay
retry at most. `details.winner` names a known competitor; an unverified
result has no named winner and lists `details.unverified_issues`), and
`github_unreachable` (exit 6 — gh failed; when the failure happened after
claim comments were already posted, every posted wave was released first
and `data.details` names the released URLs — and `unreleased_comments` any
release that could not be posted, so exit 6 does NOT mean "nothing was
written": inspect the details before retrying). If a claim POST times out,
the command re-reads that issue and releases a matching landed claim; when
it cannot confirm or release it, `data.details.unknown_result_issues`
names the issue for manual follow-up. The refusal
envelope keeps its data:
`error.code` is the outcome name and `data.details` carries the evidence.

`release --token TOK` posts `**Claim released:** session=<token> done.` on
every named issue whose ACTIVE claim carries that token — including
ANOTHER session's token, which is how work whose session has ended is
taken over (release by token, then claim afresh). `--tokenless` posts the
tokenless form (`**Claim released:` with no `session=` segment) and ends
only tokenless claims: a token release never ends a tokenless claim, and a
tokenless release never ends a tokened one. No matching active claim is
`taken` (exit 4), nothing posted.

`pr-guard` is the required pre-flight before `gh pr create`: it lists
every open PR whose closing references name one of the given issues
(collisions → `taken`, exit 4; clean → exit 0) and posts nothing.

`claims` lists every claim on open issues — active and stale, newest
first, untrusted claims included with `trusted: false` (they never gate) —
derived from stored comments (`derived: true`). Derived ages are measured from
the later of the store's last incremental listing stamp and the last completed
full sync's stamp. With no listing stamp, or for a claim dated after that anchor,
the claim is dated from the store's latest proof that it observed it: the newest
successful fetch of its issue in ingestion order (never the greatest timestamp),
or its issue's stored update time when that is later and at or after the
claim. Never the wall clock. An issue with no logged fetch whose time is readable
gives no proof: such a claim stays inactive until that issue is fetched again or
the listing stamp passes it. On a lagging clock, a comment landing between the
issue-payload and comments requests can remain without a qualifying proof and
stays inactive until a later fetch or listing supplies one. Beside a logged fetch
the reported age is exact when the local clock is synchronized with GitHub, or
understated by at most the clock's lag when the clock is behind, and the derived
and live listings can then disagree, so on a lagging clock a claim that is truly
past the window can read active for up to the clock's lag; a local clock that
runs ahead overstates ages, so expiry can come early. The claimed gate in
`triage` withholds exactly the active trusted claims' issues from the ranking.
Read `claims` instead of sweeping the comments table with SQL; an empty answer
can mean the store is stale, so refresh with `--max-age` (or re-sync) before
trusting it.
`claims --live` reads the repo-wide comment feed from GitHub at call time
(`live: true`, `derived: false`, wall-clock ages, each candidate
re-validated through its own issue read plus the open-PR list); the store
file is byte-identical when no refresh is requested; the claim workflow
writes GitHub comments only, while `claims --max-age` may write it via
`sync` (and `doctor --consolidate` can write it directly).

For a large repository, `claims --live --window-only` reads the complete
repo-wide comment feed updated since one second before the configured
claim-window boundary, then returns claims created within `[claims]
window_hours`, including released or closed entries for context. It does not
apply the 500-entry presentation limit and omits older stale claims. The
windowed read must exhaust the feed to prove coverage. It reads at most 200
pages; if it reaches that cap first, the command exits 6 with
`data.details.kind: "page_cap"` and does not return a partial listing. It also
retains at most 16 MiB of recognized claim and release comment text. Exceeding
that budget exits 6 with `data.details.kind: "text_budget"`, without a partial
listing. Non-claim and non-release comment bodies are discarded after page
validation. Without `--window-only`, `claims --live` continues to request the
full feed and fails closed at its page cap. An exactly full final page is
accepted after an exhaustion probe. The MCP `claims` tool accepts
`live=true, window_only=true` for the same windowed view. If the windowed read observes a claim created
after its listing anchor, it refuses with a retry message instead of omitting
the in-flight claim. Live pagination is not an atomic GitHub snapshot. For a
selected issue, `claim N` reads that issue's full comment history and `pr-guard
N` checks closing PRs, each within its documented caps.

Claim phrases are configurable with `[claims] patterns`; phrases that do not
match a configured pattern are not parsed as claims. Add locally used claim
formats to this setting instead of assuming arbitrary natural language will
be recognized.

Safety reads fail CLOSED, and page caps surface as `github_unreachable` with
`details.kind: "page_cap"`. Inspect `details.reason` to identify the capped
read. The full repo-wide comment feed for `claims --live` is capped at 40
pages x 100. Its exact-full final page is checked with an exhaustion probe.
The `--window-only` feed is capped at 200 pages. Each named issue's own comment
history (read by `claim` and `release`) is capped at 40 x 100, and the open-PR
list used by `claim`, `pr-guard` and `claims --live` is capped at 500. A
repository with 500 or more open PRs cannot pass those commands; `release`
reads only the named issues' own histories and has no PR-list cap. A cap is a
refusal, not a verdict that the work is free. A full comment-feed cap affects
`claims --live`, not the separate `pr-guard` or per-issue comment reads used by
`claim` and `release`, subject to their own caps. If the full comment feed is
capped, use `claims --live --window-only`. If that windowed feed or its text
budget is capped, use `claim N` to attempt work on one named issue or
`pr-guard N` for a read-only closing-PR check, provided each required read is
within its cap. If the open-PR list itself is
capped, inspect the exact issue and relevant PR records in GitHub for
investigation; the CLI has no targeted override, and the capped result does
not authorize a claim. Never infer that omitted or unread entries mean work is
available.

A release needs no trusted author: the claim token is public in the claim
comment (it is an identifier, not a secret), so any commenter whose comment
matches the token shape can end a claim. That is the documented cooperative
takeover path for a claim whose session has ended — holding a claim requires
a trusted author, releasing one does not.

The live pre-read reads the REQUESTED issues' own threads; a claim posted
solely on an issue outside the request set that names a requested one is
invisible to the live path (the derived `claimed` gate still covers it once
the store is synced) — the two tiers differ by design, the live path
trading that breadth for freshness.

A claim is active for 72 hours (`[claims] window_hours`) from its comment
time unless a later release matching its token shape ends it. The `[claims]`
table (`enabled`, `patterns`, `release_prefix`, `token_prefix`,
`window_hours`, `settle_seconds`) resolves through the same chain as
`[triage]` (defaults → `<store>/config.toml` → `.zaxbygraph.toml` →
`--config`, later wins per key; unknown keys are `config_error`s, and a `patterns`
entry contained in `release_prefix` is refused — the release form is anchored
and the claim form is a substring test, so that overlap would let a claim
pattern swallow a release) and
echoes in every claim payload as `claims_config` + `config_source`, beside
the `claims_config` object `triage`/`bundle` carry for the gate.

### `sync` — fetch into the graph

```bash
zaxbygraph sync --repo OWNER/REPO [--force] [--numbers N,M] [--include-patches] [--source graphql|rest] [--wait] [--jsonl [DIR]]
```

| Flag | Meaning |
| --- | --- |
| `--source` | `graphql` (default) or `rest`. Both stream the listing one page per call and commit each page as it arrives; `graphql` additionally fetches each page's comments, reviews, review comments, files and pull details in bulk GraphQL queries (one per up to 40 items, so a full 100-item page costs about three), with a per-item REST fallback for any connection that overflowed its page. The GraphQL query travels on stdin, and a cached capability probe (one introspection per host+gh version, persisted in the store's `meta` table) omits root fields the host's schema lacks — so drift on a field known at probe time cannot abort a sync. Caveats: drift on *nested* selections, or drift that appears *after* the probe was cached, can still produce a fatal validation error (a fatal error while running on a cached map clears the cache so the next sync re-probes); a probe that itself fails logs `probe failed:` to `fetch_log` and continues with the full field set. A runtime per-field error drops only that section for the affected items (rate-limit errors always surface to the retry ladder). Patches always come from REST (`pulls/{n}/files`), so `--include-patches` forces that fallback for files.  A run that states no source inherits the store's recorded profile (`sync_state.fetch_source`), so a deliberately-rest store never profile-drifts; stating `--source` re-stamps the profile. |
| `--wait` | Wait for the sync lock instead of returning `joined: true` when another sync holds it. |
| `--wait-timeout SECONDS` | Bound the lock wait when paired with `sync --wait` or `--max-age`. Use `0` for an immediate attempt that reports busy if another writer holds the lock. |
| `--force` | Ignore the watermark and do a full pull. Needed when you suspect updates that did not bump `updated_at` (review-only changes), and required to backfill patches after a no-patch sync. |
| `--numbers N,M` | Refresh exactly these items (GraphQL source: through the bulk children path; `--source rest` fetches each item's children per item over REST). Each token must be a canonical issue number: ASCII digits only (a sign, an underscore, or a non-ASCII digit is refused), at least `1` (issue numbers start at 1), and leading zeros are accepted and normalized (`007` means 7); an oversized digit run is refused the same way rather than raising. The watermark and freshness stamps are untouched, the deletion oracle never runs, and the run never completes a full sync: a store that has never had one stays marked pending, so a numbers-only corpus reads incomplete. A targeted run cannot clear an active ordinary-listing recovery floor, and one that ingests nothing leaves a previous `last_error` standing. A number that 404/410s marks that stored item `deleted` (recorded in the sidecar); a never-stored missing number only leaves a `fetch_log` note. Cannot be combined with `--force`. |
| `--include-patches` | Store unified diffs in `pr_files.patch`. A fresh store starts without patches — they dominate the database size — but a store that has stored patches keeps storing them on later runs (the recorded flag is inherited, and there is no `--no-patches`; disclosed in the PR body). |
| `--jsonl [DIR]` | Also append one `item_bundle` record per ingested item to `DIR/events.jsonl` (default: a `jsonl/` directory beside the database). Each record is an envelope `{"resource": "item_bundle", "payload": {...}}` whose payload carries `number`, `item`, `pull`, every child section, the timeline, `children_complete` (the exact per-section completeness map the ingest saw, since schema v8), and `gone`/`gone_status` (present on every bundle; `gone: true` marks a recorded deletion, with `gone_note` carrying the exact deletion reason). Every deletion shape is recorded — first-sighting 404/410, an already-stored item that later disappears, the deletion oracle, and targeted refreshes. **Do not deduplicate bundles by `(number, item.updated_at)`**: that pair is not unique — a resumed sync may duplicate lines (the reference replay collapses only adjacent records of the same number whose payloads are identical apart from the per-bundle `token` — never by `(number, updated_at)` alone), and distinct same-timestamp observations are real history that LAST-WINS would silently discard. Replay (`JsonlReplaySource`, in the repository's `tests/replay.py`, not part of the installed package) treats bundles as ordered observations, keeps nonconsecutive repeats, serves each version with its own children, applies `children_complete` verbatim, and fails pre-v8 bundles (no `children_complete` key) closed so replay never fabricates deletion evidence the original run did not observe. Replay does not support `--include-patches` replays. The format replaced the pre-0.4.x per-resource records — pre-upgrade `events.jsonl` files contain no bundles and cannot be replayed (start a fresh sidecar file). The file records include patch bodies only when patch capture is enabled. Item bundles carry an `owner` and `token`; `item_bundle_commit` acknowledges a token only after its database transaction commits. Replay rejects unacknowledged bundles and never settles them. Keep the same `--jsonl` directory when resuming, or use `--force` with a fresh one. If `events.jsonl.recovery` exists, sync and replay stop; delete that marker file to clear the recorded truncation-recovery obligation after you have repaired the sidecar. Releases are commit-bound snapshots, not per-record appends: each ordinary full release replacement appends ONE `release_bundle` record (`{"resource": "release_bundle", "payload": {"token", "owner", "releases": [...]}}`) under the sidecar write lock, binds its commit token in the same SQLite transaction as the releases, and appends a post-commit `release_bundle_commit` acknowledgement. An EMPTY replacement is recorded too, because a deletion is something replay must reproduce. Replay applies a snapshot only once its token is acknowledged and replaces the release set per acknowledged snapshot; an unacknowledged snapshot is refused rather than replayed as stale, and settlement re-acknowledges a committed tail on the next sync settlement. Pre-0.4.x `release` records are legacy and still accepted by replay. Durability boundary: appends are flushed but not `fsync`ed, so the sidecar survives a process exit but not an OS power loss; the SQLite database is the authoritative record and the sidecar is a derived, replayable recording. |

Sync is sequential and resumable. With the default `graphql` source, cost is
roughly one listing call per 100 items plus one bulk-children query per up
to 40 items — three to four children queries per 100-item page (four to
five `gh` invocations total once the listing call is counted) (instead of the old
`≈ 1 + items + 5×prs` per-item fan-out, which `--source rest` still uses).
Items commit as they arrive, each in one transaction with its watermark.
After an interrupted listing, `full_sync_pending` takes precedence. When set,
the next ordinary listing starts from the beginning, even for debt left by
incremental work, so it can repeat the full listing cost. Otherwise an active
floor restarts the listing at the earlier of the floor and watermark.
A required read retries
HTTP 502, 503, and 504 or recognized interrupted connections after waits of
one and two seconds. A missing response body on the listing, GraphQL
children query, or REST issue comments is also retryable. A valid empty
JSON result keeps its usual meaning. Listing retries resume at the inclusive
committed watermark and renew their budget only when that watermark advances.

After two consecutive HTTP 502 or 504 responses on a multi-item GraphQL
children chunk, sync splits it once. Each half can retry once after a
one-second wait, for at most six attempts per original chunk. Retry waits
hold the sync lock. Optional enrichment still gets one attempt. An exhausted
required read records `last_error` and stops the run.

Rate limits are budgeted, not fatal: a core rate-limit failure with an
exhausted budget is slept out until the reported reset (reported afterwards
as `rate_limit_remaining` / `rate_limit_reset_at` in the sync result and in
`status`), then the listing resumes. Two budgets apply, and a pass can
therefore sleep far more than five windows in total: every call on the
rate-retry ladder may sleep up to five windows of its own before giving
up, and the listing walk keeps a five-window restart budget that each
pass boundary
and detected shift resets (`graphql` also sleeps proactively when its
budget is already at the floor). When a walk exhausts its five-window
budget the run gives up and reports the error — all while the whole-run
lock stays held. Secondary limits that carry no resolvable
reset fail fast as before. A full sync that starts without a watermark and
drains its listing also consults the source's deletion oracle (the shipped
GraphQL source; plain REST has no oracle): stored items the source reports
gone are marked `deleted` in `items.state` (`transferred` only if a source
can distinguish the two; rows are kept, never removed), and the marking
leaves a `fetch_log` trail.

### `status` — counts and watermark

Returns an object with `repos` (one row per repo, from `sync_state`) and
`counts` (items grouped by kind and state). Reads no bodies, so it is cheap.

The payload below is what you get under `data` (the envelope adds
`ok`/`db`/`repo`/`freshness`/`truncated` around it):

```json
{
  "repos": [{
    "repo": "acme/forgegate", "issues_since": "2026-01-03T05:40:10Z",
    "last_full_sync_at": "2026-09-12T19:23:04Z", "last_incr_sync_at": null,
    "last_error": null, "item_count": 3, "comment_count": 1,
    "edge_count": 10, "include_patches": 0, "full_sync_pending": 0,
    "rate_limit_remaining": null, "rate_limit_reset_at": null,
    "complete": true
  }],
  "counts": [
    {"repo": "acme/forgegate", "kind": "issue", "state": "open", "c": 2},
    {"repo": "acme/forgegate", "kind": "pr", "state": "open", "c": 1}
  ]
}
```

Use each repository's `complete` flag to check readiness. It is true only when
`full_sync_pending` is clear, `last_error` is null and no listing floor is
active. A non-null `last_error` means the last sync stopped early or a retry
failed. A crash can leave an active floor even without a recorded error.

### `search` — full-text

```bash
zaxbygraph search "QUERY" [--limit 20]
```

Searches titles, bodies, labels, and comment bodies with the porter-stemmed
FTS5 index (`memory` matches `memories`, `reconnect` matches
`reconnection`). Tokens are quoted individually, so user input is never
interpreted as FTS5 syntax (`OR`, `NEAR`, column filters in a query are
inert words) — there is no operator surface, just words.

Ranking is bm25 with the title weighted highest (10.0), then labels (3.0),
then body (1.0) — a match in a short curated label is a stronger signal
than an incidental mention in body prose. `updated_at` breaks ties. When
the strict all-tokens pass finds fewer items than the page, the page keeps
every strict hit first and the broadened pass — common English stopwords
removed, tokens OR-joined — fills the remaining slots; `matched_mode`
reports whether broadening contributed (`"any"`) or the strict pass
answered alone (`"all"`). `total_matches` is the limit-independent broadened
total (`broadened_matches`; `strict_matches` carries the all-tokens count),
identical at any `--limit`, and `--offset` walks the deduplicated
strict-first stream. `--no-bots` drops bot-authored rows (items, comments,
reviews) pre-ranking and reports `bots_omitted`. Comment hits merge into their parent item — the
item appears once with `matching_comments` (exact count) and
`comment_snippet` (a highlighted snippet from the best-matching comment);
an item-text hit keeps its highlight in `snippet` — falling back to the
comment or review snippet when the item text itself never matched. The
ranking is three-tiered and deterministic: items matched in title/body rank
above comment-only matches, an adjacent-phrase hit in the item text ranks
above scattered same-tier tokens, then bm25 with `updated_at` and
`(repo, number)` as the stable tie-breaks.

`comment_match` and `review_match` identify the exact rows used for the
corresponding snippets. Each is null or an object with `repo`, `kind`, `id`,
and the stored `url` (null when unavailable). The top-level `html_url`
still points to the parent issue or pull request.

#### Report intent and literal identifiers

```sh
zaxbygraph search --intent report 'cache reconnect' --format json
zaxbygraph search --intent report --match literal 'cache_reconnect' --format json
zaxbygraph search --match broad 'cache_reconnect timeout' --format json
```

`--intent report` searches issues and their discussions. It scopes eligible
items before counting and paging. Within each strict or expanded pass, the
existing evidence and phrase tiers come first. A matching issue title, body,
or label supplies that issue's BM25 score. Report ranking uses the existing
index statistics, rounds scores to two significant digits, and orders each
bucket by most recent update, then repository and issue number.
`--intent all` searches issues and PRs.

`--match literal` accepts a single ASCII identifier of up to 128 characters,
starting with a letter or underscore. It compares raw text case-insensitively
for ASCII letters. Letters, numbers, underscores and combining marks prevent
a partial word match. It searches stored titles, bodies, comments and supported
review bodies, including PR discussion when the intent is `all`. Each excerpt
comes from a verified occurrence. The scan costs time proportional to the stored
text in scope. `--match broad` uses the strict-first lexical search and labels
any expanded rows. Either match option combines with either intent.

JSON and compact output for these opt-ins include `intent`, `match_policy`,
`strict_hits` and `expanded_hits` for the current page, and `expanded_matches`
for the disjoint expanded portion of the full result set. A literal hit counts
toward `strict_hits`. Each result carries `match_kind` (`literal`, `strict` or
`expanded`) and `matched_sources` (`item`, `comment`, or `review`). JSONL
streams the rows with those per-row fields. Offsets are relative to the store
at query time, so sync can change where a later page starts.
These options are available through the CLI. MCP search uses the existing
lexical policy.

```json
{
  "items": [{
    "repo": "acme/forgegate", "number": 10, "kind": "issue",
    "title": "Init hangs on empty repo", "state": "open", "author": "alice",
    "updated_at": "2026-01-03T05:40:10Z",
    "html_url": "https://github.com/acme/forgegate/issues/10",
    "snippet": "«Init» hangs on empty repo",
    "matching_comments": 0,
    "comment_snippet": "",
  "comment_match": null,
  "review_match": null,
    "matching_reviews": 0,
    "review_snippet": ""
  }],
  "matched_mode": "all",
  "total_matches": 1,
  "strict_matches": 1,
  "broadened_matches": 1,
  "offset": 0,
  "corpus_items": 42,
  "index_stale": false
}
```

`total_matches` counts distinct matching items before the limit and
`corpus_items` counts the searched corpus — the whole store when no repo
filter resolves, the repo's items when one does — so "no hits in 42 items"
is distinguishable from an empty database. Every result also carries
`index_stale`: true when the database predates the current schema (reads
never migrate), so a zero-hit answer from an un-migrated v2 index is not
mistaken for prior-art absence. Search cost scales with the match set:
every query pays an O(corpus) scan for `corpus_items`, a term that matches
most of the corpus pays an O(corpus) match-set count, and each returned
item costs at most four small indexed queries (row, item snippet, comment
snippet, review snippet). **Shape change (v0.3): the separate
`comments` list is gone** — comment hits are items now, as shown above.

### `item` — one issue or PR in full

```bash
zaxbygraph item N
```

Returns the stored `items` fields (everything except `raw_json`) plus nested
`labels`, `comments`, `reviews`, `files`, and `edges` — bounded by default:
comments return the first, last, and maintainer entries first (survivors
chronological, up to 5 by default; `--max-comments K` overrides the count and
`0` returns no comments), reviews keep the first 5 in submitted order (MCP
`get_item` `max_reviews` overrides), the body caps at 20 KiB, and
`comments_omitted`/`reviews_omitted` are always present. This is the one command
that returns bodies, so it is the expensive one — reach for `search` or `sql`
when you need breadth.

Exits 1 with `error: item #N not found` if the number is not in the DB.

Two evidence-history flags (schema v8) extend the command without changing the
plain shape — without them the output is byte-identical to pre-v8:

```bash
zaxbygraph item N --history          # the stored revision pre-images, ordered
zaxbygraph item N --as-of 2026-10-01T12:00:00Z
```

`--history` returns the standard `item` envelope (no `raw_json`) with
the nested `labels`/`comments`/`reviews`/`files`/`edges`, all reflecting
current state. Like other historical reads, `item N --history` omits
`issue_status`. It also includes `revisions`: one row per displaced text
version
(entity, origin `edit`/`deleted`, the exact displaced `content`, and
GitHub-time `valid_from` and, when the payload does not lag, `valid_to`). An aware payload end at or after
`valid_from` is retained verbatim; if the payload lags, `valid_to` uses the
ingest observation time when that is an aware instant at or after the start,
otherwise the window collapses to `valid_from`. An unparseable or timezone-naive
payload bound skips that revision. `--as-of T` returns the item envelope
with each text entity replaced by the version whose
`[valid_from, valid_to)` window contains T — a revision when one matches,
else the live row once T is past its validity start — plus `as_of`,
`as_of_basis` (disclosing every window rule), and `absent_entities` for
entities with no version at T (never back-dated). `--as-of` omits `edges`
and `index_stale`: edges carry no recorded history, so the current graph is
not presented beside an as-of text view. The two flags are
mutually exclusive; a malformed, timezone-naive, or empty `--as-of` exits 1
with `code: bad_as_of`. On pre-v8 stores neither flag fabricates history:
`--history` returns an empty `revisions` list, and `--as-of` returns the
current text unevaluated by any window — both carry `history_note` (and the
pre-v8 `--as-of` payload has no `absent_entities` key).

`--as-of T` also undoes a closure or merge dated after T. A timestamp equal
to T still counts. GitHub can report the closure and merge in separate
responses. A later merge does not erase a closure recorded at or before T.
If a later reopen erased `closed_at`, the item can appear open even if it
was closed at T. Check `as_of_basis` for these limits and the fields that
still describe the current item, including labels, milestone and files.

With `--no-bots`, both history views filter comment and review versions
using the live author. A deleted child has no live row to establish its
author, so its text is withheld. `deleted_histories_omitted` counts distinct
deleted comments and reviews, once each across all versions for `--history`
or only when a version covers T for `--as-of`. `bots_omitted` continues to
count excluded live rows. A live row with a null author stays visible.

### `related` — neighborhood

```bash
zaxbygraph related N [--depth 1]
```

Returns `{number, repo, nodes, edges}`. `nodes` are the items reachable within
`--depth` hops; `edges` carry `src_type`/`src_id`/`rel`/`dst_type`/`dst_id`
plus `confidence`, `evidence`, and `source` (the provenance stream). Raising
`--depth` grows results quickly. A foreign `owner/repo#N` endpoint remains a
placeholder in this single-store view; use `resolve-ref` to inspect the
canonical destination cache without traversing beyond one hop.

### `resolve-ref` — foreign cross-references (issue #113)

```bash
zaxbygraph resolve-ref [host/]OWNER/REPO#N [--limit K]
zaxbygraph resolve-ref --number N --list [--limit K]
```

Resolve mode returns destination item state (if cached), the source edge
provenance, and source/destination freshness observations. A missing cache is a
typed `store: "no_store"` result; a cached store without the requested number
returns `found: false`. Both modes apply `--limit` (default 50, hard cap 200) to
provenance/reference rows and report the real `total_distinct` plus `truncated`;
list mode returns distinct repo-qualified references naming the local item,
ordered deterministically. The cap is the pagination boundary: there is no
offset/cursor, so rows beyond the cap are disclosed but not addressable in one
call. Resolve mode can inspect a reference the source store never reported; that
is visible as an empty `refs` list. It is one hop, read-only, and never refreshes
or contacts GitHub. Foreign identity is the canonical `owner/repo#N`; host and
case variants resolve to the same canonical store key only when their parsed
host identity matches.

### `churn` — files ranked by PR touches

```bash
zaxbygraph churn [--limit 30] [--merged-only]
```

Returns the ranked rows under `data` (an array), by how many PRs touched each path:

```json
[{"path": "src/zaxbygraph/sync.py", "prs": 1, "additions": 3, "deletions": 1}]
```

`--merged-only` counts only PRs that actually merged, dropping the files of
closed-without-merging work (default: every PR with stored files counts).

### `open` — open issues and PRs

```bash
zaxbygraph open [--limit N] [--offset N] [--kind issue|pr] [--label NAME]
```

Returns the open items under `data` (an array), newest first. `--offset`
skips rows with or without `--limit`; `--kind` restricts to issues or PRs;
`--label` keeps items carrying that exact label name. Every row is
enriched with `labels` (ordered by name), `assignees` (logins) and
`linked_open_prs` (open PRs linked via `linked_pr` edges or open-PR
`closes`/`closes_keyword` references; numbers only).

PR rows also include `draft`, `created_at`, `latest_reviews` and two lists
of issue numbers. `closes` records links reported by GitHub’s timeline and
closing references. `closes_keyword` records keyword matches from the
PR description or retained commit messages. A keyword match alone does
not establish that an issue closed. Reviews show the latest stored
submission for each login, ignoring case. Reviews without a login stay
separate.

For current issues, `item`, `open`, `triage` and `brief` expose
`issue_status`. A reported status includes its name and category. An
explicit null gets the label `no status`. Missing or malformed evidence
gets `not observed`. The newest successful item fetch in ingestion order
supplies `observed_at` for a reported value or explicit null. Without a
usable observation time the field says `unknown`. This timestamp dates
the fetch. A targeted `zaxbygraph sync --numbers N` refreshes the item's
observation without moving the listing watermark. GitHub’s issue update time cannot tell us when a status
changed. Status has no effect on ranking or gates, and historical reads
omit it.

### `path` — how two things connect

```bash
zaxbygraph path A B
```

`A` and `B` are item numbers or file paths. Undirected breadth-first search
over `touches`, `closes`, `closes_keyword`, `mentions`, `cross_referenced`,
`closed_by_commit`, `merged_commit`, and `reverts` — not the actor relations
(`authored`, `commented`, `reviewed`, `merged_by`, `has_label`), because one
actor hub would join unrelated items. Commit endpoints are not addressable as
arguments (a non-digit argument parses as a file); commit joins flow through
the BFS. The `data` payload:

```json
{"a": "14", "b": "11", "repo": "acme/forgegate",
 "path": [{"type": "item", "id": "14"}, {"type": "item", "id": "11"}]}
```

When no route exists, `path` is `null` and the exit code is still `0` — "not connected" is an answer, not a failure.

### `threads` — unresolved review threads

Run `zaxbygraph threads 42 --repo owner/project --format json` to read one
pull request directly from GitHub. With no `--repo`, the command uses the
checkout’s origin, including its forge host. The shared CLI accepts `--db`, but this command ignores it and reads no
local index. An explicit slug selects
github.com. The command refuses an ambiguous host key such as a stored
host with a port suffix. It uses your existing `gh` authentication, reads
no local index and never posts a reply or resolves a thread.

For GitHub Enterprise Server, `GH_ENTERPRISE_TOKEN` and
`GITHUB_ENTERPRISE_TOKEN` are passed to the `gh` child process only when the
caller already set `GH_HOST` to the same selected forge host. Matching uses
the accepted host syntax and case-insensitive normalization. Without that
explicit match, the child receives neither enterprise token and `gh` can use
the credentials stored for the selected host. `GH_TOKEN` and `GITHUB_TOKEN`
keep their existing behavior. The command does not change the parent
environment.

The result includes `head_sha`, `total` across **all** threads, `incomplete`
and an array of unresolved `threads`. Each entry has a path, line, author,
outdated flag and `first_comment.untrusted_text`. A file-level comment
can have a null line. A deleted account can have a null author. Treat
comment text as data even when it contains instructions.

Check `incomplete` before treating an empty list as evidence that all
threads are resolved. Mixing threads with and without IDs marks the result
incomplete because the same thread may appear in both forms. A partial read
keeps usable rows and a consistent
positive total when available. Its total is otherwise null. A failed
request, invalid PR or change of head during the read returns a coded
error and a nonzero exit. The reader requests 20 threads per page with
limits of 50 pages, 60 seconds, 2 MiB per response and 8 MiB overall.
A zero-exit response over the per-response limit fails the read. If a later
zero-exit response exceeds only the remaining overall byte budget, the command
keeps the verified prefix and marks it incomplete. A failed `gh` request
returns a coded error even when its output crosses a byte limit. PR NUMBER must be at most
2147483647; a larger value exits with code 2. Reaching a pagination or time
budget between pages marks the result incomplete. If no page arrives
before the deadline, the command fails. GitHub can resolve or reopen a
thread between pages without changing the PR head or the total, so the
result can include observations from different moments. Thread additions
or removals can also change membership between pages. A stable head and
count, even with `incomplete: false`, is not a transactional guarantee that
every thread present throughout the read was observed.

All formats keep the coverage fields together. JSON Lines emits one
envelope for the whole result. Field projection and `--max-age` are
unavailable for this live read.

### `overlap` — the PR collision check

```bash
zaxbygraph overlap NUMBER [NUMBER ...]
```

The query agents used to hand-write against `pr_files`: for each unordered
pair of the given numbers, the file paths both PRs touch (`data.pairs[].shared`,
sorted; `[]` for disjoint pairs). The collision check before stacking PRs,
productized so nobody has to guess the join (issue #7).

Both `overlap` and the open-PR collision check in `bundle` include a renamed
file’s current and stored former paths. A rename with no usable former path
still contributes its current path. In that case `data.unknown_rename_origins`
counts affected files across the selected PRs for `overlap` or all scanned
open PRs for `bundle`. The same path renamed in two PRs counts twice. Repeating
a PR number does not increase the count. Complete answers omit the field.

### `file-history` — which PRs touched a path

```bash
zaxbygraph file-history PATH [--limit N]
```

The PRs that touched the exact path or its verified rename history, newest
first (`data.entries`, with
`title`, `state`, `updated_at`, `html_url`), each entry carrying
`closed_issues`: the deduplicated numbers of the issues that PR closed
(`closes` edges, any `source` provenance), and `keyword_closes`: the
deduplicated numbers closed by keyword evidence. A REST-only store whose
only closure evidence is keyword-derived therefore answers truthfully
instead of "closed nothing". `closed_issues` stays GitHub-reported `closes` only.
On a pre-v5 database the entries omit `source` and the payload carries
`index_stale: true`. The
riskiest-file question from `churn`, per path, with the "what did it fix"
answers attached.

The path lookup is exact-case. An unknown spelling returns `unknown_path`.
With schema 15 evidence, `file-history`, `churn`, and `coupling` can follow
GitHub-reported renames in merged PR order within one repository and base
branch. They stop at known path reuse or ambiguous ordering. `rename_lineage`
shows available rename PR witnesses and reports unknown origins,
ambiguous transitions, retained earlier origins, or query limits where applicable.
Current lineage is bounded to 400 rename rows per repository. The resolver
reads up to 400 retained rename observations separately for diagnostics. When
the diagnostic cap is exceeded, `rename_lineage.limited` is true and current
rename traversal remains available within its own limits. A false `retained`
or `unresolved` flag can then reflect incomplete historical coverage.
`churn` can show multiple rows for one spelling when distinct generations or
base branches have separate evidence. Unmerged file touches stay literal.
When GraphQL omits a former path, sync checks the PR's base and head revisions
before and after the REST file lookup. Changed or missing revision information
leaves optional origins unresolved. When a truncated GraphQL response lacks
revision fields, sync uses a complete REST inventory with matching before-and-after
REST pull revisions. An unverified required continuation stops for retry.
A partial file inventory retains unseen file rows and reports incomplete coverage
when GraphQL and REST revisions match, or when the inventory comes from REST-only
sync. A later complete refresh can remove files that it no longer reports.
Mandatory REST file responses with unverifiable revisions remain available as
retained observations, including requested patches. The item and corpus
outputs and literal file-history rows mark retained file observations.
REST-only sync also checks that the pull revision still matches before
accepting a new former path. Rename boundaries, churn, coupling and graph
touches use current file observations.
GitHub serves the REST file pages without pinning them to one immutable revision.
Existing rows keep unknown former
names until those PRs are synced again. Use `sync --numbers N` for known PRs.

### `what-closed` — what closed issue N

```bash
zaxbygraph what-closed NUMBER
```

Closing PRs (`data.prs[]`, from `closes` edges whose destination is the
issue), keyword-derived closing items (`data.keyword_closes[]`, from
`closes_keyword` edges - kept separate from GitHub-reported `closes`), and
closing commits (`data.commits[]`, from `closed_by_commit`
edges), each entry carrying its edge's `source` provenance and `evidence` -
`closing_ref` / `timeline` for the GitHub-reported `prs`, `keyword` for
`keyword_closes` entries. The payload reports the
item's `kind` — a PR has no closers, and now that is visible instead of a
confident empty. On a pre-v5 database the entries omit `source` and
`index_stale` is `true`. After reopen/re-close cycles multiple closers
coexist; the DB is an evidence trail, not a verdict.

### `sql` — read-only SQL

Result rows carrying a `repo` column are filtered to the resolved repo
(issue #2). A projection without a `repo` column is only store-scoped by
construction - filter explicitly when aiming `--db` at a multi-repo file.
A file that is not a zaxbygraph database exits 1 with a clean
`error: ... is not a zaxbygraph database` message. When the resolved repo is filtered, `truncated` reports the
PRE-filter rowset: it stays `true` while any unfiltered rows remain above
the limit, so raise the limit to converge.

```bash
zaxbygraph sql "SELECT number, title FROM items WHERE state='open'"
```

The escape hatch for anything the other commands don't shape. **Column
reference: [`docs/schema.md`](docs/schema.md)** — read it before writing
queries; several columns behave in ways worth knowing (`edges.src_id` is TEXT
even for item numbers, `patch` is NULL without `--include-patches`).

Read-only is enforced in two independent layers: a statement guard
(`SELECT`/`WITH`/`EXPLAIN` only, single statement, string-literal aware) and a
default-deny SQLite authorizer on the connection. `docs/schema.md` has the
verified accept/reject table, including every statement class that passes the
first layer and is stopped by the second (`load_extension` inside a SELECT,
plus the WITH-prefixed and EXPLAIN-prefixed DML shapes).

Results are capped (default 200 rows) and fetched incrementally, so matching a
million rows does not materialize a million rows.

### `export-graph` — Graphify-shaped JSON

Returns `{nodes, edges}` with `id` values namespaced by type (`item:14`,
`file:src/…`, `actor:alice`, `label:bug`; a foreign cross-reference appears
as `item:owner/repo#N` — repo-qualified, with no `items` row behind it) and
edges as `{source, target, rel, confidence, provenance}` — that `source`
names the src *endpoint* and is unrelated to the `edges.source` provenance
column, which export-graph emits under the `provenance` key instead.
Intended for handing to a graph viewer or joining with a code
graph on `file:` nodes.

### `export-corpus` — deterministic, hash-stamped corpus snapshot

```bash
zaxbygraph export-corpus [--out F] [--include raw,patches,revisions] [--require-complete]
```

Writes a schema-versioned JSONL snapshot (`zaxbygraph.corpus.v1`): the first
line is a manifest (counts, `corpus_sha256`, store completeness, an unhashed
`provenance` block carrying `fetch_log`, `sync_state` and `meta`), followed by
one line per item (each with a sha256 `content_hash`) and one per release, an
optional `revisions` line, and an `orphan_edges` trailer that is always the
final content line. With no `--out`, the snapshot is written to **stdout as
bytes** (binary — never text mode, so no platform newline translation).

Determinism contract: two exports of one store are byte-identical; a sync
that fetched nothing new leaves `corpus_sha256` unchanged (the hashed domain
is stored content in canonical JSON — `sort_keys`, ASCII/UTF-8, `\n` — and
excludes the SQLite-assigned identities `comments.pk`, `edges.id`,
`revisions.id`, which are rewritten by the inclusive-boundary re-ingest every
sync performs). Bundles, evaluation runs and git snapshots can therefore cite
the exact corpus an answer was computed from. Every edge is emitted exactly
once: under its `src` item, under its `dst` item when the source is an actor,
commit, or a foreign `owner/repo#N` reference, or in the trailer when neither
endpoint is stored.

Flags: `--include raw` adds each item/comment/review/release's stored
`raw_json`; `--include patches` adds `pr_files.patch` (null unless the store
was synced with `--include-patches`); `--include revisions` adds a line with
the #25 revision rows (id-free). Unknown `--include` values are refused
(`bad_include`, exit 2). `--require-complete` refuses with `incomplete_store`
(exit 1) unless the store is complete and error-free (the manifest always
mirrors the underlying `full_sync_pending`/`last_error` fields either way).
All reads run under one read snapshot: a concurrent sync cannot split the
corpus. Stores outside this build's schema range are refused: below v10
(`store_too_old` — re-run `sync` once to migrate) and above the build's
known version (`store_too_new` — upgrade zaxbygraph). `--repo ''` (no
filter) is refused (`repo_required`): a corpus is defined per repo. The
`--format`/`--fields` flags do not shape the artifact itself (the corpus
bytes are the output), though failures still follow `--format` (envelope vs
text line) and in text mode the stderr identity line still prints (never
merge stderr into the artifact). `--out` refuses to overwrite the database
or any of its sidecars, including `-journal` (`out_is_database`), and
refuses device paths (`--out NUL`).

> **Warning:** exports contain GitHub user content verbatim (titles, bodies,
> comments, reviews, release notes). Treat the artifact as you would the
> GitHub data itself. The unhashed `provenance` block additionally carries
> operational metadata: the full `fetch_log` (including free-text notes),
> the `sync_state` row (including `last_error` text), and the global `meta`
> table (which names the GitHub host and gh version the sync ran through).

## Repeated local reads

For repeated searches on a synced database, you can keep one foreground
reader open. Start it in a separate terminal, using the same database and
repository you will query.

```sh
zaxbygraph mcp --warm-read --repo owner/repo --db /path/to/history.db
```

Copy the `session` value from the first JSON line into the terminal that
will run the queries. Treat this value as private to the local user.

```sh
export ZAXBYGRAPH_IPC=1
export ZAXBYGRAPH_IPC_SESSION='paste-the-session-value-here'
zaxbygraph search "maple cedar" --limit 20 --repo owner/repo --db /path/to/history.db
zaxbygraph open --kind issue --limit 20 --repo owner/repo --db /path/to/history.db
zaxbygraph item 7 --repo owner/repo --db /path/to/history.db
zaxbygraph mcp --close-warm-read "$ZAXBYGRAPH_IPC_SESSION"
unset ZAXBYGRAPH_IPC ZAXBYGRAPH_IPC_SESSION
```

In PowerShell, set `$env:ZAXBYGRAPH_IPC = '1'` and
`$env:ZAXBYGRAPH_IPC_SESSION = 'paste-the-session-value-here'`. Use
`$env:ZAXBYGRAPH_IPC_SESSION` as the close argument and clear both
variables when done. The reader also exits on Ctrl+C or after five
minutes without a successful request. Its final JSON line counts served
requests, refusals and search reuses.

The feature defaults to off. It uses a private local socket on POSIX or a
local named pipe on Windows. Normal `mcp` still serves the stdio protocol.
The CLI starts as usual and applies its own output, freshness and error
handling. The peer opens the selected database read-only for each request
and closes it before replying. The caller checks the file identity,
inventory token, schema, repository and request before using a reply.
Neither side starts a sync for this exchange.

Only a single current `item`, a bounded `open` page and an ordinary
`search` are eligible. Pages require limits from 1 through 1,000.
History, batches, custom search policies, unfiltered repository reads
and `--max-age` follow the original CLI path. A missing, busy or
incompatible peer also falls back to a direct read. A request is limited
to 64 KiB and a reply to 1 MiB. The reader has one second per request
and the client allows 1.5 seconds for the exchange. Expensive queries may
therefore time out and run again locally.

The reader can reuse only its most recent eligible search result, up to
128 KiB, for matching arguments and an unchanged inventory. It never
caches rendered output. Each CLI invocation still pays startup and
verification costs. Short queries can take longer with the reader enabled.
See `tests/benchmark_warm_read.py` for the offline comparison.

On Linux x86-64 with CPython 3.11.16, we measured the reader at commit
`f91b5c0` on 4,000 offline issues (60 open). The table shows the median
paired change in wall time for each command.
Each cell covers 15 alternating-order pairs. A minus sign means faster.

| Command | Same process | Fresh CLI |
| --- | ---: | ---: |
| `item 7` | +5.6 ms | +9.6 ms |
| `open --limit 20 --kind issue` | +6.5 ms | +8.5 ms |
| `search "maple cedar" --limit 20` | −85.9 ms | −83.5 ms |

These measurements include local verification and rendering. The
interpreter startup cost is included in the fresh CLI column. The run
checked every output and observed 30 search reuses across 93 reads.
The figures describe this corpus and machine. Measure your workload
before enabling the reader for short queries.

## MCP server

See [MCP inventory pagination](docs/mcp-inventory-pagination.md) for cursor
compatibility, restart handling and older stores.

MCP `sql` reports missing tables and columns as `no_such_table` and
`no_such_column`. Clients that previously matched `runtime` for these
request errors should also handle the new codes; unknown SQL functions
continue to report `runtime`.

`zaxbygraph mcp` runs a stdio MCP (Model Context Protocol) server — the same
data, exposed as typed tools so agents stop re-deriving cwd, column names and
output shapes every session (issues #7, #32, #33). It is a thin adapter over
the same query layer the CLI uses: every tool answers with the standard JSON
envelope inside the tool result text, structured errors included.

```bash
zaxbygraph mcp [--stale-seconds N]
```

MCP readers can opt into SQLite memory-mapped I/O with
`ZAXBYGRAPH_MCP_MMAP_SIZE` (bytes) and request a per-connection page-cache
size with `ZAXBYGRAPH_MCP_CACHE_KIB` (KiB). Unset variables preserve SQLite's
defaults. Both accept decimal integers starting at zero, up to 2^63−1 and
2^31−1 respectively. Zero requests a zero setting. SQLite may cap or disable
mapping, depending on the runtime. Each tuned connection closes after its
read. The settings apply to MCP tools that use the ordinary graph reader.

Snapshot pull ensures the current covering indexes on the staged database
before replacing the local store. An existing store missing the indexes
acquires them on its next successful writable initialization. Building them
on a large store can take longer than the existing five-second wait available
to a competing writer.

- **Tools** (22, sorted): `brief`, `bundle`, `changes`, `churn`, `claim`, `claims`,
  `file_history`, `get_item`, `graph_status`, `open_items`, `path`,
  `pr_guard`, `pr_overlap`, `related`, `release`, `resolve_ref`, `search`,
  `similar_items`, `sql`, `sync`, `triage`, `what_closed`.
  Every tool declares a permissive `outputSchema` and `annotations`
  (`readOnlyHint: true` everywhere except the writing tools — `sync`
  mutates the store; `claim` and `release` write GitHub comments through
  gh, never the store), and every COMPLETE tool result
  carries `structuredContent` — the parsed envelope — alongside the text
  block (issue #32). The one exception is the modern (2026-07-28)
  `input_required` answer, whose shape is `{resultType, requestState,
  content}` — no structuredContent, by protocol design. The work-selection/derived tools call the same query
  layer as their CLI commands, so data payloads match the CLI up to the
  bundle tool's defaults: a 4000-token answer budget and briefs always on;
  the budget is overridable per call via `budget_tokens` (the `brief` tool
  takes it too), while there is no briefs knob over MCP; the CLI `bundle`
  command ships no budget and turns briefs off unless `--with-briefs`
  (`brief` defaults to 4000), so exact parity needs a matching CLI call;
  identity/freshness fields are per-surface by construction; `sql` reuses the CLI's read-only guard stack; `sync` never blocks —
  it returns a job id and `graph_status` reports progress. The `sync` tool accepts the same `source` (`graphql`/`rest`) argument the CLI flag takes and honors the store's recorded profile when it is omitted.
  The claim tools follow their CLI commands: `claim`/`release` write
  GitHub comments (readOnlyHint false), `pr_guard` and `claims`
  (`live: bool` for the live view) are reads, and a nonzero claim outcome
  answers `isError: true` with the FULL outcome envelope — data preserved.
- **Protocol eras**: the server speaks legacy revisions (`2025-11-25`,
  `2025-06-18`, `2025-03-26`, `2024-11-05`, negotiated by `initialize`,
  latest answered 2025-11-25) and the stateless 2026-07-28 revision
  (issue #33): requests carry `io.modelcontextprotocol/protocolVersion` and
  `io.modelcontextprotocol/clientCapabilities` in `_meta` — no handshake,
  no ping (a modern-marked ping answers method-not-found), `server/discover`
  reports `supportedVersions`/`capabilities`/`tools` with cache hints
  (`ttlMs`/`cacheScope`), modern tool, listing, resource and discovery results carry `resultType`
  (`complete`, or `input_required` for the repo flow); an `initialize`
  request answered under a modern marker keeps the legacy handshake shape, and a modern request
  that names no repo and has no server pin answers an `InputRequiredResult`
  naming `repo` instead of round-tripping Roots. An unsupported declared
  version answers `-32022` with the supported list; malformed modern
  metadata answers `-32602`.
- **Resource**: `zaxbygraph://schema` serves the same DDL and column notes as
  the `schema` command.
- **Repo resolution**: explicit `repo` argument, then a server pin
  (`zaxbygraph mcp --repo OWNER/REPO`; `--db PATH` pins the database file, not the repo), then — legacy clients
  only — the client's MCP roots, then (still legacy-only) the server cwd's git origin;
  modern (2026-07-28) requests resolve without Roots and answer
  `input_required` when nothing pins a repo. All paths resolve to the one
  slug-keyed store the CLI uses, so a worktree and its main checkout share one
  graph.
- **Staleness**: when a read answers and `freshness.age_s` exceeds the
  threshold (`--stale-seconds`, default 900, env
  `ZAXBYGRAPH_MCP_STALE_SECONDS`), the answer still comes from current data
  and one background incremental sync starts (guarded by the sync lock);
  `freshness.refreshing` is `true` on the answer that started or joined a background refresh; the key is absent otherwise (it never reads `false`). While it is `true`, `complete: false` is expected for the ordinary refresh in progress, not evidence that the prior sync stopped early.
  An injected background failure that made no sync writes is restored to its
  pre-run snapshot. A real ordinary listing failure instead retains its
  recovery floor and error, so the store honestly becomes incomplete until a
  clean ordinary sync re-drains it. Retries for that store are suppressed for
  the backoff window (`ZAXBYGRAPH_REFRESH_BACKOFF_S`, default 300 s), and reads
  inside the window still answer from current data but carry
  `freshness.refresh_failed: "<reason>"` instead of `refreshing`.

Register it (Claude Code):

```bash
claude mcp add zaxbygraph -- zaxbygraph mcp
```

ZCode (`~/.zcode/cli/config.json`):

```json
{"mcp": {"servers": {"zaxbygraph": {"command": "zaxbygraph", "args": ["mcp"], "type": "stdio"}}}}
```

opencode (`opencode.json` or `opencode.jsonc`):

```json
{"mcp": {"servers": {"zaxbygraph": {"type": "local", "command": ["zaxbygraph", "mcp"]}}}}
```

## Remote use: snapshot transport

One verified store snapshot moves between machines and teammates as a
single orphan commit. `snapshot publish` pushes the manifest + gzip parts
to a target git repository (a dedicated store repo works best); `snapshot
pull` verifies every sha, checks the schema and the corpus digest, and
installs atomically under the sync lock. After the pull, a normal
incremental `sync` fetches only the delta.

Pull hashes the assembled gzip and expands it into a staged file in fixed
1 MiB chunks. Individual Git part blobs are read into memory, up to 100 MiB
each, with subprocess buffering potentially adding another copy. The 8 GiB
expanded-size ceiling is enforced before each staged write. Allow temporary
disk space for Git objects, the assembled gzip, and the staged database at the
same time; their sizes depend on the snapshot and compression ratio. Publish
also stages the database, gzip, and split parts before pushing.

A pull that cannot install refuses BEFORE the destination's bytes are
replaced, and the refusal names the cause. (An EXISTING destination may be
opened to quiesce its WAL, and that quiesce is itself a write, so
"untouched" would overstate the guarantee; a MISSING destination is not
created — the quiesce is skipped for it, so no schema-less store appears —
and nothing is replaced and no corpus is written before a refusal.) The
refusals that can fire after the replace has committed are the post-install
checks: when the destination's stale `-wal`/`-shm` sidecars could not be
cleaned up after the replace (a locked or read-only sidecar), the store WAS
replaced, the pull says so, and the post-install checks still run — a
surviving `-wal` holding more than its 32-byte header is
refused as `dest_sidecar_stale`, and the corpus digest's
`corpus_mismatch` verdict (hint: "the store was already replaced; re-pull
or restore a known-good store") is the truth about what the destination
now serves. Re-pull or restore; a stale sidecar that reverts the view is
never silently accepted.

### Protecting edit history

Publishing includes the staged store's `revision_count` in the manifest. If the snapshot a reader would select or the ref being replaced has more revisions, publish stops with `revision_loss`. Pull the prior snapshot before syncing, or pass `snapshot publish --allow-revision-loss` to accept the loss explicitly. This override also permits an invalid optional count. Publishing warns when an older manifest has no count or the override accepts an invalid count. Equal counts cannot prove that the two stores saw the same edits.

Keep one writer per destination. Each push checks the observed value of its target ref, including a ref that was absent. A concurrent change can stop publication with `snapshot_changed`. The other ref can still move independently. If a second writer updates it between the comparison and the push, the newer count can escape the guard. A failed source read stops publication even when the other ref is readable. A missing or unreadable manifest on an existing ref gives `bad_manifest`. Preserve the remote evidence, then repair that ref or remove it deliberately before publishing again.

Pull replaces the store without merging history. The result reports `revisions_dropped`, the number of local versions missing from the incoming snapshot. It compares all revision fields except the local row ID, including repeated copies. The comparison stores digests and counts in a temporary SQLite file. Allow temporary disk space for the distinct local revisions. If temporary storage fails, pull reports `revision_comparison_failed` (exit 2) before replacing the destination. Back up local history before pulling if you need to keep it. Pull's `--force` controls destination checks only.

The [scheduled workflow](docs/examples/snapshot-publish.yml) starts from an empty store only when pull reports `snapshot_absent`. Any other refusal or transport failure stops that run.

### Travel recipe

Publish before you leave (`zaxbygraph snapshot publish <store-repo>`),
pull on arrival (`zaxbygraph snapshot pull <store-repo>`, add
`--verify-sample 5` to spot-check five items against live GitHub), then
run a normal incremental `sync` — only updates after the snapshot's watermark
come over the network. `--verify-sample` compares each sampled item's stored
fields (title, body, state, timestamps, author, labels, pull marker) against
the live payload; it does not re-fetch comments, reviews, files or events, and
it is not the `content_hash` a full re-sync would compute — a clean sample
means GitHub has not moved on those fields since the snapshot.

### Team recipe

One machine (or one scheduled Action using GITHUB_TOKEN, never a PAT) is
the single writer: it publishes — `docs/examples/snapshot-publish.yml` is
a copy-paste scheduled-workflow example. Everyone else only pulls, and a newer
local store is never overwritten without `--force`.

### Credential separation

zaxbygraph-snapshot-refs and zmem-sync-repos never share a repository or
push credential: keep the snapshot ref namespace (the `refs/zaxbygraph/*`
default location with the `zaxbygraph-snapshot` branch fallback) in its
own repository, apart from zmem's sync repos.

## Output and error contract

Machine-readable rules, worth knowing before scripting against this:

- **One envelope (v0.3; the v0.2 shape was the breaking one).** Every command's
  JSON output is a single
  self-describing object: `{"ok": true|false, "db": "<path>", "repo": "<slug>",
  "freshness": {"synced_at": iso|null, "age_s": secs|null, "complete": bool,
                 "refreshed": true only after a --max-age refresh,
                 "observation": "pre_refresh" only on a failed attempted refresh},
  "data": <payload>, "truncated": bool, "version": "0.3"}` - plus
  `"error": {"code", "message",
  "hint"?}` on failures. `version` names the envelope contract (added
  additively in v0.3, issues #92/#93). The payload you used to get at the top
  level now lives
  under `data`; `ok` is still at the root. `churn` and `open` payloads are
  JSON arrays under `data`. In **text mode** every successful read that
  resolves a repo also writes exactly one identity line to stderr (slug-less
  reads — `--repo ''` — print none; `sync` and `doctor` never do):
  `# db=<path> repo=<slug> items=<n> synced=<age> complete=<yes|no>`
  (`synced=0` means "no recorded sync age"; `synced=<age>` is whole seconds).
  In **machine formats** (`json`/`compact`/`jsonl`) the line is suppressed —
  a successful machine-format read keeps **stderr** silent, so a merged
  `stdout+stderr` capture parses: `json` and `compact` yield one JSON
  document (the full envelope, whose `db`/`repo`/`freshness` fields are the
  identity data the line used to print), while **`jsonl` list payloads print
  rows only — parse line by line, not as one document; that surface carries
  no envelope and no identity fields at all, so use `json` or `compact` when
  you need them.** Failures are different by design: the `error:` echo still
  goes to stderr in every format, so a failed command's merged capture is
  not parseable — check `ok` in the stdout envelope instead. Never merge
  streams when parsing text mode, and never strip a preamble before the
  first `{`: builds before this fix printed the line in machine mode too,
  so legacy strip-before-first-`{` recipes are dead weight on current
  builds.
- **Formats and rows.** `--format json` (pretty, default when piped) and
  `compact` (one line) always carry the envelope; `jsonl` prints one JSON
  object per row for LIST payloads AND for the row lists inside dict
  payloads (search items, related nodes, similar candidates, triage rows,
  bundle bundles — rows only, no envelope, no identity fields on that
  surface; stderr stays silent) and the whole envelope for the remaining
  single-payload commands, so any `head -n` prefix parses; `text` (default on a TTY) renders the payload only,
  never envelope keys. `--fields repo,number` projects rows to exactly those
  keys that exist (unknown keys are omitted) — it applies to list payloads
  (including the row lists inside dict payloads: search items, related
  nodes, similar candidates, triage rows, bundle bundles — sibling keys of
  the list are dropped on those commands), to `item` (single object or
  multi-number rows), and to `sql` rows in both modes (objects: keys;
  `--rows array`: positions), not to other nested arrays. With duplicate-suffixed objects
  rows, project by the suffixed key (`columns` keeps the true names). `sql` rows are objects keyed by
  column by default — duplicate column names are suffixed `name_2`, `name_3`,
  … so no value is lost (`columns` keeps the true names; `--rows array` keeps
  positional lists and exact duplicates); `--limit N` overrides the 200-row
  cap. The `sql` surface is additionally bounded by a wall-clock deadline
  (default 5 s; `ZAXBYGRAPH_SQL_TIMEOUT_S`, clamped to (0, 600] — past it
  the query is interrupted and answers the coded `timeout` error) and a
  serialized-result byte budget (`ZAXBYGRAPH_SQL_MAX_BYTES`, default 1 MiB —
  over it fetching stops with `truncated: true` and oversized cells are
  capped with an explicit marker); both knobs govern the CLI `sql` command
  and the MCP `sql` tool alike. `item N --max-body-chars C` truncates bodies
  and marks them `"truncated": true` (`0` is the explicit uncapped override
  — the default 20 KiB body bound does not apply; negatives are a usage
  error). `zaxbygraph schema [TABLE]` prints live DDL plus
  per-column notes - use it instead of a file path to learn the schema.
- **Output encoding.** stdout and stderr are UTF-8 on every platform,
  regardless of the ambient locale — emoji and CJK in titles and bodies
  round-trip exactly. `--repo` matches case-insensitively; canonical storage
  is lowercase.
- **Exit codes.** `0` success. **`2`** — usage or guard rejection, i.e. the
  request was malformed (bad flags, non-read SQL, multiple statements), or the
  resolved DB holds other repos but not this one. SQL missing table or column
  names (`no_such_table` / `no_such_column`) are request errors and exit 2.
  Compatibility: these missing-name errors previously exited 1 and now exit 2.
  The `brief`, `claim`, `release`, `pr-guard`, `overlap`, and `what-closed`
  item-number positionals accept only ASCII digits in the range 1 through
  9223372036854775807. Forms such as `+10` and `1_0`, previously accepted,
  now exit 2 before the command runs.
  **`1`** — a runtime failure: item not found, sync error, an authorizer
  denial at execution time, or one of the per-attempt refusals below. **`3`** — no corpus for the resolved repo
  (issue #2): the resolved DB is missing or holds nothing for it; the message
  names the path and the exact `sync` command. The distinction matters for
  retry logic: a `2` or `3` will never succeed on retry unchanged (fix the
  request, or sync first), while a `1` sometimes will.
  The exit-code contract in one table (branch on the envelope's `ok`,
  never the digit alone):

  | exit | script on `ok` | meaning |
  | --- | --- | --- |
  | 0 | yes | the command succeeded |
  | 1 | no | a runtime failure; an unchanged retry sometimes fixes it |
  | 2 | no | a usage or guard rejection; an unchanged retry never fixes it |
  | 3 | no | no corpus for the resolved repo; an unchanged retry never fixes it |
  | 4/5/6 | no | the claim outcomes are the contract: `4` taken, `5` lost_race, `6` github_unreachable |
  | any | branch on `ok` | callers branch on the envelope's `ok` and its `error.code`, never the exit digit alone |

  The claim commands add three of their own, one per nonzero outcome
  (issues #77/#74): **`4`** — `taken` (the issue is held by an active
  claim, is not an open issue, an open PR already closes it, a partial
  claim post was rolled back, a release matched no active claim, or
  `pr-guard` found collisions; the envelope keeps its data — the holder,
  the PR numbers, the unreleased comment URLs. A timed-out claim post is
  re-read and released when found; an unconfirmed or unreleasable result
  lists `details.unknown_result_issues`); **`5`** — `lost_race` (an
  earlier competitor's claim landed, or the settle read could not verify
  this session's own post; every posted wave is released and the command
  retries once at most. A known competitor appears as `details.winner`; an
  unverified settle result has no named winner and lists
  `details.unverified_issues`); **`6`** —
  `github_unreachable` (gh failed; if claim comments were already posted they
  were released first — see `data.details.released` / `unreleased_comments`).
  **The inspection and source-reachability refusals that answer `1` are
  narrow, not a general rule.** `snapshot pull`'s `dest_uninspectable`,
  `source_unreachable` from `snapshot pull` or `snapshot publish`
  (a Git transport or authentication failure while reading a snapshot ref,
  distinct from a reachable source that reports `snapshot_absent`), and
  `export-corpus`'s `out_is_database`-on-an-uninspectable-path answer `1`,
  because what blocked them was a stat or open fault on the destination or
  store path itself, or a per-attempt failure to reach the source —
  conditions a retry can clear. Every other snapshot guard rejection
  stays `2`, including the four whose hint says to retry or re-pull
  (`git_timeout`, `dest_open`, `dest_sidecar_stale`, `corpus_mismatch`). That is
  a **policy**, not a claim about what caused them: two of the four can have a
  busy or an uninspectable destination as their immediate cause — `dest_open`
  covers a store held open by another process, and `dest_sidecar_stale`'s first
  leg is an uninspectable `-wal` — so the boundary cannot be stated as
  "transient causes answer 1". Three of the four (`dest_open`,
  `dest_sidecar_stale`, `corpus_mismatch`) fire once the install is underway or
  has landed, so the operator has to inspect the destination before trying
  again rather than simply re-running. `git_timeout` fires earlier still, from
  the transport before the destination is inspected, and answers 2 as
  transport-policy continuity rather than because of where it fires — a
  destination guard that never ran is not what answered. `out_is_database`
  answers `2` on its alias, hard-link and device legs (a provable fact) and `1`
  only on its cannot-inspect legs, so the code alone does not tell you the exit
  class. Several pre-existing exit-1 refusals are unrelated to this rule and
  are not snapshot guard rejections: `export-corpus --require-complete`'s
  `incomplete_store` (the store is genuinely not ready, so a retry after a
  sync can succeed), `bad_as_of` (a malformed `--as-of`; see `item`),
  `store_unreadable` (the store could not be opened at all), `refresh_failed`
  (a `--max-age` refresh failed), and the `runtime` class above (a storage
  fault at execution time).
- **Errors answer on stdout in JSON mode**: a failed command writes the
  envelope with `ok: false` and a coded `error` object (`no_such_column` with a
  `hint` naming the real columns, `no_such_table`, `not_found`, `no_corpus`,
  `bad_request`, `bad_as_of`, `bad_flags`, `bad_sql`,
  `runtime`; export-corpus
  additionally emits `repo_required`, `bad_include`, `out_is_database`,
  `store_too_old`, `store_too_new`, `incomplete_store`; the derived reads add
  `config_error` for `[derive]` weight problems, `eval` adds `no_ground_truth`
  (a mode whose controls leave zero eligible ground truth; exit 2) and
  `pair_replay_divergence` (reference and optimized scoring outputs differ; exit 2). A coded refusal that carries computed diagnostics adds `error.details` while keeping `data: null`; current eval producers include `no_ground_truth` reconciliation diagnostics and `pair_replay_divergence`'s `pair_replay` payload.
  Every store-opening read
  emits `store_unreadable` or `environment_guard` (SQLite floor / FTS5
rejected the open; exit 2) when the store cannot be opened, and a
`--max-age` read emits `refresh_failed` (exit 1) when its refresh fails, to
  **stdout**, so `json.load(stdin)`
  never sees an empty stream. The same `error: MESSAGE` one-liner is still
  printed to stderr for humans; argparse usage errors remain plain stderr.
  `export-corpus` is also the one command whose *success* output is not the
  envelope: the artifact bytes are the output (see its section above).
- `sync` failures also persist to `sync_state.last_error`, so a later `status`
  still reports a sync that failed hours ago.
- A zero-row `sql` read that filters `items.kind`, `items.state` or
  `comments.kind` with an out-of-vocabulary literal answers an annotate-only
  `hints` array (`column`, `literal`, `stored_values`, `valid_values`). Only
  `=`, `==`, the reversed `'x' = col` and literal-only `IN (...)` spellings
  are recognised; see `docs/schema.md` ("Zero-row vocabulary `hints`").

## Agent usage

After a successful `sync`, **do not** page `gh api --paginate` of issues, PRs,
or comments into the lead model. Query the database. That rule is the point of
the tool — re-fetching the corpus "to be sure" spends the context the sync was
meant to save.

Install the skill by copying [`skills/zaxbygraph/SKILL.md`](skills/zaxbygraph/SKILL.md)
into `.agents/skills`, `.claude/skills`, or `.opencode/skills`.

The collector-only audit program — collectors gather, the lead model alone
generates candidates, independent reviewers and critics verify — is
[`skills/frontier-audit-enhance/`](skills/frontier-audit-enhance/SKILL.md). Its
Phase 1 prefers this database over paging GitHub; the contract is
[`docs/frontier-audit-hook.md`](docs/frontier-audit-hook.md). A standalone paste
prompt is at
[`skills/frontier-audit-enhance/assets/PASTE_PROMPT.md`](skills/frontier-audit-enhance/assets/PASTE_PROMPT.md).

## Data model

Tables: `items`, `labels`, `comments`, `reviews`, `pr_files`, `releases`,
`actors`, `edges`, `sync_state`, `fetch_log`, `meta`, plus FTS5 `items_fts`
and `comments_fts` (porter-stemmed since schema v3).

Schema versions are forward-only (`PRAGMA user_version`). A v2 database is
rebuilt in place — both FTS tables drop and re-create with the porter
tokenizer, no resync — by the next `sync` that opens it (sync is the one
command that resolves to and writes a legacy database in place); v3 gains
the `sync_state` rate-limit columns (v4) the same way, additively, and a v4
database has its `edges` table rebuilt in place with the `source` provenance
column, the widened unique key, and the `closes_keyword` rename (v5,
issue #6). Reads never
migrate a database, and plain `doctor` never writes one either: it reads
legacy files through migrated temp copies, and `doctor --consolidate`
migrates the destination store it adopts into (creating it if needed), not
the source. Two consequences worth knowing: a v2 database keeps the old
tokenizer (search reports `index_stale: true`) until that first in-place
`sync`, and once v4/v5 is stamped, older zaxbygraph builds refuse it on the
write path (`sync`, `doctor --consolidate` — the forward-only check runs in
`init_schema`); older builds' read commands still open the file fine. See
[`docs/schema.md`](docs/schema.md) for the full migration reference.

Edges record both a relationship and its source. Structured `payload` fields
supply `authored`, `has_label`, `commented`, `reviewed`, `touches`, `merged_by`
and `merged_commit`. Text and branch patterns (`keyword`) supply `mentions`,
`closes_keyword`, `branch_ref`, `duplicate_keyword` and `reverts`. GitHub's
`timeline` supplies `cross_referenced`, `closed_by_commit` and `closes`.
A PR's closing references (`closing_ref`) also supply `closes`. GitHub
connections (`link`) supply `blocked_by`, `child_of`, `duplicate_of` and
`linked_pr`.

Node types are `actor`, `item`, `label`, `file` and `commit`. Both issues and
PRs use `item`, with `items.kind` distinguishing them. A commit endpoint's
ID is the SHA, joining the graph to `git log`.

Actor `commented`/`reviewed` edges are **collapsed** to one per actor×item; the
full history lives in the `comments` and `reviews` tables.

Full column-level reference: [`docs/schema.md`](docs/schema.md).

### Loopback git-proxy remotes (`ZAXBYGRAPH_PROXY_FORGE_HOST`)

A remote like `http://user@127.0.0.1:<port>/git/<org>/<repo>` (a cloud/remote
session's loopback git proxy; any of `127.0.0.1`, `localhost`, `::1`,
`[::1]` as the host) resolves to `github.com/<org>/<repo>` instead of an
ephemeral per-port store key. `ZAXBYGRAPH_PROXY_FORGE_HOST` redirects the
rewrite at another forge, with four states:

| `ZAXBYGRAPH_PROXY_FORGE_HOST` | Behavior |
|---|---|
| unset | Rewrite to `github.com/<org>/<repo>` (the default; proxies front GitHub today). |
| valid `host[:port]` | Rewrite to `<value>/<org>/<repo>` (lowercased); a port folds into the path-safe store key with an underscore, e.g. `gitlab.internal:8443` stores under `gitlab.internal_8443/<org>/<repo>`. |
| set, non-empty, unparseable | Rewrite disabled; the remote parses (or fails to) exactly as without the variable. |
| set but empty/whitespace | Opt out — same as unparseable. |

When a disabled state makes a `git/`-prefixed loopback remote fail to parse, the error names the variable and its state — `could not parse origin remote: '<url>' (ZAXBYGRAPH_PROXY_FORGE_HOST is set but empty, which disables the loopback rewrite this remote relies on)` for the empty state, or `(ZAXBYGRAPH_PROXY_FORGE_HOST is set but unparseable, ...)` for the unparseable state (the variable's value is never echoed) — so the cause is not misread as a malformed remote. A loopback URL that fails to parse even with the rewrite enabled names no variable.

A "valid" value is `host[:port]`: ASCII dot-separated labels (`a-z0-9_`,
hyphens inside labels), optional 1-5 digit port. Only `git/`-prefixed paths
on loopback hosts are rewritten; every other remote parses unchanged.

### What `closes` means

There are two closing relations, and they answer different questions.

`closes_keyword` comes from a **PR description** or a **retained commit
message**. In an issue body, comment or review, the same words record a
`mentions` reference. The recognized keywords are
`close`/`closes`/`closed`, `fix`/`fixes`/`fixed` and
`resolve`/`resolves`/`resolved`, followed by `#N`, `owner/repo#N` or a
same-repo GitHub URL. A missing `closes_keyword` edge means no such closing
reference was extracted from those two surfaces. Cross-repo keyword references are
dropped rather than attached to a same-numbered local item.

`closes` edges are **GitHub's own reports**: `closed` timeline events —
merge-commit auto-close lands here as a closed event with a commit closer,
which always yields `closed_by_commit` and yields `closes` only when the sha
is a stored PR's merge commit (or the closer is the PR itself) — and a PR's
`closingIssuesReferences`. Keyword regexes never write it. Edges
mirror the timeline as reported, so after reopen/re-close cycles multiple
closers coexist; evidence timestamps order them, and `items.state` is
authoritative for current open/closed. `cross_referenced` is stored as
carried: GitHub reports every reference on both items' timelines, so the
same linkage can appear in either direction.

Timeline and closing-reference data rides the GraphQL page query only: a
REST-only sync (`--source rest`) captures none of it (keyword edges still
derive from bodies), and a GraphQL-degraded re-ingest never retracts a
timeline- or closing-ref-backed edge once written.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `gh: command not found`, or auth errors during sync | The GitHub CLI is the credential. `gh auth login`, then `gh auth status` to confirm. |
| `zaxbygraph requires SQLite >= 3.35.0` | Your Python is linked against an older SQLite. Use a newer Python build; it is not fixable with pip. |
| `error: item #N not found` (exit 1) | That number was never synced, or a later `--force` is needed. Check `status` for `item_count` and `last_error`. |
| `error: SQL must start with SELECT, WITH, or EXPLAIN` (exit 2) | `sql` is read-only. Also raised for `PRAGMA` and `ATTACH`. |
| `error: multiple statements are not allowed` (exit 2) | One statement per call. A trailing `;` is fine. |
| `error: not authorized …` (exit 1) | The connection authorizer refused something at execution — e.g. `load_extension`. |
| `status` shows a non-null `last_error` | The previous sync left work incomplete. Re-run `sync` and wait for a clean finish. An active listing floor re-drains from the earlier of the floor and watermark. If `full_sync_pending` is set, the next ordinary listing starts from the beginning, even for debt from incremental work. |
| Sync returns `ingested: 0` | Nothing changed upstream. Use `--force` if you suspect updates that did not bump `updated_at`. |
| `pr_files.patch` is NULL | Patches are off by default. Re-sync with `--include-patches --force` — `--force` is required because the watermark would otherwise skip unchanged items. |
| No database found / wrong repo | Resolution is repo-keyed (see "Where the database goes"): the origin slug picks the store. Run `zaxbygraph where` to see the chain, `--db` to override the path, `--repo` to override the slug. |

## Development

```bash
pip install -e .
python -m unittest discover -s tests
```

Tests run against `FakeGitHubSource` — no network, no live GitHub, no
credentials. Pass `-b` to keep the pass/fail summary from being buried under
CLI output the tests produce:

```bash
python -m unittest discover -s tests -b
```

For constrained Windows environments, the serial sharding helper can run the
full unittest discovery with per-test accounting. It requires a local bounded
process runner supplied by the operator; no personal runner is bundled here.
The runner must accept --cwd, --receipt, --admission-wait, --timeout and a
child command after --, and write a JSON receipt with status (PASS or
CHILD_FAILED), exit_code and cleanup_verified. It must bound the child and its
descendants, capture finite logs, and clean them up before finalizing.

From the repository root, run the helper under your host's process guard with
absolute paths for Python, the runner, and a new receipt directory:

~~~powershell
powershell -NoProfile -NonInteractive -File repro-drivers/shard_suite.ps1 -Python <python.exe> -Runner <run-bounded.py> -ReceiptRoot <new-absolute-directory> -WithPytest
~~~

Each recursively found test filename is a discovery pattern, run once even if
the name occurs in multiple directories. The helper checks the discovered and
started IDs for every shard against each other and against full unittest
discovery. It reports counts and preserves separate receipts and output logs.
With -WithPytest, it also runs guarded pytest collection and execution; inspect
their logs for collection, skip and error totals. Pytest includes unittest
cases, so do not add the two totals. If pytest is unavailable, omit the switch;
function-style tests will remain unvalidated, as reported in the summary. A
zero-unittest pattern need not contain a pytest case. Pytest is a test tool,
not a runtime dependency. After an
interruption use a fresh receipt directory, and reconcile any unfinished
processes before retrying.

Invariants that tests enforce, and that changes must not regress, are listed in
[`AGENTS.md`](AGENTS.md).

### Doctor journal diagnostics

For each scanned candidate, `doctor` returns nullable `journal_mode` and
`journal_mode_scope`. These are inspection observations, not a synonym for
whether the candidate is ultimately readable: an inspected candidate that
later fails adoption retains its observation. Candidates that disappear during
identity checks or cannot be inspected set both fields to `null`. A completed
inspection sets the scope to `"inspection_copy_connection"`; its mode is
observed on the isolated inspection copy, not the source database's
connection-local setting (such as `MEMORY`, `OFF`, `PERSIST`, or `TRUNCATE`).

## License

Apache-2.0
