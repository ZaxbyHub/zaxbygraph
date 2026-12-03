"""Evaluate held-out search cases against the shipped FTS ranking.

Input is a frozen JSON object with a ``cases`` array. Each case has ``repo``,
``period``, ``family``, ``query``, and ``relevant`` (item numbers). Optional
``sources`` entries contain ``kind``, ``id``, and ``url``. A source may also
name its item with ``number``; otherwise it is accepted for any relevant item
in that case. Optional ``evidence_url`` and ``date`` fields are copied through
to the output for auditability.

The harness is read-only. It compares the shipped search ranking, a lexical
reranking of its top candidate pool, and a one-hop expansion over stored
GitHub-reported ``closes`` edges. The latter keeps link-derived candidates
after each seed candidate and marks their citation as absent because they did
not produce a text match.

Run from the checkout root with the repo's supported Python:
    python tests/benchmark_search_heldout.py --cases PATH --cache-root PATH
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path
from time import perf_counter
from typing import Any

try:
    from zaxbygraph.query import search
except ImportError as exc:  # pragma: no cover - helpful standalone invocation
    raise SystemExit("Run with the checkout's src directory on PYTHONPATH") from exc


METHODS = ("shipped_fts", "lexical_rerank", "closes_expansion")
MAX_CASES = 500
MAX_CANDIDATES = 200
MAX_REPEATS = 25
MAX_TEXT_CHARS = 8192
MAX_CHILDREN_PER_KIND = 40
MAX_CLOSURE_EDGES = 200
_REPO = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*")
MAX_INPUT_BYTES = 10 * 1024 * 1024
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def _tokens(value: str) -> list[str]:
    return [part.casefold() for part in _WORD.findall(value)]


def _validate_cases(path: Path) -> list[dict[str, Any]]:
    if path.stat().st_size > MAX_INPUT_BYTES:
        raise ValueError(f"case file exceeds {MAX_INPUT_BYTES} bytes")
    raw = json.loads(path.read_text(encoding="utf-8"))
    cases = raw.get("cases") if isinstance(raw, dict) else None
    if not isinstance(cases, list) or not cases or len(cases) > MAX_CASES:
        raise ValueError(f"cases must be a non-empty list of at most {MAX_CASES}")
    seen: set[tuple[str, str, str]] = set()
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise ValueError(f"case {index} must be an object")
        for key in ("repo", "period", "family", "query"):
            if not isinstance(case.get(key), str) or not case[key].strip():
                raise ValueError(f"case {index} requires non-empty string {key}")
        if "group" in case and (not isinstance(case["group"], str) or not case["group"].strip()):
            raise ValueError(f"case {index} group must be a non-empty string")
        if _REPO.fullmatch(case["repo"]) is None:
            raise ValueError(f"case {index} repo must be owner/repo")
        case["repo"] = case["repo"].lower()
        relevant = case.get("relevant")
        if not isinstance(relevant, list) or bool(relevant) == (case["family"] == "no-match"):
            raise ValueError(f"case {index} requires positive qrels or an explicit no-match case")
        if any(type(number) is not int or number <= 0 for number in relevant):
            raise ValueError(f"case {index} relevant entries must be positive integers")
        case["relevant"] = sorted(set(relevant))
        sources = case.get("sources", [])
        if not isinstance(sources, list):
            raise ValueError(f"case {index} sources must be a list")
        for source in sources:
            if not isinstance(source, dict) or not {"kind", "id", "url"} <= source.keys():
                raise ValueError(f"case {index} source requires kind, id, and url")
            if not isinstance(source["kind"], str) or type(source["id"]) is not int:
                raise ValueError(f"case {index} source kind/id have invalid types")
            if source["url"] is not None and not isinstance(source["url"], str):
                raise ValueError(f"case {index} source url must be a string or null")
            if "number" in source and source["number"] not in case["relevant"]:
                raise ValueError(f"case {index} source number must be relevant")
        key = (case["repo"].casefold(), case["period"], case["query"])
        if key in seen:
            raise ValueError(f"duplicate repo/period/query case at index {index}")
        seen.add(key)
    return cases


def _database_path(root: Path, repo: str) -> Path:
    owner, name = (part.casefold() for part in repo.split("/", 1))
    path = (root / owner / name / "history.db").resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError(f"snapshot path escapes cache root for {repo}")
    if not path.is_file():
        raise FileNotFoundError(f"no existing cache for {repo}: {path}")
    return path


def _open_readonly(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute("BEGIN")
    conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    return conn


def _candidate_rows(conn: sqlite3.Connection, repo: str, numbers: list[int]) -> list[dict[str, Any]]:
    if not numbers:
        return []
    marks = ",".join("?" for _ in numbers)
    items = conn.execute(
        f"SELECT repo, number, kind, substr(title,1,{MAX_TEXT_CHARS}) AS title, "
        f"substr(body,1,{MAX_TEXT_CHARS}) AS body, state, updated_at, html_url "
        f"FROM items WHERE repo = ? AND number IN ({marks})",
        [repo, *numbers],
    ).fetchall()
    by_number = {int(row["number"]): dict(row) for row in items}
    if not by_number:
        return []
    for number, item in by_number.items():
        text = item["_child_text"] = []
        for table, key in (("comments", "pk"), ("reviews", "id")):
            rows = conn.execute(
                f"SELECT substr(body,1,?) FROM {table} WHERE repo = ? AND number = ? "
                f"ORDER BY {key} LIMIT ?",
                (MAX_TEXT_CHARS, repo, number, MAX_CHILDREN_PER_KIND),
            )
            text.extend(row[0] or "" for row in rows)
    return list(by_number.values())


def _lexical_rank(conn: sqlite3.Connection, repo: str, query: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rerank only the FTS candidate pool with fixed, transparent weights."""
    query_terms = Counter(_tokens(query))

    def score(row: dict[str, Any]) -> tuple[float, int, int]:
        title = Counter(_tokens(row.get("title") or ""))
        body = Counter(_tokens(row.get("body") or ""))
        children = Counter(_tokens(" ".join(row.get("_child_text", []))))
        value = sum(min(count, title[term]) * 5 for term, count in query_terms.items())
        value += sum(min(count, body[term]) * 2 for term, count in query_terms.items())
        value += sum(min(count, children[term]) for term, count in query_terms.items())
        phrase = " ".join(_tokens(query))
        all_text = " ".join(_tokens(" ".join((row.get("title") or "", row.get("body") or "", *row.get("_child_text", [])))))
        if phrase and phrase in all_text:
            value += 1
        return (value, -int(row["_rank"]), -int(row["number"]))

    return sorted(rows, key=score, reverse=True)


