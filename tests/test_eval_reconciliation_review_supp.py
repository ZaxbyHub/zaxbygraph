"""Supplemental regressions for the evaluation reconciliation review fixes."""

from __future__ import annotations

import math
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import zaxbygraph
from fixtures import REPO, FakeGitHubSource, issue, pr_file, pull
from zaxbygraph import derive, evaluate
from zaxbygraph.db import connect, init_schema
from zaxbygraph.derive import load_weights
from zaxbygraph.sync import sync_repo


STAMP = "2027-01-01T00:00:00Z"


def _assert_tree_under_test() -> None:
    """Prove imports come from this checkout rather than an installed copy."""
    root = Path(__file__).resolve().parents[1]
    imported = Path(zaxbygraph.__file__).resolve()
    if root not in imported.parents:
        raise AssertionError(
            f"zaxbygraph was imported from {imported}, not from the checkout"
            f" under test ({root})"
        )


def _insert_item(
    conn,
    number: int,
    *,
    kind: str = "issue",
    created_at: str | None = STAMP,
    merged_at: str | None = None,
    state: str = "closed",
) -> None:
    conn.execute(
        "INSERT INTO items (id, repo, number, kind, title, state, created_at,"
        " updated_at, merged_at, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')",
        (
            100_000 + number,
            REPO,
            number,
            kind,
            f"item {number}",
            state,
            created_at,
            STAMP,
            merged_at,
        ),
    )


def _insert_edge(conn, src: int, rel: str, dst: int) -> None:
    conn.execute(
        "INSERT INTO edges (repo, src_type, src_id, rel, dst_type, dst_id,"
        " confidence, evidence, source)"
        " VALUES (?, 'item', ?, ?, 'item', ?, 'EXTRACTED', 'fixture', 'link')",
        (REPO, str(src), rel, str(dst)),
    )


def _insert_close(conn, pr: int, issue_number: int) -> None:
    conn.execute(
        "INSERT INTO edges (repo, src_type, src_id, rel, dst_type, dst_id,"
        " confidence, evidence, source)"
        " VALUES (?, 'item', ?, 'closes', 'item', ?, 'EXTRACTED',"
        " 'fixture', 'closing_ref')",
        (REPO, str(pr), str(issue_number)),
    )


def _merged_pull(number: int, merged_at: str) -> dict:
    result = pull(number, merged=True)
    result["merged_at"] = merged_at
    return result


def _build_localize_route_store(conn) -> None:
    """Build symmetric co-change targets plus unrelated eligible items."""
    items = []
    files = []

    def add_item(number: int, *, kind: str, merged_at: str | None = None) -> None:
        items.append(
            (
                200_000 + number, REPO, number, kind, f"route item {number}",
                "closed", "2026-06-01T00:00:00Z", STAMP, merged_at, "{}",
            )
        )

    def add_pr(number: int, paths: list[str]) -> None:
        add_item(number, kind="pr", merged_at="2026-05-01T00:00:00Z")
        files.extend((REPO, number, path, "modified", 1, 1, 2, "deadbeef", "") for path in paths)

    add_item(1, kind="issue")
    add_item(2, kind="issue")
    add_pr(10, ["src/t0.py", "src/q0.py"])
    add_pr(11, ["src/t0.py", "src/q0.py"])
    add_pr(12, ["src/t1.py", "src/q1.py"])
    add_pr(13, ["src/t1.py", "src/q1.py"])
    for number in range(20, 28):
        add_pr(number, [f"src/noise{number}a.py", f"src/noise{number}b.py"])
    conn.executemany(
        "INSERT INTO items (id, repo, number, kind, title, state, created_at,"
        " updated_at, merged_at, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        items,
    )
    conn.executemany(
        "INSERT INTO pr_files (repo, number, path, status, additions, deletions,"
        " changes, sha, patch) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        files,
    )
    refs = (
        (REPO, 1, "body", "src/t0.py"),
        (REPO, 1, "body", "src/t1.py"),
        (REPO, 2, "body", "src/q0.py"),
        (REPO, 2, "body", "src/q1.py"),
    )
    conn.executemany(
        "INSERT INTO item_path_refs (repo, number, origin, path) VALUES (?, ?, ?, ?)",
        refs,
    )
    conn.commit()


