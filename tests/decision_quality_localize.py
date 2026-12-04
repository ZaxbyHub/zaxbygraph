"""Development-only localization evidence for issue #114.

This module measures path recall/precision by historical path frequency on the
same as-of candidate pool used by the production localizer. It deliberately
keeps each target's paths and cutoff evidence so a reader can audit the
aggregate. No result here changes the shipped scorer.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import PurePosixPath, PureWindowsPath
import sqlite3
from typing import Any

from zaxbygraph import evaluate
from zaxbygraph.derive import localize_files


def _metric(numerator: int, denominator: int, reason: str) -> dict[str, Any]:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "value": numerator / denominator if denominator else None,
        **({} if denominator else {"reason": reason}),
    }


def _repo_path(value: str) -> str | None:
    """Return a normalized repository-relative path; never emit host paths."""
    path = value.replace("\\", "/")
    if PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute():
        return None
    if any(part == ".." for part in PurePosixPath(path).parts):
        return None
    return path


def _visible_path_counts(
    conn: sqlite3.Connection,
    repo: str,
    cutoff: str,
    excluded_prs: set[int],
) -> Counter[str]:
    """Count distinct merged PRs touching each path in the visible pool."""
    rows = conn.execute(
        "SELECT pf.number, pf.path, pf.status, i.merged_at FROM pr_files pf"
        " JOIN items i ON i.repo = pf.repo AND i.number = pf.number"
        " WHERE pf.repo = ? AND i.merged_at IS NOT NULL",
        (repo,),
    ).fetchall()
    cutoff_dt = evaluate._parse_instant(cutoff)
    per_pr: dict[int, set[str]] = {}
    for row in rows:
        try:
            number = int(row["number"])
        except (TypeError, ValueError):
            continue
        if number in excluded_prs or row["status"] == "removed":
            continue
        merged_dt = evaluate._parse_instant(row["merged_at"])
        if cutoff_dt is None or merged_dt is None or merged_dt > cutoff_dt:
            continue
        path = _repo_path(row["path"])
        if path is not None:
            per_pr.setdefault(number, set()).add(path)
    counts: Counter[str] = Counter()
    for paths in per_pr.values():
        counts.update(paths)
    return counts


def _path_bucket(count: int) -> str:
    if count == 0:
        return "unreachable"
    if count <= 2:
        return "rare"
    return "common"


def _ratio_for_paths(
    selected: set[str], denominator_paths: set[str], *, reason: str
) -> dict[str, Any]:
    intersection = selected & denominator_paths
    return _metric(len(intersection), len(denominator_paths), reason)


def _bucket_summary(
    records: list[dict[str, Any]],
    bucket: str,
    field: str,
) -> dict[str, Any]:
    truths = [set(row["truth_buckets"][bucket]) for row in records]
    predictions = [set(row[field][bucket]) for row in records]
    truth_paths = set().union(*truths) if truths else set()
    predicted_paths = set().union(*predictions) if predictions else set()
    truth_total = sum(map(len, truths))
    predicted_total = sum(map(len, predictions))
    hits = sum(len(t & p) for t, p in zip(truths, predictions))
    target_hits = sum(bool(t & p) for t, p in zip(truths, predictions))
    return {
        "target_count": len(records),
        "truth_path_count": truth_total,
        "prediction_path_count": predicted_total,
        "hits": hits,
        "target_hits": target_hits,
        "precision": _metric(
            hits, predicted_total,
            "no top-five predictions in this path-frequency stratum",
        ),
        "recall": _metric(
            hits, truth_total,
            "no truth paths in this path-frequency stratum",
        ),
        "exact_truth_paths": sorted(truth_paths),
        "exact_predicted_paths": sorted(predicted_paths),
    }


def _aggregate(
    records: list[dict[str, Any]], field: str
) -> dict[str, Any]:
    eligible = [row for row in records if row["truth_paths"]]
    rare = _bucket_summary(eligible, "rare", field)
    unreachable = _bucket_summary(eligible, "unreachable", field)
    common = _bucket_summary(eligible, "common", field)
    return {
        "eligible_count": len(eligible),
        "target_count": len(records),
        "rare_path_recall": rare["recall"],
        "rare_path_precision": rare["precision"],
        "unreachable_path_recall": unreachable["recall"],
        "unreachable_path_precision": {
            "numerator": None,
            "denominator": None,
            "value": None,
            "reason": "unreachable paths are absent from the visible candidate pool",
        },
        "frequency_strata": {
            "rare_1_2": rare,
            "common_3_plus": common,
            "unreachable_0": unreachable,
        },
    }


def measure_localization(
    conn: sqlite3.Connection, repo: str, cases: list[dict]
) -> dict[str, Any]:
    """Measure selected fixing-PR cases with production localization.

    Each case has pr, created_at, and closed keys as returned by
    evaluate._fix_pr_cases. Target issue timestamps define candidate visibility;
    the earliest applicable fixing-PR timestamp defines the comment cutoff.
    Only selected fixes supply file truth. Every known closing fix for a
    target is excluded from the path pool.
    """
    all_cases = evaluate._fix_pr_cases(conn, repo, 1)
    selected_targets: dict[int, set[int]] = {}
    for case in cases:
        pr = int(case["pr"])
        for target in case["closed"]:
            selected_targets.setdefault(int(target), set()).add(pr)

    records: list[dict[str, Any]] = []
    disclosures: list[dict[str, Any]] = []
    for target in sorted(selected_targets):
        closers = sorted(
            int(case["pr"]) for case in all_cases if target in case["closed"]
        )
        if not closers:
            disclosures.append({
                "target": target,
                "selected_fix_prs": sorted(selected_targets[target]),
                "reason": "no_closing_fix_case_available",
            })
            continue
        target_created = evaluate._item_created(conn, repo, target)
        cutoff_dt = evaluate._parse_instant(target_created)
        if cutoff_dt is None:
            disclosures.append({
                "target": target,
                "selected_fix_prs": sorted(selected_targets[target]),
                "closing_fix_prs": closers,
                "reason": "target_created_at_missing_or_unparseable",
            })
            continue
        timestamped_closers: list[tuple[Any, int, str]] = []
        for pr in closers:
            created = evaluate._item_created(conn, repo, pr)
            parsed = evaluate._parse_instant(created)
            if parsed is not None and parsed >= cutoff_dt:
                timestamped_closers.append((parsed, pr, created))
        if not timestamped_closers:
            disclosures.append({
                "target": target,
                "selected_fix_prs": sorted(selected_targets[target]),
                "closing_fix_prs": closers,
                "reason": "no_applicable_closing_fix_timestamp",
            })
            continue
        _, first_fix_pr, comment_cutoff = min(timestamped_closers)
        applicable_closers = sorted(pr for _, pr, _ in timestamped_closers
                                    if pr in selected_targets[target])
        truth: set[str] = set()
        for pr in applicable_closers:
            truth |= evaluate._merged_pr_files(conn, repo, pr)
        if not truth:
            disclosures.append({
                "target": target,
                "selected_fix_prs": sorted(selected_targets[target]),
                "closing_fix_prs": closers,
                "applicable_closing_fix_prs": applicable_closers,
                "reason": "applicable_closing_fixes_have_no_file_truth",
            })
            continue
        leakage: list[str] = []
        revised, revisions_ok = evaluate._revised_after(conn, repo, target, cutoff_dt)
        if not revisions_ok:
            leakage.append("revisions_unavailable")
        elif revised:
            leakage.append("item_revised_after_cutoff")
        pool = evaluate._eval_pool(conn, repo, target, target_created, closers)
        counts = _visible_path_counts(conn, repo, target_created, set(closers))
        # Keep only paths with the same normalized spelling used by the pool.
        pool &= set(counts)
        truth_paths = {_repo_path(path) for path in truth}
        truth_paths.discard(None)
        reachable_truth = truth_paths & pool
        unreachable_truth = truth_paths - pool
        if not reachable_truth and not unreachable_truth:
            disclosures.append({
                "target": target,
                "selected_fix_prs": sorted(selected_targets[target]),
                "closing_fix_prs": closers,
                "reason": "no_valid_repository_relative_truth_paths",
            })
            continue

        out = localize_files(
            conn,
            repo,
            target,
            cutoff=target_created,
            top=5,
            excluded_prs=set(closers),
            comment_cutoff=comment_cutoff,
        )
        leakage.extend(out.get("leakage_notes", []))
        ranked = []
        for entry in out.get("files", [])[:5]:
            path = _repo_path(entry["path"])
            if path is not None and path in pool and path not in ranked:
                ranked.append(path)
        most_touched = sorted(pool, key=lambda path: (-counts[path], path))[:5]
        truth_buckets = {
            "rare": sorted(path for path in reachable_truth if _path_bucket(counts[path]) == "rare"),
            "common": sorted(path for path in reachable_truth if _path_bucket(counts[path]) == "common"),
            "unreachable": sorted(unreachable_truth),
        }
        ranked_buckets = {
            bucket: sorted(path for path in ranked if _path_bucket(counts[path]) == bucket)
            for bucket in ("rare", "common", "unreachable")
        }
        touched_buckets = {
            bucket: sorted(path for path in most_touched if _path_bucket(counts[path]) == bucket)
            for bucket in ("rare", "common", "unreachable")
        }
        records.append({
            "target": target,
            "selected_fix_prs": sorted(selected_targets[target]),
            "closing_fix_prs": closers,
            "applicable_closing_fix_prs": applicable_closers,
            "first_applicable_fix_pr": first_fix_pr,
            "target_created_at": target_created,
            "comment_cutoff": comment_cutoff,
            "visible_pool_size": len(pool),
            "visible_pool_sha256": hashlib.sha256(
                json.dumps(sorted(pool), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "path_frequencies": {
                path: counts[path]
                for path in sorted(set(truth_paths) | set(ranked) | set(most_touched))
            },
            "truth_paths": sorted(reachable_truth | unreachable_truth),
            "reachable_truth_paths": sorted(reachable_truth),
            "unreachable_truth_paths": sorted(unreachable_truth),
            "truth_buckets": truth_buckets,
            "ranked_top_five": ranked,
            "most_touched_top_five": most_touched,
            "ranked_buckets": ranked_buckets,
            "most_touched_buckets": touched_buckets,
            "truth_hits": sorted(set(ranked) & reachable_truth),
            "most_touched_hits": sorted(set(most_touched) & reachable_truth),
            "leakage_disclosures": sorted(set(leakage)),
        })

    ranked_summary = _aggregate(records, "ranked_buckets")
    baseline_summary = _aggregate(records, "most_touched_buckets")
    # The full category details are retained for independent inspection.
    return {
        **ranked_summary,
        "matched_most_touched": {
            **baseline_summary,
            "matching": "same target, cutoff, visible path pool, exclusions, and top-five size",
        },
        "targets": records,
        "unavailable_targets": disclosures,
        "disclosures": {
            "frequency": "number of distinct visible merged PRs touching each path",
            "rare": "frequency 1-2",
            "common": "frequency >=3",
            "unreachable": "frequency 0 in the visible pool",
            "first_fix_cutoff": "earliest timestamped closing fix at or after target creation",
            "fixing_pr_exclusion": "all merged fixes closing the target are excluded from the historical path pool",
            "metric_denominators": "path precision/recall use exact path counts; null values carry a reason",
        },
    }
