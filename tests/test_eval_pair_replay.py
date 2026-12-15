"""AC8 — a paired reference-vs-optimized replay that fails on a changed result.

RED at base, GREEN after the fix.

The defect (issue #157 AC4 / root cause RC4): nothing in the evaluator
measures reference-vs-optimized scorer equivalence — there is no route
selector, no operation counters and no identity-diff reporting, so the
claim "the optimization changes nothing" cannot be checked by the tool
that ships it.

This file freezes the trace Assumption 3 shape:

* ``eval triage --pair-replay`` exists (same argparse surface as
  ``--sample``) and succeeds;
* ``data["pair_replay"]`` carries ``identity_diff``, ``operation_counts``,
  ``selection_cost``, ``enrichment_cost`` and ``equivalence``;
* on an unchanged result ``equivalence`` is true and ``identity_diff`` is
  empty;
* the pair is honest about its inputs: the corpus digest the replay ran
  on is the one the payload reports;
* an INJECTED mutation of the optimized-side scorer must be DETECTED:
  the replay reports ``equivalence: false`` (or exits non-zero / raises),
  so "equivalence: true" is a checked claim, not a decoration.

The mutation is applied with the repo's own idiom
(``tests/benchmark_term_mass.py``: ``patch.object`` on the derive module),
and the probe asserts the mutation actually LANDED (the patched seam was
called) before it accepts a detection.

probe: (base, worktree b5b8b13, PYTHONPATH bound to this checkout)
probe: PYTHONPATH="src;tests" python -m pytest tests/test_eval_pair_replay.py -q
probe: exit 1 - 3 failed. AC8-PAIR-REPLAY-FLAG: `eval triage
probe:   --pair-replay` exited 2 with "unrecognized arguments:
probe:   --pair-replay"; AC8-MUTATION-DETECTED: no injected mutation
probe:   of the optimized-side scorer was detected. The paired replay
probe:   surface does not exist at base.
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fixtures import REPO, FakeGitHubSource, issue, pr_file, pull
from fixtures_eval import _insert_edge
import zaxbygraph
from zaxbygraph import derive
from zaxbygraph.cli import main
from zaxbygraph.db import connect, init_schema
from zaxbygraph.sync import sync_repo

#: Merged fix PRs (each closing one issue) — the paired workload.
CASES = 4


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


def _build_store(conn) -> None:
    src = FakeGitHubSource()
    src.add_pr(
        issue(5, title="vocab", body="", kind="pr",
              created_at="2027-01-01T00:00:00Z"),
        _merged_pull(5, "2027-01-03T00:00:00Z"),
        files=[pr_file("src/one.py"), pr_file("src/two.py")],
    )
    for i in range(CASES):
        src.add_issue(
            issue(
                11 + i,
                title=f"fault {i}",
                body="refs src/one.py:1:1",
                labels=[{"name": "bug", "color": "ff0000"}],
                created_at=f"2027-01-04T{i:02d}:00:00Z",
            )
        )
    for i in range(CASES):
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
    for i in range(CASES):
        _insert_edge(conn, REPO, 21 + i, "closes", 11 + i, source="closing_ref")
    _pin_synced_at(conn)
    conn.commit()


def _drop_last_candidate(result):
    """Mutation: drop one candidate from a ranked candidate list."""
    if isinstance(result, list):
        return result[:-1]
    if isinstance(result, dict) and isinstance(result.get("candidates"), list):
        mutated = dict(result)
        mutated["candidates"] = mutated["candidates"][:-1]
        return mutated
    return result


def _perturb_components(components):
    """Mutation: flip a tie-break by perturbing one component's score."""
    if not isinstance(components, dict) or "title" not in components:
        return components
    mutated = dict(components)
    title = dict(mutated["title"])
    title["score"] = round(float(title.get("score", 0.0)) + 0.5, 6)
    mutated["title"] = title
    return mutated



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

