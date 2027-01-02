# Changelog

## [Unreleased]

- **#211 / #212** Live operations, including snapshot sampling, refuse a
  canonical store whose host conflicts with the resolved repository host.
  Enterprise environment tokens require a matching original `GH_HOST`; the
  comparison accepts case differences and preserves public token behavior.

## [0.11.0]

- **#154 / #155** Budgeted bundles retain selected issues and cohort evidence
  ahead of rejected pairs. Bundle and brief results report what a budget
  omitted and the compact minimum. MCP 2026-07-28 clients can send a budget for
  brief, bundle, search or related. CLI projections can opt into diagnostics.
- **#193** Eval adds deterministic `--sample` and `--pair-replay` diagnostics,
  including visibility, attribution, operation costs, and coded refusal details.
- **#164** Start an optional local foreground reader with `mcp --warm-read`.
  Set `ZAXBYGRAPH_IPC=1` and `ZAXBYGRAPH_IPC_SESSION` to the printed session
  ID to opt in to repeated `item`, `open` and `search` reads. Unsupported
  requests and unavailable or stale replies fall back to a direct read.
  Use `mcp --close-warm-read SESSION` to stop the reader. The published
  performance measurements cover Linux only. Open queries also use a SQLite
  planner hint in both direct and warm-reader paths.
- **#226, #227** Open PR rows show draft state, creation time, closing
  references and the latest reviews. Current issue reads distinguish an
  explicit empty status from missing evidence and report the observation
  time when the fetch log supports it.

Durable full-sync resume and commit-bound `events.jsonl` sidecar replay on schema v16. The #229 scope includes durable skip memory, item and release bundle tokens, and replay settlement. The 22-tool registry digest remains
`eaea70c3f7908cb56ae4b527fdf5f41b26bb10fd2c5d902b2701a46e245c787b`.

- **#229** A resumed full sync no longer re-fetches the details the same
  attempt already completed. A new `sync_attempt_items` table records one
  skip-memory row per observation occurrence, scoped to the attempt id in
  `sync_state.full_sync_attempt`; a resumed run skips an item whose details
  are already persisted-complete while the deletion oracle still sees the
  complete listing. `sync_pending.torn_occurrence` preserves the delivery
  ordinal a torn observation tore at, so the torn retry records at that
  ordinal. Pre-v16 stores keep current behavior (no skip).

- **#211 / #212** Store discovery normalizes supported GitHub remote forms and
  keeps Enterprise host keys separate. Live reads use the bound host. Origins
  that contain an ambiguous SSH alias receive a diagnostic.

## [0.10.0]

PR file rename evidence on schema v15. The 22-tool registry digest remains
`eaea70c3f7908cb56ae4b527fdf5f41b26bb10fd2c5d902b2701a46e245c787b`.

- **#162** File history, churn, and coupling follow verified PR file renames.
  Older rows keep unknown previous paths until refreshed.

## [0.9.0]

Revision-safe MCP inventories on schema v14. The 22-tool registry digest
remains `eaea70c3f7908cb56ae4b527fdf5f41b26bb10fd2c5d902b2701a46e245c787b`.

- **#152 / #153** MCP search, file history and open-item continuation tokens
  are now bound to one store revision and request. Restart the inventory
  when a token expires or the store changes. Sustained sync activity can
  require repeated restarts, including refetches with equivalent values.
  Use a consistent backup for an uninterrupted walk. Sync upgrades older
  stores before they can serve continuations. See the [MCP inventory
  pagination guide](docs/mcp-inventory-pagination.md).
- **#111** `brief N --also M` (and MCP `brief` with `also: [M, ...]`)
  returns up to ten ordered packets, preserving duplicates, from one read
  snapshot. Each packet has its own budget; batch output reports whether any
  packet was truncated, fails atomically when an item is missing, and cannot
  use live GitHub data. Calls without `--also`/`also` keep the single-brief
  response shape.
