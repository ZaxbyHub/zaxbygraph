# Decision quality on frozen history

Issue #114 revisits work selection and localization with earlier and later archives of ZaxbyGraph and opencode-swarm. The original late ZaxbyGraph run reproduced 5 of 22 co-closure pairs, 18 proposed pair occurrences and 2 exact sets across 16 fixing PRs. Co-closure records the issues GitHub associated with a later fix. It provides a reproducible comparison key and leaves semantic compatibility to a separate judgment.

## Original pair audit

Each occurrence is keyed by fixing PR and unordered issue pair. Two fresh reviewers saw the same text excerpts in fixed, shuffled order, with method, fixing PR and original outcome withheld. GitHub creation and last-edit timestamps and complete title-rename metadata bounded which current text could be shown at each PR creation time. Issue update timestamps alone could not establish that boundary. Two occurrences remained unknown. Reviewers used the same label rubric, treated broad trackers and authorized co-release as insufficient for a common implementation, and preserved disagreements.

| Original outcome | Occurrences | Related only | Unrelated | Disagreed | Unverified text |
| --- | ---: | ---: | ---: | ---: | ---: |
| Hit | 5 | 2 | 0 | 3 | 0 |
| Miss | 17 | 8 | 7 | 2 | 0 |
| Outside key | 13 | 4 | 1 | 6 | 2 |

