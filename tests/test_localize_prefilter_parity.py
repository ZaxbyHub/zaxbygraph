"""AC3 — ``localize_files`` must prefilter the eligible population.

RED at base, GREEN after the fix.

The defect (issue #156 AC3 / root cause RC3): ``derive.localize_files``
walks EVERY other eligible item and evaluates the co-visibility predicate
by brute force — the full ``other_paths x target_paths`` cross-product with
a ``pair_support`` lookup per pair — even though the evidence it needs
(path membership and the co-change support pairs) is exactly the join data
an inverted index provides. On a corpus of thousands of time-cut eligible
items the scan pays the cross-product for items that can never link.

What this file freezes:

1. ``AC3-LOCALIZE-PARITY`` — the ranked files (path, score, support) and
   the pool size must be byte-equal to an in-test UNFILTERED FULL SCAN
   reference computed from the fixture geometry. The reference is written
   out here (brute force over every eligible item) so the optimized
   implementation cannot agree with itself by construction.
2. ``AC3-LOCALIZE-WORK-PROPORTIONAL`` — the scan must not evaluate the
   cross-product for items that cannot link. The work proxy counts the
   ``min``/``max`` calls the base scan makes per (other path, target path)
   pair; a prefiltered scan evaluates that cross-product only for the
   linked items.
3. ``AC3-LOCALIZE-COUNTER-BITES`` — the work proxy is live: the base-style
   cross-product copied into this file DOES move it.

probe: (base, worktree b5b8b13, PYTHONPATH bound to this checkout)
probe: PYTHONPATH="src;tests" python -m pytest tests/test_localize_prefilter_parity.py -q
probe: exit 1 - 1 failed, 2 passed. AC3-LOCALIZE-WORK-PROPORTIONAL:
probe:   the scan evaluated 15285 cross-product path pairs for 1913
probe:   eligible items (budget 1913). The parity and counter-bite
probe:   checks PASS at base (the base output IS the unfiltered
probe:   full-scan oracle).
"""

from __future__ import annotations

import builtins
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fixtures import REPO
import zaxbygraph
from zaxbygraph import derive
from zaxbygraph.db import connect, init_schema

#: Noise PRs — eligible, but never linkable with the target.
NOISE = 1900
#: PRs sharing the target's first path.
SHARED = 1
#: PRs that make the shared path's own support high (so the file the
#: shared PR offers scores BELOW the co-change files and cannot crowd them
#: out of the top five).
FILLER = 4
#: PRs that co-change with the target's second path.
COCHANGE = 5
#: PRs that link ONLY through the co-change support rule (support >= 2).
SUPPORT_ONLY = 3
#: PRs merged after the cutoff — must never enter the pool.
LATE = 3

T0 = "2026-06-01T00:00:00Z"
BEFORE = "2026-05-01T00:00:00Z"
AFTER = "2026-07-01T00:00:00Z"


def _parse(value: str | None):
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _norm(path: str) -> str:
    normalized = path.replace("\\", "/")
    if normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


# ==== in-test oracle: the unfiltered full scan =============================