- **#125** Live claim listings can request the complete configured claim window
  with `claims --live --window-only` on repositories whose full comment feed
  exceeds the safety page cap. The windowed feed is bounded to 200 pages and
  16 MiB of recognized claim/release text, includes released and closed entries
  for context, and is not an atomic GitHub
  snapshot. It refuses with a retry message if it observes a claim created
  after its listing anchor. Exactly exhausted feeds at the cap are accepted,
  while incomplete feeds fail closed with `details.kind: "page_cap"`; the text
  budget refusal uses `details.kind: "text_budget"`. The
  skill uses `details.reason` to distinguish full-feed, window-feed and
  open-PR-list caps, and documents the limits of each recovery path. The
  existing `[claims] patterns` setting is the supported way to recognize additional
  claim phrases, including `Claiming for active work`.
- **#118** The `brief`, `claim`, `release`, `pr-guard`, `overlap`, and
  `what-closed` item-number positionals now require canonical ASCII digits in
  the signed 64-bit positive range. Previously accepted forms such as `+10`
  and `1_0` now fail with a usage error. MCP `sql` reports missing tables and
  columns as `no_such_table` and `no_such_column` instead of `runtime`; clients
  matching `runtime` for those errors should also handle the new codes.

## [0.8.0] - 2026-12-01

Resolve stored repo-qualified foreign references on schema v13 (no schema change;
22-tool MCP registry digest `eaea70c3f7908cb56ae4b527fdf5f41b26bb10fd2c5d902b2701a46e245c787b`).

- **#113** Add read-only `resolve-ref` / `resolve_ref` one-hop resolution and
  bounded listing of foreign cross-references, with destination cache state,
  provenance, and per-store freshness. Missing caches remain typed; no network
  calls or refreshes are triggered.

## [0.7.0] - 2026-11-30

Cursor-based evidence change feeds and schema v13. The feed versions material
item and evidence changes per repository, exposes bounded CLI and MCP reads,
and invalidates cursors safely across retention, replacement, restoration,
actor fanout, and tracker-capacity fallback.

The 0.7.0 MCP registry contains 21 tools; its pinned registry digest is
`3e37e8900557388b96f10d3e426fcdf0e93286b0fa3cfeb6339447e2c8b30147`.

- **#110** Added resumable compact change notifications with explicit coverage,
  open-work filtering, retention and reset semantics. Existing stores migrate
  to schema v13 without fabricating historical events; snapshot and doctor
  replacement rotate imported identities safely.

## [0.6.3] - 2026-11-30

Correctness fixes for revision windows, status precedence, positional numbers,
tracking gates, and SQL missing-name exits on schema v12 (no schema change;
the 20-tool MCP registry digest is unchanged from 0.6.2).

- **#101** Revision windows compare aware timestamp instants, reject malformed
  or timezone-naive payload bounds, and never end before they begin: a lagging
  payload uses the ingest observation time when it is usable, otherwise the
  window collapses to its start.
- **#97** Authoritative HTTP/status codes now outrank incidental digits in
  GitHub diagnostics; the item, related, similar and explain positional
  commands enforce the canonical ASCII-decimal range.
- **#99** A task-list tracking gate requires every checkbox line to be checked
  and every referenced child to be a known closed issue.
- **#102** SQL missing-table and missing-column errors are request errors with
  exit 2 rather than exit 1.

## [0.6.2] - 2026-11-29

Claims anchor and gate fail-open paths on schema v12 (CURRENT_USER_VERSION 12;
no schema change, and the 20-tool MCP registry digest is unchanged from 0.6.1).

- **#105** The derived claims tier no longer reads a live claim as inactive and
  ungated in three situations. (1) After `sync --force` on a store that already
  holds an incremental listing stamp, derived ages are measured from the later of
  the last incremental listing stamp and the last completed full sync's stamp, as
  `status` reports it (they were measured from the incremental stamp alone). (2)
  On a store with no listing stamp at all (for example one populated only by
  `sync --numbers`), a claim is dated by its logged-fetch proof, so a proven
  trusted claim is active with a non-negative age and gates its issue; a claim
  with no proof stays inactive, and a stamp that is present but unparseable still
  gives no age. (3) A storage fault while reading the listing stamp or the
  open-issue numbers of the gate map is reported as an unreadable store
  (`store_unreadable`, non-zero exit) instead of an `ok:true` answer with every
  claim inactive or a gate map without a claim's named issues. The ranking as-of
  used by `triage` (`derive._synced_at`) keeps its incremental-first order and is
  not changed here.

## [0.6.1] - 2026-11-28

Claim observation ages and CLI stream boundaries on schema v12
(CURRENT_USER_VERSION 12; no schema change, and the 20-tool MCP registry
digest is unchanged from 0.6.0).