def _build_triage_store(conn, *, invalid_bundle_case: bool = False) -> None:
    """Four replayable one-issue cases, plus an optional undated bundle case."""
    source = FakeGitHubSource()
    source.add_pr(
        issue(5, title="vocabulary", body="", kind="pr", created_at=STAMP),
        _merged_pull(5, "2027-01-02T00:00:00Z"),
        files=[pr_file("src/one.py"), pr_file("src/two.py")],
    )
    for index in range(4):
        source.add_issue(
            issue(
                11 + index,
                title=f"fault {index}",
                body="refs src/one.py:1:1",
                labels=[{"name": "bug", "color": "ff0000"}],
                created_at=f"2027-01-03T{index:02d}:00:00Z",
            )
        )
        source.add_pr(
            issue(
                21 + index,
                title=f"Fix fault {index}",
                body="",
                kind="pr",
                created_at=f"2027-01-05T{index:02d}:00:00Z",
            ),
            _merged_pull(21 + index, f"2027-01-06T{index:02d}:00:00Z"),
            files=[pr_file("src/one.py"), pr_file(f"src/patch{index}.py")],
        )
    if invalid_bundle_case:
        source.add_issue(issue(31, title="one", created_at="2027-01-03T05:00:00Z"))
        source.add_issue(issue(32, title="two", created_at="2027-01-03T06:00:00Z"))
        source.add_pr(
            issue(33, title="Fix both", body="", kind="pr", created_at=STAMP),
            _merged_pull(33, "2027-01-07T00:00:00Z"),
            files=[pr_file("src/one.py")],
        )
    sync_repo(conn, source, REPO)
    for index in range(4):
        _insert_close(conn, 21 + index, 11 + index)
    if invalid_bundle_case:
        _insert_close(conn, 33, 31)
        _insert_close(conn, 33, 32)
        conn.execute(
            "UPDATE items SET created_at = NULL WHERE repo = ? AND number = 33",
            (REPO,),
        )
    conn.commit()


class EvalReconciliationReviewSuppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        _assert_tree_under_test()
        cls._td = tempfile.TemporaryDirectory()
        cls.sample_db = Path(cls._td.name) / "sample.db"
        conn = connect(cls.sample_db)
        init_schema(conn)
        _build_triage_store(conn)
        conn.close()

        cls.controls_db = Path(cls._td.name) / "controls.db"
        conn = connect(cls.controls_db)
        init_schema(conn)
        _build_triage_store(conn, invalid_bundle_case=True)
        conn.close()

        cls.localize_db = Path(cls._td.name) / "localize-routes.db"
        conn = connect(cls.localize_db)
        init_schema(conn)
        _build_localize_route_store(conn)
        conn.close()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._td.cleanup()

    def _open_sample(self):
        return connect(self.sample_db)

    def test_truth_controls_disclose_adapter_exclusions(self) -> None:
        path = Path(self._td.name) / "truth-controls.db"
        conn = connect(path)
        init_schema(conn)
        _build_triage_store(conn)
        try:
            _insert_item(conn, 100, created_at=None)
            _insert_item(conn, 101, created_at="2027-01-01T00:00:00Z")
            _insert_item(conn, 102, created_at="2027-01-02T00:00:00Z")
            _insert_edge(conn, 100, "duplicate_of", 100)
            _insert_edge(conn, 101, "duplicate_of", 102)
            conn.commit()

            diagnostics = evaluate.replay_reconciliation(
                conn, REPO, mode="similar", result={"per_target": []}
            )
            records = diagnostics["attribution"]["stages"]
            identities = {record["instance"] for record in records}
            self.assertNotIn("100:100", identities)
            self.assertNotIn("101:102", identities)
            controls = diagnostics["attribution"]["truth_controls"]
            self.assertEqual(
                controls["similar"]["targets_without_parseable_created_at"],
                1,
            )
            self.assertEqual(
                controls["similar"]["partners_after_target_cutoff_or_unparseable"],
                1,
            )
            self.assertEqual(
                controls["similar"]["targets_without_parseable_created_at"],
                len(controls["similar"]["excluded_pairs"]["targets_without_parseable_created_at"]),
            )
            self.assertEqual(
                controls["similar"]["partners_after_target_cutoff_or_unparseable"],
                len(controls["similar"]["excluded_pairs"]["partners_after_target_cutoff_or_unparseable"]),
            )
            self.assertEqual(
                controls["similar"]["excluded_pairs"],
                {
                    "targets_without_parseable_created_at": ["100:100"],
                    "partners_after_target_cutoff_or_unparseable": ["101:102"],
                },
            )
        finally:
            conn.close()

    def test_localize_reference_route_is_exhaustive_and_parity_preserving(self) -> None:
        conn = connect(self.localize_db)
        try:
            optimized = derive.localize_files(conn, REPO, 1, cutoff="2026-06-01T00:00:00Z")
            reference = derive.localize_files(
                conn, REPO, 1, cutoff="2026-06-01T00:00:00Z", route="reference"
            )
            reverse = derive.localize_files(
                conn, REPO, 2, cutoff="2026-06-01T00:00:00Z", route="reference"
            )
            optimized_reverse = derive.localize_files(
                conn, REPO, 2, cutoff="2026-06-01T00:00:00Z"
            )
            self.assertEqual(reference["files"], optimized["files"])
            self.assertEqual(reverse["files"], optimized_reverse["files"])
            self.assertEqual(reference["scan_visits"]["route"], "reference")
            self.assertEqual(optimized["scan_visits"]["route"], "optimized")
            self.assertEqual(reference["scan_visits"]["items_scanned"], len(derive.build_context(conn, REPO, derive._Capabilities(conn))["items"]))
            self.assertGreater(
                reference["scan_visits"]["items_scanned"],
                optimized["scan_visits"]["items_scanned"],
            )
        finally:
            conn.close()

    def test_localize_unknown_route_is_rejected(self) -> None:
        conn = connect(self.localize_db)
        try:
            with self.assertRaisesRegex(ValueError, "unknown scoring route: 'mystery'"):
                derive.localize_files(conn, REPO, 1, route="mystery")
        finally:
            conn.close()

    def test_sampled_triage_does_not_measure_unreplayed_truth(self) -> None:
        path = Path(self._td.name) / "sample-reconcile.db"
        conn = connect(path)
        init_schema(conn)
        _build_triage_store(conn)
        try:
            sampled = evaluate.run_eval(conn, REPO, "triage", sample=2)
            attribution = sampled["attribution"]
            selected = set(sampled["sample"]["ids"])
            staged_prs = {record["pr"] for record in attribution["stages"]}
            self.assertEqual(staged_prs, selected)
            not_replayed = attribution["not_replayed"]
            self.assertEqual(
                {record["pr"] for record in not_replayed},
                {21, 22, 23, 24} - selected,
            )
            self.assertTrue(
                all("not_replayed" in record["reason"] for record in not_replayed)
            )
            self.assertFalse(
                any(
                    record["stage"] == "ranked_out"
                    and record["pr"] not in selected
                    for record in attribution["stages"]
                )
            )
            self.assertEqual(
                attribution["sampling"],
                {
                    "sampled": True,
                    "replayed_cases": 2,
                    "not_replayed_instances": len(not_replayed),
                },
            )

            full = evaluate.run_eval(conn, REPO, "triage")
            self.assertEqual(full["attribution"]["not_replayed"], [])
            self.assertEqual(full["attribution"]["sampling"]["sampled"], False)
        finally:
            conn.close()

    def test_scoring_lock_blocks_unrelated_public_triage_callers(self) -> None:
        lock = derive._SCORING_LOCK
        self.assertIsInstance(lock, type(threading.RLock()))
        self.assertIs(evaluate._PAIRED_REPLAY_LOCK, lock)
        started = threading.Event()
        completed = threading.Event()
        errors: list[BaseException] = []

        def run_triage() -> None:
            conn = connect(self.sample_db)
            started.set()
            try:
                derive.triage(conn, REPO, limit=5)
            except BaseException as exc:
                errors.append(exc)
            finally:
                conn.close()
                completed.set()

        lock.acquire()
        worker = threading.Thread(target=run_triage, daemon=True)
        worker.start()
        self.assertTrue(started.wait(timeout=5), "worker did not start")
        self.assertFalse(completed.wait(timeout=0.25), "triage entered while scoring lock was held")
        lock.release()
        worker.join(timeout=30)
        self.assertFalse(worker.is_alive(), "triage worker exceeded 30 seconds")
        self.assertTrue(completed.is_set())
        self.assertFalse(errors, f"triage worker raised: {errors!r}")
        self.assertIs(evaluate._PAIRED_REPLAY_LOCK, lock)

    def test_brief_entries_acquire_scoring_lock(self) -> None:
        lock = derive._SCORING_LOCK
        started = threading.Event()
        completed = threading.Event()
        errors: list[BaseException] = []

        def quick_brief(*_args, **_kwargs):
            return {"brief": True}

        def run_brief() -> None:
            conn = connect(self.sample_db)
            started.set()
            try:
                derive.brief(conn, REPO, 11, budget_tokens=4000)
            except BaseException as exc:
                errors.append(exc)
            finally:
                conn.close()
                completed.set()

        with patch.object(derive, "_brief", side_effect=quick_brief):
            lock.acquire()
            worker = threading.Thread(target=run_brief, daemon=True)
            worker.start()
            try:
                self.assertTrue(started.wait(timeout=5), "brief worker did not start")
                self.assertFalse(
                    completed.wait(timeout=0.25),
                    "brief entered while the scoring lock was held",
                )
            finally:
                lock.release()
            worker.join(timeout=30)
        self.assertFalse(worker.is_alive(), "brief worker exceeded 30 seconds")
        self.assertTrue(completed.is_set())
        self.assertFalse(errors, f"brief worker raised: {errors!r}")

    def test_brief_many_entries_acquire_scoring_lock(self) -> None:
        lock = derive._SCORING_LOCK
        started = threading.Event()
        completed = threading.Event()
        errors: list[BaseException] = []

        def quick_brief(*_args, **_kwargs):
            return {"brief": True}

        def run_brief_many() -> None:
            conn = connect(self.sample_db)
            started.set()
            try:
                derive.brief_many(conn, REPO, [11], budget_tokens=4000)
            except BaseException as exc:
                errors.append(exc)
            finally:
                conn.close()
                completed.set()

        with patch.object(derive, "_brief", side_effect=quick_brief):
            lock.acquire()
            worker = threading.Thread(target=run_brief_many, daemon=True)
            worker.start()
            try:
                self.assertTrue(started.wait(timeout=5), "brief_many worker did not start")
                self.assertFalse(
                    completed.wait(timeout=0.25),
                    "brief_many entered while the scoring lock was held",
                )
            finally:
                lock.release()
            worker.join(timeout=30)
        self.assertFalse(worker.is_alive(), "brief_many worker exceeded 30 seconds")
        self.assertTrue(completed.is_set())
        self.assertFalse(errors, f"brief_many worker raised: {errors!r}")

    def test_visibility_reports_measured_and_post_control_denominators(self) -> None:
        path = Path(self._td.name) / "measured-denominator.db"
        conn = connect(path)
        init_schema(conn)
        _build_triage_store(conn, invalid_bundle_case=True)
        conn.execute(
            "UPDATE items SET created_at = NULL WHERE repo = ? AND number = 24",
            (REPO,),
        )
        conn.execute(
            "UPDATE items SET created_at = '2027-02-01T00:00:00Z'"
            " WHERE repo = ? AND number = 11",
            (REPO,),
        )
        conn.commit()
        try:
            payload = evaluate.run_eval(conn, REPO, "triage")
            visibility = payload["visibility"]
            self.assertGreater(
                visibility["store_truth_counts"]["triage"],
                payload["metrics"]["eligible_targets"],
            )
            self.assertNotEqual(
                visibility["per_mode_denominators"]["triage"],
                visibility["store_truth_counts"]["triage"],
                "fixture must distinguish measured and post-control triage counts",
            )
            self.assertEqual(
                visibility["denominator_status"]["triage"]["kind"], "measured"
            )
            self.assertTrue(
                visibility["denominator_status"]["triage"]["for_executed_mode"]
            )
            self.assertEqual(
                visibility["per_mode_denominators"]["triage"],
                payload["metrics"]["eligible_targets"],
            )
            self.assertEqual(visibility["per_mode_denominators"]["bundle"], 0)
            self.assertGreater(visibility["store_truth_counts"]["bundle"], 0)
            self.assertEqual(
                payload["disclosures"]["empty_denominators"]["bundle"],
                visibility["store_truth_counts"]["bundle"],
            )
            self.assertEqual(
                visibility["denominator_status"]["bundle"]["kind"],
                "post_control_estimate",
            )
            self.assertFalse(
                visibility["denominator_status"]["bundle"]["for_executed_mode"]
            )
            self.assertEqual(set(visibility["per_mode_denominators"]), set(evaluate.EVAL_MODES))
            self.assertTrue(
                all(isinstance(value, int) for value in visibility["per_mode_denominators"].values())
            )
            status = visibility["denominator_status"]
            self.assertEqual(set(status), set(evaluate.EVAL_MODES))
            self.assertEqual(status["triage"], {"kind": "measured", "for_executed_mode": True})
            for mode in set(evaluate.EVAL_MODES) - {"triage"}:
                self.assertEqual(
                    status[mode],
                    {"kind": "post_control_estimate", "for_executed_mode": False},
                )
        finally:
            conn.close()

    def test_localize_reconciliation_preserves_each_issue_replay(self) -> None:
        path = Path(self._td.name) / "localize-reconcile.db"
        conn = connect(path)
        init_schema(conn)
        _build_triage_store(conn)
        try:
            _insert_item(conn, 40, kind="pr", created_at=STAMP, merged_at="2027-01-08T00:00:00Z")
            _insert_item(conn, 41, created_at="2026-12-01T00:00:00Z")
            _insert_item(conn, 42, created_at="2026-12-02T00:00:00Z")
            for issue_number in (41, 42):
                _insert_close(conn, 40, issue_number)
            for path in ("p_A", "p_B", "p_C", "p_D"):
                conn.execute(
                    "INSERT INTO pr_files (repo, number, path, status)"
                    " VALUES (?, 40, ?, 'modified')",
                    (REPO, path),
                )
            conn.commit()
            result = {
                "per_fix_pr": [
                    {
                        "pr": 40,
                        "issue": 41,
                        "created_at": STAMP,
                        "ranked": ["p_A"],
                        "pool": [],
                    },
                    {
                        "pr": 40,
                        "issue": 42,
                        "created_at": STAMP,
                        "ranked": ["p_B"],
                        "pool": ["p_C"],
                    },
                ]
            }
            with patch.object(
                evaluate, "_anchorless", side_effect=lambda _c, _r, number, _cutoff: number == 42
            ):
                diagnostics = evaluate.replay_reconciliation(
                    conn, REPO, mode="localize", result=result
                )
            stages = {record["path"]: record["stage"] for record in diagnostics["attribution"]["stages"]}
            self.assertEqual(stages["p_A"], "hit")
            self.assertEqual(stages["p_B"], "hit")
            self.assertEqual(stages["p_C"], "ranked_out")
            self.assertEqual(stages["p_D"], "unassigned")
        finally:
            conn.close()

    def test_selection_timing_excludes_capture(self) -> None:
        conn = self._open_sample()
        try:
            cases = evaluate._fix_pr_cases(conn, REPO, 1)
            self.assertGreaterEqual(len(cases), 2, "fixture needs multiple valid fix-PR cases")
            sha, _labels = evaluate._snapshot_sha(conn, REPO)
            replay = evaluate._paired_route_replay(
                conn, REPO, load_weights(), cases, sha
            )
            selection = replay["selection_cost"]
            for route in ("reference", "optimized"):
                self.assertGreater(
                    selection["capture_seconds"][route], 0,
                    "fixture must perform non-trivial candidate capture",
                )
                self.assertAlmostEqual(
                    selection["selection_seconds"][route],
                    selection["operation_timings"][route]["_rank_candidates"],
                    places=10,
                    msg=f"{route} selection must equal in-triage ranker time",
                )
                self.assertGreater(
                    selection["ranker_total_seconds"][route],
                    selection["selection_seconds"][route],
                    "capture ranker calls must be separate from selection",
                )
                self.assertLess(
                    selection["selection_seconds"][route],
                    selection["ranker_total_seconds"][route],
                    f"{route} selection must exclude capture ranker work",
                )

        finally:
            conn.close()

    def test_selection_timing_excludes_capture(self) -> None:
        conn = self._open_sample()
        try:
            cases = evaluate._fix_pr_cases(conn, REPO, 1)
            self.assertGreaterEqual(len(cases), 2, "fixture needs multiple valid fix-PR cases")
            sha, _labels = evaluate._snapshot_sha(conn, REPO)
            replay = evaluate._paired_route_replay(
                conn, REPO, load_weights(), cases, sha
            )
            selection = replay["selection_cost"]
            for route in ("reference", "optimized"):
                self.assertGreater(selection["capture_seconds"][route], 0)
                self.assertAlmostEqual(
                    selection["selection_seconds"][route],
                    selection["operation_timings"][route]["_rank_candidates"],
                    places=10,
                    msg=f"{route} selection timing must equal only in-triage ranker time",
                )
                self.assertLess(
                    selection["selection_seconds"][route],
                    selection["triage_total_seconds"][route],
                )
        finally:
            conn.close()

    def test_item_file_mass_weight_key_staleness(self) -> None:
        path = Path(self._td.name) / "file-mass-weights.db"
        conn = connect(path)
        init_schema(conn)
        _insert_item(conn, 10, kind="pr", merged_at="2027-01-02T00:00:00Z")
        _insert_item(conn, 11, kind="pr", merged_at="2027-01-03T00:00:00Z")
        _insert_item(conn, 20, created_at=STAMP, state="open")
        conn.executemany(
            "INSERT INTO pr_files (repo, number, path, status)"
            " VALUES (?, ?, ?, 'modified')",
            [(REPO, 10, "src/hub.py"), (REPO, 11, "src/other.py")],
        )
        conn.execute(
            "INSERT INTO item_path_refs (repo, number, origin, path)"
            " VALUES (?, 20, 'body', 'src/hub.py')",
            (REPO,),
        )
        conn.commit()
        try:
            ctx = derive.build_context(conn, REPO, derive._Capabilities(conn))
            item = ctx["items"][20]
            w1 = {"hub_share": 0.4, "hub_floor": 0.25}
            w2 = {"hub_share": 0.6, "hub_floor": 0.25}
            self.assertEqual(ctx["hub_share_of_population"]["src/hub.py"], 0.5)

            warm_w1 = derive._item_file_mass(item, ctx, w1)
            same_context_w2 = derive._item_file_mass(item, ctx, w2)
            fresh_ctx = derive.build_context(conn, REPO, derive._Capabilities(conn))
            fresh_w2 = derive._item_file_mass(fresh_ctx["items"][20], fresh_ctx, w2)
            self.assertNotEqual(warm_w1, fresh_w2, "weight change must change expected mass")
            self.assertEqual(same_context_w2, fresh_w2)
            self.assertNotEqual(same_context_w2, warm_w1)
        finally:
            conn.close()

    def test_pair_replay_discloses_reverse_timing_and_cost_units(self) -> None:
        conn = self._open_sample()
        try:
            payload = evaluate.run_eval(conn, REPO, "triage", pair_replay=True)
            block = payload["pair_replay"]
            selection = block["selection_cost"]
            for route in ("reference", "optimized"):
                self.assertIn(route, selection["seconds"])
                self.assertGreater(selection["seconds"][route], 0)
                self.assertTrue(math.isfinite(selection["seconds"][route]))
                self.assertGreater(selection["selection_seconds"][route], 0)
                self.assertTrue(math.isfinite(selection["selection_seconds"][route]))
                self.assertGreater(selection["triage_total_seconds"][route], 0)
                self.assertTrue(math.isfinite(selection["triage_total_seconds"][route]))
                self.assertGreater(selection["reverse_seconds"][route], 0)
                self.assertTrue(math.isfinite(selection["reverse_seconds"][route]))
                self.assertGreaterEqual(selection["instrumentation_overhead_estimate"][route], 0)
                self.assertTrue(math.isfinite(selection["instrumentation_overhead_estimate"][route]))
            self.assertTrue(selection["instrumented"])
            self.assertFalse(selection["reverse_instrumented"])
            self.assertEqual(block["enrichment_cost"]["timed"], False)
            self.assertEqual(
                set(selection["triage_total_seconds"]), {"reference", "optimized"}
            )
            self.assertEqual(
                set(selection["instrumentation_overhead_estimate"]),
                {"reference", "optimized"},
            )
            self.assertEqual(
                selection["instrumentation_overhead_disclosure"],
                "difference between instrumented forward and uninstrumented reverse triage loops; estimate, not isolated measurement",
            )
            self.assertEqual(block["enrichment_cost"]["derived"], True)
            self.assertEqual(
                block["enrichment_cost"]["method"],
                "triage total minus measured selection (includes gates, stage-2 analog, vocab, serialization)",
            )
            self.assertEqual(
                set(block["enrichment_cost"]["seconds"]), {"reference", "optimized"}
            )
            self.assertTrue(
                all(math.isfinite(value) for value in block["enrichment_cost"]["seconds"].values())
            )
            self.assertEqual(
                set(selection["definitions"]),
                {"selection", "capture", "reverse", "enrichment"},
            )
            self.assertEqual(
                selection["definitions"]["selection"],
                "cumulative time inside the _rank_candidates wrapper",
            )
            replayed_cases = len(evaluate._fix_pr_cases(conn, REPO, 1))
            self.assertEqual(
                block["selection_cost"]["reverse_cases"],
                {"optimized": replayed_cases, "reference": replayed_cases},
            )
            self.assertTrue(block["operation_counts"])
            self.assertTrue(
                all(isinstance(value, int) for value in block["operation_counts"].values())
            )
        finally:
            conn.close()

    def test_paired_replays_serialize_global_instrumentation(self) -> None:
        lock = derive._SCORING_LOCK
        self.assertIsInstance(lock, type(threading.RLock()))
        self.assertIs(evaluate._PAIRED_REPLAY_LOCK, lock)
        self.assertTrue(lock.acquire(blocking=False))
        lock.release()

        outputs: list[dict | None] = [None, None]
        errors: list[BaseException] = []

        def replay(index: int) -> None:
            conn = connect(self.sample_db)
            try:
                cases = evaluate._fix_pr_cases(conn, REPO, 1)
                sha, _labels = evaluate._snapshot_sha(conn, REPO)
                outputs[index] = evaluate._paired_route_replay(
                    conn, REPO, load_weights(), cases, sha
                )
            except BaseException as exc:
                errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=replay, args=(index,), daemon=True) for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertFalse(any(thread.is_alive() for thread in threads), "paired replay thread exceeded 60 seconds")
        self.assertFalse(errors, f"paired replay raised: {errors!r}")
        self.assertIsNotNone(outputs[0])
        self.assertIsNotNone(outputs[1])
        for output in outputs:
            self.assertEqual(output["equivalence"], outputs[0]["equivalence"])
            self.assertEqual(output["operation_counts"], outputs[0]["operation_counts"])

    def test_default_pool_cap_disclosure_is_unbound(self) -> None:
        conn = self._open_sample()
        try:
            payload = evaluate.run_eval(conn, REPO, "triage")
            ceilings = payload["disclosures"]["candidate_ceilings"]
            self.assertEqual(ceilings["limit"], 1000)
            self.assertEqual(ceilings["limit"], evaluate._POOL_CAP)
            self.assertFalse(ceilings["bound"])
            self.assertEqual(ceilings["cases"], [])
        finally:
            conn.close()

    def test_reduced_pool_cap_binds_and_discloses_the_same_limit(self) -> None:
        conn = self._open_sample()
        try:
            with patch.object(evaluate, "_POOL_CAP", 2, create=True):
                payload = evaluate.run_eval(conn, REPO, "triage")
            ceilings = payload["disclosures"]["candidate_ceilings"]
            self.assertTrue(ceilings["bound"])
            self.assertTrue(ceilings["cases"])
            self.assertTrue(
                any(
                    entry["closed_issues"][0] not in entry["pool"]
                    and len(entry["pool"]) == 2
                    for entry in payload["per_fix_pr"]
                ),
                "fixture must have a truth target beyond the two-candidate cap",
            )
            self.assertTrue(
                all(len(entry["pool"]) <= 2 for entry in payload["per_fix_pr"])
            )
            self.assertTrue(
                any(entry["pr"] in ceilings["cases"] for entry in payload["per_fix_pr"])
            )
            self.assertEqual(ceilings["limit"], 2)
            self.assertEqual(payload["pool_cap"]["limit"], 2)
            self.assertEqual(payload["pool_cap"]["limit"], ceilings["limit"])
        finally:
            conn.close()

    def test_pool_cap_block_is_absent_when_default_does_not_bind(self) -> None:
        conn = self._open_sample()
        try:
            payload = evaluate.run_eval(conn, REPO, "triage")
            self.assertFalse(payload["disclosures"]["candidate_ceilings"]["bound"])
            self.assertNotIn("pool_cap", payload)
        finally:
            conn.close()

    def test_full_triage_partitions_every_truth_instance_once(self) -> None:
        conn = self._open_sample()
        try:
            payload = evaluate.run_eval(conn, REPO, "triage")
            truth = evaluate._truth_adapters(conn, REPO)["triage"]
            records = payload["attribution"]["stages"]
            instances = [record["instance"] for record in records]
            self.assertEqual(len(instances), len(truth))
            self.assertEqual(len(instances), len(set(instances)))
            self.assertEqual(
                set(instances), {f"{pr}:{issue_number}" for pr, issue_number in truth}
            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