def _reference_files(conn, number: int, cutoff: str, top: int):
    """The base scan, written out: every eligible item is examined and the
    co-visibility predicate is evaluated by brute force."""
    merged = {
        row["number"]: row["merged_at"]
        for row in conn.execute(
            "SELECT number, merged_at FROM items WHERE repo = ? AND kind = 'pr'"
            " AND merged_at IS NOT NULL",
            (REPO,),
        )
    }
    cutoff_dt = _parse(cutoff)
    eligible: dict[int, set[str]] = {}
    pool: set[str] = set()
    for row in conn.execute(
        "SELECT pf.number, pf.path FROM pr_files pf"
        " JOIN items i ON i.repo = pf.repo AND i.number = pf.number"
        " WHERE pf.repo = ? AND i.merged_at IS NOT NULL"
        " AND (pf.status IS NULL OR pf.status != 'removed')",
        (REPO,),
    ):
        merged_dt = _parse(merged.get(row["number"]))
        if merged_dt is None or merged_dt > cutoff_dt:
            continue
        path = _norm(row["path"])
        if not path:
            continue
        eligible.setdefault(row["number"], set()).add(path)
        pool.add(path)
    population = [
        paths for n, paths in eligible.items() if n in merged and 2 <= len(paths) <= 50
    ]
    pair_support: dict[tuple[str, str], int] = {}
    file_support: dict[str, int] = {}
    for paths in population:
        ordered = sorted(paths)
        for i, fa in enumerate(ordered):
            file_support[fa] = file_support.get(fa, 0) + 1
            for fb in ordered[i + 1 :]:
                key = (fa, fb)
                pair_support[key] = pair_support.get(key, 0) + 1
    # The fixture's target refs are exact vocabulary paths, so the resolved
    # set is the exact-match set (no suffix resolution needed here).
    target_paths = {
        _norm(row["path"])
        for row in conn.execute(
            "SELECT path FROM item_path_refs WHERE repo = ? AND number = ?",
            (REPO, number),
        )
    }
    target_paths = {p for p in target_paths if p in pool}

    covisible: dict[str, tuple[float, int]] = {}

    def _offer(path: str, score: float, support: int) -> None:
        current = covisible.get(path)
        if current is None or (score, support) > current:
            covisible[path] = (score, support)

    for path in target_paths:
        _offer(path, 1.0, file_support.get(path, 0))
    for other_num, other_paths in eligible.items():
        if other_num == number or not other_paths:
            continue
        shares = target_paths & other_paths
        linked = bool(shares) or any(
            pair_support.get((min(fa, fb), max(fa, fb)), 0) >= 2
            for fa in other_paths
            for fb in target_paths
        )
        if not linked:
            continue
        other_score = 0.0
        other_support = 0
        for fa in other_paths:
            for fb in target_paths:
                key = (min(fa, fb), max(fa, fb))
                denom = file_support.get(key[0], 0)
                conf = pair_support.get(key, 0) / denom if denom else 0.0
                if conf > other_score or (
                    conf == other_score
                    and pair_support.get(key, 0) > other_support
                ):
                    other_score = conf
                    other_support = pair_support.get(key, 0)
        for path in other_paths:
            if path in shares:
                _offer(path, 1.0, max(file_support.get(path, 0), other_support))
            else:
                _offer(path, other_score, other_support)
    ranked = sorted(
        (
            (p, sc, sup)
            for p, (sc, sup) in covisible.items()
            if p in pool
        ),
        key=lambda e: (-e[1], -e[2], e[0]),
    )[: max(0, top)]
    return [
        {"path": p, "score": round(sc, 6), "support": sup}
        for p, sc, sup in ranked
    ], len(pool)


# ==== fixture ==============================================================


def _build_store(conn) -> None:
    items: list[tuple] = []
    files: list[tuple] = []
    refs: list[tuple] = []

    def add_pr(number: int, paths: list[str], merged_at: str) -> None:
        items.append(
            (
                number,
                REPO,
                number,
                "pr",
                f"pr {number}",
                f"body {number}",
                "closed",
                "alice",
                BEFORE,
                BEFORE,
                merged_at,
                "{}",
            )
        )
        for path in paths:
            files.append((REPO, number, path, "modified", 1, 1, 2, "deadbeef", ""))

    for i in range(SHARED):
        add_pr(3100 + i, ["src/t0.py", f"src/s{i}.py"], BEFORE)
    for i in range(FILLER):
        add_pr(3050 + i, ["src/s0.py", f"src/f{i}.py"], BEFORE)
    for i in range(COCHANGE):
        add_pr(3200 + i, ["src/t1.py", "src/q1.py"], BEFORE)
    for i in range(SUPPORT_ONLY):
        add_pr(3300 + i, ["src/q1.py", f"src/r{i}.py"], BEFORE)
    for i in range(NOISE):
        add_pr(4000 + i, [f"src/n{i}a.py", f"src/n{i}b.py"], BEFORE)
    for i in range(LATE):
        add_pr(6000 + i, ["src/t0.py", f"src/late{i}.py"], AFTER)
    # The target: an issue whose eight refs are exact vocabulary paths.
    items.append(
        (
            1,
            REPO,
            1,
            "issue",
            "target issue",
            "body",
            "open",
            "alice",
            T0,
            T0,
            None,
            "{}",
        )
    )
    for i in range(2):
        refs.append((REPO, 1, "body", f"src/t{i}.py"))
    conn.executemany(
        "INSERT INTO items (id, repo, number, kind, title, body, state, author,"
        " created_at, updated_at, merged_at, raw_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        items,
    )
    conn.executemany(
        "INSERT INTO pr_files (repo, number, path, status, additions, deletions,"
        " changes, sha, patch) VALUES (?,?,?,?,?,?,?,?,?)",
        files,
    )
    conn.executemany(
        "INSERT INTO item_path_refs (repo, number, origin, path)"
        " VALUES (?,?,?,?)",
        refs,
    )
    conn.commit()



def _assert_tree_under_test() -> None:
    """The imported package must come from THIS checkout, never from an
    installed copy: a wrong-checkout witness makes a base-leg RED
    meaningless."""
    root = Path(__file__).resolve().parents[1]
    imported = Path(zaxbygraph.__file__).resolve()
    if root not in imported.parents:
        raise AssertionError(
            f"zaxbygraph was imported from {imported}, not from the checkout"
            f" under test ({root})"
        )

