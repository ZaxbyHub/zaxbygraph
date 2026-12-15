"""AC1 — the candidate loop must prune never-anchorable pairs BEFORE scoring.

RED at base, GREEN after the fix.

The defect (issue #156 AC1 / root cause RC1): ``derive._rank_candidates``
scores EVERY stored item against the target with the full
``pair_components`` + ``_apply_cochange`` pipeline and only afterwards asks
the cheap anchor predicate whether the pair may exist at all. A pair that
shares no signature, no neighbour, no resolved path and no co-change
support edge can NEVER anchor, yet it still pays the whole scoring cost.

What this file freezes:

1. ``AC1-PRUNE-BEFORE-SCORE`` — on a fixture of thousands of rare / hub /
   co-change-only items, the number of ``pair_components`` calls must fall
   far below the number of stored items. At base the count is one call per
   stored item (the defect); after the fix only the anchorable pairs are
   scored.
2. ``AC1-PARITY`` — the ranked candidate list (order, anchors, scores,
   component scores, evidence and the ``round(x, 6)`` strings) must be
   BIT-IDENTICAL to an in-test exhaustive reference that scores every pair
   with a copy of the base algorithm frozen into this file. The reference is
   the oracle: it is what "no result changed" means.
3. ``AC1-MERGED-PR-ONLY`` — the merged-PR-only candidate stream (issue #69
   AC8) must keep excluding open non-merged PR bait, and the target itself
   must never be a candidate.

The exhaustive reference below is a verbatim copy of the base algorithm
(``derive.pair_components`` / ``_cochange_between`` / ``_anchor_list`` /
``_rank_candidates`` at base ``b5b8b13``). It is deliberately NOT calling
the module's own scoring functions: the point of the check is that an
optimized implementation reproduces the base numbers exactly, including the
float summation order the base code uses.

probe: (base, worktree b5b8b13, PYTHONPATH bound to this checkout)
probe: PYTHONPATH="src;tests" python -m pytest tests/test_derive_anchor_index_parity.py -q
probe: exit 1 - 1 failed, 3 passed. AC1-PRUNE-BEFORE-SCORE:
probe:   pair_components was called 2042 times for 2043 stored items
probe:   (budget 102) - the never-anchorable pairs must not be scored.
probe:   The parity, anchor-kind and merged-PR-only checks PASS at base
probe:   (the base output IS the exhaustive oracle).
"""

from __future__ import annotations

import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from unittest.mock import patch

from fixtures import REPO
import zaxbygraph
from zaxbygraph import derive
from zaxbygraph.db import connect, init_schema

#: The fixture's anchor target. Its two resolved paths make the
#: files_direct share threshold land exactly on 0.5 for the partner that
#: shares one of them.
TARGET = 1
#: Merged PR that anchors through a shared path (the analog candidate).
MERGED_ANALOG = 200
#: OPEN PR with the same shared path — bait that merged_prs_only excludes.
OPEN_BAIT = 3000
#: Bulk, never-anchorable items (rare + hub geometry).
BULK = 2000
#: Base thresholds frozen into the reference oracle (issue #69 AC3).
FILES_DIRECT_SHARE = 0.5
COCHANGE_MIN_SUPPORT = 2
DAYS_PROXIMITY = 30

_CANDIDATE_KEYS = (
    "number",
    "kind",
    "state",
    "title",
    "created_at",
    "anchor",
    "total_score",
    "components",
)


# ==== exhaustive reference (a copy of the base algorithm) ===================


