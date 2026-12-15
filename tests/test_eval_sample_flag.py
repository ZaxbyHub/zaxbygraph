"""AC5 — ``eval triage --sample N``: a deterministic, disclosed case sample.

RED at base, GREEN after the fix.

The defect (issue #157 AC1 / root cause RC4): the ``eval`` command's
argparse carries only ``mode`` and ``--config``, and ``_eval_triage``
replays the full production triage over EVERY merged fix-PR case. The
evaluation cost is therefore irreproducible: a reader cannot tell which
cases were replayed, and a full run over a large corpus is unbounded.

This file freezes the new surface (trace Assumption 1 and Assumption 4):

1. ``AC5-SAMPLE-FLAG-ABSENT`` — at base ``--sample`` is an UNRECOGNIZED
   argument (the absence signature). After the fix the flag exists and the
   run succeeds.
2. ``AC5-SAMPLE-SHAPE`` — the payload's ``data`` carries a ``sample``
   block with ``ids``, ``sample_size``, ``population``, ``cutoff`` and
   ``exclusions``.
3. ``AC5-SAMPLE-SIZE`` — with at least five eligible cases, exactly five
   ids are selected and the sample block says so.
4. ``AC5-SAMPLE-DETERMINISTIC`` — the same store sampled twice yields the
   identical id set.
5. ``AC5-SAMPLE-NOT-ORDER`` — the selection is NOT "the first five cases
   in list order" and NOT "the five smallest / five largest ids": the
   hash-rank property of Assumption 4.
6. ``AC5-SAMPLE-ORDER-INDEPENDENT`` — reordering the case input list
   (the evaluator's own case enumeration, reversed) leaves the selection
   unchanged.
7. ``AC5-SAMPLE-SHORT-POPULATION`` — with fewer than five eligible cases
   every eligible case is selected and the shortfall is disclosed.
8. ``AC5-SAMPLE-REPLAYS-FEWER`` — the sampled run replays only the
   sampled cases (the point of the flag: bounded evaluation cost).

probe: (base, worktree b5b8b13, PYTHONPATH bound to this checkout)
probe: PYTHONPATH="src;tests" python -m pytest tests/test_eval_sample_flag.py -q
probe: exit 1 - 6 failed. AC5-SAMPLE-FLAG-ABSENT: `eval triage
probe:   --sample 5` exited 2 with "unrecognized arguments: --sample
probe:   5" - the sample surface does not exist at base.
"""

from __future__ import annotations

import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fixtures import REPO, FakeGitHubSource, issue, pr_file, pull
from fixtures_eval import _insert_edge
from zaxbygraph import evaluate
import zaxbygraph
from zaxbygraph.cli import main
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo

#: Eligible fix-PR cases in the large store (>= the requested sample).
CASES = 8
#: Eligible fix-PR cases in the small store (< the requested sample).
FEW_CASES = 3
SAMPLE = 5


def _merged_pull(number: int, merged_at: str) -> dict:
    p = pull(number, merged=True)
    p["merged_at"] = merged_at
    return p


def _pin_synced_at(conn, repo: str = REPO, stamp: str = "2027-03-01T00:00:00Z") -> None:
    conn.execute(
        "UPDATE sync_state SET last_full_sync_at = ?, last_incr_sync_at = ?"
        " WHERE repo = ?",
        (stamp, stamp, repo),
    )
    conn.commit()


def _build_store(conn, cases: int) -> None:
    """``cases`` merged fix PRs, each closing one issue (the triage case
    geometry: one closed issue per merged fix PR)."""
    src = FakeGitHubSource()
    src.add_pr(
        issue(5, title="vocab", body="", kind="pr",
              created_at="2027-01-01T00:00:00Z"),
        _merged_pull(5, "2027-01-03T00:00:00Z"),
        files=[pr_file("src/one.py"), pr_file("src/two.py")],
    )
    for i in range(cases):
        src.add_issue(
            issue(
                11 + i,
                title=f"fault {i}",
                body="refs src/one.py:1:1",
                labels=[{"name": "bug", "color": "ff0000"}],
                created_at=f"2027-01-04T{i:02d}:00:00Z",
            )
        )
    for i in range(cases):
        src.add_pr(
            issue(
                21 + i,
                title=f"Fix fault {i}",
                body="",
                kind="pr",
                created_at=f"2027-01-06T{i:02d}:00:00Z",
            ),
            _merged_pull(21 + i, f"2027-01-07T{i:02d}:00:00Z"),
            files=[pr_file("src/one.py"), pr_file(f"src/patch{i}.py")],
        )
    sync_repo(conn, src, REPO)
    for i in range(cases):
        _insert_edge(conn, REPO, 21 + i, "closes", 11 + i, source="closing_ref")
    _pin_synced_at(conn)


def _as_ints(ids) -> list[int]:
    out = []
    for value in ids:
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            out.append(value)
            continue
        match = re.search(r"-?\d+", str(value))
        if match:
            out.append(int(match.group(0)))
    return sorted(out)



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

