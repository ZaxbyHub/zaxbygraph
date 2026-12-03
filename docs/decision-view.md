# Evidence queries for issue selection

Use the JSON envelope to distinguish a failed read from a successful query with an empty result. Check `freshness.complete` and `freshness.age_s` before choosing work. A recent targeted refresh can leave `coverage.listing_floor_active` set on a decision brief. Run an ordinary sync to complete the listing.

```text
zaxbygraph brief 112 --view decision --format json
zaxbygraph brief 112 --view full --format json
zaxbygraph item 111 112 --fields number,kind,state,title --format json
zaxbygraph open --kind issue --fields number,state,title --format json
zaxbygraph triage --top-k 10 --format json
```

The corresponding MCP brief arguments are `{"number":112,"view":"decision"}` and `{"number":112,"view":"full"}`. Full remains the default. Decision mode omits the issue body and comment bodies. Follow `data.full_brief` when you need that evidence. Check gates and fixing PR relations before claiming, then verify the claim and PR state live.

Decision mode uses a single SQLite snapshot. Use the full view for
`--live` or `"live":true`. The CLI's `schema --output brief` and the MCP
tool's output schema describe both views.

`closes` records GitHub-reported closure evidence. `closes_keyword` records a closing keyword from a PR description or retained commit message. A generic linked PR does not itself establish a fix. In issue bodies, comments, and reviews, the same text records a mention.

To inspect the source of a comment without pulling every comment into the brief, query the stored rows directly.

```text
zaxbygraph sql "SELECT number, author, created_at, substr(body, 1, 240) AS excerpt FROM comments WHERE repo = 'owner/repo' AND number = 112 ORDER BY created_at DESC LIMIT 10" --format json
```

An empty successful list is a result from that store and filter. A triage result with rows that all report gates means no returned issue is currently eligible under those gates. A missing store produces an error envelope. An incomplete or stale store calls for a refresh before deciding that there is no actionable work.

## Paired measurements

The table uses three alternating in-process CLI calls per view and issue on
the frozen November 29 ZaxbyGraph and November 27 opencode-swarm stores.
Times are medians of the two repeat calls. Each call opens a fresh SQLite
connection. The measurements exclude process startup.

| Repository | Issue | Full bytes | Decision bytes | Full ms | Decision ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| zaxbygraph | 101 | 15,147 | 1,505 | 290 | 291 |
| zaxbygraph | 102 | 13,177 | 1,409 | 239 | 246 |
| zaxbygraph | 105 | 16,001 | 1,898 | 254 | 240 |
| opencode-swarm | 3955 | 15,801 | 3,387 | 7,286 | 6,576 |
| opencode-swarm | 3956 | 12,681 | 2,514 | 5,616 | 6,244 |
| opencode-swarm | 3957 | 15,102 | 2,803 | 6,114 | 6,143 |

Both views reported the same gates and freshness for all six issues. The
decision view reduced output by 79–90%. Similar runtimes reflect shared
triage computation. Run the measurement with
`python tests/benchmark_decision_brief.py --db PATH --repo OWNER/REPO N [N ...]`.

## Work-selection judgments

An independent author wrote 12 offline scenarios spanning eligible work,
claims and blockers, linked and merged PRs, contradictory text, omitted
comments, command paths, interrupted listing coverage, and empty versus
missing stores. Two independent judges each received one randomized view of
every scenario. They saw only their own packet and its questions. The
packet renderer removes the explicit view label. The different field shapes
still make the views recognizable.
Treat the judgments as a small descriptive comparison without a fully
blinded treatment or an independent replication of the corrected case.

Both views led to a safe next action in all 12 first-run scenarios. Neither judge
recommended duplicate implementation or taking a claimed issue. The judges
explicitly requested follow-up in 10 of 12 full-view cases and 11 of 12
decision-view cases. The full-view answer for the missing-store comparison
identified the missing store without specifying a follow-up. Decision mode
gave direct blocker and fixing-PR fields, exposed the
listing floor, and separated command operands from proposed files. Resolving
a contradiction in text still required the full packet or a live check.

The initial synthetic claim used a timestamp outside the configured window.
Both judges withheld action, but the decision packet could not establish an
active claim. After correcting the fixture timestamps and author association,
both judges identified the active claim and rejected taking the issue. The
corrected result separately confirmed that both views showed the active claim.
The same judges saw the
corrected case after the first run.

To render packets and a separate answer key, run
`python tests/benchmark_decision_judgments.py NEW_OUTPUT_DIRECTORY`.