def _ref_overlap(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def _ref_file_weight(path: str, ctx: dict, weights: dict) -> float:
    share = ctx["hub_share_of_population"].get(path, 0.0)
    if share and share >= weights["hub_share"]:
        return weights["hub_floor"]
    return 1.0


def _ref_is_hub(path: str, ctx: dict, weights: dict) -> bool:
    share = ctx["hub_share_of_population"].get(path, 0.0)
    return bool(share) and share >= weights["hub_share"]


def _ref_parse_instant(value: str | None):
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


def _ref_term_idf(term: str, ctx: dict) -> float:
    n_items = max(1, ctx.get("item_count", 1))
    df = ctx.get("term_df", {}).get(term, 0)
    return math.log(1.0 + n_items / max(1, df))


def _ref_pair_components(a, b, ctx: dict, weights: dict) -> dict:
    components: dict[str, dict] = {}
    shared_terms_set = a.tokens & b.tokens
    union_terms_set = a.tokens | b.tokens
    if shared_terms_set and union_terms_set:
        shared_idf = sum(_ref_term_idf(t, ctx) for t in shared_terms_set)
        union_idf = sum(_ref_term_idf(t, ctx) for t in union_terms_set)
        lexical_score = shared_idf / union_idf if union_idf else 0.0
    else:
        lexical_score = 0.0
    shared_terms = sorted(
        shared_terms_set, key=lambda t: (-_ref_term_idf(t, ctx), t)
    )[:12]
    components["lexical"] = {
        "score": lexical_score,
        "evidence": {"shared_terms": shared_terms},
    }
    title_overlap = a.title_tokens & b.title_tokens
    components["title"] = {
        "score": _ref_overlap(a.title_tokens, b.title_tokens),
        "evidence": {"shared_terms": sorted(title_overlap)[:12]},
    }
    shared_sigs = a.signatures & b.signatures
    components["signature"] = {
        "score": _ref_overlap(a.signatures, b.signatures) if shared_sigs else 0.0,
        "evidence": {
            "shared": [
                {"exception": e, "error_line": line}
                for e, line in sorted(shared_sigs)[:5]
            ]
        },
    }
    direct_a, direct_b = a.paths, b.paths
    shared_paths = direct_a & direct_b
    if shared_paths:
        wa = sum(_ref_file_weight(p, ctx, weights) for p in direct_a)
        wb = sum(_ref_file_weight(p, ctx, weights) for p in direct_b)
        wi = sum(_ref_file_weight(p, ctx, weights) for p in shared_paths)
        score = wi / (wa + wb - wi) if (wa + wb - wi) else 0.0
    else:
        score = 0.0
    components["files_direct"] = {
        "score": score,
        "evidence": {"shared_paths": sorted(shared_paths)[:12]},
    }
    analog_pairs = []
    by_dir: dict[str, set[str]] = {}
    by_base: dict[str, set[str]] = {}
    for p in direct_a | direct_b:
        parts = PurePosixPath(p)
        parent = str(parts.parent) if str(parts.parent) not in (".", "") else ""
        by_dir.setdefault(parent, set()).add(p)
        by_base.setdefault(parts.name, set()).add(p)
    for group in list(by_dir.values()) + list(by_base.values()):
        in_a = sorted(group & direct_a)
        in_b = sorted(group & direct_b)
        if in_a and in_b and not (set(in_a) & set(in_b)):
            analog_pairs.append((in_a[0], in_b[0]))
    analog_pairs = sorted(set(analog_pairs))
    denom = min(len(direct_a), len(direct_b)) or 1
    components["files_analog"] = {
        "score": min(1.0, len(analog_pairs) / denom) if analog_pairs else 0.0,
        "evidence": {"pairs": [list(p) for p in analog_pairs[:8]]},
    }
    shared_neighbors = a.neighbors & b.neighbors
    union = a.neighbors | b.neighbors
    components["structural"] = {
        "score": (len(shared_neighbors) / len(union)) if union else 0.0,
        "evidence": {"shared_adjacent_items": sorted(shared_neighbors)[:12]},
    }
    shared_labels = a.labels & b.labels
    same_author = bool(a.author) and a.author == b.author
    same_milestone = (
        ctx["caps"].has_milestone
        and bool(a.milestone)
        and a.milestone == b.milestone
    )
    da, db_ = _ref_parse_instant(a.created_at), _ref_parse_instant(b.created_at)
    close_days = False
    if da and db_:
        close_days = abs((da - db_).total_seconds()) <= DAYS_PROXIMITY * 86400
    facets = sum(
        1 for f in (shared_labels, same_author, same_milestone, close_days) if f
    )
    components["context"] = {
        "score": facets / 4,
        "evidence": {
            "shared_labels": sorted(shared_labels)[:8],
            "same_author": same_author,
            "same_milestone": bool(same_milestone),
            "created_within_30d": close_days,
        },
    }
    return components


def _ref_cochange(a, b, ctx: dict):
    support = ctx.get("coupling_support")
    if support is None:
        return 0.0, []
    file_support = ctx.get("coupling_filesupport") or {}
    best = 0.0
    pairs = []
    seen: set[frozenset[str]] = set()
    for fa in sorted(a.paths):
        row = support.get(fa)
        if not row:
            continue
        for fb, _conf, sup in row:
            if fb in b.paths:
                sym_conf = sup / max(
                    file_support.get(fa, sup), file_support.get(fb, sup)
                )
                key = frozenset((fa, fb))
                if key in seen:
                    continue
                seen.add(key)
                pairs.append(
                    {"a": fa, "b": fb, "support": sup, "confidence": sym_conf}
                )
                best = max(best, sym_conf)
    pairs.sort(key=lambda p: (-p["support"], p["a"], p["b"]))
    return best, pairs[:6]


def _ref_anchor_list(a, b, components: dict, ctx: dict, weights: dict) -> list[str]:
    fired: list[str] = []
    for name in ("signature", "structural"):
        if components.get(name, {}).get("score", 0) > 0:
            fired.append(name)
    shared = a.paths & b.paths
    if shared:
        denom = min(len(a.paths), len(b.paths))
        if denom and len(shared) / denom >= FILES_DIRECT_SHARE:
            fired.append("files_direct")
    support = ctx.get("coupling_support") or {}
    file_support = ctx.get("coupling_filesupport") or {}
    population = ctx.get("coupling_population") or 0
    if population and components.get("cochange", {}).get("score", 0) > 0:
        cochange_ok = False
        for fa in a.paths:
            row = support.get(fa)
            if not row:
                continue
            for fb, _conf, sup in row:
                if fb not in b.paths:
                    continue
                sup_a = file_support.get(fa, 0)
                sup_b = file_support.get(fb, 0)
                if not sup_a or not sup_b:
                    continue
                if population * sup / (sup_a * sup_b) <= 1.0:
                    continue
                if (
                    _ref_is_hub(fa, ctx, weights)
                    or _ref_is_hub(fb, ctx, weights)
                ) and sup < COCHANGE_MIN_SUPPORT:
                    continue
                cochange_ok = True
                break
            if cochange_ok:
                break
        if cochange_ok:
            fired.append("cochange")
    fired.sort(
        key=lambda name: (
            -(weights.get(name, 0.0) * components.get(name, {}).get("score", 0.0)),
            name,
        )
    )
    return fired


def _ref_rank_candidates(ctx: dict, weights: dict, number: int) -> list[dict]:
    """The base candidate loop, copied verbatim: score every pair, then
    keep only the anchored ones."""
    items = ctx["items"]
    target = items.get(number)
    if target is None:
        raise LookupError(f"item not found: #{number}")
    candidates = []
    for other in items.values():
        if other.number == number:
            continue
        components = _ref_pair_components(target, other, ctx, weights)
        score, pairs = _ref_cochange(target, other, ctx)
        components["cochange"] = {"score": score, "evidence": {"pairs": pairs}}
        anchors = _ref_anchor_list(target, other, components, ctx, weights)
        if not anchors:
            continue
        total = sum(
            weights[name] * comp["score"] for name, comp in components.items()
        )
        candidates.append(
            {
                "number": other.number,
                "kind": other.kind,
                "state": other.state,
                "title": other.title,
                "created_at": other.created_at,
                "anchor": anchors[0],
                "total_score": round(total, 6),
                "components": {
                    name: {
                        "score": round(comp["score"], 6),
                        "evidence": comp["evidence"],
                    }
                    for name, comp in components.items()
                },
            }
        )
    candidates.sort(key=lambda c: (-c["total_score"], c["number"]))
    return candidates


def _project(candidates: list[dict]) -> list[dict]:
    return [{k: c.get(k) for k in _CANDIDATE_KEYS} for c in candidates]


# ==== fixture ==============================================================


def _iso(seconds: int) -> str:
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return (base + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _build_store(conn) -> None:
    """A store with thousands of items that can never anchor against the
    target, plus one partner per anchor kind."""
    items: list[tuple] = []
    refs: list[tuple] = []
    sigs: list[tuple] = []
    files: list[tuple] = []
    prs: list[tuple] = []

    def add_item(number, kind, title, body, paths, merged_at=None, sig=None):
        items.append(
            (
                number,
                REPO,
                number,
                kind,
                title,
                body,
                "open",
                "alice",
                _iso(number),
                _iso(number),
                merged_at,
                "{}",
            )
        )
        for p in paths:
            refs.append((REPO, number, "body", p))
        if sig is not None:
            sigs.append((REPO, number, sig[0], sig[1]))

    def add_pr(number, paths, merged_at, ref_paths=()):
        items.append(
            (
                number,
                REPO,
                number,
                "pr",
                f"pr {number}",
                "",
                "closed",
                "alice",
                _iso(number),
                _iso(number),
                merged_at,
                "{}",
            )
        )
        for p in paths:
            files.append((REPO, number, p, "modified", 1, 1, 2, "deadbeef", ""))
        for p in ref_paths:
            refs.append((REPO, number, "body", p))

    # The target: two resolved paths, one signature, one neighbour.
    add_item(TARGET, "issue", "target crash", "crash target body",
             ["src/target.py", "src/other_target.py"], sig=("ValueError", "42"))
    # files_direct partner: shares exactly one of the target's two paths
    # (share 1/2 == 0.5, exactly the admission threshold).
    add_item(2, "issue", "hub neighbour", "crash body",
             ["src/target.py", "src/hub.py"])
    # signature partner: no shared path, no neighbour.
    add_item(3, "issue", "signature twin", "crash body",
             ["src/couple.py"], sig=("ValueError", "42"))
    # structural partner: a SHARED neighbour (not an edge to the target --
    # the structural anchor fires on a common neighbour), no shared path and
    # no shared signature.
    add_item(4, "issue", "adjacent item", "crash body", ["src/fill0.py"])
    add_item(5, "issue", "bridge item", "crash body", ["src/fill1.py"])
    # co-change-only partner: no shared path, signature or neighbour; the
    # coupling support edge (src/target.py, src/couple.py) is the only link.
    add_item(9, "issue", "cochange twin", "crash body", ["src/couple.py"])
    # Bulk items: half rare (one unique path), half hub (a shared hub path
    # plus a unique one). None of them shares a path, signature or
    # neighbour with the target, and none is support-adjacent to it. Every
    # bulk body repeats the target's wording so a lexical admission (or
    # lexical pruning) would change the answer.
    for i in range(BULK):
        number = 1000 + i
        paths = [f"src/fill{i % 20}.py"]
        if i % 2 == 0:
            paths = ["src/hub.py"] + paths
        add_item(number, "issue", f"bulk {i}", "crash target body",
                 paths, sig=(f"E{number}", "1"))
    # Open non-merged PR bait: same shared path as the merged analog.
    add_item(OPEN_BAIT, "pr", "open bait", "crash target body",
             ["src/target.py", "src/hub.py"])

    # Merged PR population: the coupling population, the hub path and the
    # co-change support edge the co-change partner needs.
    for i in range(4):
        add_pr(200 + i, ["src/target.py", "src/couple.py"], _iso(200 + i),
               ref_paths=(["src/target.py"] if i == 0 else []))
    for i in range(4):
        add_pr(210 + i, ["src/other_target.py", "src/other2.py"], _iso(210 + i))
    for i in range(20):
        add_pr(300 + i, ["src/hub.py", f"src/fill{i}.py"], _iso(300 + i))
    for i in range(8):
        add_pr(400 + i, [f"src/fill{i}a.py", f"src/fill{i}b.py"], _iso(400 + i))

    conn.executemany(
        "INSERT INTO items (id, repo, number, kind, title, body, state, author,"
        " created_at, updated_at, merged_at, raw_json)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        items,
    )
    conn.executemany(
        "INSERT INTO item_path_refs (repo, number, origin, path)"
        " VALUES (?,?,?,?)",
        refs,
    )
    conn.executemany(
        "INSERT INTO item_signatures (repo, number, exception, error_line)"
        " VALUES (?,?,?,?)",
        sigs,
    )
    conn.executemany(
        "INSERT INTO pr_files (repo, number, path, status, additions, deletions,"
        " changes, sha, patch) VALUES (?,?,?,?,?,?,?,?,?)",
        files,
    )
    conn.executemany(
        "INSERT INTO edges (repo, src_type, src_id, rel, dst_type, dst_id,"
        " confidence, evidence, source)"
        " VALUES (?, 'item', ?, 'mentions', 'item', ?, 'EXTRACTED', 'fixture',"
        " 'link')",
        [(REPO, "5", str(TARGET)), (REPO, "5", "4")],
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

class AnchorIndexParityTest(unittest.TestCase):
    """AC1: prune before scoring, and change nothing that survives."""

    @classmethod
    def setUpClass(cls) -> None:
        _assert_tree_under_test()
        cls._td = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls._td.name) / "anchor.db"
        cls.conn = connect(cls.db_path)
        init_schema(cls.conn)
        _build_store(cls.conn)
        cls.weights = derive.load_weights()
        cls.ctx = None
        cls.calls = 0
        cls._orig = derive.pair_components

        def counting(*args, **kwargs):
            AnchorIndexParityTest.calls += 1
            if AnchorIndexParityTest.ctx is None and len(args) >= 3:
                AnchorIndexParityTest.ctx = args[2]
            return AnchorIndexParityTest._orig(*args, **kwargs)

        cls._counting = counting
        cls.out = None
        with patch.object(derive, "pair_components", counting):
            cls.out = derive.similar(
                cls.conn, REPO, TARGET, limit=None, weights=cls.weights
            )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.conn.close()
        cls._td.cleanup()

    def test_anchor_index_prunes_before_scoring(self) -> None:
        """Never-anchorable pairs must not be scored at all."""
        items = len(self.ctx["items"])
        budget = max(20, items // 20)
        self.assertLess(
            self.calls,
            budget,
            f"AC1-PRUNE-BEFORE-SCORE: pair_components was called {self.calls}"
            f" times for {items} stored items; an anchor-indexed candidate"
            f" loop must not score the never-anchorable pairs (budget"
            f" {budget})",
        )

    def test_similar_output_bit_identical_to_exhaustive_reference(self) -> None:
        """The optimized candidate list must equal the base algorithm's."""
        expected = _ref_rank_candidates(self.ctx, self.weights, TARGET)
        actual = self.out["candidates"]
        self.assertEqual(
            _project(expected),
            _project(actual),
            "AC1-PARITY: the ranked candidate list changed against the"
            " exhaustive reference scoring every pair",
        )
        self.assertNotIn(
            TARGET,
            [c["number"] for c in actual],
            "AC1-PARITY: the target must never be its own candidate",
        )

    def test_every_anchor_kind_is_exercised(self) -> None:
        """Fixture sanity: one partner per anchor kind survives, so the
        parity comparison above is not vacuously empty."""
        anchors = {c["number"]: c["anchor"] for c in self.out["candidates"]}
        self.assertEqual(anchors.get(2), "files_direct", "AC1-PARITY")
        self.assertEqual(anchors.get(3), "signature", "AC1-PARITY")
        self.assertEqual(anchors.get(4), "structural", "AC1-PARITY")
        self.assertEqual(anchors.get(9), "cochange", "AC1-PARITY")
        self.assertIn(MERGED_ANALOG, anchors, "AC1-PARITY")
        self.assertIn(OPEN_BAIT, anchors, "AC1-PARITY")

    def test_merged_prs_only_keeps_open_bait_out(self) -> None:
        """The merged-PR-only stream must still exclude open PR bait."""
        analog, _flag = derive._analog_for(
            self.conn, REPO, TARGET, set(), weights=self.weights
        )
        self.assertIsNotNone(analog, "AC1-MERGED-PR-ONLY: no analog found")
        self.assertEqual(
            analog["number"],
            MERGED_ANALOG,
            "AC1-MERGED-PR-ONLY: the merged-PR-only candidate stream must"
            " pick the merged analog, not the open non-merged PR bait",
        )
        self.assertNotEqual(analog["number"], OPEN_BAIT)


if __name__ == "__main__":
    unittest.main()
