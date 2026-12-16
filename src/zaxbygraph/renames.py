"""Bounded, branch-scoped traversal of GitHub's recorded rename witnesses."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
import sqlite3

from zaxbygraph.db import _column_exists, _index_exists


# Two names per rename leave room for the repository parameter even on a
# SQLite build with a 999-variable limit. Overflow keeps literal queries usable.
_MAX_RENAMES = 400
_MAX_RETAINED_RENAMES = 400
_MAX_BOUNDARIES = 2400

# (terminal path, branch, boundary ending this generation)
Identity = tuple[str, str, str]


@contextmanager
def read_snapshot(conn: sqlite3.Connection):
    """Pin a multi-statement read without taking ownership of a caller's transaction."""
    owned = not conn.in_transaction
    if owned:
        conn.execute("BEGIN")
    try:
        yield
    finally:
        if owned:
            conn.rollback()


def snapshot_read(fn):
    @wraps(fn)
    def wrapped(conn, *args, **kwargs):
        with read_snapshot(conn):
            return fn(conn, *args, **kwargs)
    return wrapped


@dataclass(frozen=True)
class Boundary:
    time: str
    number: int
    kind: str
    other: str | None = None


def has_previous_path(conn: sqlite3.Connection) -> bool:
    return _column_exists(conn, "pr_files", "previous_path")


def has_file_observation_retained(conn: sqlite3.Connection) -> bool:
    return _column_exists(conn, "pr_files", "file_observation_retained")


