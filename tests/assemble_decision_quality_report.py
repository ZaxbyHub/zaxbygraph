"""Assemble a decision-quality report from four benchmark runs and frozen judgments."""
from __future__ import annotations

import argparse
import hashlib
from itertools import chain
import json
from pathlib import Path
import random
import re

from benchmark_decision_quality import SNAPSHOTS, partition, summarize_triage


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
    distribution = bundle["same_size_shuffle"]
    seed_zero = distribution["seed_zero"]
    shuffled_pool = bundle["pool"].copy()
    random.Random(0).shuffle(shuffled_pool)
    shuffled_ids = flat(partition(shuffled_pool, bundle["group_sizes"]))
    shuffle = {
        "method": "same_size_shuffle",
        "example_seed": 0,
        **{key: value for key, value in distribution.items() if key != "seed_zero"},
    }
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
                "SELECT 1 FROM edges WHERE repo=? AND src_type='item' AND src_id=?"
                " AND dst_type='item' AND dst_id=? AND rel='mentions'", (REPO, "671", "672")
            ).fetchone()
            candidate = next(row for row in triage(conn, REPO, include_gated=True)["rows"]
                             if row["number"] == 671)
            if mention is None or not candidate.get("ranked") or candidate.get("gates"):
                raise ValueError("a mention did not remain a rankable, non-blocking relation")
    return {"scope": "offline FakeGitHubSource control", "mention_stored": True,
            "referencing_issue": 671, "mentioned_issue": 672, "ranked": True, "gates": []}


def action_packet(repo: str, period: str, case: dict) -> tuple[str, dict, dict]:
    """Reconstruct the evidence shown to the judges, including arm assignment."""
    context = f"{repo}\0{period}\0{case['pr']}"
    packet_id = hashlib.sha256(f"packet\0{context}".encode()).hexdigest()[:20]
    arm_hash = hashlib.sha256(f"arm-map\0{context}".encode()).hexdigest()
    methods = ("shipped", "lowest_number_first")
    if int(arm_hash[:8], 16) % 2:
        methods = methods[::-1]
    mapping = dict(zip(("X", "Y"), methods, strict=True))
    numbers = {"shipped": case.get("triage", {}).get("first"),
               "lowest_number_first": case.get("triage", {}).get("lowest_number_first")}
    evidence = {row["number"]: row for row in case.get("action_candidate_evidence", [])}

    def display(number):
        row = evidence.get(number)
        if row is None:
            return None
        title = row.get("title")
        if isinstance(title, str) and title.strip():
            title = title.strip()
            if len(title) > 8192:
                raise ValueError("blind action title exceeds evidence limit")
            title = re.sub(r"https?://\S+", "[link]", title, flags=re.IGNORECASE)
            title = re.sub(r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#\d+", "[issue reference]", title)
            title = re.sub(r"\b(issue|PR)\s+#?\d+\b", r"\1 reference", title, flags=re.IGNORECASE)
        else:
            title = None
        gates = row.get("gates")
        has_gates = isinstance(gates, list)
        return {"title": title, "title_available": title is not None,
                "gates": sorted(gate for gate in gates if isinstance(gate, str)) if has_gates else None,
                "gate_evidence_available": has_gates}

    actions = {f"action_{arm.lower()}": display(numbers[method]) for arm, method in mapping.items()}
    same_candidate = numbers["shipped"] is not None and numbers["shipped"] == numbers["lowest_number_first"]
    if same_candidate or actions["action_x"] == actions["action_y"]:
        actions["sampling_note"] = (
            "The displayed evidence may be identical; judge whether it supports "
            "a distinction, otherwise abstain."
        )
    return packet_id, mapping, actions


def verify_judgments(judgments: dict, indexed: dict) -> None:
    """Require frozen judgments to match the archive and actions they describe."""
    occurrences = judgments["original_occurrences"]
    for group in ("hits", "misses", "outside_key"):
        for row in occurrences[group]:
            key = row["repo"], row["period"]
            if row["snapshot_sha256"] != SNAPSHOTS[key][0]:
                raise ValueError(f"pair judgment archive mismatch in {key}")

    def proposals(strata):
        return {
            (stratum["repo"], stratum["period"], case["pr"]): (
                case.get("available"),
                case.get("triage", {}).get("first"),
                case.get("triage", {}).get("lowest_number_first"),
                case.get("action_candidate_evidence"),
            )
            for stratum in strata for case in stratum["cases"]
        }

    prior = proposals(judgments["triage"]["strata"])
    strata = [shard["triage"]["strata"][0] for shard in indexed.values()]
    current = proposals(strata)
    cases = {(s["repo"], s["period"], c["pr"]): c for s in strata for c in s["cases"]}
    expected = set()
    for stratum in strata:
        repo, period = stratum["repo"], stratum["period"]
        ordered = sorted(
            (case["pr"] for case in stratum["cases"]),
            key=lambda pr: hashlib.sha256(f"sample\0{repo}\0{period}\0{pr}".encode()).hexdigest(),
        )
        expected.update((repo, period, pr) for pr in ordered[:3])

    rows = judgments["blind_actions"]["cases"]
    keys = [(row["repo"], row["period"], row["fix_pr"]) for row in rows]
    if len(keys) != len(expected) or set(keys) != expected:
        raise ValueError("blind judgments must match deterministic sample coverage")
    for key, row in zip(keys, rows, strict=True):
        if (row["snapshot_sha256"] != SNAPSHOTS[key[:2]][0]
                or key not in prior or key not in current or prior[key] != current[key]):
            raise ValueError(f"blind judgment evidence mismatch for {key}")
        packet_id, mapping, evidence = action_packet(*key[:2], cases[key])
        shown = row["shown_evidence"]
        if (row["case_id"] != packet_id or row["mapping"] != mapping
                or shown != {"packet_id": packet_id, **evidence}):
            raise ValueError(f"blind judgment packet mismatch for {key}")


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
            == SNAPSHOTS[key][0]
        ):
            raise ValueError(f"unstable snapshot in {key}")
        indexed[key] = shard
    if indexed.keys() != STRATA:
        raise ValueError("provide one result per repository and period")

    verify_judgments(judgments, indexed)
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