- **#100** A trusted claim ingested by a targeted refresh (`sync --numbers`)
  is reported active with a truthful, non-negative age when the store holds
  a proof that it observed the claim: the derived claims listing shows it
  active, and triage, bundle, brief, and their MCP surfaces gate its issue.
  The proof is the newest
  successful fetch of its issue, selected in ingestion order (never by the
  greatest timestamp), or that issue's stored update time when it is later
  and at or after the claim. The stored update time counts only beside a
  readable logged fetch: it proves the claim existed by then, not when the
  store observed it. A claim dated after the listing stamp that has no such
  proof remains inactive and gates nothing; a claim dated at or before the
  stamp keeps the stamp as its anchor, as before. A caller-supplied as-of
  view remains strict. A storage fault while reading the proof (for example
  a missing `fetch_log` table or a locked store) is reported as an
  unreadable store, never read as no proof. (Acceptance criteria AC1, AC2,
  AC5 and AC8 of the issue.)
- **Clock skew, stated because it is visible.** Beside a logged fetch the
  reported age is exact when the local clock is synchronized with GitHub. On
  a clock that runs behind the age is understated by at most the clock's lag,
  so a claim that is truly past the window can read active for up to that
  lag; on a clock that runs ahead, ages are overstated and expiry can come
  early.
- **CLI stream boundaries:** A stdout or stderr descriptor closed after process
  start, or a standard stream that is `None` at CLI start, now preserves the
  command's intended exit code and machine-output contract, including default
  JSON selection when stdout is unavailable. Help/version with stdout unavailable
  exit 0 without a traceback; help/version on a dead pipe exit quietly.
  Non-dead-stream write/flush errors still propagate. Not covered: the MCP
  stdio server, and `export-corpus` without `--out` when stdout is `None` (its
  binary artifact needs `sys.stdout.buffer`, so it answers a `runtime` error,
  exit 1). The stderr redirection after a broken stream is a one-shot CLI
  behavior for the rest of the process.

## [0.6.0] - 2026-11-25

Output-contract honesty and the self-describing surface on schema v12
(CURRENT_USER_VERSION 12; no schema change, and the 20-tool MCP registry
digest is unchanged from 0.5.2).