class EvalPairReplayTest(unittest.TestCase):
    """AC8: the paired replay reports equivalence and detects a change."""

    @classmethod
    def setUpClass(cls) -> None:
        _assert_tree_under_test()
        cls._td = tempfile.TemporaryDirectory()
        cls.db = str(Path(cls._td.name) / "pair.db")
        conn = connect(Path(cls.db))
        init_schema(conn)
        _build_store(conn)
        conn.close()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._td.cleanup()

    def _run(self, extra: list[str]) -> tuple[int, dict, str]:
        out = io.StringIO()
        err = io.StringIO()
        argv = [
            "eval",
            "triage",
            *extra,
            "--db",
            self.db,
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
        return code, envelope, text + "\n" + err.getvalue()

    def _pair_replay(self) -> dict:
        code, envelope, raw = self._run(["--pair-replay"])
        self.assertEqual(
            code,
            0,
            "AC8-PAIR-REPLAY-FLAG: `eval triage --pair-replay` exited"
            f" {code}; the paired replay surface must exist and succeed."
            f" Output: {raw[-600:]}",
        )
        data = envelope.get("data") or {}
        self.assertIn(
            "pair_replay",
            data,
            "AC8-PAIR-REPLAY-BLOCK: the payload data carries no `pair_replay`"
            " block",
        )
        block = data["pair_replay"]
        self.assertIsInstance(block, dict, "AC8-PAIR-REPLAY-BLOCK")
        for key in (
            "identity_diff",
            "operation_counts",
            "selection_cost",
            "enrichment_cost",
            "equivalence",
        ):
            self.assertIn(
                key,
                block,
                f"AC8-PAIR-REPLAY-BLOCK: data.pair_replay has no {key!r} key",
            )
        return block

    def test_pair_replay_reports_equivalence(self) -> None:
        """An unchanged result must be reported as equivalent."""
        block = self._pair_replay()
        self.assertTrue(
            block["equivalence"],
            "AC8-EQUIVALENCE: the paired replay does not report equivalence"
            " on an unchanged result",
        )
        self.assertFalse(
            block["identity_diff"],
            "AC8-IDENTITY-DIFF: the paired replay reports an identity diff on"
            " an unchanged result",
        )
        counts = block["operation_counts"]
        self.assertIsInstance(counts, dict, "AC8-OPERATION-COUNTS: not a mapping")
        self.assertTrue(
            counts,
            "AC8-OPERATION-COUNTS: the paired replay reports no operation"
            " counts",
        )
        for key, value in counts.items():
            self.assertIsInstance(
                value, int, f"AC8-OPERATION-COUNTS: {key!r} is not a count"
            )
        for key in ("selection_cost", "enrichment_cost"):
            self.assertIsNotNone(
                block[key],
                f"AC8-COSTS: data.pair_replay.{key} is None — the paired"
                " replay must report what each route cost",
            )

    def test_pair_replay_runs_on_the_reported_digest(self) -> None:
        """The replay must be paired on the corpus the payload reports."""
        code, envelope, raw = self._run(["--pair-replay"])
        self.assertEqual(code, 0, f"AC8-PAIR-REPLAY-FLAG: exited {code}")
        data = envelope.get("data") or {}
        digest = data.get("corpus_sha256")
        self.assertTrue(digest, "AC8-PAIR-REPLAY-BLOCK: no corpus digest")
        block = data.get("pair_replay") or {}
        self.assertIn(
            digest,
            json.dumps(block, sort_keys=True),
            "AC8-PAIR-REPLAY-DIGEST: the paired replay does not report the"
            " corpus digest it ran on",
        )
        self.assertTrue(
            envelope.get("version"),
            "AC8-PAIR-REPLAY-DIGEST: the envelope carries no version — the"
            " pair must be versioned",
        )

    def test_uninstrumented_reverse_drift_refuses(self) -> None:
        import inspect

        original = derive.triage

        def drift(*args, **kwargs):
            result = original(*args, **kwargs)
            caller = inspect.currentframe().f_back
            if (kwargs.get("route") == "optimized" and
                    "reverse_started" in caller.f_locals):
                result = dict(result)
                result["rows"] = list(result.get("rows", [])) + [{"injected": True}]
            return result

        with patch.object(derive, "triage", drift):
            code, envelope, _ = self._run(["--pair-replay"])
        self.assertEqual(code, 2)
        self.assertEqual(envelope["error"]["code"], "pair_replay_divergence")
        block = envelope["error"]["details"]["pair_replay"]
        self.assertFalse(block["reverse_equivalence"])
        self.assertTrue(block["reverse_identity_diff"])

    def test_pair_replay_digest_tracks_effective_triage_config(self) -> None:
        baseline = self._pair_replay()["config_digest"]
        original = derive.load_triage_config

        def altered(*args, **kwargs):
            cfg = dict(original(*args, **kwargs))
            cfg["top_k"] += 1
            return cfg

        with patch.object(derive, "load_triage_config", altered):
            changed = self._pair_replay()["config_digest"]
        self.assertNotEqual(baseline["triage"], changed["triage"])

    def test_pair_replay_detects_an_injected_mutation(self) -> None:
        """A perturbed optimized-side scorer must break the equivalence."""
        seams = (
            ("_rank_candidates", _drop_last_candidate),
            ("similar", _drop_last_candidate),
            ("pair_components", _perturb_components),
        )
        detections = []
        for name, mutate in seams:
            seam = getattr(derive, name, None)
            if seam is None:
                continue
            calls: list[int] = []

            def wrapper(*args, _seam=seam, _mutate=mutate, **kwargs):
                calls.append(1)
                return _mutate(_seam(*args, **kwargs))

            with patch.object(derive, name, wrapper):
                code, envelope, raw = self._run(["--pair-replay"])
            if not calls:
                continue  # this seam is not on the replayed route
            error = envelope.get("error") or {}
            block = (error.get("details") or {}).get("pair_replay") or {}
            equivalence = block.get("equivalence")
            identity_diff = block.get("identity_diff")
            if identity_diff and equivalence is not False:
                self.fail(
                    "AC8-EQUIVALENCE-LIE: the paired replay reported an"
                    f" identity diff ({json.dumps(identity_diff)[:300]}) but"
                    " still claimed equivalence — the equivalence verdict is"
                    " not computed from the comparison",
                )
            detected = (code != 0 and error.get("code") == "pair_replay_divergence"
                        and equivalence is False and bool(identity_diff))
            detections.append((name, detected, code, equivalence))
            if detected:
                break
        self.assertTrue(
            any(detected for _name, detected, _code, _eq in detections),
            "AC8-MUTATION-DETECTED: no injected mutation of the optimized-side"
            " scorer was detected by the paired replay — the equivalence"
            " claim is unchecked. Probes: "
            + json.dumps(
                [
                    {"seam": n, "detected": d, "exit": c, "equivalence": e}
                    for n, d, c, e in detections
                ]
            ),
        )


    def test_candidate_rows_are_released_before_the_next_case(self) -> None:
        import weakref

        from zaxbygraph import evaluate

        class CandidateRows(list):
            pass

        rank = derive._rank_candidates_reference
        prepare = evaluate.prepare_snapshot
        current_case = first_case = None
        references = []
        prior_rows_released = None

        def track_case(*args, **kwargs):
            nonlocal current_case, prior_rows_released
            current_case = kwargs.get("exclude_pr")
            if (
                first_case is not None and current_case is not None
                and current_case != first_case and prior_rows_released is None
            ):
                prior_rows_released = all(ref() is None for ref in references)
            return prepare(*args, **kwargs)

        def track_candidates(*args, **kwargs):
            nonlocal first_case
            rows = CandidateRows(rank(*args, **kwargs))
            if first_case is None:
                first_case = current_case
            if current_case == first_case:
                references.append(weakref.ref(rows))
            return rows

        with (
            patch.object(evaluate, "prepare_snapshot", track_case),
            patch.object(derive, "_rank_candidates_reference", track_candidates),
        ):
            self._pair_replay()
        self.assertTrue(references, "the reference ranker must have run")
        self.assertIs(prior_rows_released, True, "prior-case rankings survived into another case")


if __name__ == "__main__":
    unittest.main()
