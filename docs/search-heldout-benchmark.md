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

The harness reads local snapshots and does not sync or write ranking or graph data. The snapshots were copied using SQLite backup.

- zaxbygraph: 17,682,432 bytes, SHA-256 `1608462e4cfdb87e660d2c3803af0a5d417da692d5e41f9b2172a89ebd44ab5e`
- opencode-swarm: 249,569,280 bytes, SHA-256 `7c4fbb7edb8d0577ea910cae7679610a71e3a70849abaceb9a09f89ebddb53bc`

The baseline is shipped FTS. Candidates use lexical rescoring of the first 20 FTS hits or one-hop expansion of GitHub-reported fix links. A graph-only hit supplies no text citation. No offline model was evaluated.

## Results and decision

| Method | Mean relevant-set recall@5 | MRR@5 | Mean candidate-set recall | Median ms | p95 ms | Median projected result bytes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Shipped FTS | 0.750 | 0.642 | 0.875 | 67.3 | 717.8 | 3,531 |
| Lexical rerank | 0.750 | 0.633 | 0.875 | 337.1 | 1,398.1 | 3,711 |
| Fix-link expansion | 0.775 | 0.600 | 0.900 | 177.9 | 1,158.6 | 2,817 |

Keep shipped ranking. Both treatments increased latency and reduced overall
MRR. The paired 95% cluster-bootstrap interval for recall@5 gain included
zero for lexical reranking (−0.158 to +0.159) and fix expansion
(0 to +0.063). The seven clusters make these descriptive intervals.
All eight exact targets were found by all methods. Shipped FTS and fix
expansion retrieved and correctly cited all four literal citation controls.
Lexical reranking retrieved three and correctly cited all three.

[Machine-readable results](search-heldout-results.json) include per-case ranks,
source judgments and strata by repository, period, combined repository and
period, and query family. Recall uses the judged relevant set rather than
only asking if any result hit. Citation accuracy is conditional on retrieving
a relevant result. The response size is a common field projection
without the full JSON envelope. Timing is in-process and exploratory:
the three methods run in fixed order on warm connections. It does not measure
CLI startup or establish production latency at scale.

The issue remains open for a larger independently authored and judged set,
true historical snapshots if required, and more diverse sources. No runtime
ranking, dependencies, or ingest changes were made.
