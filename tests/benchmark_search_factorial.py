"""Run a bounded factorial search comparison on the sealed D1 fixture.

The fixture and expected digest are intentionally checked before JSON parsing.
All corpus rows live in a fresh in-memory SQLite database. This driver is an
offline experiment, not part of the supported ZaxbyGraph runtime.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys
from typing import Any

from zaxbygraph.db import init_schema
from zaxbygraph.query import (
    _run_search_pass,
    _search,
    search,
    build_match_queries,
    build_phrase_query,
)


D1_KEY = Path(__file__).with_name("heldout_search_cases_d1.json")
D1_KEY_SHA256 = "7d0f6b3c5cba14c1ed37f03fa308b6e9e9cd6baecd18ab1eb14ce4953e095f50"
MAX_KEY_BYTES = 128 * 1024
MAX_ITEMS = 500
MAX_CHILD_ROWS = 1000
MAX_TEXT_BYTES = 8192
RRF_K = 60
MAX_SQLITE_ID = (1 << 63) - 1
ROUTE_NAMES = (
    "stock",
    "stock_postfilter",
    "issue_prefilter",
    "issue_or",
    "issue_title_or",
    "issue_fusion",
    "pr_prefilter",
    "discussion_prefilter",
)


class _CountingConnection(sqlite3.Connection):
    """Count Python execute calls without tracing SQLite's internal steps."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.execute_calls = 0

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        self.execute_calls += 1
        return super().execute(sql, parameters)


def _parse_time(value: str, field: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} must include a UTC offset")
    return parsed.astimezone(timezone.utc)


def _valid_sqlite_id(value: Any) -> bool:
    return type(value) is int and 0 < value <= MAX_SQLITE_ID


def _load_key(path: str | Path, expected_sha256: str) -> tuple[dict[str, Any], str]:
    key_path = Path(path)
    with key_path.open("rb") as stream:
        raw = stream.read(MAX_KEY_BYTES + 1)
    if len(raw) > MAX_KEY_BYTES:
        raise ValueError(f"case key exceeds {MAX_KEY_BYTES} bytes")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_sha256:
        raise ValueError(
            f"case key SHA-256 mismatch: expected {expected_sha256}, got {digest}"
        )
    try:
        key = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("case key is not valid UTF-8 JSON") from exc
    if not isinstance(key, dict) or key.get("version") != 1:
        raise ValueError("case key must be an object with version 1")
    return key, digest


def _validate_key(key: dict[str, Any]) -> tuple[list[dict[str, Any]], datetime]:
    cutoff = _parse_time(key.get("cutoff"), "cutoff")
    corpus = key.get("corpus")
    cases = key.get("cases")
    if not isinstance(corpus, dict) or not isinstance(cases, list) or not cases:
        raise ValueError("case key requires corpus data and a non-empty cases list")
    items = corpus.get("items")
    comments = corpus.get("comments", [])
    reviews = corpus.get("reviews", [])
    if not isinstance(items, list) or not items or len(items) > MAX_ITEMS:
        raise ValueError(f"corpus items must contain 1 to {MAX_ITEMS} rows")
    if not isinstance(comments, list) or not isinstance(reviews, list):
        raise ValueError("comments and reviews must be lists")
    if len(comments) + len(reviews) > MAX_CHILD_ROWS:
        raise ValueError(f"child corpus exceeds {MAX_CHILD_ROWS} rows")
    for index, row in enumerate(items):
        if not isinstance(row, dict):
            raise ValueError(f"item {index} must be an object")
        if not _valid_sqlite_id(row.get("number")):
            raise ValueError(f"item {index} requires a positive SQLite number")
        if row.get("kind") not in ("issue", "pr"):
            raise ValueError(f"item {index} kind must be issue or pr")
        if not isinstance(row.get("title"), str) or not isinstance(
            row.get("body"), str
        ):
            raise ValueError(f"item {index} requires string title and body")
        item_text_bytes = len(row["title"].encode("utf-8")) + len(
            row["body"].encode("utf-8")
        )
        if item_text_bytes > MAX_TEXT_BYTES:
            raise ValueError(f"item {index} text exceeds {MAX_TEXT_BYTES} bytes")
        _parse_time(row.get("updated_at"), f"item {index} updated_at")
    for family in (comments, reviews):
        for index, row in enumerate(family):
            if not isinstance(row, dict):
                raise ValueError(f"child row {index} must be an object")
            if not _valid_sqlite_id(row.get("id")):
                raise ValueError(f"child row {index} requires a positive SQLite id")
            if not _valid_sqlite_id(row.get("number")):
                raise ValueError(f"child row {index} requires a positive SQLite number")
            if not isinstance(row.get("body"), str):
                raise ValueError(f"child row {index} requires a string body")
            if len(row["body"].encode("utf-8")) > MAX_TEXT_BYTES:
                raise ValueError(
                    f"child row {index} text exceeds {MAX_TEXT_BYTES} bytes"
                )
            _parse_time(row.get("created_at"), f"child row {index} created_at")
    if len(cases) > MAX_ITEMS:
        raise ValueError(f"case list exceeds {MAX_ITEMS} rows")
    seen_ids: set[str] = set()
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise ValueError(f"case {index} must be an object")
        case_id = case.get("id")
        if not isinstance(case_id, str) or not case_id or case_id in seen_ids:
            raise ValueError(f"case {index} requires a unique non-empty id")
        seen_ids.add(case_id)
        if case.get("intent") not in ("report", "pr", "discussion", "path"):
            raise ValueError(f"case {case_id} has an unsupported intent")
        if not isinstance(case.get("query"), str) or not case["query"].strip():
            raise ValueError(f"case {case_id} requires a non-empty query")
        if len(case["query"]) > 512:
            raise ValueError(f"case {case_id} query exceeds 512 characters")
        positive = case.get("positive")
        if not isinstance(positive, list) or any(
            not _valid_sqlite_id(number) for number in positive
        ):
            raise ValueError(
                f"case {case_id} positive must be a list of positive integers"
            )
        if len(set(positive)) != len(positive):
            raise ValueError(f"case {case_id} positive contains duplicate item numbers")
        if case.get("uncertainty") not in ("low", "medium", "high"):
            raise ValueError(
                f"case {case_id} requires a low, medium, or high uncertainty"
            )
    if not isinstance(key.get("repo"), str) or "/" not in key["repo"]:
        raise ValueError("case key repo must use owner/repo form")
    return cases, cutoff


