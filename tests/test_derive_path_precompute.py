"""AC2 — per-item path/file/date derivations must not be recomputed per pair.

RED at base, GREEN after the fix.

The defect (issue #156 AC2 / root cause RC2): ``derive.pair_components``
rebuilds, for EVERY candidate pair, values that depend on a single item:

* ``PurePosixPath(p).parent`` / ``.name`` for every path of both items
  (the path-object construction itself);
* the per-path ``_file_weight`` float and the per-item totals that sum it;
* the parsed ``created_at`` instant of both items.

All three are pure functions of the item, so they belong in a per-item cache
that the candidate loop consumes. This file freezes:

1. ``AC2-PATH-SHAPE-PARITY`` — the cached parent/basename must agree with
   ``PurePosixPath`` on the awkward slash shapes (repeated ``//``, trailing
   ``/``, leading ``/``, a top-level path whose parent is empty, and the
   root path whose basename is empty). The in-test oracle is
   ``PurePosixPath`` itself, so a hand-rolled parser that does not collapse
   ``//`` or ignore a trailing ``/`` is caught.
2. ``AC2-NO-PER-PAIR-PATH-OBJECT`` — the scoring path must not construct a
   path object per pair: the number of ``PurePosixPath`` constructions
   inside the scoring path must stay at or below the number of
   (item, path) memberships in the store.
3. ``AC2-FILE-WEIGHT-NOT-PER-PAIR`` — the same bound for ``_file_weight``.
4. ``AC2-PARSE-INSTANT-NOT-PER-PAIR`` — ``_parse_instant`` must be called
   at most once per stored item.
5. ``AC2-COUNTER-BITES`` — the instrument itself is live: the base-style
   per-pair loop copied into this file DOES move the counter, so a green
   count means "no per-pair construction", not "the counter is broken".

The counters are attributed to the scoring path only: the counter deltas
are taken around each ``pair_components`` call, so context building (which
legitimately walks the vocabulary) is not counted.

A stored path can never be the empty string (``build_context`` drops an
empty ref), so the empty path's parent/name semantics are pinned through
the two reachable equivalents: the root path ``/`` (empty basename) and a
top-level path (empty parent).

probe: (base, worktree b5b8b13, PYTHONPATH bound to this checkout)
probe: PYTHONPATH="src;tests" python -m pytest tests/test_derive_path_precompute.py -q
probe: exit 1 - 6 failed, 3 passed. AC2-EMPTY-PATH-SHAPE:
probe:   AC2-PATH-META-HELPER: no callable in the derive module
probe:   returns the cached (parent, basename) pair for a path - the
probe:   cached path metadata must be reachable so its answers can
probe:   be pinned. AC2-DOUBLE-SLASH-LEAD fires the same way. The
probe:   cost checks fail too: AC2-NO-PER-PAIR-PATH-OBJECT: 3065
probe:   PurePosixPath constructions inside the scoring path for
probe:   607 (item, path) memberships; AC2-FILE-WEIGHT-NOT-PER-PAIR:
probe:   8985 _file_weight calls; AC2-PARSE-INSTANT-NOT-PER-PAIR:
probe:   6060 _parse_instant calls for 607 stored items.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from unittest.mock import patch

from fixtures import REPO
import zaxbygraph
from zaxbygraph import derive
from zaxbygraph.db import connect, init_schema

#: Number of bulk merged PRs, all sharing one resolved path.
BULK = 600
#: Awkward slash shapes, stored verbatim and resolved verbatim.
SHAPE_PATHS = ("a//b", "a/b/", "/a/b", "a", "/", "b")
#: Targets replayed against ONE shared context (the work-selection shape:
#: many candidates, one context, so a per-item cache can amortize).
TARGETS = 5


def _iso(seconds: int) -> str:
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return (base + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _target_numbers():
    return [1000 + i for i in range(TARGETS)]


# ==== in-test oracle (PurePosixPath / base semantics) =======================


def _ref_file_weight(path: str, ctx: dict, weights: dict) -> float:
    share = ctx["hub_share_of_population"].get(path, 0.0)
    if share and share >= weights["hub_share"]:
        return weights["hub_floor"]
    return 1.0


def _ref_files_direct(a_paths: set, b_paths: set, ctx: dict, weights: dict) -> dict:
    shared_paths = a_paths & b_paths
    if shared_paths:
        wa = sum(_ref_file_weight(p, ctx, weights) for p in a_paths)
        wb = sum(_ref_file_weight(p, ctx, weights) for p in b_paths)
        wi = sum(_ref_file_weight(p, ctx, weights) for p in shared_paths)
        score = wi / (wa + wb - wi) if (wa + wb - wi) else 0.0
    else:
        score = 0.0
    return {
        "score": score,
        "evidence": {"shared_paths": sorted(shared_paths)[:12]},
    }


def _ref_files_analog(a_paths: set, b_paths: set) -> dict:
    analog_pairs = []
    by_dir: dict[str, set[str]] = {}
    by_base: dict[str, set[str]] = {}
    for p in a_paths | b_paths:
        parts = PurePosixPath(p)
        parent = str(parts.parent) if str(parts.parent) not in (".", "") else ""
        by_dir.setdefault(parent, set()).add(p)
        by_base.setdefault(parts.name, set()).add(p)
    for group in list(by_dir.values()) + list(by_base.values()):
        in_a = sorted(group & a_paths)
        in_b = sorted(group & b_paths)
        if in_a and in_b and not (set(in_a) & set(in_b)):
            analog_pairs.append((in_a[0], in_b[0]))
    analog_pairs = sorted(set(analog_pairs))
    denom = min(len(a_paths), len(b_paths)) or 1
    return {
        "score": min(1.0, len(analog_pairs) / denom) if analog_pairs else 0.0,
        "evidence": {"pairs": [list(p) for p in analog_pairs[:8]]},
    }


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


def _ref_context(a, b, ctx: dict) -> dict:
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
        close_days = abs((da - db_).total_seconds()) <= 30 * 86400
    facets = sum(
        1 for f in (shared_labels, same_author, same_milestone, close_days) if f
    )
    return {
        "score": facets / 4,
        "evidence": {
            "shared_labels": sorted(shared_labels)[:8],
            "same_author": same_author,
            "same_milestone": bool(same_milestone),
            "created_within_30d": close_days,
        },
    }


#: Every slash shape the cached path metadata must reproduce. The empty
#: path and the leading double slash are NOT reachable through the store
#: (``build_context`` drops an empty ref and normalises the rest), so they
#: are pinned against the cache helper directly.
SLASH_SHAPES = ("", "//a/b", "a//b", "a/b/", "/a/b", "a", "/", "b")


def _stdlib_path_meta(path: str) -> tuple[str, str]:
    """The stdlib oracle: ``(parent, basename)`` as PurePosixPath gives it,
    with the production's own "."-parent normalisation."""
    parts = PurePosixPath(path)
    parent = str(parts.parent) if str(parts.parent) not in (".", "") else ""
    return parent, parts.name


