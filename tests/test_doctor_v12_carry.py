"""What `doctor --consolidate` must CARRY (phase-4.5 review fixes).

Two obligations the adoption's replace-the-slug shape would otherwise drop,
because both live in tables the consolidation rewrites wholesale:

* the LISTING RECOVERY FLOOR (issue #65 AC1): a store whose last run could
  not quiesce holds an unresolved window obligation in `sync_state`. The
  candidate's row replaces it, so the fold must take the EARLIEST
  unresolved floor of the two (a NULL active floor means "from the
  beginning" and subsumes any timestamp) — dropping either side would let
  the next sync drain from the watermark and seal a window neither run
  quiesced.
* the ACTOR BOT VERDICT (issue #67): `actors.is_bot` must never
  DOWNGRADE on consolidation. `actors` is copied wholesale, so a store
  that already knows a login as a bot keeps that verdict (MAX on
  conflict), while a candidate-only actor's verdict adopts as-is.

Offline: no network, no live `gh`.
"""
from __future__ import annotations

import gc
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from zaxbygraph.db import connect, init_schema  # noqa: E402
from zaxbygraph import doctor as doctor_module  # noqa: E402
from zaxbygraph.sync import acquire_sync_lock, lock_path_for  # noqa: E402

REPO = "probe/carry"
STAMP = "2026-02-01T00:00:00Z"
CANDIDATE_STAMP = "2026-02-02T00:00:00Z"


def _rmtree(path: Path) -> None:
    for _ in range(5):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return
        gc.collect()
        time.sleep(0.2)


def _child_env() -> dict:
    env = dict(os.environ)
    parts = [str(ROOT / "src")]
    if env.get("PYTHONPATH"):
        parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def _parse_envelope(stdout: bytes) -> dict | None:
    text = stdout.decode("utf-8", "replace")
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    try:
        return json.loads("\n".join(lines))
    except ValueError:
        return None


class _CarryCase(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Path(tempfile.mkdtemp(prefix="zg-carry-"))
        self.addCleanup(_rmtree, self.scratch)

    def _db(self, name: str) -> Path:
        path = self.scratch / name / "history.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = connect(path)
        init_schema(conn)
        conn.close()
        return path

    @staticmethod
    def _seed_item(conn: sqlite3.Connection, gid: int) -> None:
        conn.execute(
            "INSERT INTO items(id, repo, number, kind, title, state,"
            " updated_at, raw_json) VALUES (?, ?, 1, 'issue', 'one',"
            " 'open', ?, '{}')",
            (gid, REPO, STAMP),
        )

    @staticmethod
    def _seed_floor(conn: sqlite3.Connection, floor: str | None,
                    active: int) -> None:
        # last_full_sync_at makes the candidate COMPLETE: doctor adopts the
        # freshest COMPLETE candidate, so a candidate without it is scanned
        # and skipped (the adoption never runs, and nothing is carried).
        conn.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at,"
            " listing_floor, listing_floor_active) VALUES (?, ?, ?, ?, ?)",
            (REPO, STAMP, STAMP, floor, active),
        )

    @staticmethod
    def _seed_actor(conn: sqlite3.Connection, login: str, is_bot: int) -> None:
        conn.execute(
            "INSERT INTO actors(login, html_url, is_bot) VALUES (?, ?, ?)",
            (login, f"https://github.com/{login}", is_bot),
        )

    def _candidate(self, *, floor: str | None = None, active: int = 0,
                   actors: tuple[tuple[str, int], ...] = ()) -> Path:
        path = self._db("cand")
        conn = connect(path)
        self._seed_item(conn, 100)
        if floor is not None or active:
            self._seed_floor(conn, floor, active)
        else:
            conn.execute(
                "INSERT INTO sync_state(repo, issues_since, last_full_sync_at)"
                " VALUES (?, ?, ?)",
                (REPO, STAMP, STAMP),
            )
        for login, bot in actors:
            self._seed_actor(conn, login, bot)
        conn.execute(
            "UPDATE sync_state SET issues_since = ? WHERE repo = ?",
            (CANDIDATE_STAMP, REPO),
        )
        conn.commit()
        conn.close()
        return path

    def _store(self, *, floor: str | None = None, active: int = 0,
               actors: tuple[tuple[str, int], ...] = ()) -> Path:
        path = self._db("store")
        conn = connect(path)
        self._seed_item(conn, 1)
        if floor is not None or active:
            self._seed_floor(conn, floor, active)
        else:
            conn.execute(
                "INSERT INTO sync_state(repo, issues_since, last_full_sync_at)"
                " VALUES (?, ?, ?)",
                (REPO, STAMP, STAMP),
            )
        for login, bot in actors:
            self._seed_actor(conn, login, bot)
        conn.commit()
        conn.close()
        return path

    def _downgrade_sync_state(
        self, path: Path, *, version: int, without: set[str]
    ) -> None:
        """Make a faithful historical sync_state shape for staged migration."""
        columns = [
            ("repo", "TEXT PRIMARY KEY"),
            ("issues_since", "TEXT"),
            ("last_full_sync_at", "TEXT"),
            ("last_incr_sync_at", "TEXT"),
            ("last_error", "TEXT"),
            ("item_count", "INTEGER NOT NULL DEFAULT 0"),
            ("comment_count", "INTEGER NOT NULL DEFAULT 0"),
            ("edge_count", "INTEGER NOT NULL DEFAULT 0"),
            ("include_patches", "INTEGER NOT NULL DEFAULT 0"),
            ("full_sync_pending", "INTEGER NOT NULL DEFAULT 0"),
            ("rate_limit_remaining", "INTEGER"),
            ("rate_limit_reset_at", "TEXT"),
            ("fetch_source", "TEXT"),
            ("listing_floor", "TEXT"),
            ("listing_floor_active", "INTEGER NOT NULL DEFAULT 0"),
        ]
        retained = [(name, ddl) for name, ddl in columns if name not in without]
        names = ", ".join(name for name, _ in retained)
        conn = connect(path)
        conn.execute("ALTER TABLE sync_state RENAME TO sync_state_current")
        conn.execute(
            "CREATE TABLE sync_state ("
            + ", ".join(f"{name} {ddl}" for name, ddl in retained)
            + ")"
        )
        conn.execute(
            f"INSERT INTO sync_state ({names}) SELECT {names} FROM sync_state_current"
        )
        conn.execute("DROP TABLE sync_state_current")
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
        conn.close()

    def _consolidate(self, store: Path, candidate: Path) -> dict:
        scan = self.scratch / "scan"
        scan.mkdir(exist_ok=True)
        shutil.copy(candidate, scan / "history.db")
        proc = subprocess.run(
            [sys.executable, "-m", "zaxbygraph", "doctor", "--repo", REPO,
             "--db", str(store), "--scan", str(scan), "--consolidate",
             "--format", "json"],
            capture_output=True, env=_child_env(), cwd=str(ROOT), timeout=180,
        )
        envelope = _parse_envelope(proc.stdout) or {}
        data = envelope.get("data") or {}
        self.assertTrue(
            data.get("adopted"),
            f"the candidate must be adopted (rc={proc.returncode}):"
            f" {envelope} stderr={proc.stderr.decode('utf-8', 'replace')[-400:]}",
        )
        return envelope

    @staticmethod
    def _floor(conn: sqlite3.Connection) -> tuple[str | None, int]:
        row = conn.execute(
            "SELECT listing_floor, listing_floor_active FROM sync_state"
            " WHERE repo = ?", (REPO,),
        ).fetchone()
        return (row["listing_floor"], row["listing_floor_active"]) if row else (None, -1)