- **#92** Exits, envelopes and freshness agree. An `ok:false` answer now
  always exits nonzero and an `ok:true` answer exits 0 (the documented
  claim outcomes `4`/`5`/`6` keep their own exits): a dead stdout or a
  dead stderr no longer turns a failing command's exit code into 0 (the
  render and echo boundaries absorb the dead pipe, so every
  failure-emitter class returns
  its OWN exit code — usage 2, sql 1/2, no-corpus 3, claim outcomes 4/5/6,
  snapshot failures their code, successes 0 — instead of a flattened
  quiet-0, the envelope still rendering on the live pipe), and the
  shutdown-flush death preserves the dispatched command's
  code — including main()'s early-return arms: a
  usage error or an invalid repo slug on a dead stdout no longer exits
  120 with 'Exception ignored' noise; the arms answer their own code 2,
  and the coded runtime catch-all keeps 1).
  An unexpected exception escaping a command is a coded
  `runtime` envelope (`{TypeName}: {message}`), nonzero exit and no
  traceback, reported through a per-invocation context so a fault after
  the store opened still names the store's db/repo identity. CLI failure
  envelopes emitted after the store opened carry that store's real
  freshness — including the arms that close the connection before
  emitting, and the read/sync/init guard refusals that fire right after
  the open — with a no-filter post-open failure falling back to the
  store's single stored repo (zero or several stored repos keep the null
  block). MCP failures get the same guarantee through per-call
  thread-local state (reset at the start of every `tools/call`, so no
  stale identity leaks between calls or concurrent sessions). A `--max-age`
  read whose refresh FAILS carries the same real freshness: the staleness
  probe records the store the moment it opens, so the `refresh_failed` /
  `environment_guard` refusals say what the store last synced instead of
  the null block. The README
  now carries the one exit-contract table (branch on the envelope's `ok`),
  states the MCP bundle's defaults beside every payload-parity claim
  (a 4000-token answer budget and briefs always on, the budget overridable
  per call via `budget_tokens`, no briefs knob over MCP), and the MCP
  registration guidance names all three documented clients (Claude Code,
  ZCode, opencode, the latter per the current `mcp.servers.<name>` shape).
  `docs/schema.md` now lists the WITH-prefixed and EXPLAIN/EXPLAIN QUERY
  PLAN DML statement classes that pass the statement guard and are denied
  by the authorizer, beside the retained `load_extension` row.
- **#93** The CLI's answers describe themselves. Every envelope carries
  `version: "0.3"` naming the envelope contract (additive; existing keys
  and payload shapes preserved), the MCP tool outputSchemas declare the
  `version` key in their required lists, and `schema --output COMMAND`
  emits a full-envelope JSON Schema for every registry command — derived
  from the one shape registry, covering the CLI-specific `open` bare list
  and the `item` object|array|null union — that real success AND failure
  envelopes validate against (shape drift corrected in passing: `brief`
  declares its real always-present keys including author/created_at/
  html_url/labels/updated_at; `triage` declares `features_missing`;
  `pr_guard` no longer requires the conditional `collisions` key; SQL
  positional row cells and the new `hints` are typed; the `open` row
  schema types the genuinely nullable identity columns —
  author/html_url/updated_at — as string-or-null). A zero-row `sql`
  read whose filter used a closed-vocabulary column (`items.kind`,
  `items.state`, `comments.kind`) with an out-of-vocabulary literal
  answers an annotate-only `hints` block naming the stored values and the
  canonical valid set (`items.state`'s canonical set is the production
  order open, closed, deleted, transferred — the gone-marker states sync
  writes; the empty literal hints too); the hint pass shares the
  statement's deadline, converts a deadline interrupt to the coded
  timeout exactly as the warnings pass does, and never fabricates an
  empty `stored_values` for a probe it could not run; in-vocabulary
  answers are byte-identical and
  filtered reads refuse invalid literals up front.

## [0.5.2] - 2026-11-23

Bug fixes on schema v12 (CURRENT_USER_VERSION 12; no schema change, and the
20-tool MCP registry digest is unchanged from 0.5.1).

- **#90** Guard seams. The read-only `sql` authorizer's function deny-list
  named exactly one function, so `fts3_tokenizer` (whose two-argument form
  registers a tokenizer, i.e. code execution on a build compiled with
  `ENABLE_FTS3_TOKENIZER`) passed both guard layers; the deny is now a named
  set and is build-independent. `export-corpus --out` refuses DOS device
  names with the documented `out_is_database` refusal through a portable
  predicate instead of dying late at `os.replace`: the reserved names
  (`CON`, `PRN`, `AUX`, `NUL`, `CONIN$`, `CONOUT$`, `COM1-9`, `LPT1-9`),
  any case, extension forms such as `CON.txt`/`CON.tar.gz`,
  colon-suffixed device spellings (`CON:`, `NUL:`), the superscript COM/LPT
  spellings, and absolute paths. The refusal stays Windows-only because a
  POSIX file may legitimately be named `CON`. `release --tokenless` finds a
  tokenless claim even when an older tokened holder is active on the same
  issue. The nearest-flag hint no longer suggests the very flag argparse just
  rejected (the bad-value hint still names its own flag, and cross-command
  hints for a valid flag are unchanged). The MCP `bundle` tool enforces its
  published bounds (`count`, `max_files`, and `pool`/`exclude` entries, all
  `>= 1`, with the item minima now published in the inputSchema), and the CLI
  `bundle --max-files` override refuses a value below 1 the way the
  `[triage] max_files` config key already did.
- **#89** Refusals and classifications. The `gh` stderr 429 verdict needs a
  status context (`HTTP 429`, `status code 429`) or the `too many requests`
  reason phrase, so an exact issue number such as "issue 429 ... (HTTP 404)"
  no longer shadows the real 404; genuine rate-limit messages still classify
  429. `sync --numbers` (and `bundle --pool`/`--exclude`) accept canonical
  ASCII decimal issue numbers only; a sign, underscore, non-ASCII digit, a
  value below 1, a value past the signed 64-bit range, or an oversized digit
  run is a coded `bad_request` before any fetch (the MCP `sync` and `bundle`
  number sinks enforce the same range, so no accepted number can reach a SQL
  bind and fail as an uncoded runtime error). The
  no-corpus test names its repo explicitly, so it no longer depends on the
  working directory being a git checkout. The repo-resolution error names the
  `--repo OWNER/REPO` remedy exactly once. The MCP paging cursor enforces the
  producer's own ASCII-decimal shape (`1_0`, `+5`, ` 5`, and non-ASCII digits
  are `bad_request`; `"0"` and ordinary offsets still page).

