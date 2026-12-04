"""Offline decision-quality replay on four immutable archived GitHub stores.

Each invocation measures one pre-registered repository/period stratum. The
runner never writes a source database and reports unresolved judgments as such.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from itertools import combinations
import json
from pathlib import Path
import random
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from benchmark_brief_disk_cache import file_sha256
from decision_quality_localize import measure_localization
from zaxbygraph import derive, evaluate
from zaxbygraph.db import _readonly_uri

SNAPSHOTS = {
    ("zaxbyhub/zaxbygraph", "early"): (
        "4d20e611881bb280b2e130e7fc9f080e80983c42e72479677b262ec30d5bd203",
        "2026-10-28T17:39:40Z",
    ),
    ("zaxbyhub/zaxbygraph", "late"): (
        "0273344d29f2ac07532a0f91870fa9c99592eb7760fe379e2501d4285cc390e2",
        "2026-10-28T17:39:40Z",
    ),
    ("zaxbyhub/opencode-swarm", "early"): (
        "a2f8cb727fbf7e49c1a98a3066e26a27971955f3c2fa8ad38cae98d571f3f9cc",
        "2026-10-30T02:00:08Z",
    ),
    ("zaxbyhub/opencode-swarm", "late"): (
        "7c4fbb7edb8d0577ea910cae7679610a71e3a70849abaceb9a09f89ebddb53bc",
        "2026-10-30T02:00:08Z",
    ),
}


def instant(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else None


def select_cases(conn, repo, period, threshold, boundary):
    """Choose chronologically spaced PRs independently of replay scores."""
    cases = evaluate._fix_pr_cases(conn, repo, threshold)
    dated = []
    excluded = []
    for case in cases:
        date = instant(case["created_at"])
        if date is None:
            excluded.append({"pr": case["pr"], "reason": "unparseable_pr_created_at"})
        elif (date <= boundary) == (period == "early"):
            dated.append(case)
    dated.sort(key=lambda case: (instant(case["created_at"]), case["pr"]))
    sample_limit = 3 if repo == "zaxbyhub/opencode-swarm" else 8
    count = min(sample_limit, len(dated))
    indexes = [0] if count == 1 else [
        i * (len(dated) - 1) // (count - 1) for i in range(count)
    ] if count else []
    return [dated[index] for index in indexes], {
        "source_cases": len(cases),
        "in_period": len(dated),
        "outside_period": len(cases) - len(dated) - len(excluded),
        "selected": count,
        "sample_limit": sample_limit,
        "invalid_dates": excluded,
        "selection": "systematic chronological spacing independent of scores",
    }


def pairs(groups):
    result = set()
    for group in groups:
        result.update(combinations(sorted(set(group)), 2))
    return result


def groups_from_snapshot(snapshot):
    groups = []
    for bundle in snapshot.get("bundles", []):
        groups.append([
            int(member["number"]) if isinstance(member, dict) else int(member)
            for member in bundle["members"]
        ])
    return groups


def partition(pool, sizes):
    groups = []
    offset = 0
    for size in sizes:
        groups.append(pool[offset:offset + size])
        offset += size
    return groups


def score_groups(groups, truth_members):
    truth = set(combinations(sorted(truth_members), 2))
    proposed = pairs(groups)
    return {
        "pair_numerator": len(proposed & truth),
        "pair_denominator": len(proposed),
        "truth_pairs": len(truth),
        "pair_precision": len(proposed & truth) / len(proposed) if proposed else None,
        "pair_recall": len(proposed & truth) / len(truth) if truth else None,
        "exact_sets": int(any(set(group) == truth_members for group in groups)),
        "proposed_pairs": [list(pair) for pair in sorted(proposed)],
    }


def bundle_metrics(snapshot, truth_members):
    current = groups_from_snapshot(snapshot)
    sizes = [len(group) for group in current]
    pool = list(snapshot.get("pool", []))
    if sum(sizes) > len(pool) or len(set(pool)) != len(pool):
        raise ValueError("emitted bundle sizes exceed or duplicate pool")
    rank_groups = partition(sorted(pool), sizes)
    permutations = []
    for seed in range(200):
        shuffled = pool.copy()
        random.Random(seed).shuffle(shuffled)
        permutations.append(score_groups(partition(shuffled, sizes), truth_members))
    hits = [row["pair_numerator"] for row in permutations]
    exact = [row["exact_sets"] for row in permutations]
    return {
        "pool": pool,
        "group_sizes": sizes,
        "current_groups": current,
        "current": score_groups(current, truth_members),
        "rank_order_groups": rank_groups,
        "rank_order": score_groups(rank_groups, truth_members),
        "same_size_shuffle": {
            "seed_count": len(permutations),
            "seed_zero": permutations[0],
            "pair_hits_min": min(hits),
            "pair_hits_max": max(hits),
            "pair_hits_mean": sum(hits) / len(hits),
            "exact_set_count": sum(exact),
            "note": "same candidate pool and group sizes; co-closure proxy only",
        },
    }


def verify_snapshot(conn, repo, stamp, fixing_pr):
    cutoff = instant(stamp)
    if cutoff is None:
        raise ValueError("unparseable replay cutoff")
    checks = {}
    checks["fixing_pr_absent"] = conn.execute(
        "SELECT 1 FROM items WHERE repo=? AND number=?", (repo, fixing_pr)
    ).fetchone() is None
    for table, column in (("items", "created_at"), ("comments", "created_at"),
                          ("reviews", "submitted_at"), ("item_events", "created_at")):
        rows = conn.execute(
            f"SELECT {column} FROM {table} WHERE repo=?", (repo,)
        )
        late = 0
        unknown = 0
        for row in rows:
            value = instant(row[0])
            if value is None:
                unknown += 1
            elif value > cutoff:
                late += 1
        checks[table] = {"later": late, "unknown": unknown}
    if not checks["fixing_pr_absent"] or any(
        checks[table]["later"] or checks[table]["unknown"]
        for table in ("items", "comments", "reviews", "item_events")
    ):
        raise ValueError("replay contains fixing PR, post-cutoff rows, or undated rows")
    return checks


def replay(conn, repo, case, mode):
    stamp = case["created_at"]
    if instant(stamp) is None:
        return {"pr": case["pr"], "available": False,
                "unavailable_reason": "unparseable replay cutoff"}
    info = evaluate._scoreable_case(conn, repo, case)
    truth = set(info["scoreable"])
    row = {
        "pr": case["pr"],
        "cutoff": stamp,
        "closed_issues": sorted(case["closed"]),
        "visible_truth_issues": sorted(truth),
        "excluded_endpoints": info["excluded_endpoints"],
        "ground_truth": case["ground_truth"],
    }
    try:
        evaluate.prepare_snapshot(conn, repo, stamp, exclude_pr=case["pr"], reopen=True)
        row["temporal_checks"] = verify_snapshot(conn, repo, stamp, case["pr"])
        meta = {r["key"]: json.loads(r["value"]) for r in conn.execute(
            "SELECT key,value FROM asof_meta"
        )}
        row["snapshot_disclosures"] = meta["disclosures"]
        unknown = meta.get("text_as_of_unknown", [])
        if mode == "bundle":
            out = derive.bundle(conn, repo)
            row["bundle"] = bundle_metrics(out, truth)
            row["gated"] = out.get("gated")
            row["dropped"] = out.get("dropped")
        else:
            out = derive.triage(conn, repo, limit=1000, include_gated=False)
            rows = [item for item in out["rows"] if item.get("ranked")]
            pool = [item["number"] for item in rows]
            first = pool[0] if pool else None
            oldest = min(pool) if pool else None
            candidates = {item["number"]: item for item in rows}
            row["action_candidate_evidence"] = [
                {
                    "number": number,
                    "title": candidates[number].get("title"),
                    "gates": candidates[number].get("gates", []),
                    "created_at": candidates[number].get("created_at"),
                }
                for number in sorted({value for value in (first, oldest) if value is not None})
            ]
            row["triage"] = {
                "ranked_pool": pool,
                "ranked_evidence": rows[:3],
                "first": first,
                "lowest_number_first": oldest,
                "top_k_hit": bool(set(pool[:3]) & truth),
                "first_hit": first in truth if first is not None else None,
                "lowest_first_hit": oldest in truth if oldest is not None else None,
                "truth_in_ranked_pool": sorted(truth & set(pool)),
                "truth_outside_ranked_pool": sorted(truth - set(pool)),
                "abstained": first is None,
                "truncated": bool(out.get("truncated")),
                "gated": out.get("gated", {}),
            }
        # Snapshot suppresses uncertified text slots. Blank both text slots for
        # any uncertified issue to test sensitivity to its certified sibling;
        # path/signature data remain a limitation of this probe.
        changes_before = conn.total_changes
        if unknown:
            conn.executemany(
                "UPDATE temp.items SET title='', body='' WHERE repo=? AND number=?"
                " AND (COALESCE(title, '') <> '' OR COALESCE(body, '') <> '')",
                [(repo, number) for number in unknown],
            )
        changed_text = conn.total_changes - changes_before
        if changed_text:
            sensitive = derive.bundle(conn, repo) if mode == "bundle" else derive.triage(
                conn, repo, limit=1000, include_gated=False
            )
            if mode == "bundle":
                row["uncertified_text_sensitivity"] = {
                    "uncertified_items": len(unknown),
                    "candidate_groups": groups_from_snapshot(sensitive),
                    "note": "both text slots blanked for uncertified items; TEMP side data retained",
                }
            else:
                row["uncertified_text_sensitivity"] = {
                    "uncertified_items": len(unknown),
                    "first": next((r["number"] for r in sensitive["rows"]
                                   if r.get("ranked")), None),
                    "note": "NULL text blanked; existing TEMP side data retained",
                }
        else:
            row["uncertified_text_sensitivity"] = {
                "uncertified_items": len(unknown),
                "note": "uncertified items already have no textual signals",
                **({"candidate_groups": row["bundle"]["current_groups"]} if mode == "bundle"
                   else {"first": row["triage"]["first"]}),
            }
        row["available"] = True
    except (ValueError, sqlite3.Error, KeyError, TypeError) as exc:
        row["available"] = False
        row["unavailable_reason"] = f"{type(exc).__name__}: {exc}"
    finally:
        evaluate.drop_snapshot(conn)
    return row


def zero_duplicate_control(conn, repo):
    conn.execute("CREATE TEMP TABLE edges AS SELECT * FROM main.edges WHERE rel <> 'duplicate_of'")
    try:
        evaluate._eval_similar(conn, repo, None, {})
    except evaluate.NoGroundTruthError as exc:
        return {"eligible_duplicate_partners": 0, "result": exc.code,
                "selected_duplicate": None, "evidence": str(exc)}
    finally:
        conn.execute("DROP TABLE IF EXISTS temp.edges")
    raise RuntimeError("zero-duplicate control failed to refuse no-ground-truth")


def summarize_triage(rows):
    available = [row["triage"] for row in rows if row.get("available")]
    nonempty = [row for row in available if row["first"] is not None]
    denominator = len(available)
    scoreable = [row for row in nonempty if row["truth_in_ranked_pool"]]
    return {
        "eligible_count": len(scoreable),
        "available_count": denominator,
        "selected_count": len(rows),
        "first_action": {
            "conditional_hits": sum(bool(row["first_hit"]) for row in scoreable),
            "conditional_denominator": len(scoreable),
            "overall_hits": sum(bool(row["first_hit"]) for row in available),
            "overall_denominator": denominator,
            "all_selected_denominator": len(rows),
            "note": "proxy next-fix hit, not independently judged action quality",
        },
        "top_k_hit": {
            "hits": sum(row["top_k_hit"] for row in available),
            "denominator": denominator,
            "all_selected_denominator": len(rows),
        },
        "gating_abstention": {
            "empty_pools": sum(row["abstained"] for row in available),
            "unavailable": len(rows) - denominator,
            "truth_outside_pool_cases": sum(bool(row["truth_outside_ranked_pool"])
                                             for row in available),
            "truncated_cases": sum(row["truncated"] for row in available),
        },
        "lowest_number_first": {
            "conditional_hits": sum(bool(row["lowest_first_hit"]) for row in scoreable),
            "conditional_denominator": len(scoreable),
            "overall_hits": sum(bool(row["lowest_first_hit"]) for row in available),
            "overall_denominator": denominator,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot-root", type=Path, required=True)
    parser.add_argument("--repo", choices=sorted({key[0] for key in SNAPSHOTS}), required=True)
    parser.add_argument("--period", choices=("early", "late"), required=True)
    args = parser.parse_args()
    expected, boundary_text = SNAPSHOTS[(args.repo, args.period)]
    db = args.snapshot_root / args.period / args.repo / "history.db"
    before = file_sha256(db)
    if before != expected:
        parser.error(f"snapshot digest mismatch for {args.repo} {args.period}")
    conn = sqlite3.connect(_readonly_uri(db), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")
        item_count = conn.execute("SELECT COUNT(*) FROM items WHERE repo=?", (args.repo,)).fetchone()[0]
        bundle_cases, bundle_selection = select_cases(
            conn, args.repo, args.period, 2, instant(boundary_text)
        )
        triage_cases, triage_selection = select_cases(
            conn, args.repo, args.period, 1, instant(boundary_text)
        )
        bundle_rows = []
        for case in bundle_cases:
            print(f"bundle fix PR {case['pr']}", file=sys.stderr, flush=True)
            bundle_rows.append(replay(conn, args.repo, case, "bundle"))
        triage_rows = []
        for case in triage_cases:
            print(f"triage fix PR {case['pr']}", file=sys.stderr, flush=True)
            triage_rows.append(replay(conn, args.repo, case, "triage"))
        print("localization", file=sys.stderr, flush=True)
        localization = measure_localization(conn, args.repo, triage_cases)
        control = zero_duplicate_control(conn, args.repo)
    finally:
        evaluate.drop_snapshot(conn)
        if conn.in_transaction:
            conn.rollback()
        conn.close()
    after = file_sha256(db)
    if after != expected:
        parser.error("snapshot digest changed while running")
    role = "development_exposed" if (args.repo, args.period) == (
        "zaxbyhub/zaxbygraph", "late"
    ) else "held_out" if (args.repo, args.period) == (
        "zaxbyhub/opencode-swarm", "early"
    ) else "cross_time_reference"
    corpus = {
        "repo": args.repo, "period": args.period, "items": item_count,
        "snapshot_sha256": expected, "snapshot_sha256_before": before,
        "snapshot_sha256_after": after, "cohort_role": role,
        "fixing_pr_excluded": bool(bundle_rows or triage_rows) and all(
            row.get("available") and row.get("temporal_checks", {}).get("fixing_pr_absent")
            for row in bundle_rows + triage_rows
        ),
        "fix_pr_numbers": sorted({case["pr"] for case in bundle_cases + triage_cases}),
        "bundle_selection": bundle_selection, "triage_selection": triage_selection,
        "split_boundary": boundary_text,
    }
    triage = summarize_triage(triage_rows)
    triage.update({"repo": args.repo, "period": args.period, "cases": triage_rows})
    localization.update({"repo": args.repo, "period": args.period})
    report = {
        "corpora": [corpus],
        "bundle": {"strata": [{"repo": args.repo, "period": args.period,
                                "cases": bundle_rows}]},
        "triage": {"strata": [triage],
                   "lowest_number_first": triage["lowest_number_first"]},
        "localization": {"strata": [localization]},
        "zero_duplicate_control": control,
    }
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
