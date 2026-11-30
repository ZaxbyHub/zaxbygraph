"""Acceptance checks for the #99 tracking-gate COMPLETENESS defect — the
ALL-CHECKED rule of the body task-list branch (plan revision after the
plan-critic's round-1 finding 6).

Contract (issue #99, revised plan):

* TGU-1 — an UNCHECKED checkbox line that carries NO resolvable reference
  is still evidence of INCOMPLETE work: the container stays RANKABLE — no
  ``tracking`` gate, ``ranked`` true, no ``closeable_trackers`` entry.
* TGU-2 — a CHECKED checkbox line citing a FOREIGN repo (``other/repo#5``)
  or an UNSTORED issue (``#999``) puts NOTHING into the task-list child
  set: the container stays RANKABLE (no gate, no tracker entry). Both
  references are pinned ALONE as well as together, so a localization
  mutant (a raw scan that drops the repo prefix onto the local lookalike
  item 5) and a fail-open mutant (an unknown child state satisfying the
  completeness branch) are both observable.
* TGU-3 — an UNCHECKED line citing ONLY a foreign reference still blocks
  completeness: the LINE is the evidence of incompleteness, not the
  reference it carries.
* TGU-4 — the bundle pool keeps an issue whose task list still carries an
  unchecked bullet over closed children RANKABLE: it is a pool member, not
  dropped as ``gated``.

Defect at base (717088f): ``src/zaxbygraph/derive.py`` scans the body for
checkbox lines and collects EVERY issue reference on such a line into the
task-list child set, then decides completeness from the referenced
children's closed state alone — the box MARK is never consulted. Two
consequences, both pinned here:

1. A list that is NOT all checked is still reported as a COMPLETED task
   list whenever its referenced children happen to be closed, so real
   unfinished work is gated ``tracking``, reported closeable and dropped
   from the ranking and from the bundle pool.
2. An unchecked line that carries NO resolvable reference is invisible to
   the reference-set predicate (it contributes nothing to the child set),
   so it can never block completeness — the completeness decision is made
   over a set the incomplete line never reaches.

The other three gate branches (sub-issue columns, ``child_of`` children,
configured ``tracking_labels``) are NOT exercised by these checks and must
stay untouched by the fix. A PROSE citation appears only inside the TGU-2
legs, where it is the reference that makes the body scannable at all; it
must stay out of the child set, which those legs also pin (the TF-1
negative case itself is pinned by tests/test_tracking_gate.py).

Hermetic: FakeGitHubSource through the real sync path; no network, no
credentials, no live GitHub. Sync freshness stamps are pinned so the
triage stage-2 arithmetic never depends on the wall clock, and the tests
run in an empty temp CWD so an operator's repo-root ``.zaxbygraph.toml``
(``[triage] tracking_labels``) can never reweight a gate assertion.
unittest style (also collectable by pytest).
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

import zaxbygraph

# Hermeticity guard (tests/test_dead_stderr_exit.py:49 pattern): the
# imported package MUST be this worktree's src, never an installed copy
# (an editable install resolves the main checkout's src otherwise).
_WORKTREE = Path(__file__).resolve().parents[1]
if not Path(zaxbygraph.__file__).resolve().is_relative_to(_WORKTREE / "src"):
    raise AssertionError(
        f"TGU-ENV: zaxbygraph resolved to {zaxbygraph.__file__}, not this"
        f" worktree's src ({_WORKTREE / 'src'}); set"
        f" PYTHONPATH=<worktree>/src{os.pathsep}<worktree>/tests"
    )

from fixtures import REPO, FakeGitHubSource, issue  # noqa: E402
from zaxbygraph import derive  # noqa: E402
from zaxbygraph.db import connect, init_schema  # noqa: E402
from zaxbygraph.sync import sync_repo  # noqa: E402

# Fixture numbers are disjoint from every number used by
# tests/test_tracking_gate.py (600/601/700-702/710/711/719/720/721/730-732/
# 740/741/800/801) and from the sibling file
# tests/test_tracking_gate_unchecked.py (810-822). Each test owns its own
# temp store, so the numbers never meet across tests.
_UNCHECKED_LINE_ISSUE, _UNCHECKED_LINE_CHILD = 830, 831
_FOREIGN_REF_ISSUE = 832
_UNCHECKED_FOREIGN_ISSUE, _UNCHECKED_FOREIGN_CHILD = 833, 834
_BUNDLE_ISSUE, _BUNDLE_CHILD_A, _BUNDLE_CHILD_B = 835, 836, 837
_FOREIGN_ONLY_ISSUE = 838
_UNKNOWN_ONLY_ISSUE = 839
# Non-vacuity CONTROLS: an ALL-CHECKED task list over a CLOSED child must
# still gate 'tracking' in every fixture below. Each check's real
# assertions are negative ("must NOT gate"), so without a control in the
# SAME store a fix that simply disabled the gate would pass them all.
_CONTROL_ISSUE = 840
_CONTROL_ISSUE_2 = 841
_CONTROL_ISSUE_3 = 842
# The FOREIGN reference's local lookalike: a STORED, CLOSED issue numbered
# 5. If the scanner ever localized `other/repo#5` onto local item 5 (a
# repo-prefix-stripping mutant), this closed child would complete a task
# list and gate the citing issue — so the foreign reference is a live trap,
# not a decorative string. #999 is deliberately NEVER stored (an unknown
# reference).
_FOREIGN_LOOKALIKE = 5
_UNKNOWN_REF = 999


def _pin_synced_at(
    conn, repo: str = REPO, stamp: str = "2027-03-01T00:00:00Z"
) -> None:
    """Freeze the store's freshness stamps so triage stage-2 arithmetic
    (and therefore the gates/ranking) is deterministic."""
    conn.execute(
        "UPDATE sync_state SET last_full_sync_at = ?, last_incr_sync_at = ?"
        " WHERE repo = ?",
        (stamp, stamp, repo),
    )
    conn.commit()


def _tracker_numbers(entry) -> list[int]:
    """``closeable_trackers`` entries may be numbers or ``{number, ...}``
    dicts (tests/test_tracking_gate.py helper)."""
    if entry is None:
        return []
    return [
        int(e) if not isinstance(e, dict) else int(e["number"])
        for e in entry
    ]


def _closed_child(number: int, title: str) -> dict:
    return issue(
        number, title=title, body="child work", state="closed",
        created_at="2027-06-01T00:00:00Z",
    )


class _TrackingGateTestCase(unittest.TestCase):
    """One fresh temp store per test; one connection per test; an empty
    temp CWD for the whole test (the tests/test_tracking_gate.py
    _StoreTestCase hermetic-CWD pattern)."""

    def setUp(self) -> None:
        self._prior_cwd = os.getcwd()
        self._hermetic_cwd = tempfile.TemporaryDirectory(
            prefix="zaxbygraph-hermetic-"
        )
        os.chdir(self._hermetic_cwd.name)
        self._store = tempfile.TemporaryDirectory(prefix="zaxbygraph-store-")
        self.conn = connect(Path(self._store.name) / "store.db")
        init_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        os.chdir(self._prior_cwd)
        self._hermetic_cwd.cleanup()
        self._store.cleanup()

    def _sync(self, records) -> None:
        src = FakeGitHubSource()
        for rec in records:
            src.add_issue(rec)
        sync_repo(self.conn, src, REPO)
        _pin_synced_at(self.conn)

    def _triage(self):
        return derive.triage(self.conn, REPO, include_gated=True)

    def _row(self, out, number: int) -> dict:
        rows = {r["number"]: r for r in out["rows"]}
        self.assertIn(
            number, rows,
            f"{self._testMethodName}/TGU-ROW: issue {number} is missing"
            f" from the triage rows; got {sorted(rows)!r}",
        )
        return rows[number]

    def _body_mention_targets(self, src_number: int) -> set[int]:
        """The stored body-origin mention targets of one item — the set the
        task-list scanner intersects its raw reference scan with, so the
        only way a reference can enter the child set."""
        return {
            int(row["dst_id"])
            for row in self.conn.execute(
                "SELECT dst_id FROM edges WHERE repo = ? AND rel = 'mentions'"
                " AND src_type = 'item' AND dst_type = 'item'"
                " AND src_id = ? AND evidence LIKE 'body@%'",
                (REPO, src_number),
            )
        }


class TrackingGateUncheckedLineTests(_TrackingGateTestCase):
    """TGU-1 / TGU-3 — an unchecked checkbox LINE blocks completeness even
    when it carries no resolvable reference."""

    def test_unchecked_unreferenced_line_blocks_completeness(self) -> None:
        """TGU-1: WHEN an open issue's body is a task list whose last line
        is an UNCHECKED checkbox with NO reference, THEN THE SYSTEM SHALL
        treat the list as INCOMPLETE — the issue keeps no ``tracking``
        gate, stays ``ranked``, and is not reported as a closeable
        tracker.

        At base (717088f) the scanner collects the references of every
        checkbox line regardless of the mark and decides completeness from
        the referenced children's closed state alone, so the unchecked
        line is invisible and the issue is gated ``tracking``."""
        self._sync([
            issue(
                _UNCHECKED_LINE_ISSUE,
                title="Epic: one bullet still unchecked",
                body="- [x] #831\n- [ ] document rollout",
                created_at="2027-06-01T00:00:00Z",
            ),
            _closed_child(_UNCHECKED_LINE_CHILD, "closed child 831"),
            # Non-vacuity control: an ALL-CHECKED list over the SAME closed
            # child. It must still gate 'tracking' — otherwise "the
            # unchecked line does not gate" above would only prove the
            # gate is off.
            issue(
                _CONTROL_ISSUE,
                title="Control: task list all checked",
                body="- [x] #831",
                created_at="2027-06-01T00:00:00Z",
            ),
        ])

        out = self._triage()
        row = self._row(out, _UNCHECKED_LINE_ISSUE)

        self.assertNotIn(
            "tracking", row["gates"],
            "test_unchecked_unreferenced_line_blocks_completeness/TGU-1a:"
            " an UNCHECKED checkbox line with no reference is evidence of"
            " INCOMPLETE work; the container must not gate 'tracking'; got"
            f" gates={row['gates']!r}",
        )
        self.assertIs(
            row["ranked"], True,
            "test_unchecked_unreferenced_line_blocks_completeness/TGU-1b:"
            " an issue whose task list still carries an unchecked line"
            " stays rankable; got"
            f" ranked={row['ranked']!r} with gates {row['gates']!r}",
        )
        trackers = _tracker_numbers(out.get("closeable_trackers"))
        self.assertNotIn(
            _UNCHECKED_LINE_ISSUE, trackers,
            "test_unchecked_unreferenced_line_blocks_completeness/TGU-1c:"
            " an unchecked line makes the task list incomplete, so the"
            " container must not be reported as a closeable tracker; got"
            f" closeable_trackers={trackers!r}",
        )

        # --- non-vacuity control: the gate still fires where it must ---
        control = self._row(out, _CONTROL_ISSUE)
        self.assertIn(
            "tracking", control["gates"],
            "test_unchecked_unreferenced_line_blocks_completeness/TGU-1d:"
            " an ALL-CHECKED task list over a closed child must still gate"
            " 'tracking' — the control proves the assertion above is not"
            " merely observing a disabled gate; got"
            f" gates={control['gates']!r}",
        )
        self.assertIs(
            control["ranked"], False,
            "test_unchecked_unreferenced_line_blocks_completeness/TGU-1e:"
            " the all-checked control is closeable, not rankable; got"
            f" ranked={control['ranked']!r} with gates {control['gates']!r}",
        )
        self.assertIn(
            _CONTROL_ISSUE, trackers,
            "test_unchecked_unreferenced_line_blocks_completeness/TGU-1f:"
            " the all-checked control is reported under closeable_trackers;"
            f" got closeable_trackers={trackers!r}",
        )


class TrackingGateForeignReferenceTests(_TrackingGateTestCase):
    """TGU-2 / TGU-3 — foreign and unknown references stay out of the child
    set, and an unchecked FOREIGN line still blocks completeness."""

    def test_foreign_and_unknown_references_stay_outside_the_child_set(self) -> None:
        """TGU-2: WHEN a CHECKED checkbox line cites a FOREIGN repo
        (``other/repo#5``) or an UNSTORED issue (``#999``), THEN THE
        SYSTEM SHALL keep both references OUTSIDE the task-list child set
        — the citing issue keeps no ``tracking`` gate, stays ``ranked``,
        and is not reported as a closeable tracker.

        TGU-3: WHEN a task list also carries an UNCHECKED line whose only
        reference is FOREIGN (``other/repo#5``), THEN THE SYSTEM SHALL
        still treat the list as INCOMPLETE (the LINE is the evidence) —
        the citing issue keeps no ``tracking`` gate, stays ``ranked``, and
        is not reported as a closeable tracker.

        At base (717088f) the TGU-3 leg fails: the unchecked line's
        foreign reference is dropped by the extractor, the remaining
        checked reference is closed, and the container is gated
        ``tracking``."""
        self._sync([
            # TGU-2 leg 1: two CHECKED lines whose references are foreign
            # (`other/repo#5`) and unknown (`#999`, never stored).
            issue(
                _FOREIGN_REF_ISSUE,
                title="Checked lines with foreign and unknown references",
                body="- [x] other/repo#5\n- [x] #999",
                created_at="2027-06-01T00:00:00Z",
            ),
            # TGU-2 leg 2: the FOREIGN reference ALONE on its checkbox
            # line. Kept separate from leg 1 on purpose: a localization
            # mutant (a raw body scan that drops the repo prefix) would
            # put local item 5 into this child set, and local item 5 is
            # STORED and CLOSED — so this leg alone makes the foreign
            # reference a live trap. In leg 1 the unknown reference fails
            # the completeness test closed and would mask that mutant.
            # The trailing PROSE citation of #834 gives the body a body@
            # mention edge, so the body IS scanned for task-list lines at
            # all: a body whose only reference is foreign carries no
            # mention edge and would never be scanned, which would hide
            # the localization mutant instead of exposing it. The prose
            # citation itself must stay out of the child set (TF-1's
            # negative case).
            issue(
                _FOREIGN_ONLY_ISSUE,
                title="Checked line with a foreign reference only",
                body="- [x] other/repo#5\nsee also #834",
                created_at="2027-06-01T00:00:00Z",
            ),
            # TGU-2 leg 3: the UNKNOWN reference ALONE on its checkbox
            # line — the other half of the child-set membership claim (an
            # unstored number is not a child, and its unknown state must
            # never satisfy the completeness branch). The prose citation
            # makes the body scannable, as in leg 2.
            issue(
                _UNKNOWN_ONLY_ISSUE,
                title="Checked line with an unknown reference only",
                body="- [x] #999\nsee also #834",
                created_at="2027-06-01T00:00:00Z",
            ),
            _closed_child(_FOREIGN_LOOKALIKE, "local lookalike 5"),
            # TGU-3 leg: one CHECKED line with a resolvable CLOSED child
            # plus one UNCHECKED line whose only reference is foreign.
            issue(
                _UNCHECKED_FOREIGN_ISSUE,
                title="Checked closed child plus unchecked foreign line",
                body="- [x] #834\n- [ ] other/repo#5",
                created_at="2027-06-01T00:00:00Z",
            ),
            _closed_child(_UNCHECKED_FOREIGN_CHILD, "closed child 834"),
            # Non-vacuity control: an ALL-CHECKED list over the SAME closed
            # child — it must still gate 'tracking', so the "no gate"
            # assertions below are not observing a disabled gate. The
            # UPPERCASE mark '- [X]' is checked too: a fix that read only
            # the lowercase mark would flag this control as unchecked and
            # lose the gate.
            issue(
                _CONTROL_ISSUE_2,
                title="Control: task list all checked",
                body="- [X] #834",
                created_at="2027-06-01T00:00:00Z",
            ),
        ])

        out = self._triage()

        # --- fixture sanity: the unknown reference really is unstored ---
        stored = {
            int(row["number"])
            for row in self.conn.execute(
                "SELECT number FROM items WHERE repo = ?", (REPO,)
            )
        }
        self.assertNotIn(
            _UNKNOWN_REF, stored,
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-2a: #999 must NOT be stored — it is the UNKNOWN reference"
            f" this check relies on; stored={sorted(stored)!r}",
        )
        self.assertIn(
            _FOREIGN_LOOKALIKE, stored,
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-2b: local item 5 must be STORED and closed — it is the"
            " lookalike that makes the foreign reference `other/repo#5` a"
            " live trap rather than a decorative string; stored="
            f"{sorted(stored)!r}",
        )

        # --- TGU-2: foreign / unknown references stay out of the set ----
        foreign = self._row(out, _FOREIGN_REF_ISSUE)
        targets = self._body_mention_targets(_FOREIGN_REF_ISSUE)
        foreign_only_targets = self._body_mention_targets(_FOREIGN_ONLY_ISSUE)
        self.assertNotIn(
            _FOREIGN_LOOKALIKE, targets | foreign_only_targets,
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-2c: `other/repo#5` is a FOREIGN reference — it must never"
            " attach to local item 5, so it can never enter the task-list"
            " child set; body@ mention targets of 832="
            f"{sorted(targets)!r} and of 838={sorted(foreign_only_targets)!r}",
        )
        self.assertNotIn(
            "tracking", foreign["gates"],
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-2d: a task list whose only references are foreign"
            " (`other/repo#5`) or unknown (`#999`) has an EMPTY child set,"
            " so it must not gate 'tracking'; got"
            f" gates={foreign['gates']!r}",
        )
        self.assertIs(
            foreign["ranked"], True,
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-2e: an issue whose checked task list references only"
            " foreign/unknown items stays rankable; got"
            f" ranked={foreign['ranked']!r} with gates {foreign['gates']!r}",
        )
        foreign_trackers = _tracker_numbers(out.get("closeable_trackers"))
        self.assertNotIn(
            _FOREIGN_REF_ISSUE, foreign_trackers,
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-2f: foreign/unknown references are not children, so the"
            " citing issue must not be reported as a closeable tracker; got"
            f" closeable_trackers={foreign_trackers!r}",
        )

        # --- TGU-2 leg 2: the FOREIGN reference alone -------------------
        # Local item 5 is stored and CLOSED, so a localization mutant (a
        # raw scan that drops the repo prefix) would complete this task
        # list and gate the issue: this leg is what makes the foreign
        # reference observable.
        foreign_only = self._row(out, _FOREIGN_ONLY_ISSUE)
        self.assertNotIn(
            "tracking", foreign_only["gates"],
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-2g: `other/repo#5` must not attach to local item 5, so a"
            " task list whose only reference is foreign has an EMPTY child"
            " set and must not gate 'tracking'; got"
            f" gates={foreign_only['gates']!r}",
        )
        self.assertIs(
            foreign_only["ranked"], True,
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-2h: an issue whose checked task list references only a"
            " foreign item stays rankable; got"
            f" ranked={foreign_only['ranked']!r} with gates"
            f" {foreign_only['gates']!r}",
        )
        foreign_only_trackers = _tracker_numbers(out.get("closeable_trackers"))
        self.assertNotIn(
            _FOREIGN_ONLY_ISSUE, foreign_only_trackers,
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-2i: a foreign reference is not a child, so the citing issue"
            " must not be reported as a closeable tracker; got"
            f" closeable_trackers={foreign_only_trackers!r}",
        )

        # --- TGU-2 leg 3: the UNKNOWN reference alone -------------------
        unknown_only = self._row(out, _UNKNOWN_ONLY_ISSUE)
        self.assertNotIn(
            "tracking", unknown_only["gates"],
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-2j: an UNSTORED reference (`#999`) is not a child, and its"
            " unknown state must never satisfy the completeness branch, so"
            " the issue must not gate 'tracking'; got"
            f" gates={unknown_only['gates']!r}",
        )
        self.assertIs(
            unknown_only["ranked"], True,
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-2k: an issue whose checked task list references only an"
            " unstored item stays rankable; got"
            f" ranked={unknown_only['ranked']!r} with gates"
            f" {unknown_only['gates']!r}",
        )
        unknown_only_trackers = _tracker_numbers(out.get("closeable_trackers"))
        self.assertNotIn(
            _UNKNOWN_ONLY_ISSUE, unknown_only_trackers,
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-2l: an unstored reference is not a child, so the citing"
            " issue must not be reported as a closeable tracker; got"
            f" closeable_trackers={unknown_only_trackers!r}",
        )

        # --- TGU-3: an unchecked FOREIGN line still blocks completeness -
        unchecked = self._row(out, _UNCHECKED_FOREIGN_ISSUE)
        self.assertNotIn(
            "tracking", unchecked["gates"],
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-3a: an UNCHECKED line blocks completeness even when its"
            " only reference is foreign — the LINE is the evidence of"
            " incompleteness; got"
            f" gates={unchecked['gates']!r}",
        )
        self.assertIs(
            unchecked["ranked"], True,
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-3b: an issue whose task list carries an unchecked line"
            " stays rankable; got"
            f" ranked={unchecked['ranked']!r} with gates {unchecked['gates']!r}",
        )
        unchecked_trackers = _tracker_numbers(out.get("closeable_trackers"))
        self.assertNotIn(
            _UNCHECKED_FOREIGN_ISSUE, unchecked_trackers,
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-3c: an unchecked line makes the task list incomplete, so"
            " the container must not be reported as a closeable tracker;"
            f" got closeable_trackers={unchecked_trackers!r}",
        )

        # --- non-vacuity control: the gate still fires where it must ---
        control = self._row(out, _CONTROL_ISSUE_2)
        self.assertIn(
            "tracking", control["gates"],
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-3d: an ALL-CHECKED task list over a closed child must still"
            " gate 'tracking' — the control proves the 'no gate' assertions"
            " above are not observing a disabled gate; got"
            f" gates={control['gates']!r}",
        )
        self.assertIn(
            _CONTROL_ISSUE_2, _tracker_numbers(out.get("closeable_trackers")),
            "test_foreign_and_unknown_references_stay_outside_the_child_set/"
            "TGU-3e: the all-checked control is reported under"
            " closeable_trackers; got"
            f" closeable_trackers={_tracker_numbers(out.get('closeable_trackers'))!r}",
        )


class TrackingGateBundlePoolTests(_TrackingGateTestCase):
    """TGU-4 — the tracking gate must not remove a container with an
    unchecked bullet from the bundle pool."""

    def test_bundle_pool_keeps_unchecked_children_issue_rankable(self) -> None:
        """TGU-4: WHEN an open issue's task list cites CLOSED children but
        still carries an UNCHECKED bullet, THEN THE SYSTEM SHALL keep the
        issue in the bundle pool — it is a pool member and is not dropped
        as ``gated``.

        At base (717088f) the container is gated ``tracking``, so the
        bundle pool drops it with reason ``gated`` and the real work never
        reaches a bundle."""
        self._sync([
            issue(
                _BUNDLE_ISSUE,
                title="Epic: one bullet still unchecked",
                body="- [x] #836\n- [ ] #837",
                created_at="2027-06-01T00:00:00Z",
            ),
            _closed_child(_BUNDLE_CHILD_A, "closed child 836"),
            _closed_child(_BUNDLE_CHILD_B, "closed child 837"),
            # Non-vacuity control: an ALL-CHECKED list over a closed child
            # — it must still gate 'tracking' and stay OUT of the pool, so
            # the pool assertion below is not observing a disabled gate.
            issue(
                _CONTROL_ISSUE_3,
                title="Control: task list all checked",
                body="- [x] #836",
                created_at="2027-06-01T00:00:00Z",
            ),
        ])

        payload = derive.bundle(self.conn, REPO, pool=[_BUNDLE_ISSUE])

        pool = list(payload.get("pool") or [])
        self.assertIn(
            _BUNDLE_ISSUE, pool,
            "test_bundle_pool_keeps_unchecked_children_issue_rankable/"
            "TGU-4a: an issue whose task list carries an unchecked bullet"
            " over closed children is INCOMPLETE work and must stay in the"
            f" bundle pool; got pool={pool!r}",
        )
        dropped = list(payload.get("dropped") or [])
        gated_drops = [
            d for d in dropped
            if int(d.get("number", -1)) == _BUNDLE_ISSUE
            and d.get("reason") == "gated"
        ]
        self.assertEqual(
            gated_drops, [],
            "test_bundle_pool_keeps_unchecked_children_issue_rankable/"
            "TGU-4b: the tracking gate must not drop the issue from the"
            f" bundle pool as 'gated'; got dropped={dropped!r}",
        )
        gated_numbers = list((payload.get("gated") or {}).get("numbers") or [])
        self.assertNotIn(
            _BUNDLE_ISSUE, gated_numbers,
            "test_bundle_pool_keeps_unchecked_children_issue_rankable/"
            "TGU-4c: the issue must not appear in the bundle payload's"
            " gated audit block; got"
            f" gated={payload.get('gated')!r}",
        )
        out = self._triage()
        row = self._row(out, _BUNDLE_ISSUE)
        self.assertNotIn(
            "tracking", row["gates"],
            "test_bundle_pool_keeps_unchecked_children_issue_rankable/"
            "TGU-4d: the unchecked bullet keeps the task list incomplete,"
            " so the container must not gate 'tracking'; got"
            f" gates={row['gates']!r}",
        )
        self.assertIs(
            row["ranked"], True,
            "test_bundle_pool_keeps_unchecked_children_issue_rankable/"
            "TGU-4e: the issue must stay rankable so it can be selected"
            f" into a bundle; got ranked={row['ranked']!r} with gates"
            f" {row['gates']!r}",
        )

        # --- non-vacuity control: the gate still fires where it must ---
        self.assertIn(
            _CONTROL_ISSUE_3, gated_numbers,
            "test_bundle_pool_keeps_unchecked_children_issue_rankable/"
            "TGU-4f: an ALL-CHECKED task list over a closed child must still"
            " gate 'tracking' and stay out of the pool — the control proves"
            " the pool assertion above is not observing a disabled gate; got"
            f" gated={payload.get('gated')!r}",
        )
        control = self._row(out, _CONTROL_ISSUE_3)
        self.assertIn(
            "tracking", control["gates"],
            "test_bundle_pool_keeps_unchecked_children_issue_rankable/"
            "TGU-4g: the all-checked control must gate 'tracking'; got"
            f" gates={control['gates']!r}",
        )
        bundle_trackers = _tracker_numbers(payload.get("closeable_trackers"))
        self.assertNotIn(
            _BUNDLE_ISSUE, bundle_trackers,
            "test_bundle_pool_keeps_unchecked_children_issue_rankable/"
            "TGU-4h: an unchecked bullet makes the task list incomplete, so"
            " the container must not be reported as a closeable tracker in"
            f" the bundle payload either; got closeable_trackers="
            f"{bundle_trackers!r}",
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