## [0.5.1] - 2026-11-22

Bug fix on schema v12 (CURRENT_USER_VERSION 12; no schema change, and the
20-tool MCP registry digest is unchanged from 0.5.0).

- **#88** A listing row the sync cannot parse no longer vanishes behind the
  advancing watermark. The row is skipped AND recorded, pins the issue-#65
  recovery floor (at the row's own `updated_at`, else the run's starting
  floor — the watermark the run started from, or from the beginning on a
  full or forced run; an earlier floor is never replaced), and keeps the run
  answering incomplete until a skip-free run re-drains and clears it. The
  fix covers the real REST page (non-dict elements are preserved by
  `GhApiSource.list_issues` instead of filtered out), the bulk GraphQL chunk
  builder, the main per-item path, the post-torn-refresh replacement, the
  pending torn-retry path, and targeted `--numbers` exact-number responses.
  A malformed row with a parseable number remains delivery evidence for the
  deletion oracle, and a run that saw any malformed row derives no new
  deletion candidates (absence needs complete listing evidence). A targeted
  run can no longer launder an active floor or its `last_error`, and a
  pre-v12 store now aborts loudly after recording instead of finishing
  clean.
- **#91** `snapshot publish` and `snapshot pull` decide which repos a store
  holds from every PRESENT repo-bearing table (all 17 tables `schema.sql`
  declares `repo` on, including `issue_field_values`), compared canonically
  (`lower(repo)`), not from `sync_state` alone — a destination or source
  carrying a foreign corpus (even child-only rows, even without its
  `sync_state` row) is refused instead of silently replaced or transferred
  under a single-repo manifest. Canonical identity now also governs
  `_bind_destination`, the local-watermark `local_newer` guard (newest
  matching watermark), publish completeness (ANY matching state row
  incomplete) and watermark (earliest non-NULL), the corpus digest (every
  stored spelling of the canonical repo), and `--repo` binding. Ownership
  scans fail closed: a present table that faults or a NULL/non-string repo
  value refuses with a coded error instead of aborting the scan into an
  allowed replacement.

## [0.5.0] - 2026-11-16

Ships schema v12 (CURRENT_USER_VERSION 12) with the 20-tool MCP registry
whose sha256 digest over
`','.join(sorted(tool names))` is
`0eb4be5f40db5a88b8ffe9aaff1591a9063197a3361ded7c9ab44af544b8a9fc`
(recorded in `tests/test_release.py`'s RELEASE_PINS beside this version; a
tool-list change must ship with a version bump, a CHANGELOG entry, and a new
recorded pin).

- **#75** A PR's filtered timeline page that arrived whole is stored as
  complete: `filteredCount` is selected by both timeline query builders with
  a host-degrade retry, false `timeline truncated` notes and their re-spent
  timeline requests stop, and reopen events reach `item_events`.
- **#70** One bounded call answers "what should we work on next":
  `bundle --with-briefs --budget-tokens B` (and the MCP `bundle` tool with
  no arguments) returns decision-complete members under a token budget;
  triage/bundle default rows are slim with `--explain` opt-in; `brief`
  computes one row carrying labels/author/date and unresolved paths as
  strings; derived commands gain a deterministic operation budget.
- **#73** One version everywhere and a one-command first use: pyproject and
  `__version__` move to 0.5.0 (this file pins version + schema + toolset
  together); `server/discover` and `status` (which now also reports the
  opened store's `schema_version` beside `tool_version`) name the version;
  `zaxbygraph init --repo O/R` preflights gh presence/auth with coded
  errors and hints, builds the store through the sync path, and prints the
  MCP registration line; packaging carries the SPDX `Apache-2.0` license
  expression, Python 3.11-3.14 classifiers, and a README pipx/uvx
  one-liner; the agent skill ships inside the package with
  `zaxbygraph skill [--install DIR | --check [--dir DIR]]`, and `doctor`
  reports stale installed skill copies over the four documented default
  skill homes.
