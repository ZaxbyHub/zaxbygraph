"""Assemble a decision-quality report from four benchmark runs and frozen judgments."""
from __future__ import annotations

import argparse
from itertools import chain
import json
from pathlib import Path
import random

from benchmark_decision_quality import partition, summarize_triage


MAX_INPUT_BYTES = 16 * 1024 * 1024
STRATA = {
    (repo, period)
    for repo in ("zaxbyhub/zaxbygraph", "zaxbyhub/opencode-swarm")
    for period in ("early", "late")
}


def load_object(path: Path) -> dict:
    with path.open("rb") as stream:
        payload = stream.read(MAX_INPUT_BYTES + 1)
    if len(payload) > MAX_INPUT_BYTES:
        raise ValueError(f"result input exceeds the limit: {path}")
    data = json.loads(payload)
    if not isinstance(data, dict):
        raise ValueError(f"expected one JSON object: {path}")
    return data


def flat(groups: list[list[int]]) -> list[int]:
    return list(chain.from_iterable(groups))


def comparable(case: dict) -> dict:
    if not case["available"]:
        reason = case["unavailable_reason"]
        return {
            "pr": case["pr"], "current_candidate_ids": [], "candidate_pool_ids": [],
            "baselines": [
                {"method": method, "available": False, "unavailable_reason": reason}
                for method in ("rank_order", "same_size_shuffle")
            ],
        }
    bundle = case["bundle"]
    current = flat(bundle["current_groups"])
    seed_zero = bundle["same_size_shuffle"]["seed_zero"]
    shuffled_pool = bundle["pool"].copy()
    random.Random(0).shuffle(shuffled_pool)
    shuffled_ids = flat(partition(shuffled_pool, bundle["group_sizes"]))
    shuffle = {"method": "same_size_shuffle", "seed_count": 200}
    if len(shuffled_ids) == len(current):
        shuffle.update(available=True, candidate_ids=shuffled_ids, **seed_zero)
    else:
        shuffle.update(
            available=False,
            unavailable_reason="pair evidence did not identify every shuffled group member",
        )
    return {
        "pr": case["pr"],
        "current_candidate_ids": current,
        "candidate_pool_ids": bundle["pool"],
        "baselines": [
            {
                "method": "rank_order", "available": True,
                "candidate_ids": flat(bundle["rank_order_groups"]), **bundle["rank_order"],
            },
            shuffle,
        ],
    }


def verify_reference_control() -> dict:
    """A stored mention alone cannot gate otherwise rankable work."""
    from contextlib import closing
    from tempfile import TemporaryDirectory

    from fixtures import FakeGitHubSource, REPO, issue
    from zaxbygraph.db import connect, init_schema
    from zaxbygraph.derive import triage
    from zaxbygraph.sync import sync_repo

    with TemporaryDirectory(prefix="decision-prerequisite-") as tmp:
        with closing(connect(Path(tmp) / "control.db")) as conn:
            init_schema(conn)
            source = FakeGitHubSource()
            source.add_issue(issue(671, title="Independent polish",
                                   body="Related context: see #672 for wording."))
            source.add_issue(issue(672, title="Reference wording",
                                   body="Track documentation wording separately."))
            sync_repo(conn, source, REPO)
            mention = conn.execute(
                "SELECT 1 FROM edges WHERE repo=? AND src_id='671'"
                " AND dst_id='672' AND rel='mentions'", (REPO,)
            ).fetchone()
            candidate = next(row for row in triage(conn, REPO, include_gated=True)["rows"]
                             if row["number"] == 671)
            if mention is None or not candidate.get("ranked") or candidate.get("gates"):
                raise ValueError("a mention did not remain a rankable, non-blocking relation")
    return {"scope": "offline FakeGitHubSource control", "mention_stored": True,
            "referencing_issue": 671, "mentioned_issue": 672, "ranked": True, "gates": []}


def aggregate(paths: list[Path], judgments: dict) -> dict:
    indexed = {}
    for path in paths:
        shard = load_object(path)
        (corpus,) = shard["corpora"]
        key = corpus["repo"], corpus["period"]
        if key not in STRATA or key in indexed:
            raise ValueError(f"unexpected or repeated stratum {key}")
        if not (
            corpus["snapshot_sha256"]
            == corpus["snapshot_sha256_before"]
            == corpus["snapshot_sha256_after"]
        ):
            raise ValueError(f"unstable snapshot in {key}")
        indexed[key] = shard
    if indexed.keys() != STRATA:
        raise ValueError("provide one result per repository and period")

    shards = [indexed[key] for key in sorted(indexed)]
    corpora = [shard["corpora"][0] for shard in shards]
    bundles = [shard["bundle"]["strata"][0] for shard in shards]
    triage = []
    for shard in shards:
        (row,) = shard["triage"]["strata"]
        triage.append({**row, **summarize_triage(row["cases"])})
    localization = [shard["localization"]["strata"][0] for shard in shards]
    occurrences = dict(judgments["original_occurrences"])
    occurrences["comparisons"] = [
        {
            "repo": corpus["repo"], "period": corpus["period"],
            "snapshot_sha256": corpus["snapshot_sha256"],
            "geometries": [comparable(case) for case in bundle["cases"]],
        }
        for corpus, bundle in zip(corpora, bundles, strict=True)
    ]
    control = indexed[("zaxbyhub/zaxbygraph", "late")]["zero_duplicate_control"]
    return {
        "corpora": corpora,
        "bundle": {"strata": bundles},
        "triage": {
            "strata": triage,
            "lowest_number_first": {
                f"{row['repo']}/{row['period']}": row["lowest_number_first"] for row in triage
            },
        },
        "localization": {"strata": localization},
        "original_occurrences": occurrences,
        "blind_actions": judgments["blind_actions"],
        "zero_duplicate_control": control,
        "false_prerequisite_control": verify_reference_control(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--judgments", required=True, type=Path,
                        help="JSON containing original_occurrences and blind_actions")
    parser.add_argument("runs", nargs=4, type=Path)
    args = parser.parse_args()
    try:
        report = aggregate(args.runs, load_object(args.judgments))
    except (OSError, TypeError, ValueError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