The reviewers agreed on 22 of 35 raw labels (Cohen's κ = 0.377). Neither reviewer consensus nor wording alone established a same-change pair. If every disagreement or missing row were positive, the bound would be 13 of 35; the observed consensus lower bound is zero. These are bounds within the observed proposal and co-closure union. Other candidate pairs have no semantic label. Two explicit dependencies link separate changes (#68 before #69 and #77 before #74). A real prerequisite can constrain execution without making the issues a single change.

A second pair exercise mixed four hash-selected in-period controls with six original cases in the same rendering. Neither reviewer called any control a same-change pair. Random controls are plausible negatives, and neither test established their true labels. One reviewer noted that text and recurring IDs could still reveal relationship clues.

## Archived replay design

The four archives and their hashes come from the historical retrieval study. The earlier archive timestamp splits each repository’s fixing PRs into disjoint cohorts. The runner samples chronologically spaced PRs for each production evaluation, without looking at scores. The limit is eight per mode and period for ZaxbyGraph and three for opencode-swarm. An eight-case opencode-swarm attempt exhausted its 30-minute guard before emitting any metric. The same reduced limit applies to both opencode-swarm periods. The late ZaxbyGraph cohort was known from the original audit. Earlier opencode-swarm is the prespecified decision cohort for this study, and its archive previously supported retrieval evaluation. Repeated issues and files can still appear in separate cohorts when different PRs fix them. Scores are descriptive and scoped to the sampled cases.

The bounded repeat sampled the production analogue-ranking call stack during bundle selection. Time was spent in pair-component and co-change scoring, so reducing the number of audited cases leaves the production ranking algorithm intact.

## Bundle and triage

The bundle rows compare actual emitted groups with earliest-number groups and 200 deterministic shuffled allocations. Each comparator receives the same production candidate pool and ordered group sizes. The evaluation records both pair precision and recall from the counts below. A shuffle mean is an expected hit count for the matched geometry; it is not a statistical confidence interval.

| Repo and period | Fix PRs sampled / available | Shipped hits / proposed / key | Earliest hits | Shuffle mean hits | Exact shipped sets |
| --- | ---: | ---: | ---: | ---: | ---: |
| zaxbygraph early | 2/2 | 1/13/2 | 1 | 0.13 | 0/2 |
| zaxbygraph late | 8/14 | 2/9/8 | 0 | 0.30 | 1/8 |
| opencode-swarm early | 3/17 | 3/33/5 | 0 | 0.04 | 1/3 |
| opencode-swarm late | 3/51 | 0/33/5 | 0 | 0.01 | 0/3 |

| Repo and period | Triage PRs sampled / available | Shipped first-action proxy | Lowest eligible issue number | Conditional key coverage |
| --- | ---: | ---: | ---: | ---: |
| zaxbygraph early | 8/13 | 2/8 | 4/8 | 8/8 |
| zaxbygraph late | 8/23 | 4/8 | 0/8 | 4/8 |
| opencode-swarm early | 3/95 | 0/3 | 0/3 | 3/3 |
| opencode-swarm late | 3/77 | 0/3 | 0/3 | 1/3 |

The first-action proxy asks whether the sampled fixing PR later closed the chosen issue. Both methods use the same eligible pool and abstain when it is empty. The conditional denominator requires that the prior key be present in the scored pool. Replays exclude the fixing PR and check retained creation and submission dates. The shipped snapshot implementation supplies historical state and edge reconstruction. A sensitivity replay clears residual title and body evidence for issues flagged as temporally uncertain; it preserves the TEMP side tables and cannot certify missing history. The raw file lists every selected PR, every retained pool and group, and every temporal disclosure.

## File localization

The comparison uses the same pre-cutoff merged-PR pool and top-five limit. All known closing fixes are excluded as analogs. Only selected fixes supply file truth. The comments visible to localization use the creation time of the earliest known closing PR created on or after the target issue as their cutoff. That PR can be outside the sample. A rare path appeared in one or two prior merged PRs. Zero appearances means unreachable in the evaluation pool. Targets with later revisions or unavailable revision history remain counted and are flagged in the raw output.

| Repo and period | Shipped hits / reachable truth / predictions | Most-touched hits / reachable truth / predictions | Rare hits / truth | Unreachable truth |
| --- | ---: | ---: | ---: | ---: |
| zaxbygraph early | 12/48/20 | 8/48/20 | 0/11 | 103 |
| zaxbygraph late | 36/125/65 | 27/125/65 | 0/32 | 66 |
| opencode-swarm early | 6/57/20 | 3/57/20 | 0/37 | 23 |
| opencode-swarm late | 12/111/25 | 0/111/25 | 0/29 | 75 |

The shipped ranker recovered more reachable paths than most-touched in all four samples and recovered none of the 109 rare truth paths. The raw results give rare precision separately. Unreachable paths contribute to overall recall; their precision is undefined when there were no predictions in that stratum.

## Blind actions and controls

A separate case selector sampled up to three triage PRs per stratum using SHA-256 over `sample`, repository, period and PR number, separated by NUL bytes. A distinct `arm-map` salt assigned the X and Y order. The two judges saw only identically rendered title and gate evidence and no fixing PR, outcome or method. The results preserve both votes and the displayed packets.

Of 12 comparisons, judges agreed on two shipped preferences, one earliest-eligible preference, and eight abstentions. One disagreement stayed unjudged. The 2-to-1 comparison among the three decisive packets is inconclusive. Missing titles account for most abstentions. The zero-duplicate control returns `no_ground_truth`; an offline mention-only control preserves a rankable candidate without prerequisite gates.

We retained the shipped defaults because the evidence is insufficient to promote a scoring change. On early ZaxbyGraph, the lowest-number baseline found the sampled fix’s closure key in 4 of 8 replays, while shipped triage found it in 2 of 8. Other strata had different results. Co-closure captures integrated work only indirectly, and the small samples and frequent blind abstentions limit the comparison.

## Reproduction

Use the four hashed archives in [the historical retrieval benchmark](search-historical-benchmark.md). Run one repository and period at a time under the normal host guard. The benchmark checks fixture hashes before and after and keeps replay tables on a read-only connection.

```text
python tests/benchmark_decision_quality.py --snapshot-root ARCHIVES --repo zaxbyhub/zaxbygraph --period early
python tests/benchmark_decision_quality.py --snapshot-root ARCHIVES --repo zaxbyhub/zaxbygraph --period late
python tests/benchmark_decision_quality.py --snapshot-root ARCHIVES --repo zaxbyhub/opencode-swarm --period early
python tests/benchmark_decision_quality.py --snapshot-root ARCHIVES --repo zaxbyhub/opencode-swarm --period late
python tests/assemble_decision_quality_report.py --judgments docs/decision-quality-results.json EARLY_ZAX.json LATE_ZAX.json EARLY_SWARM.json LATE_SWARM.json
```

Save each run’s JSON stdout separately. The assembler takes frozen independent labels from [the results](decision-quality-results.json) and replaces the replay measurements and matched comparators. It verifies pinned archive hashes and refuses to reuse a blind judgment if its sampled PR, chosen actions, or source evidence changed. Shuffle comparisons include the distribution and explicitly identify the seed-zero example.
