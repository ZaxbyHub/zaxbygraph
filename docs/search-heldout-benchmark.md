# Retrieval benchmark for issue #109

The [frozen manifest](../tests/heldout_search_cases.json) contains 16 exact and symptom questions covering eight issue families, with issue and alternate fix judgments independently checked against public evidence before retrieval. Questions that share a fix share a resampling group. Four separately labeled literal citation controls were added after the initial run and should be read separately from symptom recall.

| Repository | Early issues | Late issues | Indexed items |
| --- | --- | --- | ---: |
| ZaxbyHub/zaxbygraph | October 2026 | November 2026 | 121 |
| ZaxbyHub/opencode-swarm | May 2026 | October 2026 | 3,958 |

The periods are issue-date strata. Every method sees the full corresponding snapshot, including newer threads. This does not measure historical as-of performance. These two related projects and the small purposive set limit generalization.

Run from an editable install with a cache root containing `zaxbyhub/<repo>/history.db` copies:

```sh
python -X utf8 tests/benchmark_search_heldout.py --cases tests/heldout_search_cases.json --cache-root PATH
```

The harness reads local snapshots and does not sync or write ranking or graph data. The sizes and hashes below refer to the main database file. Result cache sizes include any WAL and SHM sidecars. The snapshots were copied using SQLite backup.

- zaxbygraph: 17,682,432 bytes, SHA-256 `1608462e4cfdb87e660d2c3803af0a5d417da692d5e41f9b2172a89ebd44ab5e`
- opencode-swarm: 249,569,280 bytes, SHA-256 `7c4fbb7edb8d0577ea910cae7679610a71e3a70849abaceb9a09f89ebddb53bc`

The baseline is shipped FTS. Candidates use lexical rescoring of the first 20 FTS hits or one-hop expansion of GitHub-reported fix links. A graph-only hit supplies no text citation. No offline model was evaluated.

Sizes and SHA-256 values refer to history.db only. The result artifact counts the main file and any WAL and SHM sidecars. Exact reproduction requires access to the archived input copies.

## Results and decision

This table summarizes all 20 cases, including the four literal citation controls. The result artifact also reports the 16-question retrieval evaluation separately under `main_evaluation`.

| Method | Mean relevant-set recall@5 | MRR@5 | Mean candidate-set recall | Median ms | p95 ms | Median projected result bytes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Shipped FTS | 0.750 | 0.642 | 0.875 | 36.6 | 371.8 | 3531 |
| Lexical rerank | 0.800 | 0.642 | 0.875 | 181.0 | 649.8 | 3631 |
| Fix-link expansion | 0.775 | 0.600 | 0.900 | 92.7 | 598.6 | 2817 |

Keep shipped FTS. See the [historical benchmark](search-historical-benchmark.md) for the separately authored questions on dated corpora and the final decision.

The [machine-readable results](search-heldout-results.json) include per-case ranks and strata. Recall uses the judged relevant set. Citation accuracy is conditional on retrieving a relevant result. Result size is a common field projection without the full JSON envelope. Timing is in-process and exploratory: methods run in fixed order without an explicit warm-up. The run used seven trials per case.
