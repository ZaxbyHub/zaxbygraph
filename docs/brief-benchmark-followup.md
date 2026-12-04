# Matched read performance follow-up

Measurements for #111 use shipped base `133951d`.

All trials used Python 3.11 on Windows and the same checkpointed, frozen SQLite copies for both arms. Three interleaved trials per pair make p95 the maximum observed. Filesystem caches may be warm. The standalone and cache timings use fresh Python processes where indicated.

| Snapshot | Items | SQLite bytes | SHA-256 |
| --- | ---: | ---: | --- |
| ZaxbyGraph | 126 | 18,300,928 | `28107df26a0e3927499a52dcc088b13aa782458ad0d78aa6c8a744714d259e7e` |
| opencode-swarm | 4,033 | 278,880,256 | `3b19d866c5c235212b1836160e134af8e0fd6756308a3b4eb2afdfaaceb66c4d` |

## Weighted lexical term mass

| Snapshot | Pairs per trial | Lexical p50 ms, shipped → candidate | Mass build p50 ms | Full similar pair p50 ms, shipped → candidate | Raw differences across all trials |
| --- | ---: | ---: | ---: | ---: | ---: |
| zaxbygraph | 250 | 94.1 → 12.8 | 36.0 | 787.9 → 624.3 | 687 |
| opencode-swarm | 8064 | 2677.8 → 320.8 | 826.8 | 19050.3 → 16058.6 | 20679 |

The candidate uses precomputed per-item weighted term sums and derives the union mass by inclusion–exclusion. Full similarity times compare two queries and exclude the one-time mass build reported beside them. Exact returned payloads and ordered top-20 rankings matched for all measured queries. Raw scores differed by at most 1.80e-16 on the large fixture. Neither fixture had a six-decimal lexical difference. Keep the shipped expression until exact behavior can be established beyond these samples.

## Cold startup and standalone reads

A fresh `python -m zaxbygraph --help` took 323.1 ms p50 and 328.0 ms p95. Warm MCP timings measure direct handlers and exclude process startup and stdio transport. All 16 workloads matched data across CLI and MCP. SQL compares columns, positional values, and truncation because the envelopes carry different metadata. The fresh-threshold MCP checks verified that sync was not invoked. They do not measure network sync.

| Fixture/workload | Fresh CLI p50 / p95 ms | Warm MCP p50 / p95 ms |
| --- | ---: | ---: |
| large/item/4030 | 378.7 / 393.3 | 2.9 / 3.1 |
| large/item/4031 | 411.0 / 419.4 | 3.2 / 3.5 |
| large/related/4030 | 363.6 / 388.3 | 2.7 / 3.2 |
| large/related/4031 | 474.0 / 480.1 | 4.5 / 7.5 |
| large/similar/4030 | 6313.9 / 6420.2 | 6252.3 / 6379.3 |
| large/similar/4031 | 6903.4 / 7342.7 | 6592.5 / 7024.3 |
| large/sql | 381.7 / 399.1 | 7.7 / 7.7 |
| large/status | 455.5 / 479.4 | 68.0 / 72.6 |
| small/item/111 | 360.0 / 361.7 | 5.3 / 8.3 |
| small/item/114 | 458.4 / 465.4 | 3.6 / 4.7 |
| small/related/111 | 352.0 / 354.0 | 2.4 / 2.7 |
| small/related/114 | 480.6 / 483.3 | 3.1 / 3.4 |
| small/similar/111 | 654.0 / 674.9 | 284.0 / 346.2 |
| small/similar/114 | 813.0 / 815.8 | 306.6 / 396.0 |
| small/sql | 450.5 / 450.6 | 8.9 / 9.4 |
| small/status | 537.9 / 690.9 | 8.4 / 11.1 |

## Cross-process cache

Every stock and cache sample ran in a separate Python process with the same hash seed. The stock worker skipped snapshot hashing. Cache times include hash verification and load. The benchmark verified identical packets for the repeated and held-out requests, and rejected a wrong packet-cache identity, a bad context-cache checksum, and truncated context JSON. The exact-packet prototype does not checksum valid JSON payloads. It uses private temporary files and verifies the frozen copy before and after the trials.

| Fixture | Treatment | Stock p50 ms | Hit p50 ms | Snapshot hash p50 ms | Cache bytes |
| --- | --- | ---: | ---: | ---: | ---: |
| ZaxbyGraph | Exact packet, repeated two-issue request | 715.9 | 247.3 | 19.7 | 9,225 |
| ZaxbyGraph | Context and coupling, held-out issue 113 | 471.2 | 575.9 | 21.4 | 2,736,247 |
| opencode-swarm | Exact packet, repeated two-issue request | 10700.1 | 512.0 | 287.0 | 13,028 |
| opencode-swarm | Context and coupling, held-out issue 4027 | 5398.8 | 7566.7 | 294.5 | 59,575,151 |

The first exact-packet miss took 749.1 ms on ZaxbyGraph and 13436.5 ms on opencode-swarm. The large context build and write took 13654.2 ms and its held-out load and reconstruction took 4405.1 ms. The large comparison job peaked at 543.3 MiB committed memory across its processes, including stock and cache workers.

The exact-packet cache is attractive for repetitions on an immutable snapshot. It cannot answer a new request key. The context cache answered a new brief but lost to stock on both fixtures. Keep transaction-local reuse and SQLite. This experiment does not establish a production cache contract for live databases, concurrent refresh, or new retrieval options.

## Reproduce

Use checkpointed, unchanged copies and their recorded SHA-256 digests. The disk-cache harness refuses external config files and holds the code and default settings fixed within a run. Its disposable format version is scoped to this prototype and it does not reuse files between runs. The harnesses have no runtime dependency changes. Run each separately under the host process guard. Full samples, p95 values, output sizes, and parity flags are in [the results JSON](brief-benchmark-followup-results.json).

- `python tests/benchmark_term_mass.py --db SMALL.db --repo zaxbyhub/zaxbygraph --repeat 3 --full-similar 111 114`
- `python tests/benchmark_term_mass.py --db LARGE.db --repo zaxbyhub/opencode-swarm --repeat 3 --full-similar 4031 4030`
- `python tests/benchmark_brief_disk_cache.py --db SMALL.db --repo zaxbyhub/zaxbygraph --snapshot-sha256 SMALL_SHA --holdout 113 111 114`
- `python tests/benchmark_brief_disk_cache.py --db LARGE.db --repo zaxbyhub/opencode-swarm --snapshot-sha256 LARGE_SHA --holdout 4027 4031 4030`
- `python tests/benchmark_standalone_reads.py --small-db SMALL.db --small-repo zaxbyhub/zaxbygraph --small-numbers 111,114 --large-db LARGE.db --large-repo zaxbyhub/opencode-swarm --large-numbers 4031,4030 --repeat 3 --timeout 60`