class FloorCarryTests(_CarryCase):
    def test_earliest_unresolved_floor_of_store_and_candidate_wins(self) -> None:
        """Both sides hold an active floor: the ADOPTED one is the earlier
        window, because the next run must re-drain the union — the later
        floor alone would leave the earlier window sealed."""
        store = self._store(floor="2026-01-20T00:00:00Z", active=1)
        cand = self._candidate(floor="2026-01-10T00:00:00Z", active=1)
        self._consolidate(store, cand)
        conn = connect(store)
        try:
            floor, active = self._floor(conn)
        finally:
            conn.close()
        self.assertEqual(active, 1, "an unresolved floor stays unresolved")
        self.assertEqual(floor, "2026-01-10T00:00:00Z",
                         "the earliest window of the two must win")

    def test_store_floor_survives_a_later_candidate_floor(self) -> None:
        """The mirror case: the STORE's window is the earlier one, so the
        candidate's later floor must not replace it."""
        store = self._store(floor="2026-01-05T00:00:00Z", active=1)
        cand = self._candidate(floor="2026-01-25T00:00:00Z", active=1)
        self._consolidate(store, cand)
        conn = connect(store)
        try:
            floor, active = self._floor(conn)
        finally:
            conn.close()
        self.assertEqual(active, 1)
        self.assertEqual(floor, "2026-01-05T00:00:00Z")

    def test_null_active_floor_subsumes_a_timestamp(self) -> None:
        """A NULL floor with the flag set is a FULL run's floor: re-drain
        from the beginning, which covers any timestamp the other side
        names. Folding to the timestamp would silently drop that."""
        store = self._store(floor=None, active=1)
        cand = self._candidate(floor="2026-01-10T00:00:00Z", active=1)
        self._consolidate(store, cand)
        conn = connect(store)
        try:
            floor, active = self._floor(conn)
        finally:
            conn.close()
        self.assertEqual(active, 1)
        self.assertIsNone(floor, "from-the-beginning subsumes any window")

    def test_store_floor_survives_a_candidate_without_one(self) -> None:
        """The reviewer's loss shape, through the real CLI: the store holds
        an ACTIVE floor and the winning candidate (complete, so it is
        adopted) has none. The candidate's sync_state row REPLACES the
        store's, so without the fold the floor — an OBLIGATION, not a
        freshness stamp — would vanish and the next sync would drain from
        the watermark."""
        store = self._store(floor="2026-01-15T00:00:00Z", active=1)
        cand = self._candidate(floor=None, active=0)
        self._consolidate(store, cand)
        conn = connect(store)
        try:
            floor, active = self._floor(conn)
        finally:
            conn.close()
        self.assertEqual(active, 1,
                         "an active floor must survive an adoption whose"
                         " candidate carried none")
        self.assertEqual(floor, "2026-01-15T00:00:00Z")

    def test_inactive_floor_stays_resolved(self) -> None:
        """Neither side unresolved: nothing to carry, and no floor may be
        conjured into existence by the fold."""
        store = self._store(floor=None, active=0)
        cand = self._candidate(floor=None, active=0)
        self._consolidate(store, cand)
        conn = connect(store)
        try:
            floor, active = self._floor(conn)
        finally:
            conn.close()
        self.assertEqual(active, 0)
        self.assertIsNone(floor)