def _path_meta_callables():
    """Every module-level callable in ``derive`` (and every ``_ItemData``
    method) that could be the cached path-metadata helper."""
    out = []
    for name in dir(derive):
        if name.startswith("__"):
            continue
        obj = getattr(derive, name, None)
        if callable(obj):
            out.append((f"derive.{name}", obj))
    for name in dir(derive._ItemData):
        obj = getattr(derive._ItemData, name, None)
        if callable(obj):
            out.append((f"derive._ItemData.{name}", obj))
    return out


def _discover_path_meta_helper(ctx, weights):
    """Find the production's cached path-metadata helper by BEHAVIOUR: a
    callable that, given a path, returns the ``(parent, basename)`` pair
    PurePosixPath gives (in either order, or as a mapping). The helper's
    NAME is not frozen - only its answers are."""
    found = []
    for label, fn in _path_meta_callables():
        for extra in ((), (ctx,), (ctx, weights)):
            try:
                out = fn("a//b", *extra)
            except Exception:
                continue
            pair = None
            if isinstance(out, tuple) and len(out) == 2 and all(
                isinstance(x, str) for x in out
            ):
                pair = (out[0], out[1])
            elif isinstance(out, dict) and isinstance(out.get("parent"), str):
                pair = (out["parent"], str(out.get("name", "")))
            if pair is None:
                continue
            expected = _stdlib_path_meta("a//b")
            if pair in (expected, (expected[1], expected[0])):
                found.append((label, fn, extra))
            break
    return found