def _insert_corpus(
    conn: sqlite3.Connection, key: dict[str, Any], cutoff: datetime
) -> list[int]:
    repo = key["repo"].casefold()
    corpus = key["corpus"]
    included: list[int] = []
    for row in corpus["items"]:
        if _parse_time(row["updated_at"], "item updated_at") > cutoff:
            continue
        conn.execute(
            """INSERT INTO items
               (repo, number, kind, title, body, labels_text, state,
                updated_at, paths_text, raw_json)
               VALUES (?, ?, ?, ?, ?, '', 'open', ?, '', '{}')""",
            (
                repo,
                row["number"],
                row["kind"],
                row["title"],
                row["body"],
                row["updated_at"],
            ),
        )
        included.append(row["number"])
    for row in corpus.get("comments", []):
        if row["number"] not in included or _parse_time(
            row["created_at"], "comment created_at"
        ) > cutoff:
            continue
        conn.execute(
            """INSERT INTO comments
               (github_id, repo, number, kind, body, created_at, raw_json)
               VALUES (?, ?, ?, 'issue_comment', ?, ?, '{}')""",
            (row["id"], repo, row["number"], row["body"], row["created_at"]),
        )
    for row in corpus.get("reviews", []):
        if row["number"] not in included or _parse_time(
            row["created_at"], "review created_at"
        ) > cutoff:
            continue
        conn.execute(
            """INSERT INTO reviews
               (id, repo, number, body, submitted_at, raw_json)
               VALUES (?, ?, ?, ?, ?, '{}')""",
            (row["id"], repo, row["number"], row["body"], row["created_at"]),
        )
    return sorted(included)


def score_ranking(
    ranked: list[int],
    candidates: list[int],
    positive: list[int],
    *,
    calls: int,
    lexical_candidates: list[int] | None = None,
) -> dict[str, Any]:
    """Score a complete ranked sequence while preserving candidate misses."""
    ordered = list(dict.fromkeys(ranked))
    candidate_ids = set(candidates)
    relevant = set(positive)
    lexical = set(candidates if lexical_candidates is None else lexical_candidates)
    rank_map = {number: index + 1 for index, number in enumerate(ordered)}
    first_rank = {
        number: rank_map.get(number) if number in candidate_ids else None
        for number in sorted(relevant)
    }
    candidate_misses = sorted(relevant - candidate_ids)
    ranking_misses = sorted((relevant & candidate_ids) - set(ordered[:20]))
    metrics: dict[str, Any] = {}
    for cutoff in (1, 5, 20):
        shown = [number for number in ordered[:cutoff] if number in candidate_ids]
        hits = sorted(set(shown) & relevant)
        metrics[str(cutoff)] = {
            "returned": shown,
            "hits": hits,
            "precision": len(hits) / cutoff,
            "recall": len(hits) / len(relevant) if relevant else None,
            "false_positives": sorted(set(shown) - relevant),
            "abstained": not shown,
        }
    return {
        "ranked": ordered,
        "candidates": sorted(candidate_ids),
        "calls": calls,
        "first_rank": first_rank,
        "at": metrics,
        "candidate_misses": candidate_misses,
        "ranking_misses": ranking_misses,
        "lexical_hits": len(lexical),
        "zero_lexical_hits": not lexical,
        "abstained": not metrics["20"]["returned"],
    }