class ActorBotCarryTests(_CarryCase):
    def test_consolidation_never_downgrades_a_known_bot(self) -> None:
        """The store knows `copilot` as a bot; the candidate (whose
        payload never carried the signal) has it as a human. The store's
        verdict stands — a downgrade would silently un-mark every bot an
        earlier sync classified."""
        store = self._store(actors=(("copilot", 1), ("alice", 0)))
        cand = self._candidate(actors=(("copilot", 0), ("alice", 0)))
        self._consolidate(store, cand)
        conn = connect(store)
        try:
            got = {
                str(r[0]): r[1]
                for r in conn.execute("SELECT login, is_bot FROM actors")
            }
        finally:
            conn.close()
        self.assertEqual(got.get("copilot"), 1,
                         "a known bot must never be downgraded by adoption")
        self.assertEqual(got.get("alice"), 0)

    def test_candidate_bot_verdict_adopts(self) -> None:
        """A candidate-only actor the candidate classified as a bot adopts
        its verdict (the copy is wholesale, so this is the only chance to
        record it)."""
        store = self._store(actors=(("alice", 0),))
        cand = self._candidate(actors=(("alice", 0), ("graphbot", 1)))
        self._consolidate(store, cand)
        conn = connect(store)
        try:
            got = {
                str(r[0]): r[1]
                for r in conn.execute("SELECT login, is_bot FROM actors")
            }
        finally:
            conn.close()
        self.assertEqual(got.get("graphbot"), 1,
                         "the candidate's own bot verdict must adopt")
        self.assertEqual(got.get("alice"), 0)


class PendingSetCarryTests(_CarryCase):
    def test_consolidation_carries_the_pending_retry_set(self) -> None:
        """`sync_pending` rows are OBLIGATIONS, not evidence: consolidation
        must copy them, or an adopted corpus forgets that the next sync
        still owes those numbers a retry (the drift guard's rule — a table
        keyed `(repo, number)` is item-scoped and is copied — plus the
        plan's Cluster 7 "copied by doctor with its repo scope"). Both
        reasons and the recorded `computed_at` survive."""
        store = self._store()
        cand = self._db("cand")
        conn = connect(cand)
        self._seed_item(conn, 100)
        conn.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at)"
            " VALUES (?, ?, ?)",
            (REPO, CANDIDATE_STAMP, CANDIDATE_STAMP),
        )
        conn.execute(
            "INSERT INTO sync_pending(repo, number, reason, computed_at)"
            " VALUES (?, ?, ?, ?)",
            (REPO, 3, "deletion", STAMP),
        )
        conn.execute(
            "INSERT INTO sync_pending(repo, number, reason, computed_at)"
            " VALUES (?, ?, ?, ?)",
            (REPO, 4, "torn", STAMP),
        )
        conn.commit()
        conn.close()
        self._consolidate(store, cand)
        conn = connect(store)
        try:
            rows = sorted(
                (int(r[0]), str(r[1]), str(r[2]))
                for r in conn.execute(
                    "SELECT number, reason, computed_at FROM sync_pending"
                    " WHERE repo = ?",
                    (REPO,),
                )
            )
        finally:
            conn.close()
        self.assertEqual(
            rows,
            [(3, "deletion", STAMP), (4, "torn", STAMP)],
            "an adopted corpus keeps the retry debts it owes, with their"
            " reasons and the time they were recorded",
        )