def _closing_neighbors(conn: sqlite3.Connection, repo: str, numbers: list[int]) -> dict[int, list[int]]:
    """Read one-hop GitHub-reported closures, excluding keyword-derived edges."""
    if not numbers:
        return {}
    marks = ",".join("?" for _ in numbers)
    rows = conn.execute(
        "SELECT src_id, dst_id FROM edges WHERE repo = ? AND rel = 'closes' "
        "AND confidence = 'EXTRACTED' AND source IN ('timeline', 'closing_ref') "
        "AND src_type = 'item' AND dst_type = 'item' "
        f"AND (src_id IN ({marks}) OR dst_id IN ({marks})) "
        "ORDER BY src_id, dst_id, source LIMIT ?",
        [repo, *[str(n) for n in numbers], *[str(n) for n in numbers], MAX_CLOSURE_EDGES],
    ).fetchall()
    wanted = set(numbers)
    neighbors: dict[int, set[int]] = defaultdict(set)
    for row in rows:
        try:
            source, destination = int(row["src_id"]), int(row["dst_id"])
        except (TypeError, ValueError):
            continue
        if source in wanted:
            neighbors[source].add(destination)
        if destination in wanted:
            neighbors[destination].add(source)
    return {number: sorted(values) for number, values in neighbors.items()}