def _search_route(
    conn: sqlite3.Connection,
    query: str,
    repo: str,
    limit: int,
    *,
    kind: str | None = None,
) -> tuple[list[int], list[dict[str, Any]], int]:
    start_calls = conn.execute_calls  # type: ignore[attr-defined]
    if kind is None:
        result = search(conn, query, limit=limit, repo=repo)
    else:
        result = _search(conn, query, limit=limit, repo=repo, kind=kind)
    rows = result["items"]
    call_count = conn.execute_calls - start_calls  # type: ignore[attr-defined]
    return [row["number"] for row in rows], rows, call_count


def _or_route(
    conn: sqlite3.Connection, query: str, repo: str, limit: int
) -> tuple[list[int], int]:
    strict, broadened = build_match_queries(query)
    match = broadened if broadened != strict else strict
    if match == '""':
        return [], 0
    start_calls = conn.execute_calls  # type: ignore[attr-defined]
    _total, hits = _run_search_pass(
        conn,
        match,
        repo,
        limit,
        kind="issue",
        phrase=build_phrase_query(query),
    )
    call_count = conn.execute_calls - start_calls  # type: ignore[attr-defined]
    return [int(hit["number"]) for hit in hits], call_count


def _title_or_route(
    conn: sqlite3.Connection, query: str, repo: str
) -> tuple[list[int], int]:
    _strict, broadened = build_match_queries(query)
    if broadened == '""':
        return [], 0
    match = f"title : ({broadened})"
    start_calls = conn.execute_calls  # type: ignore[attr-defined]
    rows = conn.execute(
        """SELECT items.number
           FROM items_fts JOIN items ON items.id = items_fts.rowid
           WHERE items_fts MATCH ? AND items.repo = ? AND items.kind = 'issue'
           ORDER BY bm25(items_fts, 10.0, 1.0, 3.0, 0.5) ASC,
                    items.updated_at DESC, items.repo ASC, items.number ASC""",
        (match, repo),
    ).fetchall()
    call_count = conn.execute_calls - start_calls  # type: ignore[attr-defined]
    return [int(row[0]) for row in rows], call_count


def _rrf(rankings: list[list[int]]) -> list[int]:
    scores: dict[int, float] = {}
    for ranking in rankings:
        for position, number in enumerate(ranking, start=1):
            scores[number] = scores.get(number, 0.0) + 1.0 / (RRF_K + position)
    return sorted(scores, key=lambda number: (-scores[number], number))


def _wilson(successes: int, trials: int) -> dict[str, float] | None:
    if trials == 0:
        return None
    z = 1.959963984540054
    rate = successes / trials
    scale = 1.0 + z * z / trials
    center = (rate + z * z / (2 * trials)) / scale
    variance = rate * (1 - rate) / trials + z * z / (4 * trials * trials)
    margin = z * math.sqrt(variance) / scale
    return {"low": max(0.0, center - margin), "high": min(1.0, center + margin)}


def _summarize(
    cases: list[dict[str, Any]], *, allow_subset: bool = False
) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    observed_routes = {
        route for case in cases for route in case["variants"]
    }
    if not allow_subset and observed_routes != set(ROUTE_NAMES):
        raise ValueError("full summary requires every retrieval route")
    for route in ROUTE_NAMES:
        route_cases = [case for case in cases if route in case["variants"]]
        if not route_cases:
            continue
        positive_cases = [case for case in route_cases if case["positive"]]
        route_summary: dict[str, Any] = {"at": {}}
        for cutoff in ("1", "5", "20"):
            hits = 0
            precision_values: list[float] = []
            recall_values: list[float] = []
            for case in route_cases:
                metric = case["variants"][route]["at"][cutoff]
                if case["positive"]:
                    hits += bool(metric["hits"])
                    precision_values.append(metric["precision"])
                    recall_values.append(metric["recall"])
            route_summary["at"][cutoff] = {
                "positive_cases": len(positive_cases),
                "hit_rate": hits / len(positive_cases) if positive_cases else None,
                "wilson95": _wilson(hits, len(positive_cases)),
                "precision": (
                    sum(precision_values) / len(precision_values)
                    if precision_values else None
                ),
                "precision_denominator": len(precision_values),
                "recall": (
                    sum(recall_values) / len(recall_values)
                    if recall_values else None
                ),
                "recall_denominator": len(recall_values),
                "negative_cases": sum(not case["positive"] for case in route_cases),
                "false_positive_cases": sum(
                    bool(case["variants"][route]["at"][cutoff]["false_positives"])
                    for case in route_cases if not case["positive"]
                ),
                "correct_abstentions": sum(
                    case["variants"][route]["at"][cutoff]["abstained"]
                    for case in route_cases
                    if not case["positive"]
                ),
            }
        route_summary["precision_denominator"] = sum(
            bool(case["positive"]) for case in route_cases
        )
        route_summary["recall_denominator"] = sum(
            bool(case["positive"]) for case in route_cases
        )
        route_summary["calls"] = sum(
            case["variants"][route]["calls"] for case in route_cases
        )
        summary[route] = route_summary
    return summary