class FloorReadinessSelectionTests(_CarryCase):
    def test_initialized_empty_store_does_not_suppress_active_floor_fallback(self) -> None:
        """A new schema without sync state is not completed evidence."""
        store = self._db("initialized_empty")
        candidate = self._candidate(floor=None, active=1)
        with mock.patch.object(doctor_module, "candidates", return_value=[candidate]):
            result = doctor_module.doctor(
                None, REPO, store, extra_scans=[], consolidate_flag=True
            )
        self.assertEqual(result["adopted"], str(candidate))

    def test_empty_completion_stamp_candidate_does_not_block_complete_peer(self) -> None:
        """An empty timestamp folds to no completed listing, not completion."""
        store = self._store()
        empty_stamp = self._candidate()
        valid = self._db("empty_stamp_valid")
        conn = connect(valid)
        self._seed_item(conn, 200)
        conn.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at)"
            " VALUES (?, ?, ?)",
            (REPO, "2026-02-01T12:00:00Z", "2026-02-01T12:00:00Z"),
        )
        conn.commit()
        conn.close()
        conn = connect(empty_stamp)
        conn.execute(
            "UPDATE sync_state SET last_full_sync_at = '' WHERE repo = ?",
            (REPO,),
        )
        conn.commit()
        conn.close()

        with mock.patch.object(
            doctor_module, "candidates", return_value=[empty_stamp, valid]
        ):
            result = doctor_module.doctor(
                None, REPO, store, extra_scans=[], consolidate_flag=True
            )
        self.assertEqual(result["adopted"], str(valid))

    def test_live_case_split_null_completion_allows_active_floor_fallback(self) -> None:
        """A live destination needs a completed listing on every spelling."""
        store = self._store()
        candidate = self._candidate(floor=None, active=1)
        conn = connect(store)
        conn.execute(
            "INSERT INTO sync_state(repo, issues_since, listing_floor_active)"
            " VALUES (?, ?, 0)",
            ("Probe/Carry", "2026-01-01T00:00:00Z"),
        )
        conn.commit()
        conn.close()

        with mock.patch.object(doctor_module, "candidates", return_value=[candidate]):
            result = doctor_module.doctor(
                None, REPO, store, extra_scans=[], consolidate_flag=True
            )
        self.assertEqual(result["adopted"], str(candidate))

    def test_case_split_candidate_with_a_floor_does_not_block_complete_peer(self) -> None:
        """Selection must see the same recovery obligation that staging folds.

        The newest spelling is otherwise complete, but an older spelling
        holds an active listing floor.  Before the fix `inspect()` ranked this
        candidate as complete, chose it over the valid peer, and then the
        staged fold rejected it without trying that peer.
        """
        store = self._store()
        floored = self._candidate()
        valid = self._db("valid")
        conn = connect(valid)
        self._seed_item(conn, 200)
        conn.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at)"
            " VALUES (?, ?, ?)",
            (REPO, "2026-02-01T12:00:00Z", "2026-02-01T12:00:00Z"),
        )
        conn.commit()
        conn.close()

        conn = connect(floored)
        conn.execute(
            "INSERT INTO sync_state("
            "repo, issues_since, last_full_sync_at, listing_floor,"
            " listing_floor_active) VALUES (?, ?, ?, ?, 1)",
            ("Probe/Carry", STAMP, STAMP, STAMP),
        )
        conn.commit()
        conn.close()

        with mock.patch.object(
            doctor_module, "candidates", return_value=[floored, valid]
        ):
            result = doctor_module.doctor(
                None, REPO, store, extra_scans=[], consolidate_flag=True
            )
        self.assertEqual(result["adopted"], str(valid))

    def test_case_split_destination_floor_allows_active_floor_fallback(self) -> None:
        """A stale case spelling cannot make an incomplete destination healthy."""
        store = self._store()
        candidate = self._candidate(floor=None, active=1)
        conn = connect(store)
        conn.execute(
            "INSERT INTO sync_state("
            "repo, issues_since, last_full_sync_at, listing_floor,"
            " listing_floor_active) VALUES (?, ?, ?, ?, 1)",
            ("Probe/Carry", "2026-01-01T00:00:00Z", STAMP,
             "2026-01-01T00:00:00Z"),
        )
        conn.commit()
        conn.close()

        with mock.patch.object(doctor_module, "candidates", return_value=[candidate]):
            result = doctor_module.doctor(
                None, REPO, store, extra_scans=[], consolidate_flag=True
            )
        self.assertEqual(result["adopted"], str(candidate))

    def test_equal_complete_watermark_candidate_is_adopted(self) -> None:
        """Equal watermarks are a merge, not evidence that a candidate is stale."""
        store = self._store()
        candidate = self._candidate()
        conn = connect(candidate)
        conn.execute(
            "UPDATE sync_state SET issues_since = ? WHERE repo = ?",
            (STAMP, REPO),
        )
        conn.commit()
        conn.close()
        with mock.patch.object(doctor_module, "candidates", return_value=[candidate]):
            result = doctor_module.doctor(
                None, REPO, store, extra_scans=[], consolidate_flag=True
            )
        self.assertEqual(result["adopted"], str(candidate))

    def test_complete_candidate_stale_to_destination_in_scan_is_not_adopted(self) -> None:
        """Skipping the destination's alias must not remove it from ranking."""
        store = self._store()
        candidate = self._candidate()
        conn = connect(candidate)
        conn.execute(
            "UPDATE sync_state SET issues_since = ? WHERE repo = ?",
            ("2026-01-01T00:00:00Z", REPO),
        )
        conn.commit()
        conn.close()
        with mock.patch.object(
            doctor_module, "candidates", return_value=[store, candidate]
        ):
            result = doctor_module.doctor(
                None, REPO, store, extra_scans=[], consolidate_flag=True
            )
        self.assertIsNone(result["adopted"])
        conn = connect(store)
        try:
            self.assertEqual(
                1,
                conn.execute(
                    "SELECT id FROM items WHERE repo = ? AND number = 1", (REPO,)
                ).fetchone()["id"],
            )
        finally:
            conn.close()

    def test_complete_candidate_that_gains_floor_before_copy_is_rejected(self) -> None:
        """The under-lock staged-copy check closes inspect-to-copy races."""
        store = self._store()
        candidate = self._candidate()
        initial = doctor_module.inspect(candidate, REPO)
        self.assertTrue(initial and initial["complete"])
        conn = connect(candidate)
        conn.execute(
            "UPDATE sync_state SET listing_floor = NULL, listing_floor_active = 1"
            " WHERE repo = ?",
            (REPO,),
        )
        conn.commit()
        conn.close()
        with self.assertRaises(doctor_module._AdoptionRejected):
            doctor_module.consolidate(
                store, candidate, REPO, validate_winner=True
            )
        conn = connect(store)
        try:
            self.assertEqual(
                1,
                conn.execute(
                    "SELECT id FROM items WHERE repo = ? AND number = 1", (REPO,)
                ).fetchone()["id"],
            )
        finally:
            conn.close()

    def test_complete_candidate_that_loses_items_before_copy_is_rejected(self) -> None:
        """Admission must retain the scan's non-empty-corpus requirement."""
        store = self._store()
        candidate = self._candidate()
        initial = doctor_module.inspect(candidate, REPO)
        self.assertTrue(initial and initial["complete"] and initial["items"])
        conn = connect(candidate)
        conn.execute("DELETE FROM items WHERE repo = ?", (REPO,))
        conn.commit()
        conn.close()
        with self.assertRaises(doctor_module._AdoptionRejected):
            doctor_module.consolidate(
                store, candidate, REPO, validate_winner=True
            )

    def test_pre_v2_case_split_destination_is_not_mutated_before_fallback_refusal(self) -> None:
        """A raw legacy destination keeps its incomplete spelling on refusal."""
        store = self._store(floor="2026-01-20T00:00:00Z", active=1)
        candidate = self._candidate(floor=None, active=1)
        conn = connect(store)
        conn.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at)"
            " VALUES (?, ?, NULL)",
            ("Probe/Carry", "2026-03-01T00:00:00Z"),
        )
        conn.commit()
        conn.close()
        self._downgrade_sync_state(
            store, version=1,
            without={"full_sync_pending", "listing_floor", "listing_floor_active"},
        )
        with self.assertRaises(doctor_module._FallbackRejected):
            doctor_module.consolidate(
                store, candidate, REPO, fallback=True, validate_winner=True
            )
        conn = connect(store)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            casings = conn.execute(
                "SELECT COUNT(*) FROM sync_state WHERE lower(repo) = ?", (REPO,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(version, 1)
        self.assertEqual(casings, 2)

    def test_pre_v2_case_split_destination_adopts_eligible_fresher_fallback(self) -> None:
        """Legacy folding cannot turn an eligible fallback into a refusal.

        Before the v1 migration, the older spelling has no full-listing
        completion, so the newer active-floor candidate is eligible.  The
        migration folds to the fresher completed spelling; admission must keep
        judging readiness from the pre-fold live state rather than rejecting
        after that representation-only rewrite has committed.
        """
        store = self._store(floor="2026-01-20T00:00:00Z", active=1)
        candidate = self._candidate(floor=None, active=1)
        conn = connect(store)
        conn.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at)"
            " VALUES (?, ?, NULL)",
            ("Probe/Carry", "2025-12-01T00:00:00Z"),
        )
        conn.commit()
        conn.close()
        self._downgrade_sync_state(
            store, version=1,
            without={"full_sync_pending", "listing_floor", "listing_floor_active"},
        )
        doctor_module.consolidate(
            store, candidate, REPO, fallback=True, validate_winner=True
        )
        conn = connect(store)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            state = conn.execute(
                "SELECT listing_floor_active FROM sync_state WHERE repo = ?",
                (REPO,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(version, doctor_module.CURRENT_USER_VERSION)
        self.assertEqual(state["listing_floor_active"], 1)

    def test_complete_adoption_rechecks_destination_watermark(self) -> None:
        """A destination that advances after selection cannot be rolled back."""
        store = self._store()
        candidate = self._candidate()
        initial = doctor_module.inspect(candidate, REPO)
        self.assertTrue(initial and initial["complete"])
        conn = connect(store)
        conn.execute(
            "UPDATE sync_state SET issues_since = ? WHERE repo = ?",
            ("2026-03-01T00:00:00Z", REPO),
        )
        conn.commit()
        conn.close()
        with self.assertRaises(doctor_module._AdoptionRejected):
            doctor_module.consolidate(
                store, candidate, REPO, validate_winner=True
            )
        conn = connect(store)
        try:
            self.assertEqual(
                "2026-03-01T00:00:00Z",
                conn.execute(
                    "SELECT issues_since FROM sync_state WHERE repo = ?", (REPO,)
                ).fetchone()["issues_since"],
            )
        finally:
            conn.close()

    def test_complete_adoption_rechecks_mixed_case_destination_watermark(self) -> None:
        """The lock-time race check sees every case spelling of the slug."""
        store = self._store()
        candidate = self._candidate()
        initial = doctor_module.inspect(candidate, REPO)
        self.assertTrue(initial and initial["complete"])
        conn = connect(store)
        conn.execute(
            "UPDATE sync_state SET repo = ?, issues_since = ? WHERE repo = ?",
            ("Probe/Carry", "2026-03-01T00:00:00Z", REPO),
        )
        conn.commit()
        conn.close()
        with self.assertRaises(doctor_module._AdoptionRejected):
            doctor_module.consolidate(
                store, candidate, REPO, validate_winner=True
            )

    def test_adoption_folds_case_variants_before_preserving_obligations(self) -> None:
        """A successful adoption retains obligations on a duplicate-cased row."""
        store = self._store()
        candidate = self._candidate()
        conn = connect(store)
        conn.execute(
            "INSERT INTO sync_state("
            "repo, issues_since, last_full_sync_at, last_error,"
            " full_sync_pending, listing_floor, listing_floor_active)"
            " VALUES (?, ?, ?, ?, 1, NULL, 1)",
            ("Probe/Carry", "2026-01-10T00:00:00Z", STAMP,
             "case-variant interruption"),
        )
        conn.execute(
            "INSERT INTO sync_pending(repo, number, reason, computed_at)"
            " VALUES (?, 7, 'torn', ?)",
            ("Probe/Carry", STAMP),
        )
        conn.commit()
        conn.close()
        with mock.patch.object(doctor_module, "candidates", return_value=[candidate]):
            result = doctor_module.doctor(
                None, REPO, store, extra_scans=[], consolidate_flag=True
            )
        self.assertEqual(result["adopted"], str(candidate))
        conn = connect(store)
        try:
            state = conn.execute(
                "SELECT repo, full_sync_pending, last_error, listing_floor,"
                " listing_floor_active FROM sync_state WHERE repo = ?",
                (REPO,),
            ).fetchone()
            pending = conn.execute(
                "SELECT repo, number FROM sync_pending WHERE number = 7"
            ).fetchone()
            variants = conn.execute(
                "SELECT COUNT(*) FROM sync_state WHERE lower(repo) = ?",
                (REPO,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(variants, 1)
        self.assertEqual(state["repo"], REPO)
        self.assertEqual(state["full_sync_pending"], 1)
        self.assertEqual(state["last_error"], "case-variant interruption")
        self.assertIsNone(state["listing_floor"])
        self.assertEqual(state["listing_floor_active"], 1)
        self.assertEqual((pending["repo"], pending["number"]), (REPO, 7))

    def test_adoption_carries_case_variant_pending_flag_without_other_debt(self) -> None:
        """A flag-only interrupted full sync is not inferred away by its peer."""
        store = self._store()
        candidate = self._candidate()
        conn = connect(store)
        conn.execute(
            "INSERT INTO sync_state("
            "repo, issues_since, last_full_sync_at, full_sync_pending)"
            " VALUES (?, ?, ?, 1)",
            ("Probe/Carry", "2026-01-10T00:00:00Z", STAMP),
        )
        conn.commit()
        conn.close()
        with mock.patch.object(doctor_module, "candidates", return_value=[candidate]):
            result = doctor_module.doctor(
                None, REPO, store, extra_scans=[], consolidate_flag=True
            )
        self.assertEqual(result["adopted"], str(candidate))
        conn = connect(store)
        try:
            state = conn.execute(
                "SELECT full_sync_pending, last_error, listing_floor_active"
                " FROM sync_state WHERE repo = ?",
                (REPO,),
            ).fetchone()
            pending_rows = conn.execute(
                "SELECT COUNT(*) FROM sync_pending WHERE repo = ?", (REPO,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(state["full_sync_pending"], 1)
        self.assertIsNone(state["last_error"])
        self.assertEqual(state["listing_floor_active"], 0)
        self.assertEqual(pending_rows, 0)

    def test_rejected_adoption_rolls_case_fold_back(self) -> None:
        """Admission refusal cannot leave destination casings partially folded."""
        store = self._store()
        candidate = self._candidate()
        conn = connect(store)
        conn.execute(
            "INSERT INTO sync_state("
            "repo, issues_since, last_full_sync_at, full_sync_pending)"
            " VALUES (?, ?, ?, 1)",
            ("Probe/Carry", "2026-01-10T00:00:00Z", STAMP),
        )
        conn.commit()
        conn.close()
        conn = connect(candidate)
        conn.execute(
            "UPDATE sync_state SET listing_floor_active = 1 WHERE repo = ?",
            (REPO,),
        )
        conn.commit()
        conn.close()
        with self.assertRaises(doctor_module._AdoptionRejected):
            doctor_module.consolidate(
                store, candidate, REPO, validate_winner=True
            )
        conn = connect(store)
        try:
            rows = conn.execute(
                "SELECT repo, full_sync_pending FROM sync_state"
                " WHERE lower(repo) = ? ORDER BY repo",
                (REPO,),
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(
            [(row["repo"], row["full_sync_pending"]) for row in rows],
            [("Probe/Carry", 1), (REPO, 0)],
        )

    def test_post_fold_copy_failure_rolls_case_fold_back(self) -> None:
        """A copy failure after folding restores the original obligations."""
        store = self._store()
        candidate = self._candidate()
        conn = connect(store)
        conn.execute(
            "INSERT INTO sync_state("
            "repo, issues_since, last_full_sync_at, full_sync_pending,"
            " listing_floor, listing_floor_active)"
            " VALUES (?, ?, ?, 1, NULL, 1)",
            ("Probe/Carry", "2026-01-10T00:00:00Z", STAMP),
        )
        conn.execute(
            "INSERT INTO sync_pending(repo, number, reason, computed_at)"
            " VALUES (?, 7, 'torn', ?)",
            ("Probe/Carry", STAMP),
        )
        conn.commit()
        conn.close()
        with mock.patch.object(
            doctor_module,
            "_copy_table",
            side_effect=sqlite3.DatabaseError("forced post-fold copy fault"),
        ):
            with self.assertRaises(doctor_module._UnreadableCandidate):
                doctor_module.consolidate(
                    store, candidate, REPO, validate_winner=True
                )
        conn = connect(store)
        try:
            states = conn.execute(
                "SELECT repo, full_sync_pending, listing_floor,"
                " listing_floor_active FROM sync_state"
                " WHERE lower(repo) = ? ORDER BY repo",
                (REPO,),
            ).fetchall()
            pending = conn.execute(
                "SELECT repo, number, reason FROM sync_pending"
                " WHERE lower(repo) = ?",
                (REPO,),
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(
            [tuple(row) for row in states],
            [("Probe/Carry", 1, None, 1), (REPO, 0, None, 0)],
        )
        self.assertEqual(
            [tuple(row) for row in pending],
            [("Probe/Carry", 7, "torn")],
        )

    def test_doctor_adopts_pre_v12_candidate_after_staged_migration(self) -> None:
        """Admission reads the migrated copy, not the legacy raw schema."""
        store = self._store()
        candidate = self._candidate()
        self._downgrade_sync_state(
            candidate, version=11,
            without={"listing_floor", "listing_floor_active"},
        )
        with mock.patch.object(doctor_module, "candidates", return_value=[candidate]):
            result = doctor_module.doctor(
                None, REPO, store, extra_scans=[], consolidate_flag=True
            )
        self.assertEqual(result["adopted"], str(candidate))

    def test_doctor_adopts_pre_v2_candidate_after_staged_migration(self) -> None:
        """A missing v2 pending marker is restored before admission reads it."""
        store = self._store()
        candidate = self._candidate()
        self._downgrade_sync_state(
            candidate, version=1, without={"full_sync_pending"}
        )
        with mock.patch.object(doctor_module, "candidates", return_value=[candidate]):
            result = doctor_module.doctor(
                None, REPO, store, extra_scans=[], consolidate_flag=True
            )
        self.assertEqual(result["adopted"], str(candidate))

    def test_active_floor_fallback_adopts_and_null_floor_dominates(self) -> None:
        """All-incomplete fallback is positive coverage, not only rejection."""
        store = self._store(floor="2026-01-20T00:00:00Z", active=1)
        candidate = self._candidate(floor=None, active=1)
        with mock.patch.object(doctor_module, "candidates", return_value=[candidate]):
            result = doctor_module.doctor(
                None, REPO, store, extra_scans=[], consolidate_flag=True
            )
        self.assertEqual(result["adopted"], str(candidate))
        conn = connect(store)
        try:
            floor, active = self._floor(conn)
        finally:
            conn.close()
        self.assertIsNone(floor)
        self.assertEqual(active, 1)

    def test_fallback_rechecks_destination_before_replacing_it(self) -> None:
        """A destination that completes after selection wins the race."""
        store = self._store(floor="2026-01-20T00:00:00Z", active=1)
        candidate = self._candidate(floor=None, active=1)
        initial = doctor_module.inspect(candidate, REPO)
        self.assertTrue(initial and initial["listing_floor_active"])
        conn = connect(store)
        conn.execute(
            "UPDATE sync_state SET listing_floor = NULL, listing_floor_active = 0"
            " WHERE repo = ?",
            (REPO,),
        )
        conn.commit()
        conn.close()
        with self.assertRaises(doctor_module._FallbackRejected):
            doctor_module.consolidate(
                store, candidate, REPO, fallback=True, validate_winner=True
            )

    def test_fallback_recheck_counts_case_variant_destination_items(self) -> None:
        """A case-only source mutation cannot bypass the freshness recheck."""
        store = self._store(floor="2026-01-20T00:00:00Z", active=1)
        candidate = self._candidate(floor=None, active=1)
        conn = connect(store)
        conn.execute("UPDATE items SET repo = ? WHERE repo = ?", ("Probe/Carry", REPO))
        conn.execute(
            "UPDATE sync_state SET repo = ?, issues_since = ? WHERE repo = ?",
            ("Probe/Carry", "2026-03-01T00:00:00Z", REPO),
        )
        conn.commit()
        conn.close()
        with self.assertRaises(doctor_module._FallbackRejected):
            doctor_module.consolidate(
                store, candidate, REPO, fallback=True, validate_winner=True
            )

    def test_fallback_candidate_that_loses_floor_before_copy_is_rejected(self) -> None:
        """Fallback admission is tied to the staged active-floor obligation."""
        store = self._store(floor="2026-01-20T00:00:00Z", active=1)
        candidate = self._candidate(floor=None, active=1)
        initial = doctor_module.inspect(candidate, REPO)
        self.assertTrue(initial and initial["listing_floor_active"])
        conn = connect(candidate)
        conn.execute(
            "UPDATE sync_state SET listing_floor_active = 0,"
            " last_error = 'fixture generic incomplete' WHERE repo = ?",
            (REPO,),
        )
        conn.commit()
        conn.close()
        with self.assertRaises(doctor_module._FallbackRejected):
            doctor_module.consolidate(
                store, candidate, REPO, fallback=True, validate_winner=True
            )

    def test_fallback_candidate_that_loses_items_before_copy_is_rejected(self) -> None:
        """A fallback candidate must still be a non-empty corpus at staging."""
        store = self._store(floor="2026-01-20T00:00:00Z", active=1)
        candidate = self._candidate(floor=None, active=1)
        initial = doctor_module.inspect(candidate, REPO)
        self.assertTrue(initial and initial["listing_floor_active"] and initial["items"])
        conn = connect(candidate)
        conn.execute("DELETE FROM items WHERE repo = ?", (REPO,))
        conn.commit()
        conn.close()
        with self.assertRaises(doctor_module._FallbackRejected):
            doctor_module.consolidate(
                store, candidate, REPO, fallback=True, validate_winner=True
            )

    def test_consolidation_refuses_free_foreign_lock_without_claiming_live_sync(self) -> None:
        """A foreign record is protected even when nobody holds the range."""
        store = self._store()
        candidate = self._candidate()
        lock_path = lock_path_for(store)
        record = b"\x00" + json.dumps({
            "pid": 1, "host": "foreign-" + socket.gethostname(), "started_at": "then",
        }).encode("utf-8")
        lock_path.write_bytes(record)
        with mock.patch.object(doctor_module, "candidates", return_value=[candidate]), \
                mock.patch.object(doctor_module, "consolidate") as adopt:
            result = doctor_module.doctor(
                None, REPO, store, extra_scans=[], consolidate_flag=True
            )
        adopt.assert_not_called()
        self.assertIsNone(result["adopted"])
        self.assertEqual(lock_path.read_bytes(), record)
        self.assertEqual(
            result["scanned"][0]["consolidation_refused"], "sync lock unavailable"
        )

    def test_consolidation_refuses_while_sync_lock_is_held(self) -> None:
        """Doctor never races the live writer it is about to replace."""
        store = self._store()
        candidate = self._candidate()
        lock = acquire_sync_lock(store, wait=False)
        self.assertIsNotNone(lock)
        try:
            with mock.patch.object(doctor_module, "candidates", return_value=[candidate]):
                result = doctor_module.doctor(
                    None, REPO, store, extra_scans=[], consolidate_flag=True
                )
        finally:
            assert lock is not None
            lock.release_owned()
        self.assertIsNone(result["adopted"])
        self.assertEqual(
            result["scanned"][0]["consolidation_refused"], "sync lock unavailable"
        )

    def test_cli_reports_corrupt_case_split_destination_without_mutating_it(self) -> None:
        """A malformed live fold is a refusal, not a traceback or adoption."""
        store = self._store()
        candidate = self._candidate()
        conn = connect(store)
        conn.execute(
            "INSERT INTO sync_state("
            "repo, issues_since, last_full_sync_at, full_sync_pending)"
            " VALUES (?, ?, ?, 2)",
            ("Probe/Carry", "2026-01-10T00:00:00Z", STAMP),
        )
        conn.commit()
        conn.close()
        scan = self.scratch / "scan_corrupt_destination"
        scan.mkdir()
        shutil.copy(candidate, scan / "history.db")
        proc = subprocess.run(
            [sys.executable, "-m", "zaxbygraph", "doctor", "--repo", REPO,
             "--db", str(store), "--scan", str(scan), "--consolidate",
             "--format", "json"],
            capture_output=True, env=_child_env(), cwd=str(ROOT), timeout=180,
        )
        envelope = _parse_envelope(proc.stdout) or {}
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertNotIn(b"Traceback", proc.stderr)
        data = envelope.get("data") or {}
        self.assertIsNone(data.get("adopted"))
        self.assertIn("destination", data["scanned"][0]["consolidation_refused"])
        conn = connect(store)
        try:
            states = conn.execute(
                "SELECT repo, full_sync_pending FROM sync_state"
                " WHERE lower(repo) = ? ORDER BY repo",
                (REPO,),
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(
            [tuple(row) for row in states],
            [("Probe/Carry", 2), (REPO, 0)],
        )

    def test_consolidation_creates_a_new_destination_parent_before_locking(self) -> None:
        """A chosen candidate can initialize a previously absent --db parent.

        The doctor lock is deliberately taken before any replacement work, but
        its sidecar lives beside the destination.  Making the parent first is
        therefore part of the non-destructive new-store path, not a retry of
        a failed lock acquisition.
        """
        store = self.scratch / "new" / "nested" / "history.db"
        candidate = self._candidate()
        scan = self.scratch / "scan_new_destination"
        scan.mkdir()
        shutil.copy(candidate, scan / "history.db")
        proc = subprocess.run(
            [sys.executable, "-m", "zaxbygraph", "doctor", "--repo", REPO,
             "--db", str(store), "--scan", str(scan), "--consolidate",
             "--format", "json"],
            capture_output=True, env=_child_env(), cwd=str(ROOT), timeout=180,
        )
        envelope = _parse_envelope(proc.stdout) or {}
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertEqual((envelope.get("data") or {}).get("adopted"), str(scan / "history.db"))
        self.assertTrue(store.is_file())

    def test_identity_check_error_is_reported_and_never_falls_open(self) -> None:
        """A permission/stat fault cannot be reinterpreted as a distinct DB.

        `Path.resolve()` is not an identity check for existing files (hard
        links prove that), and a general OSError can also mean that either
        side became inaccessible.  The candidate must be reported and
        excluded rather than consolidated into the destination.
        """
        store = self._store()
        candidate = self._candidate()
        with (
            mock.patch.object(doctor_module, "candidates", return_value=[candidate]),
            mock.patch.object(Path, "samefile", side_effect=PermissionError("denied")),
        ):
            result = doctor_module.doctor(
                None, REPO, store, extra_scans=[], consolidate_flag=True
            )
        self.assertIsNone(result["adopted"])
        self.assertEqual(len(result["scanned"]), 1)
        entry = result["scanned"][0]
        self.assertTrue(entry["unreadable"])
        self.assertIn("identity check failed", entry["unreadable_reason"])
        self.assertFalse(entry["adopted"])

    def test_stale_active_floor_candidate_cannot_replace_fresher_incomplete_store(self) -> None:
        store = self._store(floor="2026-01-20T00:00:00Z", active=1)
        conn = connect(store)
        conn.execute(
            "UPDATE sync_state SET issues_since = ? WHERE repo = ?",
            ("2026-03-01T00:00:00Z", REPO),
        )
        conn.commit()
        conn.close()
        candidate = self._candidate(floor="2026-01-10T00:00:00Z", active=1)
        scan = self.scratch / "scan_stale"
        scan.mkdir()
        shutil.copy(candidate, scan / "history.db")
        proc = subprocess.run(
            [sys.executable, "-m", "zaxbygraph", "doctor", "--repo", REPO,
             "--db", str(store), "--scan", str(scan), "--consolidate",
             "--format", "json"],
            capture_output=True, env=_child_env(), cwd=str(ROOT), timeout=180,
        )
        envelope = _parse_envelope(proc.stdout) or {}
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertIsNone((envelope.get("data") or {}).get("adopted"))

    def test_active_floor_candidate_cannot_replace_healthy_empty_store(self) -> None:
        """A completed empty corpus is healthy evidence, not fallback fodder."""
        store = self._db("empty_store")
        conn = connect(store)
        conn.execute(
            "INSERT INTO sync_state(repo, issues_since, last_full_sync_at)"
            " VALUES (?, ?, ?)",
            (REPO, STAMP, STAMP),
        )
        conn.commit()
        conn.close()
        candidate = self._candidate(floor="2026-01-10T00:00:00Z", active=1)
        scan = self.scratch / "scan_empty"
        scan.mkdir()
        shutil.copy(candidate, scan / "history.db")
        proc = subprocess.run(
            [sys.executable, "-m", "zaxbygraph", "doctor", "--repo", REPO,
             "--db", str(store), "--scan", str(scan), "--consolidate",
             "--format", "json"],
            capture_output=True, env=_child_env(), cwd=str(ROOT), timeout=180,
        )
        envelope = _parse_envelope(proc.stdout) or {}
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertIsNone((envelope.get("data") or {}).get("adopted"))
        conn = connect(store)
        try:
            self.assertEqual(
                0,
                conn.execute(
                    "SELECT COUNT(*) FROM items WHERE repo = ?", (REPO,)
                ).fetchone()[0],
            )
        finally:
            conn.close()

    def test_active_floor_candidate_cannot_replace_healthy_store(self) -> None:
        """A recoverable candidate is adoptable only as all-incomplete fallback."""
        store = self._store()
        candidate = self._candidate(floor="2026-01-10T00:00:00Z", active=1)
        scan = self.scratch / "scan"
        scan.mkdir()
        shutil.copy(candidate, scan / "history.db")
        proc = subprocess.run(
            [sys.executable, "-m", "zaxbygraph", "doctor", "--repo", REPO,
             "--db", str(store), "--scan", str(scan), "--consolidate",
             "--format", "json"],
            capture_output=True, env=_child_env(), cwd=str(ROOT), timeout=180,
        )
        envelope = _parse_envelope(proc.stdout) or {}
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertIsNone((envelope.get("data") or {}).get("adopted"))
        conn = connect(store)
        try:
            self.assertEqual(
                1,
                conn.execute(
                    "SELECT id FROM items WHERE repo = ? AND number = 1", (REPO,)
                ).fetchone()["id"],
            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
