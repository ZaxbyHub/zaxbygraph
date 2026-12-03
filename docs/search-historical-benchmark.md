# Search retrieval on dated repository snapshots

This evaluation follows the initial current-corpus study. It uses four recovered SQLite databases captured during regular sync or audit work. ZCode history and review artifacts led to the October ZaxbyGraph snapshot and the legacy opencode-swarm cache. No database was reconstructed by filtering a modern corpus.

| Repository | Split | Last successful sync (UTC) | Items | Database bytes | SHA-256 |
| --- | --- | --- | ---: | ---: | --- |
| zaxbyhub/zaxbygraph | early | 2026-10-28T17:39:40Z | 42 | 4841472 | `4d20e611881bb280b2e130e7fc9f080e80983c42e72479677b262ec30d5bd203` |
| zaxbyhub/zaxbygraph | late | 2026-11-29T16:29:52Z | 106 | 14516224 | `0273344d29f2ac07532a0f91870fa9c99592eb7760fe379e2501d4285cc390e2` |
| zaxbyhub/opencode-swarm | early | 2026-10-30T02:00:08Z | 3503 | 253235200 | `a2f8cb727fbf7e49c1a98a3066e26a27971955f3c2fa8ad38cae98d571f3f9cc` |
| zaxbyhub/opencode-swarm | late | 2026-11-27T14:19:36Z | 3958 | 249569280 | `7c4fbb7edb8d0577ea910cae7679610a71e3a70849abaceb9a09f89ebddb53bc` |

The 24 new questions were drafted by a separate author who did not execute retrieval. Another agent checked public issue evidence without access to retrieval results. All 24 issue titles and bodies matched between the dated databases and the current-corpus copies used for verification. Alternative fix PRs were checked for presence in the bound snapshot. Prompts explicitly asking for an issue or report use issue-only judgments. Four reused literal citation controls are reported separately. Their target URLs and source IDs were frozen before this run.

The early swarm questions concern May incidents available in the October 30 corpus. The late swarm questions concern September and October incidents available in the November 27 corpus. The snapshot dates, rather than the issue dates or the originally proposed cutoff, determine what each search could see. Each question runs on one snapshot. This tests performance across two time-separated corpora per repository, but does not measure per-query drift on identical questions.

To reproduce from an editable install, place the dated copies under `ROOT/<early|late>/zaxbyhub/<repo>/history.db` and verify hashes against the table. Then run:

```sh
python -X utf8 tests/benchmark_search_heldout.py --cases tests/historical_search_cases.json --cache-root ROOT --period-snapshots
```

All methods use the same snapshot connection for a given case. The shipped implementation uses FTS at five. The other methods begin with 20 shipped FTS candidates and apply lexical rescoring or one-hop GitHub-reported closure expansion. The benchmark records recall, MRR, candidate recall, citation correctness, warm latency, result projection bytes and store sizes. The current shipped reader runs against each dated store. This is not a comparison against historical versions of the application.

## Results

The quality columns below use only the 24 newly authored questions. Latency uses all 28 runs of three trials per case, including the four separate citation controls. It is exploratory because the methods run in fixed order on warm connections.

| Method | Mean relevant-set recall@5 | MRR@5 | Candidate recall | Median ms |
| --- | ---: | ---: | ---: | ---: |
| Shipped FTS | 0.833 | 0.661 | 0.875 | 157.9 |
| Lexical rerank | 0.792 | 0.694 | 0.875 | 385.1 |
| Fix-link expansion | 0.833 | 0.656 | 0.958 | 298.1 |

The clustered 95% intervals for recall@5 gain versus shipped FTS were Lexical rerank [-0.190, 0.083] and Fix-link expansion [-0.130, 0.115]. These intervals describe this frozen query set. They do not establish performance on all repositories.

Citation controls, counted as correct source recovered within five: Shipped FTS 4/4, Lexical rerank 3/4, Fix-link expansion 4/4. The result JSON also reports accuracy conditional on a relevant retrieval.

Keep shipped FTS. Candidate changes add latency and do not demonstrate a reliable improvement on these dated corpora. No runtime ranking changes ship. The [result artifact](search-historical-results.json) includes per-case metrics and repository, period, repository-by-period, and family summaries.

The final run used `--repeats 3`. Review checked snapshot routing and flagged question types that should only credit issues. Corrected judgments and the raw benchmark output agree on all 28 cases.