def _expand_closes(conn: sqlite3.Connection, repo: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seeds = [int(row["number"]) for row in rows]
    neighbors = _closing_neighbors(conn, repo, seeds)
    added = sorted({number for values in neighbors.values() for number in values} - set(seeds))
    extras = {int(row["number"]): row for row in _candidate_rows(conn, repo, added)}
    output: list[dict[str, Any]] = []
    emitted: set[int] = set()
    for seed in rows:
        number = int(seed["number"])
        if number not in emitted:
            output.append(seed)
            emitted.add(number)
        for neighbor in neighbors.get(number, []):
            if neighbor in extras and neighbor not in emitted:
                extra = dict(extras[neighbor])
                extra["snippet"] = ""
                extra["comment_snippet"] = ""
                extra["review_snippet"] = ""
                extra["comment_match"] = None
                extra["review_match"] = None
                extra["matching_comments"] = 0
                extra["matching_reviews"] = 0
                extra["_expanded_from"] = number
                output.append(extra)
                emitted.add(neighbor)
    return output


def _source_correct(case: dict[str, Any], row: dict[str, Any]) -> bool | None:
    expected = case.get("sources", [])
    if not expected:
        return None
    number = int(row["number"])
    applicable = [source for source in expected if source.get("number", number) == number]
    if not applicable:
        return None
    for field in ("comment_match", "review_match"):
        actual = row.get(field)
        if actual is None:
            continue
        for source in applicable:
            if (actual.get("kind"), actual.get("id"), actual.get("url")) == (
                source["kind"], source["id"], source["url"]
            ):
                return True
    return False


def _rank_metrics(
    case: dict[str, Any],
    rows: list[dict[str, Any]],
    top_k: int,
    candidate_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    relevant = set(case["relevant"])
    numbers = [int(row["number"]) for row in rows]
    if not relevant:
        return {"no_match_correct": not numbers, "returned": len(numbers[:top_k])}
    relevant_ranks = {
        str(number): next((i for i, found in enumerate(numbers[:top_k], 1) if found == number), None)
        for number in sorted(relevant)
    }
    ranks = [rank for rank in relevant_ranks.values() if rank is not None]
    rank = min(ranks) if ranks else None
    returned_relevant = [row for row in rows[:top_k] if int(row["number"]) in relevant]
    source_checks = [_source_correct(case, row) for row in returned_relevant]
    judged_sources = [value for value in source_checks if value is not None]
    candidate_numbers = {
        int(row["number"]) for row in (candidate_rows if candidate_rows is not None else rows)
    }
    return {
        "relevant_ranks_at_k": relevant_ranks,
        "rank": rank,
        "recall_at_k": len(set(numbers[:top_k]) & relevant) / len(relevant),
        "reciprocal_rank": 1 / rank if rank else 0.0,
        "source_judged": len(judged_sources),
        "source_correct": sum(judged_sources),
        "source_accuracy": (sum(judged_sources) / len(judged_sources)) if judged_sources else None,
        "candidate_recall": len(candidate_numbers & relevant) / len(relevant),
        "candidate_relevant": len(candidate_numbers & relevant),
        "candidate_total": len(candidate_numbers),
    }


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(fraction * len(ordered)) - 1))
    return ordered[index]


