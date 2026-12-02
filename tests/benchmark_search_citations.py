"""Run with PYTHONPATH=src: python tests/benchmark_search_citations.py."""

import json
from statistics import median
from time import perf_counter

from fixtures import REPO, TempDBTest, issue
from zaxbygraph.query import search

CASES = (
    ("EPIPE", "write to a closed pipe", "EPIPE when the writer sends a packet"),
    ("src/cache.py", "reused results ignore edits", "src/cache.py retains stale results"),
    ("lease expired", "renewal never arrived", "lease expired after the heartbeat stopped"),
    ("jitter", "retries all fire at once", "missing retry jitter synchronizes requests"),
)


def main():
    fixture = TempDBTest()
    fixture.setUp()
    try:
        for number, (_, _, body) in enumerate(CASES, 1):
            fixture.src.add_issue(issue(number, title=f"Incident {number}"))
            fixture.src.comment_on(number, body)
        fixture.sync()
        rows = []
        for number, (exact, symptom, _) in enumerate(CASES, 1):
            for kind, query in (("exact", exact), ("symptom", symptom)):
                samples = []
                for _ in range(7):
                    started = perf_counter()
                    result = search(fixture.conn, query, repo=REPO, limit=5)
                    samples.append((perf_counter() - started) * 1000)
                hits = result["items"]
                rank = next((i for i, row in enumerate(hits, 1) if row["number"] == number), None)
                match = hits[rank - 1].get("comment_match") if rank is not None else None
                expected = fixture.conn.execute(
                    "SELECT github_id, html_url FROM comments WHERE repo = ? AND number = ?",
                    (REPO, number),
                ).fetchone()
                rows.append({
                    "query": query, "kind": kind, "rank_at_5": rank,
                    "correct_source": match is not None and match == {
                        "repo": REPO, "kind": "issue_comment",
                        "id": expected[0], "url": expected[1],
                    },
                    "median_ms": round(median(samples), 3),
                    "bytes": len(json.dumps(result, ensure_ascii=False).encode()),
                })
        print(json.dumps({
            "recall_at_5": sum(r["rank_at_5"] is not None for r in rows) / len(rows),
            "mrr_at_5": sum(1 / r["rank_at_5"] for r in rows if r["rank_at_5"]) / len(rows),
            "database_bytes": sum(p.stat().st_size for p in fixture.db_path.parent.iterdir() if p.is_file()),
            "cases": rows,
        }, indent=2))
    finally:
        fixture.tearDown()


if __name__ == "__main__":
    main()