# ==== fixture ==============================================================


def _build_store(conn) -> None:
    """Merged PRs that all share one resolved path, plus one PR per awkward
    slash shape. Every PR carries a body reference so the item resolves a
    path, and a pr_files row so the path is in the vocabulary."""
    items: list[tuple] = []
    refs: list[tuple] = []
    files: list[tuple] = []
    shared = "src/common.py"

    def add_pr(number: int, path: str) -> None:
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
                _iso(number),
                _iso(number),
                _iso(number),
                "{}",
            )
        )
        refs.append((REPO, number, "body", path))
        files.append((REPO, number, path, "modified", 1, 1, 2, "deadbeef", ""))

    for i in range(BULK):
        add_pr(1000 + i, shared)
    for i, shape in enumerate(SHAPE_PATHS):
        add_pr(2000 + i, shape)
    # A second item on the SAME awkward path: the shared-path branch of
    # files_direct must be exercised on an odd shape too.
    add_pr(2006, SHAPE_PATHS[0])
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
        "INSERT INTO pr_files (repo, number, path, status, additions, deletions,"
        " changes, sha, patch) VALUES (?,?,?,?,?,?,?,?,?)",
        files,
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

class PathPrecomputeTest(unittest.TestCase):
    """AC2: cache the per-item derivations; change nothing they feed."""

    @classmethod
    def setUpClass(cls) -> None:
        _assert_tree_under_test()
        cls._td = tempfile.TemporaryDirectory()
        cls.conn = connect(Path(cls._td.name) / "paths.db")
        init_schema(cls.conn)
        _build_store(cls.conn)
        cls.weights = derive.load_weights()
        cls.total = {"ppp": 0, "fw": 0, "pi": 0}
        cls.inside = {"ppp": 0, "fw": 0, "pi": 0}
        cls.ctx = None
        real_ppp = derive.PurePosixPath
        real_fw = derive._file_weight
        real_pi = derive._parse_instant
        real_pc = derive.pair_components

        def counted_ppp(*args, **kwargs):
            cls.total["ppp"] += 1
            return real_ppp(*args, **kwargs)

        def counted_fw(*args, **kwargs):
            cls.total["fw"] += 1
            return real_fw(*args, **kwargs)

        def counted_pi(*args, **kwargs):
            cls.total["pi"] += 1
            return real_pi(*args, **kwargs)

        def scored(*args, **kwargs):
            before = dict(cls.total)
            result = real_pc(*args, **kwargs)
            for key in cls.total:
                cls.inside[key] += cls.total[key] - before[key]
            if cls.ctx is None and len(args) >= 3:
                cls.ctx = args[2]
            return result

        cls._patched = (
            patch.object(derive, "PurePosixPath", counted_ppp),
            patch.object(derive, "_file_weight", counted_fw),
            patch.object(derive, "_parse_instant", counted_pi),
            patch.object(derive, "pair_components", scored),
        )
        for p in cls._patched:
            p.start()
            cls.addClassCleanup(p.stop)
        derive.similar(cls.conn, REPO, 1000, limit=None, weights=cls.weights)
        cls.shape_items = {}
        for i, shape in enumerate(SHAPE_PATHS):
            number = 2000 + i
            cls.shape_items[shape] = cls.ctx["items"][number]
        cls.shared_shape_item = cls.ctx["items"][2006]
        cls.memberships = sum(
            len(item.paths) for item in cls.ctx["items"].values()
        )

    @classmethod
    def tearDownClass(cls) -> None:
        for p in cls._patched:
            p.stop()
        cls.conn.close()
        cls._td.cleanup()

    def _run_counted(self) -> None:
        """Replay the candidate loop for several targets against ONE shared
        context — the shape a per-item cache amortizes over."""
        for key in self.total:
            self.total[key] = 0
            self.inside[key] = 0
        for number in _target_numbers():
            derive._analog_for(
                self.conn,
                REPO,
                number,
                set(),
                ctx=self.ctx,
                weights=self.weights,
            )

    def test_path_shapes_match_pureposixpath_reference(self) -> None:
        """Cached parents/basenames must agree with PurePosixPath."""
        pairs = [
            ("a//b", "a/b/"),
            ("/a/b", "a/b/"),
            ("a//b", "b"),
            ("a", "b"),
            ("/", "a"),
            ("/a/b", "a//b"),
        ]
        for left, right in pairs:
            a = self.shape_items[left]
            b = self.shape_items[right]
            components = derive.pair_components(a, b, self.ctx, self.weights)
            self.assertEqual(
                components["files_analog"],
                _ref_files_analog(a.paths, b.paths),
                f"AC2-PATH-SHAPE-PARITY: files_analog differs from the"
                f" PurePosixPath reference for {left!r} / {right!r}",
            )
            self.assertEqual(
                components["files_direct"],
                _ref_files_direct(a.paths, b.paths, self.ctx, self.weights),
                f"AC2-PATH-SHAPE-PARITY: files_direct differs from the"
                f" reference for {left!r} / {right!r}",
            )

    def test_no_per_pair_path_object_construction(self) -> None:
        """The scoring path must not build a path object per pair."""
        self._run_counted()
        self.assertLessEqual(
            self.inside["ppp"],
            self.memberships,
            f"AC2-NO-PER-PAIR-PATH-OBJECT: {self.inside['ppp']} PurePosixPath"
            f" constructions inside the scoring path for"
            f" {self.memberships} (item, path) memberships; the candidate"
            f" loop must consume cached parents/basenames",
        )

    def test_file_weight_not_recomputed_per_pair(self) -> None:
        """The per-path file weight must not be recomputed per pair."""
        self._run_counted()
        self.assertLessEqual(
            self.inside["fw"],
            self.memberships,
            f"AC2-FILE-WEIGHT-NOT-PER-PAIR: {self.inside['fw']} _file_weight"
            f" calls inside the scoring path for {self.memberships} (item,"
            f" path) memberships; the per-path weight must be cached",
        )

    def test_parse_instant_not_recomputed_per_pair(self) -> None:
        """The created_at instant must not be parsed once per pair."""
        self._run_counted()
        items = len(self.ctx["items"])
        self.assertLessEqual(
            self.inside["pi"],
            items,
            f"AC2-PARSE-INSTANT-NOT-PER-PAIR: {self.inside['pi']}"
            f" _parse_instant calls inside the scoring path for {items} stored"
            f" items; the parsed instant must be cached per item",
        )

    def test_counter_bites_on_base_style_loop(self) -> None:
        """The instrument is live: the base-style per-pair loop moves it."""
        self._run_counted()
        before = self.total["ppp"]
        a = self.shape_items["a//b"]
        b = self.shape_items["a/b/"]
        for path in a.paths | b.paths:
            derive.PurePosixPath(path)
        self.assertGreater(
            self.total["ppp"] - before,
            0,
            "AC2-COUNTER-BITES: the PurePosixPath counter did not move for a"
            " base-style per-pair computation through the module-level name"
            " — the instrument is broken, so the other counts in this file"
            " prove nothing",
        )

    def _assert_helper_shape(self, shape: str, tag: str) -> None:
        expected = _stdlib_path_meta(shape)
        helpers = _discover_path_meta_helper(self.ctx, self.weights)
        self.assertTrue(
            helpers,
            f"{tag}: AC2-PATH-META-HELPER: no callable in the derive module"
            " returns the cached (parent, basename) pair for a path - the"
            " cached path metadata must be reachable so its answers can be"
            " pinned",
        )
        for label, fn, extra in helpers:
            try:
                out = fn(shape, *extra)
            except Exception as exc:  # pragma: no cover - defensive
                self.fail(f"{tag}: {label} raised on {shape!r}: {exc}")
            if isinstance(out, tuple):
                pair = (out[0], out[1]) if len(out) == 2 else None
            elif isinstance(out, dict):
                pair = (out.get("parent"), str(out.get("name", "")))
            else:
                pair = None
            self.assertIsNotNone(
                pair,
                f"{tag}: {label} did not return a (parent, basename) pair for"
                f" {shape!r}",
            )
            self.assertIn(
                pair,
                (expected, (expected[1], expected[0])),
                f"{tag}: {label} maps {shape!r} to {pair!r}, but PurePosixPath"
                f" gives parent {expected[0]!r} and basename {expected[1]!r}",
            )

    def test_empty_path_shape_matches_pureposixpath(self) -> None:
        """The literal empty path must map to the empty parent/basename."""
        self._assert_helper_shape("", "AC2-EMPTY-PATH-SHAPE")

    def test_double_slash_leading_matches_pureposixpath(self) -> None:
        """A leading double slash must survive the parent derivation."""
        self._assert_helper_shape("//a/b", "AC2-DOUBLE-SLASH-LEAD")

    def test_cache_helper_matches_pureposixpath_for_every_shape(self) -> None:
        """The cache-backed helper returns (parent, basename), in that order."""
        ctx = {}
        for shape in SLASH_SHAPES:
            expected = _stdlib_path_meta(shape)
            actual = derive._cached_path_meta(shape, ctx)
            self.assertEqual(
                actual,
                expected,
                f"AC2-PATH-ORDER: expected parent then basename for {shape!r}",
            )
            self.assertEqual(ctx["path_parts"][shape], expected)

    def test_public_scoring_entries_reject_unknown_routes(self) -> None:
        """Unknown routes fail before empty-work and missing-target exits."""
        with self.assertRaisesRegex(ValueError, "unknown scoring route"):
            derive.triage(self.conn, REPO, route="mystery")
        with self.assertRaisesRegex(ValueError, "unknown scoring route"):
            derive.similar(self.conn, REPO, 999999, route="mystery")

    def test_similar_allows_missing_hub_floor_when_no_file_is_a_hub(self) -> None:
        """Caller weights need no hub floor when the configured cut never fires."""
        weights = dict(self.weights)
        weights["hub_share"] = 1.0
        weights.pop("hub_floor")
        reference = derive.similar(
            self.conn, REPO, 2000, weights=weights, route="reference"
        )
        optimized = derive.similar(
            self.conn, REPO, 2000, weights=weights, route="optimized"
        )
        self.assertIn(2006, {row["number"] for row in reference["candidates"]})
        self.assertEqual(optimized["candidates"], reference["candidates"])

    def test_values_are_unchanged_by_the_caching(self) -> None:
        """The cached derivations must feed the same numbers."""
        a = self.shape_items["a//b"]
        b = self.shape_items["a/b/"]
        bulk = self.ctx["items"][1000]
        shared = self.shared_shape_item
        components = derive.pair_components(a, bulk, self.ctx, self.weights)
        self.assertEqual(
            components["files_direct"],
            _ref_files_direct(a.paths, bulk.paths, self.ctx, self.weights),
            "AC2-PATH-SHAPE-PARITY: files_direct changed under caching",
        )
        self.assertEqual(
            components["context"],
            _ref_context(a, bulk, self.ctx),
            "AC2-PATH-SHAPE-PARITY: the context component changed under"
            " caching (the parsed created_at instant must be reused, not"
            " re-parsed into a different answer)",
        )
        # The shared-path branch of files_direct, on an awkward shape.
        shared_components = derive.pair_components(
            a, shared, self.ctx, self.weights
        )
        self.assertEqual(
            shared_components["files_direct"],
            _ref_files_direct(a.paths, shared.paths, self.ctx, self.weights),
            "AC2-PATH-SHAPE-PARITY: files_direct changed under caching for a"
            " shared awkward path",
        )
        self.assertTrue(
            shared_components["files_direct"]["score"] > 0.0,
            "AC2-PATH-SHAPE-PARITY: the shared-path branch of files_direct was"
            " not exercised",
        )


if __name__ == "__main__":
    unittest.main()
