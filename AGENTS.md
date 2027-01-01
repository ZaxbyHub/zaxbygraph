# ZaxbyGraph — agent contracts

This repo is a **stdlib-only Python CLI**. Two standing constraints:

- **No runtime dependencies.** Anything a user must `pip install` beyond this
  package is a design change, not an implementation detail.
- **No GitHub PAT anywhere** — not in the repo, CI, the database, or a config
  file. `gh` is the credential, and it stays the only one.

## What this tool is for

A local, mechanically-derived index of one repo's issues and pull requests, so
an agent can query history instead of paging it into context. The value depends
on the database being *trustworthy as evidence*, which is why the invariants
below are about faithfulness rather than convenience.

Read [`README.md`](README.md) for usage and [`docs/schema.md`](docs/schema.md)
for columns before changing anything here.

## Invariants

Each of these is a property to preserve, not a line of code to match. Where a
mechanism is named, treat it as how the property holds *today* and re-derive the
current implementation before relying on it — mechanisms move, properties
shouldn't.

### Integrity of the data

- **Every edge is `confidence='EXTRACTED'`.** Nothing in the sync path may ask a
  model what an item means. No INFERRED edges, no "purpose" field, no
  clustering, no summarization. A CHECK constraint enforces the column value;
  the real invariant is that no code path *wants* to write anything else.
- **Node types are `actor`, `item`, `label`, `file`, `commit` — and nothing
  else.** Never `issue`, `pr`, `comment`, or `review` as an edge endpoint
  type. An issue and a PR are both `item`; `items.kind` distinguishes them.
  A commit endpoint's `dst_id` is the sha, joining the graph to `git log`.