class EvalSampleFlagTest(unittest.TestCase):
    """AC5: a deterministic, disclosed case sample."""

    @classmethod
    def setUpClass(cls) -> None:
        _assert_tree_under_test()
        cls._td = tempfile.TemporaryDirectory()
        cls.big = str(Path(cls._td.name) / "big.db")
        conn = connect(Path(cls.big))
        init_schema(conn)
        _build_store(conn, CASES)
        conn.close()
        cls.small = str(Path(cls._td.name) / "small.db")
        conn = connect(Path(cls.small))
        init_schema(conn)
        _build_store(conn, FEW_CASES)
        conn.close()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._td.cleanup()

    def _run(self, db: str, extra: list[str]) -> tuple[int, dict, str]:
        out = io.StringIO()
        err = io.StringIO()
        argv = [
            "eval",
            "triage",
            *extra,
            "--db",
            db,
            "--repo",
            REPO,
            "--format",
            "json",
        ]
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main(argv)
            except SystemExit as exc:
                code = exc.code if exc.code is not None else 0
        text = out.getvalue()
        try:
            envelope = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError:
            envelope = {}
        return code, envelope, (text + "\n" + err.getvalue())

    def _sample(self, db: str, extra: list[str]) -> dict:
        code, envelope, raw = self._run(db, extra)
        self.assertEqual(
            code,
            0,
            f"AC5-SAMPLE-FLAG-ABSENT: `eval triage {' '.join(extra)}` exited"
            f" {code}; the sample surface must exist and succeed. Output:"
            f" {raw[-600:]}",
        )
        data = envelope.get("data") or {}
        self.assertIn(
            "sample",
            data,
            "AC5-SAMPLE-SHAPE: the payload data carries no `sample` block",
        )
        sample = data["sample"]
        for key in ("ids", "sample_size", "population", "cutoff", "exclusions"):
            self.assertIn(
                key,
                sample,
                f"AC5-SAMPLE-SHAPE: data.sample has no {key!r} key",
            )
        self.assertIsInstance(
            sample["ids"], list, "AC5-SAMPLE-SHAPE: data.sample.ids is not a list"
        )
        self.assertIsInstance(
            sample["exclusions"],
            list,
            "AC5-SAMPLE-SHAPE: data.sample.exclusions is not a list",
        )
        return data

    def test_unscoreable_sample_keeps_sample_diagnostics(self) -> None:
        original = evaluate.derive_triage

        def empty_pool(*args, **kwargs):
            result = dict(original(*args, **kwargs))
            result["rows"] = []
            result["gated"] = {"numbers": list(range(11, 11 + CASES))}
            return result

        with patch.object(evaluate, "derive_triage", empty_pool):
            code, envelope, _ = self._run(self.big, ["--sample", "1"])
        self.assertNotEqual(code, 0)
        details = envelope["error"]["details"]
        self.assertEqual(len(details["sample"]["ids"]), 1)
        self.assertEqual(details["sample"]["population"], CASES)
        self.assertTrue(details["attribution"]["sampling"]["sampled"])
        self.assertGreater(details["attribution"]["counts"]["gated"], 0)
        self.assertEqual(len(details["attribution"]["not_replayed"]), CASES - 1)

    def test_sample_flag_exists_and_reports_its_block(self) -> None:
        """The flag exists and the payload discloses the sample."""
        data = self._sample(self.big, ["--sample", str(SAMPLE)])
        sample = data["sample"]
        self.assertEqual(
            len(sample["ids"]),
            SAMPLE,
            f"AC5-SAMPLE-SIZE: {len(sample['ids'])} ids selected, expected"
            f" {SAMPLE}",
        )
        self.assertEqual(
            sample["sample_size"],
            len(sample["ids"]),
            "AC5-SAMPLE-SIZE: data.sample.sample_size must be the number of"
            " sampled ids",
        )
        self.assertEqual(
            sample["population"],
            CASES,
            "AC5-SAMPLE-SIZE: data.sample.population must be the number of"
            " eligible cases the sample was drawn from",
        )
        self.assertIsInstance(
            sample["cutoff"],
            (str, type(None)),
            "AC5-SAMPLE-SHAPE: data.sample.cutoff must be a string or null",
        )

    def test_sample_is_deterministic(self) -> None:
        """The same store sampled twice yields the same ids."""
        first = self._sample(self.big, ["--sample", str(SAMPLE)])
        second = self._sample(self.big, ["--sample", str(SAMPLE)])
        self.assertEqual(
            _as_ints(first["sample"]["ids"]),
            _as_ints(second["sample"]["ids"]),
            "AC5-SAMPLE-DETERMINISTIC: two identical runs selected different"
            " case ids",
        )

    def test_sample_is_not_first_n_or_sorted_n(self) -> None:
        """The selection is a hash rank, not the list order."""
        data = self._sample(self.big, ["--sample", str(SAMPLE)])
        selected = _as_ints(data["sample"]["ids"])
        population = list(range(21, 21 + CASES))
        self.assertNotEqual(
            selected,
            population[:SAMPLE],
            "AC5-SAMPLE-NOT-ORDER: the sample is the first N cases in list"
            " order — the selection must be a hash rank, not the order the"
            " cases happen to arrive in",
        )
        self.assertNotEqual(
            selected,
            sorted(population)[:SAMPLE],
            "AC5-SAMPLE-NOT-ORDER: the sample is the N smallest ids",
        )
        self.assertNotEqual(
            selected,
            sorted(population)[-SAMPLE:],
            "AC5-SAMPLE-NOT-ORDER: the sample is the N largest ids",
        )

    def test_sample_is_stable_across_case_order(self) -> None:
        """Reordering the case input list must not change the selection."""
        baseline = _as_ints(
            self._sample(self.big, ["--sample", str(SAMPLE)])["sample"]["ids"]
        )
        real = evaluate._fix_pr_cases

        def reversed_cases(conn, repo, threshold):
            return list(reversed(real(conn, repo, threshold)))

        with patch.object(evaluate, "_fix_pr_cases", reversed_cases):
            reordered = _as_ints(
                self._sample(self.big, ["--sample", str(SAMPLE)])["sample"]["ids"]
            )
        self.assertEqual(
            baseline,
            reordered,
            "AC5-SAMPLE-ORDER-INDEPENDENT: reversing the case input list"
            " changed the selection — the sample must be a hash rank over"
            " the case ids, not a position in the list",
        )

    def test_short_population_selects_all_and_discloses(self) -> None:
        """Fewer eligible cases than requested: take all, disclose it."""
        data = self._sample(self.small, ["--sample", str(SAMPLE)])
        sample = data["sample"]
        self.assertEqual(
            len(sample["ids"]),
            FEW_CASES,
            "AC5-SAMPLE-SHORT-POPULATION: every eligible case must be"
            " selected when the population is smaller than the sample",
        )
        self.assertEqual(
            sample["sample_size"],
            FEW_CASES,
            "AC5-SAMPLE-SHORT-POPULATION: data.sample.sample_size must be the"
            " number of sampled ids",
        )
        known = {"ids", "sample_size", "population", "cutoff", "exclusions"}
        text = json.dumps(sample, sort_keys=True)
        disclosed = bool(sample.get("exclusions")) or bool(set(sample) - known)
        shortfall = re.search(
            r"fewer|less|small|short|exhaust|insufficient|truncat|below|under",
            text,
            re.IGNORECASE,
        )
        self.assertTrue(
            disclosed or shortfall,
            "AC5-SAMPLE-SHORT-POPULATION: the shorter-than-requested sample"
            " is not disclosed anywhere in data.sample",
        )

    def test_sample_exact_hash_order_and_replay_ids(self) -> None:
        import hashlib

        data = self._sample(self.big, ["--sample", str(SAMPLE)])
        sample = data["sample"]
        seed = sample["cutoff"]
        expected = sorted(range(21, 21 + CASES),
                          key=lambda pr: (hashlib.sha256(f"{seed}|{pr}".encode()).hexdigest(), pr))[:SAMPLE]
        self.assertEqual(sample["ids"], expected)
        self.assertEqual({entry["pr"] for entry in data["per_fix_pr"]}, set(expected))

    def test_shortfall_has_explicit_reason(self) -> None:
        sample = self._sample(self.small, ["--sample", str(SAMPLE)])["sample"]
        self.assertEqual(sample["exclusions"], [
            {"pr": None, "reason": f"shortfall: requested {SAMPLE}, eligible population {FEW_CASES}"}
        ])

    def test_undated_case_keeps_its_timestamp_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "history.db")
            conn = connect(Path(db))
            try:
                init_schema(conn)
                _build_store(conn, 2)
                conn.execute(
                    "UPDATE items SET created_at = NULL WHERE repo = ? AND number = 21",
                    (REPO,),
                )
                conn.commit()
            finally:
                conn.close()
            data = self._sample(db, ["--sample", "1"])

        self.assertEqual(data["sample"]["ids"], [22])
        exclusions = {entry["pr"]: entry["reason"] for entry in data["sample"]["exclusions"]}
        self.assertIn(21, exclusions)
        self.assertEqual(data["attribution"]["not_replayed"], [
            {"instance": "21:11", "pr": 21, "issue": 11, "reason": exclusions[21]},
        ])

    def test_sample_replays_only_the_sampled_cases(self) -> None:
        """The sampled run must bound the replayed work."""
        data = self._sample(self.big, ["--sample", str(SAMPLE)])
        self.assertEqual(
            len(data["per_fix_pr"]),
            SAMPLE,
            "AC5-SAMPLE-REPLAYS-FEWER: the sampled run replayed"
            f" {len(data['per_fix_pr'])} cases, expected {SAMPLE}",
        )
        code, envelope, raw = self._run(self.big, [])
        self.assertEqual(
            code,
            0,
            f"AC5-SAMPLE-REPLAYS-FEWER: the unsampled run exited {code}."
            f" Output: {raw[-600:]}",
        )
        full = (envelope.get("data") or {}).get("per_fix_pr") or []
        self.assertEqual(
            len(full),
            CASES,
            "AC5-SAMPLE-REPLAYS-FEWER: the unsampled run must still replay"
            " every case",
        )


if __name__ == "__main__":
    unittest.main()
