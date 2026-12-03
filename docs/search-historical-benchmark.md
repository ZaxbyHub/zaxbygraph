# Search retrieval on dated repository snapshots

This evaluation follows the initial current-corpus study. It uses four recovered SQLite databases captured during regular sync or audit work. ZCode history and review artifacts led to the October ZaxbyGraph snapshot and the legacy opencode-swarm cache. No database was reconstructed by filtering a modern corpus.

| Repository | Split | Last successful sync (UTC) | Items | history.db bytes | SHA-256 |
| --- | --- | --- | ---: | ---: | --- |
| zaxbyhub/zaxbygraph | early | 2026-10-28T17:39:40Z | 42 | 4841472 | `4d20e611881bb280b2e130e7fc9f080e80983c42e72479677b262ec30d5bd203` |
| zaxbyhub/zaxbygraph | late | 2026-11-29T16:29:52Z | 106 | 14516224 | `0273344d29f2ac07532a0f91870fa9c99592eb7760fe379e2501d4285cc390e2` |
| zaxbyhub/opencode-swarm | early | 2026-10-30T02:00:08Z | 3503 | 253235200 | `a2f8cb727fbf7e49c1a98a3066e26a27971955f3c2fa8ad38cae98d571f3f9cc` |
| zaxbyhub/opencode-swarm | late | 2026-11-27T14:19:36Z | 3958 | 249569280 | `7c4fbb7edb8d0577ea910cae7679610a71e3a70849abaceb9a09f89ebddb53bc` |

The 24 new questions were drafted by a separate author who did not execute retrieval. Another agent checked public issue evidence without access to retrieval results. All 24 issue titles and bodies matched between the dated databases and the current-corpus copies used for verification. Alternative fix PRs were checked for presence in the bound snapshot. Prompts explicitly asking for an issue or report use issue-only judgments. Four reused literal controls, four independently authored and judged citation questions, and four no-match controls are reported separately. The new citation questions name their parent to distinguish near matches and duplicated reports. The target locators were frozen before retrieval.

The early swarm questions concern May incidents available in the October 30 corpus. The late swarm questions concern September and October incidents available in the November 27 corpus. The snapshot dates, rather than the issue dates or the originally proposed cutoff, determine what each search could see. Each question runs on one snapshot. This tests performance across two time-separated corpora per repository, but does not measure per-query drift on identical questions.

To reproduce from an editable install, place the dated copies under `ROOT/<early|late>/zaxbyhub/<repo>/history.db` and verify hashes against the table. Then run:

```sh
python -X utf8 tests/benchmark_search_heldout.py --cases tests/historical_search_cases.json --cache-root ROOT --period-snapshots --repeats 3
```

All methods use the same snapshot connection for a given case. The shipped implementation uses FTS at five. The other methods begin with 20 shipped FTS candidates and apply lexical rescoring or one-hop GitHub-reported closure expansion. The benchmark records recall, MRR, candidate recall, citation correctness, in-process latency, result projection bytes and store sizes. The current shipped reader runs against each dated store. This is not a comparison against historical versions of the application.

## Results

Quality describes 24 questions. Timing is the median of per-case medians over 36 cases, with three trials in fixed order and no explicit warm-up.

| Method | Mean relevant-set recall@5 | MRR@5 | Candidate recall | Median ms | New citations @5 | Reused citations @5 | No-match controls |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Shipped FTS | 0.833 | 0.661 | 0.875 | 51.1 | 3/4 | 4/4 | 4/4 |
| Lexical rerank | 0.792 | 0.743 | 0.875 | 209.7 | 2/4 | 3/4 | 4/4 |
| Fix-link expansion | 0.833 | 0.656 | 0.958 | 133.0 | 3/4 | 4/4 | 4/4 |

Clustered 95% intervals for recall@5 gain versus shipped FTS: Lexical rerank [-0.190, 0.083]; Fix-link expansion [-0.130, 0.115]. These describe this frozen query set.

Keep shipped FTS. Lexical reranking raised MRR but reduced top-five recall and recovered fewer exact sources. Fix-link expansion lifted candidate recall without improving recall@5, and took longer. Neither reliably improved the release gate. The [artifact](search-historical-results.json) reports per-case and cohort metrics, with portable JSON and stable IDs when supplied.

The rerun pins each connection to one read transaction. The lexical candidate reads at most 40 comments and 40 reviews per parent and clips input strings to 8,192 characters. Closure expansion admits at most 200 reported edges per lookup. Byte hashes and the table cover history.db only; measured cache bytes include any SQLite sidecars. Exact reproduction requires access to the four archived database copies.