- **Evidence is a payload, never part of an edge's identity.** The unique key
  is `(repo, src_type, src_id, rel, dst_type, dst_id, source)`. Adding
  `evidence` to that key would let the same relationship appear many times
  with different provenance strings; `source` **is** in the key because the
  same pair reported by two provenance streams is two distinct facts.
  Exception (issue #19): for `rel='closes'` the `closing_ref` and `timeline`
  streams corroborate ONE GitHub-reported closure, so they collapse to one
  row whose evidence carries both provenances, enforced at ingest
  (store.insert_edge) and by the migration-created partial index
  `ux_edges_closes_pair`. Every other relation keeps two-rows-are-two-facts.
- **Actor `commented`/`reviewed` edges collapse** to one per actor×item. Full
  history lives in the `comments` and `reviews` tables; the graph stays
  item-centric rather than growing an edge per comment.
- **Mentions and closes from comments roll up to the owning item**, so the graph
  never has a comment as an endpoint.
- **A `closes_keyword` reference is not also a `mentions` reference.** The two
  are mutually exclusive within a single text payload; across payloads one
  pair can carry both (per-payload suppression only).
- **A closing keyword is honoured only where GitHub honours it (issue #67).**
  `closes_keyword` is derived from a PR description or a retained commit
  message; the same words in an issue body, a comment, or a review record a
  `mentions` reference and never a closure. Every `source='keyword'`
  relation's derivation is bounded (reference digits are capped, so an
  oversized token matches nothing instead of wedging `int()`) and is
  offline-derivable from the stored payloads — migration v12 re-derives them
  all under exactly these rules (a row the extractors cannot take — an
  unparseable payload, or a wrong-typed field after its sanitizer — keeps
  its prior keyword edges instead: a failure never discards evidence, and
  the migration reports nothing it could not derive).
- **Cross-repo keyword references are dropped, never localized; timeline
  cross-references are kept repo-qualified.** A `#5` in another repo's URL
  must not attach to local item 5, and a foreign cross-reference is stored as
  `owner/repo#N`, which can never attach to a same-numbered local item.
- **`closes_keyword` is keyword-derived and must keep being described that
  way. `closes` is reserved for timeline- and closing-reference-backed links
  and must be described that way:** it reflects GitHub's timeline events and
  closingIssuesReferences — keyword regexes must never write it. Any doc or
  output that swaps the two is a correctness bug.

### Correctness of ingest

- **`items.id` and the watermark come from the issues-list payload.** Merging
  the `/pulls/{n}` response must not overwrite `id` or `updated_at`. There is a
  regression test for exactly this; it exists because getting it wrong silently
  corrupts incremental sync.
- **The watermark is passed back verbatim and inclusive.** Nothing is subtracted
  from it. Re-fetching the boundary item is harmless because ingest is
  idempotent; a one-second adjustment would create a window where an update is
  lost forever.
- **`sync_state` counts are finish-time snapshots** that may lag after an interrupted run — exact after every completed run, possibly stale mid-run, so query the tables, not the counts, when a mid-run answer matters (docs/schema.md).
- **Each item is ingested in one `BEGIN IMMEDIATE` that includes its own
  watermark bump**, so each item and its watermark commit together. Recovery
  may re-drain from an earlier listing floor. When `full_sync_pending` is set,
  the next ordinary listing starts from the beginning, even for debt from an
  incremental run. (Exception: `sync
  --numbers` passes `advance_watermark=False` — a targeted refresh says
  nothing about listing coverage, so it never moves the watermark.)
- **Ingest is idempotent.** Re-fetching the same row must upsert, not raise.
  GitHub's pagination can legitimately hand you the same record twice, so any
  write that can see a duplicate needs a conflict target covering the
  constraint that would actually fire.
- **A storage fault is reported, not swallowed and not a traceback.** A failing
  sync records `last_error` and exits non-zero with a message, so a later
  `status` still shows that something went wrong.
- **Item-scoped child rows are replaced on re-ingest** (labels, comments,
  reviews, pr_files, item_path_refs, item_signatures for that number), while edges pointing *at* the item from
  elsewhere survive — see the next point. The v10 exceptions are deliberate
  and completeness-gated: `item_events` and `pr_commits` replace only when
  their GitHub-reported section was fetched complete, so a degraded re-ingest
  leaves them untouched (docs/schema.md).
- **On item upsert, delete only edges the item owns**: its outbound edges and
  the actor relations pointing at it — except outbound edges with `source IN
  ('timeline','closing_ref','link')`, which are GitHub-reported link facts a
  degraded re-ingest cannot re-derive and survive every re-ingest. The v10
  `link` stream is additionally replaced **per connection** when that
  connection was fetched complete AND faithfully reported — a node that
  fails to parse, a carried plural null, or a list on a singular connection
  is malformed, not a removal, so it is union-only like an overflow
  (issue #53) — while a complete, well-formed re-fetch retracts removed
  links and a degraded one never does; a re-ingest whose EXTRACTION
  faulted keeps every prior owned edge (including the links) until a
  fault-free re-ingest refreshes the REPLACEABLE streams — the protected
  GitHub-reported classes (timeline, closing_ref, and the link
  connection rules above) keep their own survival rules either way (PR
  #76 review PRR-005, N3)
  (docs/schema.md). Inbound `mentions`/`closes` from *other*
  items must survive, or re-syncing one item silently erases another item's
  references to it.

### The read-only escape hatch

- **No path through the `sql` subcommand can write, attach a database, set a
  pragma, or load an extension.** This is the invariant. It currently holds via
  two independent layers — a statement guard in `query.py` and a default-deny
  connection authorizer in `db.py` — and it needs to keep holding via *at least
  one* layer that is not a single regex. Re-derive both before trusting either;
  `docs/schema.md` records the verified accept/reject behavior.
- A caller-supplied row limit must not reach SQL unclamped. A negative `LIMIT`
  means *unlimited* in SQLite, so a non-positive value has to be normalized
  rather than forwarded.
- Query results are fetched incrementally. A query that *matches* an enormous
  number of rows must not materialize them all to return a handful.

### Portability

- Windows is a first-class platform, not an afterthought — it is where this
  mostly runs. CI covers Windows and Linux on 3.11 through 3.14. A test that
  short-circuits on Windows is worse than no test, because it reports green
  while asserting nothing.
- The SQLite floor is real and version-dependent (see `db.py`). If you use a
  newer SQLite feature, raise the documented floor and its check together —
  don't let it fail as a bare syntax error in someone else's environment.

## After a successful sync

**Forbidden:** paging `gh api --paginate` of issues, PRs, comments, or reviews
into the lead context. Query `zaxbygraph search|item|related|churn|open|path|sql` (`where` explains resolution, `doctor` consolidates scattered DBs)
instead. Re-fetching the corpus "to be sure" spends exactly the context the sync
existed to save.

Collectors may run read commands and paste **truncated** JSON. They do not
cluster, rank, assign severity, or propose fixes — that separation is the point
of the audit program in `skills/frontier-audit-enhance/`.

If `status` reports a non-null `last_error`, re-run `sync` and wait for a clean
finish. An active listing floor re-drains from the earlier of the floor and
watermark. Whenever `full_sync_pending` is set, the next ordinary listing
starts from the beginning, including for debt left by incremental work. Use
`--force` only when you suspect updates that never bumped
`updated_at`.

## Tests

```bash
pip install -e .
python -m unittest discover -s tests -b
```

No network, no live GitHub, no credentials — `FakeGitHubSource` only, and it
should stay that way so the suite is runnable offline and in CI without secrets.

The `-b` flag matters: several tests exercise the CLI and print to stdout, which
otherwise buries the pass/fail summary.

When fixing a bug, add the regression test **first** and confirm it fails before
the fix. The invariants above each exist because something got them wrong once.