class Renames:
    def __init__(self, conn: sqlite3.Connection, repo: str | None) -> None:
        self.paths: set[str] = set()
        self.unresolved: set[str] = set()
        self.retained: set[str] = set()
        self.limited = False
        self._ambiguous: set[Identity] = set()
        self._events: dict[tuple[str, str], list[Boundary]] = {}
        self._times: dict[tuple[str, str], list[str]] = {}
        if not repo or not has_previous_path(conn):
            return

        has_retained_observations = has_file_observation_retained(conn)
        current = " AND f.file_observation_retained=0" if has_retained_observations else ""
        # Keep both lookups bounded by the rename rows when the index is present.
        rename_index = (
            " INDEXED BY idx_pr_files_renames"
            if _index_exists(conn, "idx_pr_files_renames") else ""
        )
        rename_rows = (
            " JOIN items i ON i.repo=f.repo AND i.number=f.number"
            " WHERE f.repo=? AND f.status='renamed' AND i.kind='pr'"
        )

        rows = conn.execute(
            "SELECT f.path, f.previous_path, i.base_ref, i.merged_at, i.number,"
            " f.previous_path_retained FROM pr_files f" + rename_index + rename_rows
            + current + " LIMIT ?",
            (repo, _MAX_RENAMES + 1),
        ).fetchall()
        if has_retained_observations:
            # Historical observations can explain unresolved paths but never
            # create traversal events or consume current path placeholders.
            historical = conn.execute(
                "SELECT f.path, f.previous_path FROM pr_files f" + rename_index + rename_rows +
                " AND f.file_observation_retained=1 ORDER BY f.number, f.path LIMIT ?",
                (repo, _MAX_RETAINED_RENAMES + 1),
            ).fetchall()
            self.limited = len(historical) > _MAX_RETAINED_RENAMES
            for path, previous in historical[:_MAX_RETAINED_RENAMES]:
                names = (path, previous) if previous else (path,)
                self.retained.update(names)
                self.unresolved.update(names)
        if len(rows) > _MAX_RENAMES:
            self.limited = True
            return
        for path, previous, branch, time, number, retained in rows:
            if retained:
                self.retained.add(path)
                if previous:
                    self.retained.add(previous)
                    self.unresolved.add(previous)
                # An older observation cannot establish the PR's latest
                # origin after a refresh that did not answer it.
                previous = None
            if not branch or not time or not previous:
                self.unresolved.add(path)
            if not branch or not time:
                if previous:
                    self.unresolved.add(previous)
                continue
            self.paths.add(path)
            self._record(branch, path, Boundary(time, number, "enter", previous))
            if previous and previous != path:
                self.paths.add(previous)
                self._record(branch, previous, Boundary(time, number, "leave", path))
        if not self.paths:
            return

        names = sorted(self.paths)
        placeholders = ",".join("?" for _ in names)
        cuts = conn.execute(
            "SELECT f.path, f.status, i.base_ref, i.merged_at, i.number"
            " FROM pr_files f JOIN items i ON i.repo=f.repo AND i.number=f.number"
            " WHERE f.repo=? AND i.kind='pr' AND i.merged_at IS NOT NULL"
            " AND i.base_ref IS NOT NULL AND f.status IN ('added','removed')"
            + current +
            f" AND f.path IN ({placeholders}) LIMIT ?",
            (repo, *names, _MAX_BOUNDARIES + 1),
        ).fetchall()
        if len(cuts) > _MAX_BOUNDARIES:
            self.limited = True
            self.paths.clear()
            self._events.clear()
            return
        for path, kind, branch, time, number in cuts:
            if (branch, path) in self._events:
                self._record(branch, path, Boundary(time, number, kind))
        for key, events in self._events.items():
            events.sort(key=lambda event: (event.time, event.number))
            self._times[key] = [event.time for event in events]
        for (branch, path), events in self._events.items():
            counts = Counter(self._times[branch, path])
            for event in events:
                if counts[event.time] == 1:
                    continue
                self._ambiguous.add(self.identity(path, branch, event.time, event.number))
                if event.other:
                    self._ambiguous.add(
                        self.identity(event.other, branch, event.time, event.number)
                    )
                    self._ambiguous.add(
                        self.identity(event.other, branch, event.time, before=True)
                    )

        # An ordinary touch at a boundary's second cannot be ordered against
        # that boundary, even though it is not itself a boundary event.
        boundaries = {
            (path, branch, event.time): event.number
            for (branch, path), events in self._events.items()
            for event in events
        }
        keys = [(*key, number) for key, number in boundaries.items()]
        remaining = _MAX_BOUNDARIES
        for start in range(0, len(keys), 100):
            batch = keys[start:start + 100]
            values = ",".join(["(?,?,?,?)"] * len(batch))
            # Drive from accepted boundaries and the indexed path lookup.
            # Batches stay under SQLite's original 999-variable ceiling.
            ties = conn.execute(
                f"WITH b(path, branch, stamp, number) AS (VALUES {values})"
                " SELECT b.path, b.branch, b.stamp, i.number"
                " FROM b CROSS JOIN pr_files f INDEXED BY idx_pr_files_path"
                " ON f.path=b.path AND f.repo=?"
                " CROSS JOIN items i ON i.repo=f.repo AND i.number=f.number"
                " WHERE i.kind='pr' AND i.base_ref=b.branch AND i.merged_at=b.stamp"
                + current +
                " AND i.number<>b.number LIMIT ?",
                (*[value for key in batch for value in key], repo, remaining + 1),
            ).fetchall()
            remaining -= len(ties)
            if remaining < 0:
                self.limited = True
                self.paths.clear()
                self._events.clear()
                return
            for path, branch, stamp, number in ties:
                equal, _ = self._at(branch, path, stamp)
                self._ambiguous.add(self.identity(path, branch, stamp, number))
                self._ambiguous.add(self.identity(path, branch, stamp, before=True))
                for event in equal:
                    self._ambiguous.add(self.identity(path, branch, stamp, event.number))
                    if event.other:
                        self._ambiguous.add(self.identity(event.other, branch, stamp, event.number))
                        self._ambiguous.add(self.identity(event.other, branch, stamp, before=True))

    def _record(self, branch: str, path: str, event: Boundary) -> None:
        self._events.setdefault((branch, path), []).append(event)

    def _at(self, branch: str, path: str, stamp: str) -> tuple[list[Boundary], int]:
        key = (branch, path)
        times = self._times.get(key, [])
        finish = bisect_right(times, stamp)
        start = bisect_left(times, stamp, hi=finish)
        return self._events.get(key, [])[start:finish], finish

    def identity(
        self, path: str, branch: str | None, stamp: str | None,
        number: int = 0, *, before: bool = False,
    ) -> Identity:
        """Find a terminal generation by following later, unambiguous moves."""
        if not branch or not stamp or (branch, path) not in self._events:
            return path, "", ""

        # A removal row belongs to the generation it ends. An unrelated row
        # sharing the boundary timestamp cannot be put on either side.
        equal, after = self._at(branch, path, stamp)
        if not before and equal:
            if len(equal) != 1 or equal[0].number != number:
                return path, branch, f"{stamp} #{number}"
            if equal[0].kind == "removed":
                return path, branch, stamp
        if before:
            after -= len(equal)

        while True:
            events = self._events[branch, path]
            if after == len(events):
                return path, branch, ""
            event = events[after]
            tied, _ = self._at(branch, path, event.time)
            if len(tied) != 1 or event.kind != "leave" or not event.other:
                return path, branch, event.time
            destination, next_event = self._at(branch, event.other, event.time)
            if len(destination) != 1 or destination[0].number != event.number:
                return path, branch, event.time
            # The next iteration begins strictly after this witnessed move.
            # A genuine rename back to an old spelling therefore terminates.
            path, after = event.other, next_event

    def targets(
        self, conn: sqlite3.Connection, repo: str, path: str,
    ) -> dict[str, Identity]:
        """Choose the latest observed generation of this spelling per branch."""
        if path not in self.paths:
            return {}
        targets: dict[str, Identity] = {}
        for branch, stamp, number in conn.execute(
            "SELECT branch, stamp, number FROM ("
            " SELECT i.base_ref branch, i.merged_at stamp, i.number number,"
            " row_number() OVER (PARTITION BY i.base_ref"
            " ORDER BY i.merged_at DESC, i.number DESC) AS rank"
            " FROM pr_files f JOIN items i ON i.repo=f.repo AND i.number=f.number"
            " WHERE f.repo=? AND f.path=? AND i.kind='pr'"
            + (" AND f.file_observation_retained=0" if _column_exists(conn, "pr_files", "file_observation_retained") else "") +
            " AND i.base_ref IS NOT NULL AND i.merged_at IS NOT NULL)"
            " WHERE rank=1",
            (repo, path),
        ):
            equal, _ = self._at(branch, path, stamp)
            # Prefer the witnessed generation to an unrelated tied touch;
            # the latter remains isolated and ambiguity is reported above.
            if len(equal) == 1 and equal[0].kind == "leave":
                targets[branch] = self.identity(path, branch, stamp, before=True)
            elif len(equal) == 1 and equal[0].kind == "enter":
                targets[branch] = self.identity(path, branch, stamp, equal[0].number)
            else:
                targets[branch] = self.identity(path, branch, stamp, number)

        # A previous spelling may appear only in a rename witness. And if it
        # moved again after its last literal row, use the witnessed generation.
        for (branch, name), events in self._events.items():
            if name != path or not events or branch in targets:
                continue
            event = events[-1]
            if event.kind == "leave":
                targets[branch] = self.identity(path, branch, event.time, before=True)
        return targets

    def evidence(self, path: str, identities: set[Identity]) -> dict:
        """Report a bounded witness list and distinguish unresolved evidence."""
        witnesses = []
        seen = set()
        for (branch, name), events in sorted(self._events.items()):
            for event in events:
                if event.kind != "leave" or not event.other:
                    continue
                key = (branch, name, event.other, event.number)
                if key in seen:
                    continue
                if self.identity(event.other, branch, event.time, event.number) not in identities:
                    continue
                if self.identity(name, branch, event.time, before=True) not in identities:
                    continue
                seen.add(key)
                witnesses.append({
                    "from": name, "to": event.other, "pr": event.number, "base": branch,
                })
        unresolved = path in self.unresolved or any(
            name in self.unresolved for witness in witnesses
            for name in (witness["from"], witness["to"])
        )
        return {
            "witnesses": witnesses[:32],
            "unresolved": unresolved,
            "ambiguous": not self._ambiguous.isdisjoint(identities),
            "retained": path in self.retained or any(
                witness["from"] in self.retained or witness["to"] in self.retained
                for witness in witnesses
            ),
            "limited": self.limited or len(witnesses) > 32,
        }