def _response_bytes(rows: list[dict[str, Any]], top_k: int) -> int:
    """Measure the user-facing result projection, excluding internal text buffers."""
    fields = (
        "number", "kind", "title", "state", "updated_at", "html_url",
        "snippet", "comment_snippet", "review_snippet", "matching_comments",
        "matching_reviews",
    )
    projected = []
    for row in rows[:top_k]:
        item = {key: row[key] for key in fields if key in row}
        for key in ("comment_match", "review_match"):
            locator = row.get(key)
            if isinstance(locator, dict):
                item[key] = {
                    field: locator[field]
                    for field in ("kind", "id", "url")
                    if field in locator
                }
            elif locator is not None:
                item[key] = locator
        projected.append(item)
    return len(json.dumps(projected, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _bootstrap_delta(
    records: list[dict[str, Any]],
    method: str,
    baseline: str,
    metric: str,
    samples: int,
    seed: int,
) -> dict[str, float | int | None]:
    clusters: dict[str, list[float]] = defaultdict(list)
    for record in records:
        delta = record["methods"][method][metric] - record["methods"][baseline][metric]
        clusters[str(record.get("group", record["family"]))].append(delta)
    if not clusters:
        return {"mean": None, "ci95_low": None, "ci95_high": None, "cluster_count": 0, "case_count": 0}
    rng = random.Random(seed)
    keys = sorted(clusters)
    all_deltas = [delta for values in clusters.values() for delta in values]
    means = []
    for _ in range(samples):
        sampled = rng.choices(keys, k=len(keys))
        boot_deltas = [delta for key in sampled for delta in clusters[key]]
        means.append(statistics.fmean(boot_deltas))
    return {
        "mean": statistics.fmean(all_deltas),
        "ci95_low": _percentile(means, 0.025),
        "ci95_high": _percentile(means, 0.975),
        "cluster_count": len(clusters),
        "case_count": len(all_deltas),
    }


def _summarize_group(
    records: list[dict[str, Any]], method: str, baseline: str, bootstrap_samples: int
) -> dict[str, Any]:
    metrics = [record["methods"][method] for record in records]
    base = [record["methods"][baseline] for record in records]
    return {
        "n": len(records),
        "recall_at_k": statistics.fmean(row["recall_at_k"] for row in metrics),
        "mrr": statistics.fmean(row["reciprocal_rank"] for row in metrics),
        "candidate_recall": statistics.fmean(row["candidate_recall"] for row in metrics),
        "source_accuracy": (
            sum(row["source_correct"] for row in metrics) / sum(row["source_judged"] for row in metrics)
            if sum(row["source_judged"] for row in metrics)
            else None
        ),
        "delta_recall_at_k_ci95": _bootstrap_delta(
            records, method, baseline, "recall_at_k", bootstrap_samples, 9173
        ),
        "delta_mrr_ci95": _bootstrap_delta(
            records, method, baseline, "reciprocal_rank", bootstrap_samples, 9174
        ),
    }


def run(
    cases: list[dict[str, Any]],
    cache_root: Path,
    top_k: int,
    candidate_limit: int,
    repeats: int,
    bootstrap_samples: int,
    *,
    period_snapshots: bool = False,
) -> dict[str, Any]:
    def snapshot_key(case: dict[str, Any]) -> tuple[str, str]:
        period = case["period"] if period_snapshots else ""
        if period_snapshots and period not in {"early", "late"}:
            raise ValueError("snapshot period must be early or late")
        return case["repo"], period

    db_paths = {
        (repo, period): _database_path(cache_root / period, repo)
        for repo, period in map(snapshot_key, cases)
    }
    conns: dict[tuple[str, str], sqlite3.Connection] = {}
    records: list[dict[str, Any]] = []
    try:
        for repo, path in db_paths.items():
            conns[repo] = _open_readonly(path)
        for index, case in enumerate(cases):
            conn = conns[snapshot_key(case)]
            method_rows: dict[str, list[dict[str, Any]]] = {}
            method_candidates: dict[str, list[dict[str, Any]]] = {}
            timings: dict[str, list[float]] = {method: [] for method in METHODS}
            response_bytes: dict[str, int] = {}
            for trial in range(repeats):
                started = perf_counter()
                found = search(conn, case["query"], repo=case["repo"], limit=top_k)
                baseline_rows = [dict(row) for row in found.get("items", [])]
                for rank, row in enumerate(baseline_rows, 1):
                    row["_rank"] = rank
                timings["shipped_fts"].append((perf_counter() - started) * 1000)
                method_rows["shipped_fts"] = baseline_rows
                response_bytes["shipped_fts"] = _response_bytes(baseline_rows, top_k)

                started = perf_counter()
                candidate_result = search(
                    conn, case["query"], repo=case["repo"], limit=candidate_limit
                )
                fts_pool = [dict(row) for row in candidate_result.get("items", [])]
                for rank, row in enumerate(fts_pool, 1):
                    row["_rank"] = rank
                candidates = _candidate_rows(
                    conn, case["repo"], [int(row["number"]) for row in fts_pool]
                )
                by_number = {int(row["number"]): row for row in candidates}
                lexical_pool = []
                for base_row in fts_pool:
                    candidate = by_number.get(int(base_row["number"]))
                    if candidate is not None:
                        candidate.update(base_row)
                        candidate["_rank"] = base_row["_rank"]
                        lexical_pool.append(candidate)
                lexical_rows = _lexical_rank(conn, case["repo"], case["query"], lexical_pool)
                timings["lexical_rerank"].append((perf_counter() - started) * 1000)
                method_rows["lexical_rerank"] = lexical_rows
                method_candidates["shipped_fts"] = fts_pool
                method_candidates["lexical_rerank"] = fts_pool
                response_bytes["lexical_rerank"] = _response_bytes(lexical_rows, top_k)

                started = perf_counter()
                close_result = search(
                    conn, case["query"], repo=case["repo"], limit=candidate_limit
                )
                close_pool = [dict(row) for row in close_result.get("items", [])]
                for rank, row in enumerate(close_pool, 1):
                    row["_rank"] = rank
                linked_rows = _expand_closes(conn, case["repo"], close_pool)
                timings["closes_expansion"].append((perf_counter() - started) * 1000)
                method_rows["closes_expansion"] = linked_rows
                method_candidates["closes_expansion"] = linked_rows
                response_bytes["closes_expansion"] = _response_bytes(linked_rows, top_k)

            methods = {
                method: _rank_metrics(
                    case, method_rows[method], top_k, method_candidates[method]
                )
                for method in METHODS
            }
            record = {
                "case_id": index,
                "manifest_id": case.get("id"),
                "repo": case["repo"],
                "repo_period": f"{case['repo']}|{case['period']}",
                "period": case["period"],
                "family": case["family"],
                "group": case.get("group", case["family"]),
                "query": case["query"],
                "relevant": case["relevant"],
                "date": case.get("date"),
                "evidence_url": case.get("evidence_url"),
                "methods": methods,
                "measurements": {
                    method: {
                        "median_latency_ms": statistics.median(timings[method]),
                        "p95_latency_ms": _percentile(timings[method], 0.95),
                        "response_bytes": response_bytes[method],
                    }
                    for method in METHODS
                },
            }
            records.append(record)
    finally:
        for conn in conns.values():
            conn.close()

    groups: dict[str, dict[str, list[dict[str, Any]]]] = {
        "repo": defaultdict(list), "period": defaultdict(list),
        "repo_period": defaultdict(list),
        "family": defaultdict(list), "group": defaultdict(list),
    }
    positive_records = [record for record in records if record["relevant"]]
    negative_records = [record for record in records if not record["relevant"]]
    for record in positive_records:
        for dimension in groups:
            groups[dimension][record[dimension]].append(record)
    summaries: dict[str, Any] = {}
    baseline = "shipped_fts"
    for method in METHODS:
        aggregate = (_summarize_group(positive_records, method, baseline, bootstrap_samples)
                     if positive_records else {"n": 0})
        aggregate["median_latency_ms"] = statistics.median(r["measurements"][method]["median_latency_ms"] for r in records)
        aggregate["p95_latency_ms"] = _percentile([r["measurements"][method]["p95_latency_ms"] for r in records], 0.95)
        aggregate["response_bytes_median"] = statistics.median(r["measurements"][method]["response_bytes"] for r in records)
        summaries[method] = aggregate
    stratified: dict[str, Any] = {}
    for dimension, values in groups.items():
        stratified[dimension] = {
            key: {
                method: {
                    "n": len(value),
                    "recall_at_k": statistics.fmean(r["methods"][method]["recall_at_k"] for r in value),
                    "mrr": statistics.fmean(r["methods"][method]["reciprocal_rank"] for r in value),
                    "candidate_recall": statistics.fmean(r["methods"][method]["candidate_recall"] for r in value),
                    "source_accuracy": (
                        sum(r["methods"][method]["source_correct"] for r in value)
                        / sum(r["methods"][method]["source_judged"] for r in value)
                        if sum(r["methods"][method]["source_judged"] for r in value) else None
                    ),
                    "delta_recall_at_k_ci95": _bootstrap_delta(
                        value, method, baseline, "recall_at_k", bootstrap_samples, 9173
                    ),
                    "delta_mrr_ci95": _bootstrap_delta(
                        value, method, baseline, "reciprocal_rank", bootstrap_samples, 9174
                    ),
                }
                for method in METHODS
            }
            for key, value in sorted(values.items())
        }
    cache_bytes = {}
    for (repo, period), path in db_paths.items():
        cache_bytes[f"{repo}:{period}" if period else repo] = sum(
            candidate.stat().st_size
            for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm"))
            if candidate.is_file()
        )
    return {
        "schema": "search-heldout-benchmark-v1",
        "case_count": len(records),
        "top_k": top_k,
        "candidate_limit": candidate_limit,
        "repeats": repeats,
        "bootstrap_samples": bootstrap_samples,
        "methods": {
            "shipped_fts": "zaxbygraph.query.search, unmodified shipped ranking",
            "lexical_rerank": "same FTS candidate pool; title/body/comment/review token overlap weights 5/2/1; stable FTS-rank ties",
            "closes_expansion": "one-hop EXTRACTED closes edges from timeline/closing_ref; interleaved after each seed; no text citation assigned to expansion-only rows",
        },
        "aggregate": summaries,
        "stratified": stratified,
        "cache_bytes_by_repo": cache_bytes,
        "cases": records,
        "no_match_controls": {
            method: {"total": len(negative_records),
                     "correct": sum(r["methods"][method]["no_match_correct"] for r in negative_records)}
            for method in METHODS
        },
        "main_evaluation": {
            method: _summarize_group(
                [record for record in positive_records if record["family"] != "citation-control"],
                method, "shipped_fts", bootstrap_samples,
            ) for method in METHODS
        } if any(record["family"] != "citation-control" for record in positive_records) else {},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--cache-root", type=Path, required=True)
    parser.add_argument("--period-snapshots", action="store_true",
                        help="read early/ and late/ snapshot trees beneath cache root")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--candidate-limit", type=int, default=20)
    parser.add_argument("--repeats", type=int, default=7)
    parser.add_argument("--bootstrap-samples", type=int, default=2000)
    args = parser.parse_args(argv)
    if not 1 <= args.top_k <= 20:
        parser.error("--top-k must be between 1 and 20")
    if not args.top_k <= args.candidate_limit <= MAX_CANDIDATES:
        parser.error(f"--candidate-limit must be between top-k and {MAX_CANDIDATES}")
    if not 1 <= args.repeats <= MAX_REPEATS:
        parser.error(f"--repeats must be between 1 and {MAX_REPEATS}")
    if not 100 <= args.bootstrap_samples <= 20000:
        parser.error("--bootstrap-samples must be between 100 and 20000")
    try:
        cases = _validate_cases(args.cases)
        result = run(
            cases, args.cache_root, args.top_k, args.candidate_limit,
            args.repeats, args.bootstrap_samples, period_snapshots=args.period_snapshots,
        )
    except (OSError, ValueError, sqlite3.Error, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