class LocalizePrefilterParityTest(unittest.TestCase):
    """AC3: prefilter the eligible population, predict the same files."""

    @classmethod
    def setUpClass(cls) -> None:
        _assert_tree_under_test()
        cls._td = tempfile.TemporaryDirectory()
        cls.conn = connect(Path(cls._td.name) / "localize.db")
        init_schema(cls.conn)
        _build_store(cls.conn)
        cls.eligible_count = int(
            cls.conn.execute(
                "SELECT COUNT(*) FROM items WHERE repo = ? AND kind = 'pr'"
                " AND merged_at IS NOT NULL AND merged_at <= ?",
                (REPO, BEFORE),
            ).fetchone()[0]
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.conn.close()
        cls._td.cleanup()

    def _counted_localize(self):
        """Run localize_files with the cross-product work counted."""
        counters = {"minmax": 0}
        real_min, real_max = builtins.min, builtins.max

        def _in_scan() -> bool:
            try:
                caller = sys._getframe(2)
            except ValueError:
                return False
            name = caller.f_code.co_name
            if name == "localize_files":
                return True
            if name == "_scan_candidate_items":
                try:
                    return sys._getframe(2).f_code.co_name == "localize_files"
                except ValueError:
                    return False
            if name == "<genexpr>":
                try:
                    parent = sys._getframe(3)
                    grandparent = sys._getframe(4)
                except ValueError:
                    return False
                return (
                    parent.f_code.co_name == "_scan_candidate_items"
                    and grandparent.f_code.co_name == "localize_files"
                ) or parent.f_code.co_name == "localize_files"
            return False

        def counted_min(*args, **kwargs):
            if _in_scan():
                counters["minmax"] += 1
            return real_min(*args, **kwargs)

        def counted_max(*args, **kwargs):
            if _in_scan():
                counters["minmax"] += 1
            return real_max(*args, **kwargs)

        with patch.object(builtins, "min", counted_min), patch.object(
            builtins, "max", counted_max
        ):
            out = derive.localize_files(
                self.conn, REPO, 1, cutoff=T0, top=5
            )
        return out, counters["minmax"]

    def test_localize_output_matches_unfiltered_full_scan(self) -> None:
        """The optimized scan must predict exactly what the full scan does."""
        expected_files, expected_pool = _reference_files(self.conn, 1, T0, 5)
        out = derive.localize_files(self.conn, REPO, 1, cutoff=T0, top=5)
        self.assertEqual(
            out["files"],
            expected_files,
            "AC3-LOCALIZE-PARITY: the ranked files differ from the unfiltered"
            " full-scan reference",
        )
        self.assertEqual(
            out["pool_size"],
            expected_pool,
            "AC3-LOCALIZE-PARITY: the pool size differs from the unfiltered"
            " full-scan reference",
        )
        self.assertEqual(len(out["files"]), 5, "AC3-LOCALIZE-PARITY")

    def test_localize_scan_work_is_proportional_to_linked_items(self) -> None:
        """Unlinked eligible items must not be cross-product scanned."""
        out, work = self._counted_localize()
        # A prefiltered scan may afford ONE cross-product path pair per
        # eligible item (the index build); the exhaustive scan pays one per
        # (other path, target path) pair of EVERY eligible item.
        budget = self.eligible_count
        self.assertLessEqual(
            work,
            budget,
            f"AC3-LOCALIZE-WORK-PROPORTIONAL: the scan evaluated {work}"
            f" cross-product path pairs for {self.eligible_count} eligible"
            f" items (budget {budget}); only the linked items may be"
            f" examined",
        )
        self.assertTrue(out["files"], "AC3-LOCALIZE-PARITY")

    def test_localize_counter_bites_on_base_style_scan(self) -> None:
        """The work proxy is live: the base-style cross-product moves it."""
        counters = {"minmax": 0}
        real_min, real_max = builtins.min, builtins.max

        def counted_min(*args, **kwargs):
            counters["minmax"] += 1
            return real_min(*args, **kwargs)

        def counted_max(*args, **kwargs):
            counters["minmax"] += 1
            return real_max(*args, **kwargs)

        with patch.object(builtins, "min", counted_min), patch.object(
            builtins, "max", counted_max
        ):
            for fa in ("src/x.py", "src/y.py"):
                for fb in ("src/t0.py", "src/t1.py"):
                    (min(fa, fb), max(fa, fb))
        self.assertGreater(
            counters["minmax"],
            0,
            "AC3-LOCALIZE-COUNTER-BITES: the cross-product work proxy did not"
            " move for a base-style scan — the instrument is broken, so the"
            " work-proportionality check proves nothing",
        )


if __name__ == "__main__":
    unittest.main()
