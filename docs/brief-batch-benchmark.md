# Snapshot-scoped brief reuse

An opt-in offline batch requests two to ten briefs for one repository and one set of options. It builds the context used by triage and similarity and the coupling index once, then assembles each packet in the same SQLite read transaction. It preserves order and duplicates. Prepared data expires when the request finishes. Each CLI or MCP request opens a new snapshot. Library callers that supply an open transaction keep its snapshot and must start a new read transaction to observe newer commits.

## Reproduce

Run from the checkout on copies of the measured caches, using issue numbers that are open in each snapshot.

```sh
python tests/benchmark_snapshot_reuse.py --repo zaxbyhub/zaxbygraph --db SMALL.db --repeat 3 --surfaces 111 114
python tests/benchmark_snapshot_reuse.py --repo zaxbyhub/opencode-swarm --db LARGE.db --repeat 3 --surfaces 3957 3956
```

Repeated single-issue computations are the baseline. The two core arms use one explicit transaction. The CLI and warm MCP handler arms invoke the public entry points on separate read connections and assert exact packet parity. The harness interleaves execution order and records Python allocations separately from latency. MCP transport and startup are outside the handler timing. With three samples, p95 is the maximum observed.

## Results

Windows and Python 3.11. The large cache held 4,033 items and 125 open issues. Both stores passed exact packet parity for all measured arms.

| Store | Path | Singles p50 ms | Batch p50 ms | Singles p95 ms | Batch p95 ms |
| --- | --- | ---: | ---: | ---: | ---: |
| ZaxbyGraph | Core | 535.1 | 301.6 | 549.0 | 315.1 |
| ZaxbyGraph | CLI | 588.0 | 353.8 | 592.8 | 376.8 |
| ZaxbyGraph | Warm MCP | 570.7 | 285.9 | 572.7 | 319.5 |
| opencode-swarm | Core | 14563.7 | 10813.1 | 15924.5 | 11348.5 |
| opencode-swarm | CLI | 13810.8 | 9679.3 | 15916.0 | 9868.3 |
| opencode-swarm | Warm MCP | 13471.0 | 9007.2 | 14688.6 | 9685.1 |

The small run used 62.8 MiB peak process RSS and the large run used 551.4 MiB. On the large store the separate core Python-allocation pass peaked at 235.7 MiB for each arm. Both runs reused the existing SQLite files and created no persistent derived-cache files.

These measurements cover the brief workflow, which computes similarity as part of each packet. Standalone similarity, status, conditional sync, SQL evidence queries, cold process startup, and a matched cross-process cache prototype remain outside this run.

## Design decision

Transaction-local reuse requires no new disk state or recovery. The earlier audit prototype loaded about 35 MB in 0.288 s, then produced large-store briefs in 1.74–2.26 s each. Those measurements came from a different snapshot. A cross-process treatment would need to bind store generation, weighting, configuration and evidence backfills before accepting cached inputs. File lengths and modification times cannot establish that identity. Reordering floating-point term sums can change scores. This change reuses inputs and keeps the shipped arithmetic. The measured workload does not justify a storage migration or native-language port. Single-item requests remain the exact-output fallback.