def _comparisons(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    pairs = (
        ("stock", "stock_postfilter"),
        ("stock", "issue_prefilter"),
        ("issue_prefilter", "issue_or"),
        ("issue_or", "issue_title_or"),
        ("issue_or", "issue_fusion"),
    )
    out: list[dict[str, Any]] = []
    for baseline, variant in pairs:
        paired = [
            case for case in cases
            if case["positive"]
            and baseline in case["variants"]
            and variant in case["variants"]
        ]
        comparison: dict[str, Any] = {
            "baseline": baseline,
            "variant": variant,
            "at": {},
        }
        for cutoff in ("1", "5", "20"):
            gains: list[str] = []
            losses: list[str] = []
            deltas: list[float] = []
            for case in paired:
                old = bool(case["variants"][baseline]["at"][cutoff]["hits"])
                new = bool(case["variants"][variant]["at"][cutoff]["hits"])
                if new and not old:
                    gains.append(case["case_id"])
                elif old and not new:
                    losses.append(case["case_id"])
                deltas.append(float(new) - float(old))
            comparison["at"][cutoff] = {
                "positive_cases": len(paired),
                "gain_case_ids": gains,
                "loss_case_ids": losses,
                "delta": sum(deltas) / len(deltas) if deltas else 0.0,
            }
        out.append(comparison)
    return out


def run_factorial(
    case_path: str | Path = D1_KEY,
    *,
    expected_sha256: str = D1_KEY_SHA256,
) -> dict[str, Any]:
    """Evaluate fixed retrieval routes on the sealed, cutoff-bounded corpus."""
    key, digest = _load_key(case_path, expected_sha256)
    cases, cutoff = _validate_key(key)
    conn = sqlite3.connect(":memory:", factory=_CountingConnection)
    conn.row_factory = sqlite3.Row
    try:
        init_schema(conn)
        corpus_items = _insert_corpus(conn, key, cutoff)
        repo = key["repo"].casefold()
        limit = max(len(corpus_items), 1)
        route_meta = {
            "stock": {
                "scope": "all item kinds",
                "evidence_surface": "item, comment, and review FTS fields",
                "tokenizer": "porter unicode61",
                "ranker": "shipped strict-first BM25 and surface tiers",
                "call_scope": "public search SQL, including hydration",
            },
            "stock_postfilter": {
                "scope": "issue rows after stock rank cutoff",
                "evidence_surface": "item, comment, and review FTS fields",
                "tokenizer": "porter unicode61",
                "ranker": "shipped strict-first BM25 and surface tiers",
                "call_scope": "public search SQL, including hydration",
            },
            "issue_prefilter": {
                "scope": "issue",
                "evidence_surface": "item, comment, and review FTS fields",
                "tokenizer": "porter unicode61",
                "ranker": "shipped strict-first BM25 and surface tiers",
                "call_scope": "private query SQL, including hydration",
            },
            "issue_or": {
                "scope": "issue",
                "evidence_surface": "item, comment, and review FTS fields",
                "tokenizer": "porter unicode61 with broadened OR MATCH",
                "ranker": "shipped surface tiers and BM25 on one OR pass",
                "call_scope": "candidate count and ranked candidate SQL",
            },
            "issue_title_or": {
                "scope": "issue",
                "evidence_surface": "title",
                "tokenizer": "porter unicode61 with broadened OR MATCH",
                "ranker": "title-only BM25, recency, item number",
                "call_scope": "title candidate and ranking SQL",
            },
            "issue_fusion": {
                "scope": "issue",
                "evidence_surface": "all fields and titles",
                "tokenizer": "porter unicode61 with OR component queries",
                "ranker": f"equal-weight reciprocal rank fusion, k={RRF_K}",
                "call_scope": "sum of issue_or and issue_title_or statements",
            },
            "pr_prefilter": {
                "scope": "pull request",
                "evidence_surface": "item, comment, and review FTS fields",
                "tokenizer": "porter unicode61",
                "ranker": "shipped strict-first BM25 and surface tiers",
                "call_scope": "private query SQL, including hydration",
            },
            "discussion_prefilter": {
                "scope": "comment and review evidence",
                "evidence_surface": "matching comment and review rows",
                "tokenizer": "porter unicode61",
                "ranker": "shipped ranking restricted after full discussion census",
                "call_scope": "public search SQL, including hydration",
            },
        }
        receipts: list[dict[str, Any]] = []
        for case in cases:
            query = case["query"]
            ranked_stock, stock_rows, stock_calls = _search_route(
                conn, query, repo, limit
            )
            ranked_issue, issue_rows, issue_calls = _search_route(
                conn, query, repo, limit, kind="issue"
            )
            ranked_pr, pr_rows, pr_calls = _search_route(
                conn, query, repo, limit, kind="pr"
            )
            ranked_or, or_calls = _or_route(conn, query, repo, limit)
            ranked_title, title_calls = _title_or_route(conn, query, repo)
            ranked_discussion = [
                row["number"] for row in stock_rows
                if row["matching_comments"] or row["matching_reviews"]
            ]
            discussion_candidates = list(ranked_discussion)
            fused = _rrf([ranked_or, ranked_title])
            fusion_calls = or_calls + title_calls

            stock_issue_candidates = [
                row["number"] for row in stock_rows if row["kind"] == "issue"
            ]
            ranked_by_route = {
                "stock": (ranked_stock, ranked_stock, stock_calls, ranked_stock),
                "stock_postfilter": (
                    ranked_stock,
                    stock_issue_candidates,
                    stock_calls,
                    ranked_stock,
                ),
                "issue_prefilter": (
                    ranked_issue,
                    ranked_issue,
                    issue_calls,
                    ranked_issue,
                ),
                "issue_or": (ranked_or, ranked_or, or_calls, ranked_or),
                "issue_title_or": (
                    ranked_title,
                    ranked_title,
                    title_calls,
                    ranked_title,
                ),
                "issue_fusion": (fused, fused, fusion_calls, fused),
                "pr_prefilter": (ranked_pr, ranked_pr, pr_calls, ranked_pr),
                "discussion_prefilter": (
                    ranked_discussion,
                    discussion_candidates,
                    stock_calls,
                    ranked_stock,
                ),
            }
            variants: dict[str, Any] = {}
            candidate_union: set[int] = set()
            for route in ROUTE_NAMES:
                ranked, candidates, calls, lexical_candidates = ranked_by_route[route]
                score = score_ranking(
                    ranked, candidates, case["positive"], calls=calls,
                    lexical_candidates=lexical_candidates,
                )
                variants[route] = score
                candidate_union.update(candidates)
            receipts.append({
                "case_id": case["id"],
                "intent": case["intent"],
                "query": query,
                "positive": sorted(case["positive"]),
                "uncertainty": case["uncertainty"],
                "variants": variants,
                "candidate_union": sorted(candidate_union),
            })
        return {
            "corpus_id": key.get("repo"),
            "key_sha256": digest,
            "cutoff": key["cutoff"],
            "corpus_items": corpus_items,
            "routes": route_meta,
            "cases": receipts,
            "summary": _summarize(receipts),
            "summary_by_intent": {
                intent: _summarize(
                    [case for case in receipts if case["intent"] == intent],
                    allow_subset=True,
                )
                for intent in sorted({case["intent"] for case in receipts})
            },
            "comparisons": _comparisons(receipts),
            "candidate_union": {
                case["case_id"]: case["candidate_union"] for case in receipts
            },
            "cost": {
                "calls_unit": (
                    "Python sqlite3.Connection.execute calls, excluding SQLite "
                    "internal virtual-table steps; no network or GitHub calls"
                ),
                "rrf_k": RRF_K,
                "rrf_weights": {"issue_or": 1.0, "issue_title_or": 1.0},
            },
        }
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=D1_KEY)
    parser.add_argument("--expected-sha256", default=D1_KEY_SHA256)
    args = parser.parse_args(argv)
    try:
        receipt = run_factorial(args.cases, expected_sha256=args.expected_sha256)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=True, sort_keys=True))
        return 2
    print(json.dumps(receipt, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
