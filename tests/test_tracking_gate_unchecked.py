"""Acceptance checks for issue #99 — the tracking gate's task-list branch
must only fire on a COMPLETED task list.

Contract (issue #99 AC14 / AC15):

* AC14 — unchecked acceptance bullets that cite CLOSED issues keep the
  open issue RANKABLE: no ``tracking`` gate, ``ranked`` true, and no
  ``closeable_trackers`` entry.
* AC15 — an all-checked task list whose cited children are closed stays
  closeable ``tracking`` (regression floor).

Defect at base (717088f): ``src/zaxbygraph/derive.py:2052`` matches BOTH
``- [ ]`` and ``- [x]`` task-list markers, and ``derive.py:2153-2158``
decides completeness from the cited children's closed state only — never
from the box mark. So an OPEN issue whose body is a list of UNCHECKED
acceptance bullets over CLOSED issues is gated ``tracking``, reported
closeable, and removed from the ranking/bundle pool: real, unfinished work
is hidden behind a completed-looking gate.

Only the body task-list branch is under test here; the other three gate
branches (sub-issues complete, ``child_of`` children closed, configured
``tracking_labels``) are NOT exercised by these checks and must stay
untouched by the fix.

Hermetic: FakeGitHubSource through the real sync path, no network, no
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
        f"TU-ENV: zaxbygraph resolved to {zaxbygraph.__file__}, not this"
        f" worktree's src ({_WORKTREE / 'src'}); set"
        f" PYTHONPATH=<worktree>/src{os.pathsep}<worktree>/tests"
    )

from fixtures import REPO, FakeGitHubSource, issue  # noqa: E402
from zaxbygraph import derive  # noqa: E402
from zaxbygraph.db import connect, init_schema  # noqa: E402
from zaxbygraph.sync import sync_repo  # noqa: E402

# Fixture numbers are deliberately disjoint from every number used by
# tests/test_tracking_gate.py (600/601/700-702/710/711/719/720/721/730-732/
# 740/741/800/801) so no two files share an issue number and no
# cross-test interference is possible.
_UNCHECKED_ISSUE, _UNCHECKED_CLOSED_CHILD, _UNCHECKED_SECOND_CHILD = 810, 811, 812
_MIXED_ISSUE, _MIXED_CHECKED_CHILD, _MIXED_UNCHECKED_CHILD = 813, 814, 815
_PROSE_ISSUE, _PROSE_CLOSED_CHILD = 816, 817
_COMPLETED_ISSUE, _COMPLETED_CLOSED_CHILD, _COMPLETED_SECOND_CHILD = 820, 821, 822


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
    return [int(e) if not isinstance(e, dict) else int(e["number"]) for e in entry]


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
            f"issue {number} is missing from the triage rows; got"
            f" {sorted(rows)!r}",
        )
        return rows[number]


class TrackingGateUncheckedTasklistTests(_TrackingGateTestCase):
    """AC14 — an UNCHECKED acceptance bullet is evidence of INCOMPLETE work,
    never of a finished container."""

    def test_unchecked_acceptance_bullets_stay_rankable(self) -> None:
        """AC14: WHEN an open issue's body carries unchecked ('- [ ]')
        acceptance bullets whose cited issues are all CLOSED, THEN THE
        SYSTEM SHALL keep the issue rankable — no 'tracking' gate, ranked
        true, and no closeable_trackers entry.

        At base (717088f) the task-list scanner admits both checkbox marks
        and the completeness test looks only at the children's closed state,
        so the unchecked list gates 'tracking' and the issue is reported
        closeable and dropped from the ranking."""
        # One sync for the whole file's AC14 fixture set: the three legs
        # (all-unchecked list, half-checked list, prose citation) live in
        # one store so the run stays a single deterministic ingest; the
        # legs are asserted per issue number and never interact (the gate
        # is computed per candidate from that candidate's own body).
        self._sync([
            issue(
                _UNCHECKED_ISSUE,
                title="Open work with unchecked acceptance bullets",
                body="- [ ] #811\n- [ ] #812",
                created_at="2027-06-01T00:00:00Z",
            ),
            _closed_child(_UNCHECKED_CLOSED_CHILD, "closed child 811"),
            _closed_child(_UNCHECKED_SECOND_CHILD, "closed child 812"),
            issue(
                _MIXED_ISSUE,
                title="Open work with a half-checked task list",
                body="- [x] #814\n- [ ] #815",
                created_at="2027-06-01T00:00:00Z",
            ),
            _closed_child(_MIXED_CHECKED_CHILD, "closed child 814"),
            _closed_child(_MIXED_UNCHECKED_CHILD, "closed child 815"),
            issue(
                _PROSE_ISSUE,
                title="Open bug citing closed work in prose",
                body="regression seen in #817",
                created_at="2027-06-01T00:00:00Z",
            ),
            _closed_child(_PROSE_CLOSED_CHILD, "closed child 817"),
        ])

        out = self._triage()
        row = self._row(out, _UNCHECKED_ISSUE)

        self.assertNotIn(
            "tracking", row["gates"],
            f"AC14/TU-1: unchecked acceptance bullets ('- [ ] #811') over"
            f" CLOSED children are INCOMPLETE work and must not gate"
            f" 'tracking'; got gates={row['gates']!r}",
        )
        self.assertIs(
            row["ranked"], True,
            f"AC14/TU-2: an open issue with unchecked acceptance bullets must"
            f" stay rankable; got ranked={row['ranked']!r} with gates"
            f" {row['gates']!r}",
        )
        trackers = _tracker_numbers(out.get("closeable_trackers"))
        self.assertNotIn(
            _UNCHECKED_ISSUE, trackers,
            f"AC14/TU-3: an unchecked-bullet issue must not be reported as a"
            f" closeable tracker; got closeable_trackers={trackers!r}",
        )

        # --- leg 2: a MIXED list is not a COMPLETED list either -----------
        # One checked and one unchecked bullet, both citing closed issues:
        # the task list is not complete, so the container is not closeable.
        mixed = self._row(out, _MIXED_ISSUE)
        self.assertNotIn(
            "tracking", mixed["gates"],
            f"AC14/TU-4: a task list with an unchecked bullet is not a"
            f" COMPLETED task list and must not gate 'tracking'; got"
            f" gates={mixed['gates']!r}",
        )
        self.assertIs(
            mixed["ranked"], True,
            f"AC14/TU-5: an issue whose task list still carries an unchecked"
            f" bullet stays rankable; got ranked={mixed['ranked']!r} with"
            f" gates {mixed['gates']!r}",
        )
        mixed_trackers = _tracker_numbers(out.get("closeable_trackers"))
        self.assertNotIn(
            _MIXED_ISSUE, mixed_trackers,
            f"AC14/TU-6: a half-checked task list must not be reported as a"
            f" closeable tracker; got closeable_trackers={mixed_trackers!r}",
        )

        # --- leg 3: prose citations never enter the task-list set ---------
        # 'regression seen in #817' is a prose citation of a closed issue,
        # not a task-list child: it must stay rankable (the TF-1 negative
        # case, re-pinned here so the fix cannot widen the scanner).
        prose = self._row(out, _PROSE_ISSUE)
        self.assertNotIn(
            "tracking", prose["gates"],
            f"AC14/TU-7: a prose citation of a closed issue is not a task-list"
            f" child and must not gate 'tracking'; got gates={prose['gates']!r}",
        )
        self.assertIs(
            prose["ranked"], True,
            f"AC14/TU-8: an ordinary open issue citing closed work in prose"
            f" stays rankable; got ranked={prose['ranked']!r} with gates"
            f" {prose['gates']!r}",
        )


class TrackingGateCompletedTasklistTests(_TrackingGateTestCase):
    """AC15 — a COMPLETED task list (every box checked) over closed children
    is closeable tracking. This is the regression floor the #99 fix must
    NOT break."""

    def test_completed_tasklist_stays_closeable_tracking(self) -> None:
        """AC15: WHEN an open issue's body is a task list whose boxes are
        ALL checked and whose cited issues are all CLOSED, THEN THE SYSTEM
        SHALL gate it 'tracking' (ranked false) and report it under
        closeable_trackers.

        Green at base (717088f) and green at head: this is the PRESERVING
        floor for the task-list branch."""
        self._sync([
            issue(
                _COMPLETED_ISSUE,
                title="Epic: task list all done",
                body="- [x] #821\n- [x] #822",
                created_at="2027-06-01T00:00:00Z",
            ),
            _closed_child(_COMPLETED_CLOSED_CHILD, "closed child 821"),
            _closed_child(_COMPLETED_SECOND_CHILD, "closed child 822"),
        ])

        out = self._triage()
        row = self._row(out, _COMPLETED_ISSUE)

        self.assertIn(
            "tracking", row["gates"],
            f"AC15/TU-9: a COMPLETED task list ('- [x] #821') over closed"
            f" children must gate 'tracking'; got gates={row['gates']!r}",
        )
        self.assertIs(
            row["ranked"], False,
            f"AC15/TU-10: a completed task-list container is closeable, not"
            f" rankable; got ranked={row['ranked']!r} with gates"
            f" {row['gates']!r}",
        )
        trackers = _tracker_numbers(out.get("closeable_trackers"))
        self.assertIn(
            _COMPLETED_ISSUE, trackers,
            f"AC15/TU-11: a completed task-list container is reported under"
            f" closeable_trackers; got closeable_trackers={trackers!r}",
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
