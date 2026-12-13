"""AC6 — every truth instance must be attributed to exactly one stage.

RED at base, GREEN after the fix.

The defect (issue #157 AC2 / root cause RC4): ``_eval_triage`` counts a
truth endpoint only when it lands inside the truncated ranked pool
(``truth = {n for n in info["scoreable"] if n in set(pool)}``). Every other
fate — the case skipped for an unparseable ``created_at``, the endpoint
dropped by a control, the endpoint gated out of ``ranked``, the endpoint
cut by the candidate ceiling, the endpoint simply absent — converges into
the one silent ``scoreable: False`` bucket. A reader cannot tell a hit
from each distinct loss kind, and no invariant counts every truth instance
once.

This file freezes the trace Assumption 2 shape:

* ``data["attribution"]`` carries a per-instance stage mapping into
  exactly the AC-named stages ``hit | missing | gated | anchorless |
  ranked_out | unassigned``, plus ``exactly_once: true`` and per-stage
  ``counts``;
* the stages PARTITION the truth set: the attributed IDENTITIES are
  exactly the store's truth identities (the union of the GitHub-reported
  ``closes`` stream and the admissible ``closes_keyword`` stream), each
  appearing exactly once;
* every stage is exercised by the fixture (the mapping is
  discriminating, not a single bucket) AND every fixture instance is
  pinned to the stage its own lifecycle observable produces;
* ``data["disclosures"]`` discloses THREE INDEPENDENT facts — the empty
  denominators, the baselines and the candidate ceilings — each under its
  own named key, each independently assertable;
* the refusal is preserved when NOTHING is eligible, and the diagnostics
  are still reachable on the refusal;
* every eval mode carries the same reconciliation core, and every mode's
  attribution identifies EXACTLY that mode's own store truth (the
  per-mode truth adapters, not a triage-shaped projection).

The truth sets are derived from the store itself, so the check never
trusts the payload's own idea of how many instances exist.

The frozen disclosure contract (a disclosure block is a MAPPING; the three
facts are named, so each can be asserted on its own):

``disclosures["empty_denominators"]``
    A mapping over the four ``EVAL_MODES``. Each mode's entry resolves to
    that mode's denominator as an int. A mode whose truth set is EMPTY is
    reported as ``0`` — reported, not omitted — and a mode with truth
    reports a positive denominator. Either shape is accepted per entry:
    ``{"similar": 0}`` or ``{"similar": {"denominator": 0, "reason": ...}}``.

``disclosures["baselines"]``
    A mapping carrying each mode's same-geometry baseline (the triage
    mode's ``lowest_number_first``), either as a number or as a mapping
    of the baseline's metric values. The disclosed value must not
    contradict the payload's own ``baselines`` block. Where there is no
    replayed pool the baseline is disclosed as ``None`` WITH a reason.

``disclosures["candidate_ceilings"]``
    A mapping carrying the candidate ceiling's LIMIT (an int > 0) and
    whether it bound a case (a bool, or the list of cases it bound).

probe: (base, worktree b5b8b13, PYTHONPATH bound to this checkout)
probe: PYTHONPATH="src;tests" python -m pytest tests/test_eval_pool_attribution.py -q
probe: exit 1 - 15 failed. AC6-ATTRIBUTION-BLOCK: the eval payload
probe:   carries no `attribution` block; the payload lists 8 fix-PR
probe:   cases of which only 5 are scoreable, so three truth
probe:   instances leave the denominator without a stage. The
probe:   identity, exactly-once, stage-coverage, stage-mapping,
probe:   zero-eligible and per-mode checks fail with their own tags.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import zaxbygraph
from fixtures import REPO, FakeGitHubSource, issue, pr_file, pull
from fixtures_eval import _insert_edge
from zaxbygraph.db import connect, init_schema
from zaxbygraph.evaluate import EVAL_MODES, NoGroundTruthError, run_eval
from zaxbygraph.sync import sync_repo

#: The AC-named stage vocabulary (trace Assumption 2).
STAGES = ("hit", "missing", "gated", "anchorless", "ranked_out", "unassigned")
#: The one truth pair the fixture reports through BOTH provenance streams
#: (the GitHub-reported closes edge AND an admissible closes_keyword) — the
#: union is one pair, so it must be attributed exactly once.
DUAL_STREAM_PR = 27
DUAL_STREAM_ISSUE = 17
#: The truth pair reported ONLY by the admissible keyword stream.
KEYWORD_ONLY_PR = 28
KEYWORD_ONLY_ISSUE = 18
#: The per-instance stage every fixture instance must carry, keyed by its
#: (fix PR, issue) identity. The labels are the OBSERVABLE outcome of each
#: instance's lifecycle, not the implementation's stage-source internals:
#:
#:   21:11 hit         - ranks inside the measured window;
#:   22:12 missing     - the fix PR has no parseable created_at (skipped);
#:   23:13 gated       - the issue is locked (gated out of the rows);
#:   24:14 unassigned  - the issue was created AFTER its fix PR;
#:   25:15 ranked_out  - it ranks, but BELOW the measured window;
#:   26:16 anchorless  - it ranks with NO derived evidence at all;
#:   27:17 hit         - dual-stream pair (closes UNION closes_keyword);
#:   28:18 hit         - keyword-only pair.
EXPECTED_STAGES = {
    (21, 11): "hit",
    (22, 12): "missing",
    (23, 13): "gated",
    (24, 14): "unassigned",
    (25, 15): "ranked_out",
    (26, 16): "anchorless",
    (27, 17): "hit",
    (28, 18): "hit",
}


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


def _instant(text: str | None):
    """The parsed instant of a stored stamp, or None."""
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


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
    """Eight merged fix PRs, each closing one issue, with one DISTINCT
    outcome per case:

    * 21 -> 11: a plain hit (the issue ranks inside the measured window);
    * 22 -> 12: the fix PR carries no parseable created_at, so the case is
      SKIPPED (the instance is missing);
    * 23 -> 13: the issue is LOCKED, so the triage gates it out of the
      ranked rows (the instance is gated);
    * 24 -> 14: the issue was created AFTER its fix PR, so the as-of
      control drops the endpoint (the instance is unassigned);
    * 25 -> 15: the issue ranks, but BELOW the measured window (the
      instance is ranked out);
    * 26 -> 16: the issue ranks with NO derived evidence at all (no path,
      label, comment or neighbour) (the instance is anchorless);
    * 27 -> 17: the pair is reported by BOTH provenance streams;
    * 28 -> 18: the pair is reported ONLY by the admissible keyword
      stream.

    Issues 17 and 18 carry real comments (dated before every replay
    cutoff), so they rank INSIDE the measured window while issue 15
    ranks below it. The window membership is what separates a hit from
    a window miss, so the fixture pins it explicitly instead of leaving
    it to a tie-break.
    """
    src = FakeGitHubSource()
    src.add_pr(
        issue(5, title="vocab", body="", kind="pr",
              created_at="2027-01-01T00:00:00Z"),
        _merged_pull(5, "2027-01-03T00:00:00Z"),
        files=[pr_file("src/one.py"), pr_file("src/two.py")],
    )
    total = 8
    for i in range(total):
        body = "refs src/one.py:1:1"
        labels = [{"name": "bug", "color": "ff0000"}]
        if i == 5:  # issue 16: no derived evidence at all
            body = ""
            labels = []
        src.add_issue(
            issue(
                11 + i,
                title=f"fault {i}",
                body=body,
                labels=labels,
                created_at=f"2027-01-04T{i:02d}:00:00Z",
            )
        )
    for i in range(total):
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
    # Demand: issues 17 and 18 carry real comments, dated before every
    # replay cutoff, so they rank inside the measured window.
    for number in (DUAL_STREAM_ISSUE, KEYWORD_ONLY_ISSUE):
        for k in range(3):
            src.comment_on(number, f"still broken ({k})", author="bob")
    sync_repo(conn, src, REPO)
    for i in range(total):
        if i == 7:
            # Case 28's pair rides ONLY the admissible keyword stream.
            continue
        _insert_edge(conn, REPO, 21 + i, "closes", 11 + i, source="closing_ref")
    # Case 22: the fix PR has no usable created_at (the evaluator skips it).
    conn.execute(
        "UPDATE items SET created_at = NULL WHERE repo = ? AND number = ?",
        (REPO, 22),
    )
    # Case 23: the truth issue is LOCKED (the triage gates it out).
    conn.execute(
        "UPDATE items SET locked = 1 WHERE repo = ? AND number = ?", (REPO, 13)
    )
    # Case 24: the truth issue was created AFTER its fix PR (the as-of
    # control drops the endpoint).
    conn.execute(
        "UPDATE items SET created_at = '2027-02-01T00:00:00Z'"
        " WHERE repo = ? AND number = ?",
        (REPO, 14),
    )
    # Case 27: the pair rides BOTH provenance streams (the union is one
    # pair - it must be attributed exactly once).
    conn.execute(
        "INSERT INTO edges (repo, src_type, src_id, rel, dst_type, dst_id,"
        " confidence, evidence, source) VALUES (?, 'item', ?, 'closes_keyword',"
        " 'item', ?, 'EXTRACTED', 'body@fix', 'keyword')",
        (REPO, str(DUAL_STREAM_PR), str(DUAL_STREAM_ISSUE)),
    )
    # Case 28: the pair rides ONLY the admissible keyword stream.
    conn.execute(
        "INSERT INTO edges (repo, src_type, src_id, rel, dst_type, dst_id,"
        " confidence, evidence, source) VALUES (?, 'item', ?, 'closes_keyword',"
        " 'item', ?, 'EXTRACTED', 'body@fix', 'keyword')",
        (REPO, str(KEYWORD_ONLY_PR), str(KEYWORD_ONLY_ISSUE)),
    )
    _pin_synced_at(conn)
    conn.commit()


def _build_multimode_store(conn) -> None:
    """A store where ALL FOUR eval modes carry ground truth: a
    reciprocal duplicate_of pair (the similar mode), a merged PR closing
    TWO issues (the bundle mode's truth PAIRS), a merged PR closing one
    issue (the triage mode) and merged PR files (the localize mode).

    The geometry is chosen so that each mode's truth is unambiguous:

    * the two duplicate issues carry the SAME created_at, so BOTH
      directions of the duplicate pair are visible at each other's
      cutoff and both are scored (the similar truth is the reciprocal
      pair set);
    * the vocabulary PR touches the fix PR's paths as well, so every
      touched file is REACHABLE in the localize candidate pool and the
      scored truth equals the store's touched-file truth.
    """
    src = FakeGitHubSource()
    src.add_pr(
        issue(5, title="vocab", body="", kind="pr",
              created_at="2027-01-01T00:00:00Z"),
        _merged_pull(5, "2027-01-03T00:00:00Z"),
        files=[pr_file("src/one.py"), pr_file("src/two.py"),
               pr_file("src/patch.py")],
    )
    src.add_issue(
        issue(11, title="fault one", body="refs src/one.py:1:1",
              labels=[{"name": "bug", "color": "ff0000"}],
              created_at="2027-01-04T00:00:00Z")
    )
    src.add_issue(
        issue(12, title="fault two", body="refs src/two.py:1:1",
              labels=[{"name": "bug", "color": "ff0000"}],
              created_at="2027-01-04T01:00:00Z")
    )
    src.add_issue(
        issue(22, title="fault one again", body="refs src/one.py:2:2",
              labels=[{"name": "bug", "color": "ff0000"}],
              created_at="2027-01-04T00:00:00Z")
    )
    src.add_pr(
        issue(21, title="Fix both faults", body="", kind="pr",
              created_at="2027-01-06T00:00:00Z"),
        _merged_pull(21, "2027-01-07T00:00:00Z"),
        files=[pr_file("src/one.py"), pr_file("src/patch.py")],
    )
    sync_repo(conn, src, REPO)
    _insert_edge(conn, REPO, 21, "closes", 11, source="closing_ref")
    _insert_edge(conn, REPO, 21, "closes", 12, source="closing_ref")
    # The similar mode's ground truth: a duplicate_of pair (reciprocal).
    _insert_edge(conn, REPO, 22, "duplicate_of", 11, source="link")
    _pin_synced_at(conn)
    conn.commit()


# ==== the store-derived truth (the check's own oracle) =======================


def _merged_fix_pr_truth(conn) -> dict:
    """``pr -> closed issues`` for every merged fix PR, under closes UNION
    the admissible closes_keyword stream (the ``_fix_pr_cases`` semantics:
    a keyword closure is admissible only when its evidence is a PR body
    or a retained commit message - never an issue body or a comment)."""
    gh: dict = {}
    for row in conn.execute(
        "SELECT CAST(e.src_id AS INTEGER) AS pr, CAST(e.dst_id AS INTEGER) AS n"
        " FROM edges e JOIN items i ON i.repo = e.repo"
        " AND i.number = CAST(e.src_id AS INTEGER)"
        " WHERE e.repo = ? AND e.src_type = 'item' AND e.dst_type = 'item'"
        " AND e.rel = 'closes' AND i.kind = 'pr' AND i.merged_at IS NOT NULL",
        (REPO,),
    ):
        gh.setdefault(int(row["pr"]), set()).add(int(row["n"]))
    kw: dict = {}
    for row in conn.execute(
        "SELECT CAST(e.src_id AS INTEGER) AS pr, CAST(e.dst_id AS INTEGER) AS n"
        " FROM edges e JOIN items i ON i.repo = e.repo"
        " AND i.number = CAST(e.src_id AS INTEGER)"
        " WHERE e.repo = ? AND e.src_type = 'item' AND e.dst_type = 'item'"
        " AND e.rel = 'closes_keyword' AND e.source = 'keyword'"
        " AND i.kind = 'pr' AND i.merged_at IS NOT NULL"
        " AND (e.evidence LIKE 'body@%' OR e.evidence LIKE 'commit %')",
        (REPO,),
    ):
        kw.setdefault(int(row["pr"]), set()).add(int(row["n"]))
    out = {}
    for pr in set(gh) | set(kw):
        out[pr] = gh.get(pr, set()) | kw.get(pr, set())
    return out


def _triage_truth(conn) -> set:
    """The triage mode's truth instances: every closed issue of every merged
    fix PR, as ``(pr, issue)``."""
    return {
        (pr, issue)
        for pr, closed in _merged_fix_pr_truth(conn).items()
        for issue in closed
    }


def _bundle_truth(conn) -> set:
    """The bundle mode's truth instances: the co-member PAIRS of every
    merged fix PR that closes at least two issues, as ``(pr, issue_a,
    issue_b)`` with ``issue_a < issue_b``."""
    out = set()
    for pr, closed in _merged_fix_pr_truth(conn).items():
        if len(closed) < 2:
            continue
        ordered = sorted(closed)
        for index, first in enumerate(ordered):
            for second in ordered[index + 1:]:
                out.add((pr, first, second))
    return out


def _similar_truth(conn) -> set:
    """The similar mode's truth instances: the reciprocal duplicate_of
    partners, as ``(target, partner)``, restricted to the partners that
    are VISIBLE at the target's cutoff (the partner's created_at at or
    before the target's) - the same visibility rule the harness applies
    before it scores a partner."""
    pairs: dict = {}
    for row in conn.execute(
        "SELECT src_id, dst_id FROM edges WHERE repo = ?"
        " AND src_type = 'item' AND dst_type = 'item' AND rel = 'duplicate_of'",
        (REPO,),
    ):
        try:
            src, dst = int(row["src_id"]), int(row["dst_id"])
        except (TypeError, ValueError):
            continue
        pairs.setdefault(src, set()).add(dst)
        pairs.setdefault(dst, set()).add(src)
    created = {
        int(row["number"]): row["created_at"]
        for row in conn.execute(
            "SELECT number, created_at FROM items WHERE repo = ?", (REPO,)
        )
    }
    out = set()
    for target, partners in pairs.items():
        target_at = _instant(created.get(target))
        if target_at is None:
            continue
        for partner in partners:
            partner_at = _instant(created.get(partner))
            if partner_at is not None and partner_at <= target_at:
                out.add((target, partner))
    return out


def _localize_truth(conn) -> set:
    """The localize mode's truth instances: every merged fix PR's touched
    files, as ``(pr, path)``. The multimode fixture makes every touched
    file reachable in the candidate pool (the vocabulary PR touches the
    same paths before the cutoff), so the scored truth and the store's
    touched-file truth coincide and the check never has to re-derive the
    pool."""
    out = set()
    for row in conn.execute(
        "SELECT pf.number AS pr, pf.path AS path FROM pr_files pf"
        " JOIN items i ON i.repo = pf.repo AND i.number = pf.number"
        " WHERE pf.repo = ? AND i.merged_at IS NOT NULL"
        " AND (pf.status IS NULL OR pf.status != 'removed')",
        (REPO,),
    ):
        pr = int(row["pr"])
        if pr in _merged_fix_pr_truth(conn):
            out.add((pr, str(row["path"]).replace("\\", "/")))
    return out


# ==== the payload readers ====================================================


def _records(attribution: dict) -> list:
    """The per-instance records, tolerant of the two natural encodings (a
    LIST of per-instance records - the plan's mandated form - or a mapping
    from instance key to stage)."""
    raw = attribution.get("stages")
    out = []
    if isinstance(raw, list):
        for record in raw:
            if isinstance(record, dict):
                out.append(record)
        return out
    if isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, dict):
                record = dict(value)
                record.setdefault("instance", key)
                out.append(record)
            else:
                out.append({"instance": key, "stage": value})
    return out


def _identity(record: dict) -> tuple:
    """The instance identity of one record: the numeric identity fields it
    carries, in a canonical order."""
    parts = []
    for key in ("pr", "issue", "partner", "target", "other"):
        value = record.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            parts.append(value)
        elif isinstance(value, str) and value.isdigit():
            parts.append(int(value))
    if parts:
        return tuple(parts)
    instance = record.get("instance")
    text = str(instance)
    digits = [
        int(chunk)
        for chunk in text.replace(":", " ").split()
        if chunk.isdigit()
    ]
    return tuple(digits) if digits else (text,)


def _stage_counts(records: list) -> dict:
    counts = {}
    for record in records:
        stage = record.get("stage")
        counts[stage] = counts.get(stage, 0) + 1
    return counts


def _int_field(record: dict, names) -> int | None:
    """The first int-valued field among ``names``."""
    for name in names:
        value = record.get(name)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    return None


def _instance_parts(record: dict) -> list:
    """The ':'-separated parts of the record's instance key."""
    return [part for part in str(record.get("instance", "")).split(":") if part != ""]


def _mode_identities(mode: str, records: list, tag: str) -> list:
    """The identity of every record, in the shape the mode's truth uses:

    * ``triage``  -> ``(pr, issue)``;
    * ``bundle``  -> ``(pr, issue_a, issue_b)`` (the co-member pair);
    * ``similar`` -> ``(target, partner)``;
    * ``localize``-> ``(pr, path)``.

    A record may carry the identity in named fields or in its instance
    key; a record that carries neither is a tagged failure.
    """
    out = []
    for record in records:
        parts = _instance_parts(record)
        if mode == "triage":
            pr = _int_field(record, ("pr", "case", "src"))
            issue = _int_field(record, ("issue", "dst", "target"))
            if pr is None or issue is None:
                numbers = [int(p) for p in parts if p.isdigit()]
                if len(numbers) >= 2:
                    pr, issue = numbers[0], numbers[1]
            if pr is None or issue is None:
                raise AssertionError(
                    f"{tag}: a record carries no (pr, issue) identity: {record!r}"
                )
            out.append((pr, issue))
        elif mode == "bundle":
            pr = _int_field(record, ("pr", "case", "src"))
            pair = None
            issues = record.get("issues")
            if isinstance(issues, (list, tuple)) and len(issues) == 2:
                pair = sorted(int(i) for i in issues)
            elif "issue_a" in record and "issue_b" in record:
                pair = sorted(
                    [int(record["issue_a"]), int(record["issue_b"])]
                )
            if pr is None or pair is None:
                numbers = [int(p) for p in parts if p.isdigit()]
                if len(numbers) >= 3:
                    pr = numbers[0]
                    pair = sorted(numbers[1:3])
            if pr is None or pair is None:
                raise AssertionError(
                    f"{tag}: a record carries no (pr, issue_a, issue_b)"
                    f" identity: {record!r}"
                )
            out.append((pr, pair[0], pair[1]))
        elif mode == "similar":
            target = _int_field(record, ("target", "pr", "src"))
            partner = _int_field(record, ("partner", "issue", "dst"))
            if target is None or partner is None:
                numbers = [int(p) for p in parts if p.isdigit()]
                if len(numbers) >= 2:
                    target, partner = numbers[0], numbers[1]
            if target is None or partner is None:
                raise AssertionError(
                    f"{tag}: a record carries no (target, partner) identity:"
                    f" {record!r}"
                )
            out.append((target, partner))
        elif mode == "localize":
            pr = _int_field(record, ("pr", "case", "src"))
            path = record.get("path")
            if not isinstance(path, str):
                path = None
            if pr is None or path is None:
                numbers = [int(p) for p in parts if p.isdigit()]
                if numbers:
                    pr = numbers[0]
                others = [p for p in parts if not p.isdigit()]
                if others:
                    path = others[0]
            if pr is None or path is None:
                raise AssertionError(
                    f"{tag}: a record carries no (pr, path) identity: {record!r}"
                )
            out.append((pr, path))
        else:
            raise AssertionError(f"{tag}: unknown eval mode {mode!r}")
    return out


# ==== the disclosure readers =================================================


def _disclosure_block(payload: dict, key: str, tag: str) -> dict:
    """The named disclosure fact, as a mapping."""
    disclosures = payload.get("disclosures")
    if not isinstance(disclosures, dict):
        raise AssertionError(
            f"{tag}: the payload's `disclosures` block is not a mapping of"
            f" named facts (got {type(disclosures).__name__}) - the empty"
            " denominators, the baselines and the candidate ceilings are"
            " disclosed INDEPENDENTLY, each under its own key"
        )
    if key not in disclosures:
        raise AssertionError(
            f"{tag}: the disclosures block carries no {key!r} fact - the"
            " three facts are disclosed independently, so one of them"
            " cannot stand in for another"
        )
    block = disclosures[key]
    if not isinstance(block, dict):
        raise AssertionError(
            f"{tag}: the {key!r} disclosure is not a mapping (got"
            f" {type(block).__name__})"
        )
    return block


def _mode_entry(block, mode: str, _depth: int = 0):
    """The entry of one eval mode inside a disclosure block: the mode name
    as a key, or a record carrying a ``mode`` field (searched one level
    down as well, so a ``{"denominators": {...}}`` wrapper is still read)."""
    if _depth > 3:
        return None
    if isinstance(block, dict):
        if mode in block:
            return block[mode]
        for value in block.values():
            if isinstance(value, dict) and value.get("mode") == mode:
                return value
            if isinstance(value, (list, tuple)):
                for item in value:
                    if isinstance(item, dict) and item.get("mode") == mode:
                        return item
        for value in block.values():
            if isinstance(value, (dict, list, tuple)):
                found = _mode_entry(value, mode, _depth + 1)
                if found is not None:
                    return found
    elif isinstance(block, (list, tuple)):
        for item in block:
            if isinstance(item, dict) and item.get("mode") == mode:
                return item
    return None


def _denominator(entry) -> int | None:
    """The denominator an entry reports, as an int (or None)."""
    if isinstance(entry, bool):
        return None
    if isinstance(entry, int):
        return entry
    if isinstance(entry, dict):
        for key in (
            "denominator", "count", "value", "n", "total", "eligible", "size",
        ):
            value = entry.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


#: The "not disclosed at all" marker: a disclosed value may legitimately be
#: ``None`` (the baseline of a run with no replayed pool), so the readers
#: must tell "absent" from "present and None".
_MISSING = object()


def _find_named(obj, name: str):
    """The first value stored under ``name`` anywhere inside ``obj``, or
    ``_MISSING`` when the name is not disclosed at all."""
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        for value in obj.values():
            found = _find_named(value, name)
            if found is not _MISSING:
                return found
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            found = _find_named(value, name)
            if found is not _MISSING:
                return found
    return _MISSING


def _numbers_in(obj) -> list:
    """Every number inside ``obj``."""
    out = []
    if isinstance(obj, bool):
        return out
    if isinstance(obj, (int, float)):
        return [obj]
    if isinstance(obj, dict):
        for value in obj.values():
            out.extend(_numbers_in(value))
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            out.extend(_numbers_in(value))
    return out


def _ceiling_summary(block) -> tuple:
    """``(limits, bounds)`` reported inside a candidate-ceilings block: the
    ceiling limits (ints) and whether each ceiling bound a case (bools)."""
    limits: list = []
    bounds: list = []
    limit_keys = (
        "limit", "limit_value", "pool_cap", "cap", "ceiling", "max_rows",
        "top_k",
    )
    bound_keys = (
        "bound", "bounded", "truncated", "did_bind", "applied", "hit",
    )
    case_keys = ("cases", "bound_cases", "truncated_cases", "hit_cases")

    def scan(obj) -> None:
        if isinstance(obj, dict):
            for key, value in obj.items():
                name = str(key).lower()
                if name in limit_keys and isinstance(value, int) \
                        and not isinstance(value, bool):
                    limits.append(value)
                elif name in bound_keys and isinstance(value, bool):
                    bounds.append(value)
                elif name in case_keys and isinstance(value, (list, tuple)):
                    bounds.append(bool(value))
            for value in obj.values():
                scan(value)
        elif isinstance(obj, (list, tuple)):
            for value in obj:
                scan(value)

    scan(block)
    return limits, bounds


def _reason_text(obj) -> str | None:
    """The first non-empty reason string inside ``obj``."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if str(key).lower() in ("reason", "reasons", "why", "explanation"):
                if isinstance(value, str) and value.strip():
                    return value
                if isinstance(value, dict):
                    for inner in value.values():
                        if isinstance(inner, str) and inner.strip():
                            return inner
        for value in obj.values():
            found = _reason_text(value)
            if found:
                return found
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            found = _reason_text(value)
            if found:
                return found
    return None


class EvalPoolAttributionTest(unittest.TestCase):
    """AC6: the stages partition the truth set, and the counts reconcile."""

    @classmethod
    def setUpClass(cls) -> None:
        _assert_tree_under_test()
        cls._td = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls._td.name) / "attrib.db"
        cls.conn = connect(cls.db_path)
        init_schema(cls.conn)
        _build_store(cls.conn)
        cls.truth = _triage_truth(cls.conn)
        cls.payload = run_eval(cls.conn, REPO, "triage")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.conn.close()
        cls._td.cleanup()

    def _attribution(self, payload=None) -> dict:
        """The attribution block, or a tagged failure."""
        payload = self.payload if payload is None else payload
        self.assertIn(
            "attribution",
            payload,
            "AC6-ATTRIBUTION-BLOCK: the eval payload carries no `attribution`"
            " block — the loss stages are not attributed",
        )
        attribution = payload["attribution"]
        self.assertIsInstance(attribution, dict, "AC6-ATTRIBUTION-BLOCK")
        self.assertIn(
            "exactly_once",
            attribution,
            "AC6-ATTRIBUTION-BLOCK: the attribution block carries no"
            " `exactly_once` flag",
        )
        self.assertTrue(
            attribution["exactly_once"],
            "AC6-EXACTLY-ONCE: the attribution block does not claim that every"
            " truth instance is attributed exactly once",
        )
        return attribution

    def test_attribution_block_exists(self) -> None:
        """The payload must carry the attribution block."""
        self._attribution()

    def test_attribution_partitions_the_truth_set(self) -> None:
        """The attributed identities ARE the store's truth identities."""
        attribution = self._attribution()
        records = _records(attribution)
        self.assertTrue(
            records,
            "AC6-STAGE-MAPPING: the attribution block carries no per-instance"
            " records",
        )
        attributed = {_identity(record) for record in records}
        expected = {(pr, issue) for pr, issue in self.truth}
        self.assertEqual(
            attributed,
            expected,
            "AC6-TRUTH-PARTITION: the attributed identities are not the"
            " store's truth identities (the union of the closes and the"
            " admissible closes_keyword streams)",
        )
        self.assertEqual(
            len(records),
            len(expected),
            "AC6-EXACTLY-ONCE: the attribution carries"
            f" {len(records)} records for {len(expected)} truth instances —"
            " an instance must be attributed exactly once",
        )

    def test_no_truth_instance_is_attributed_twice(self) -> None:
        """A pair reported by BOTH provenance streams is ONE instance."""
        attribution = self._attribution()
        records = _records(attribution)
        seen = set()
        duplicates = []
        for record in records:
            identity = _identity(record)
            if identity in seen:
                duplicates.append(identity)
            seen.add(identity)
        self.assertEqual(
            duplicates,
            [],
            "AC6-EXACTLY-ONCE: the same truth instance was attributed more"
            f" than once: {duplicates} (the closes and the admissible"
            " closes_keyword streams are ONE fact)",
        )
        dual = (DUAL_STREAM_PR, DUAL_STREAM_ISSUE)
        self.assertIn(
            dual,
            seen,
            "AC6-TRUTH-PARTITION: the pair reported by both provenance"
            " streams is not attributed at all",
        )

    def test_every_stage_is_exercised(self) -> None:
        """The mapping must discriminate the losses, not collapse them."""
        attribution = self._attribution()
        records = _records(attribution)
        counts = _stage_counts(records)
        for stage in STAGES:
            self.assertIn(
                stage,
                counts,
                "AC6-STAGE-COVERAGE: the attribution never uses the"
                f" {stage!r} stage — the fixture exercises every stage",
            )
            self.assertGreater(
                counts[stage],
                0,
                f"AC6-STAGE-COVERAGE: the {stage!r} stage carries no instance",
            )
        for record in records:
            self.assertIn(
                record.get("stage"),
                STAGES,
                "AC6-STAGE-VOCABULARY: an instance is attributed to a stage"
                f" outside {STAGES}",
            )

    def test_each_instance_carries_its_expected_stage(self) -> None:
        """Every fixture instance lands on the stage its own lifecycle
        observable produces (the plan's per-instance mapping)."""
        attribution = self._attribution()
        records = _records(attribution)
        stages = {}
        for record in records:
            stages[_identity(record)] = record.get("stage")
        for identity, expected in sorted(EXPECTED_STAGES.items()):
            self.assertIn(
                identity,
                stages,
                "AC6-STAGE-MAPPING: the instance"
                f" {identity[0]}:{identity[1]} is not attributed at all —"
                " every truth instance carries a stage",
            )
            self.assertEqual(
                stages[identity],
                expected,
                f"AC6-STAGE-MAPPING: the instance {identity[0]}:{identity[1]}"
                f" is attributed to {stages[identity]!r}, not {expected!r}"
                " (its own lifecycle observable decides the stage)",
            )

    def test_counts_reconcile_with_the_mapping(self) -> None:
        """The per-stage counts must add up to the attributed instances."""
        attribution = self._attribution()
        records = _records(attribution)
        counts = attribution.get("counts")
        if not isinstance(counts, dict):
            counts = attribution.get("stage_counts")
        self.assertIsInstance(
            counts, dict, "AC6-COUNTS: the attribution block carries no counts"
        )
        for stage, count in counts.items():
            self.assertIn(
                stage,
                STAGES,
                f"AC6-STAGE-VOCABULARY: counts carry the unknown stage"
                f" {stage!r}",
            )
            self.assertIsInstance(count, int, "AC6-COUNTS: a stage count is not an int")
        self.assertEqual(
            sum(counts.values()),
            len(records),
            "AC6-COUNTS: the per-stage counts do not reconcile with the"
            " per-instance records",
        )
        self.assertEqual(
            dict(counts),
            _stage_counts(records),
            "AC6-COUNTS: the per-stage counts disagree with the instances"
            " actually attributed to each stage",
        )

    def test_disclosures_report_the_empty_denominators(self) -> None:
        """The empty denominators are disclosed INDEPENDENTLY: every eval
        mode is named, and a mode with no truth is reported as zero rather
        than omitted."""
        tag = "AC6-EMPTY-DENOMINATORS"
        block = _disclosure_block(self.payload, "empty_denominators", tag)
        truth = {
            "triage": _triage_truth(self.conn),
            "similar": _similar_truth(self.conn),
            "localize": _localize_truth(self.conn),
            "bundle": _bundle_truth(self.conn),
        }
        zeros = 0
        positives = 0
        for mode in EVAL_MODES:
            entry = _mode_entry(block, mode)
            self.assertIsNotNone(
                entry,
                f"{tag}: the disclosures name no denominator for the"
                f" {mode!r} mode — an empty denominator is REPORTED (as 0),"
                " never omitted",
            )
            denominator = _denominator(entry)
            self.assertIsNotNone(
                denominator,
                f"{tag}: the {mode!r} denominator is not an integer"
                f" (got {entry!r})",
            )
            self.assertGreaterEqual(
                denominator,
                0,
                f"{tag}: the {mode!r} denominator is negative ({denominator})",
            )
            if truth[mode]:
                self.assertGreater(
                    denominator,
                    0,
                    f"{tag}: the {mode!r} mode has {len(truth[mode])} store"
                    " truth instances, but its disclosed denominator is"
                    f" {denominator}",
                )
                positives += 1
            else:
                self.assertEqual(
                    denominator,
                    0,
                    f"{tag}: the {mode!r} mode has no store truth, but its"
                    f" disclosed denominator is {denominator} (an empty"
                    " denominator is reported as 0)",
                )
                zeros += 1
        self.assertGreater(
            zeros,
            0,
            f"{tag}: no mode reports an empty denominator — the fixture's"
            " similar and bundle modes have no truth at all",
        )
        self.assertGreater(
            positives,
            0,
            f"{tag}: every mode reports an empty denominator — the"
            " disclosure must distinguish the empty ones from the measured"
            " ones",
        )

    def test_disclosures_report_the_baselines(self) -> None:
        """The same-geometry baselines are disclosed INDEPENDENTLY, and the
        disclosed value must not contradict the payload's own baseline."""
        tag = "AC6-BASELINES"
        block = _disclosure_block(self.payload, "baselines", tag)
        entry = _find_named(block, "lowest_number_first")
        self.assertIsNot(
            entry,
            _MISSING,
            f"{tag}: the disclosures carry no `lowest_number_first` baseline"
            " — the baseline the triage mode measures against is disclosed"
            " on its own",
        )
        disclosed = _numbers_in(entry)
        self.assertTrue(
            disclosed,
            f"{tag}: the disclosed baseline carries no value ({entry!r})",
        )
        payload_baseline = (self.payload.get("baselines") or {}).get(
            "lowest_number_first"
        )
        self.assertIsInstance(
            payload_baseline,
            dict,
            f"{tag}: the payload carries no `lowest_number_first` baseline"
            " block to compare the disclosure against",
        )
        expected = _numbers_in(payload_baseline)
        self.assertTrue(
            expected,
            f"{tag}: the payload's own baseline block carries no value"
            f" ({payload_baseline!r})",
        )
        for number in disclosed:
            self.assertIn(
                number,
                expected,
                f"{tag}: the disclosed baseline value {number!r} contradicts"
                f" the payload's own baseline block {payload_baseline!r}",
            )

    def test_disclosures_report_the_candidate_ceilings(self) -> None:
        """The candidate ceilings are disclosed INDEPENDENTLY: the limit AND
        whether the ceiling bound a case."""
        tag = "AC6-CANDIDATE-CEILINGS"
        block = _disclosure_block(self.payload, "candidate_ceilings", tag)
        limits, bounds = _ceiling_summary(block)
        self.assertTrue(
            limits,
            f"{tag}: no candidate ceiling limit is disclosed ({block!r}) —"
            " the truncation limit is disclosed on its own",
        )
        for limit in limits:
            self.assertGreater(
                limit,
                0,
                f"{tag}: the disclosed candidate ceiling limit is {limit},"
                " not a positive limit",
            )
        self.assertTrue(
            bounds,
            f"{tag}: the disclosure does not say whether a ceiling bound a"
            f" case ({block!r})",
        )
        pool_cap = self.payload.get("pool_cap")
        if isinstance(pool_cap, dict) and isinstance(pool_cap.get("limit"), int):
            self.assertIn(
                pool_cap["limit"],
                limits,
                f"{tag}: the disclosed ceiling limit {limits!r} contradicts"
                f" the payload's own pool_cap limit {pool_cap['limit']!r}",
            )

    def test_zero_eligible_store_refuses_and_still_reports(self) -> None:
        """Nothing eligible: the refusal stands, the diagnostics do not."""
        td = tempfile.TemporaryDirectory()
        conn = None
        try:
            db_path = Path(td.name) / "zero.db"
            conn = connect(db_path)
            init_schema(conn)
            _build_store(conn)
            # Every fix PR loses its usable created_at: every case is
            # skipped, so nothing is eligible.
            conn.execute(
                "UPDATE items SET created_at = NULL WHERE repo = ? AND kind = 'pr'"
                " AND number >= 21",
                (REPO,),
            )
            conn.commit()
            refusal = None
            try:
                run_eval(conn, REPO, "triage")
            except NoGroundTruthError as exc:
                refusal = exc
            self.assertIsNotNone(
                refusal,
                "AC6-ZERO-ELIGIBLE-DIAGNOSTICS: the zero-eligible store did"
                " not raise the coded no_ground_truth refusal",
            )
            payload = getattr(refusal, "payload", None)
            self.assertIsNotNone(
                payload,
                "AC6-ZERO-ELIGIBLE-DIAGNOSTICS: the refusal carries no"
                " payload — the replay diagnostics for the skipped cases"
                " are unreachable",
            )
            attribution = payload.get("attribution")
            self.assertIsNotNone(
                attribution,
                "AC6-ZERO-ELIGIBLE-DIAGNOSTICS: the refusal carries no"
                " attribution block — the skipped cases' instances are"
                " not attributed",
            )
            records = _records(attribution)
            self.assertTrue(
                records,
                "AC6-ZERO-ELIGIBLE-DIAGNOSTICS: the refusal carries no"
                " per-instance stages for the skipped cases",
            )
            for record in records:
                self.assertIn(
                    record.get("stage"),
                    STAGES,
                    "AC6-ZERO-ELIGIBLE-DIAGNOSTICS: a skipped case's"
                    " instance is attributed to a stage outside"
                    f" {STAGES}",
                )
            tag = "AC6-ZERO-ELIGIBLE-DIAGNOSTICS"
            disclosures = payload.get("disclosures")
            self.assertIsInstance(
                disclosures,
                dict,
                f"{tag}: the refusal's disclosures block is not a mapping of"
                " named facts — the empty denominators, the baselines and the"
                " candidate ceilings are disclosed independently",
            )
            empty = _disclosure_block(payload, "empty_denominators", tag)
            entry = _mode_entry(empty, "triage")
            self.assertIsNotNone(
                entry,
                f"{tag}: the refusal names no empty denominator for the"
                " refused mode — an empty denominator is REPORTED, never"
                " omitted",
            )
            self.assertEqual(
                _denominator(entry),
                0,
                f"{tag}: the refused mode's empty denominator is not"
                f" reported as zero ({entry!r})",
            )
            baselines = _disclosure_block(payload, "baselines", tag)
            baseline = _find_named(baselines, "lowest_number_first")
            self.assertIsNot(
                baseline,
                _MISSING,
                f"{tag}: the refusal discloses no baseline — with no"
                " replayed pool the baseline is disclosed as None WITH a"
                " reason",
            )
            self.assertIsNotNone(
                _reason_text(baseline) or _reason_text(baselines),
                f"{tag}: the refusal discloses no reason for the absent"
                f" baseline ({baseline!r})",
            )
            _disclosure_block(payload, "candidate_ceilings", tag)
        finally:
            if conn is not None:
                conn.close()
            td.cleanup()


class EvalPoolAttributionModesTest(unittest.TestCase):
    """AC6: every eval mode reconciles ITS OWN store truth, exactly."""

    @classmethod
    def setUpClass(cls) -> None:
        _assert_tree_under_test()
        cls._td = tempfile.TemporaryDirectory()
        cls.conn = connect(Path(cls._td.name) / "modes.db")
        init_schema(cls.conn)
        _build_multimode_store(cls.conn)
        cls.truth = {
            "triage": _triage_truth(cls.conn),
            "similar": _similar_truth(cls.conn),
            "localize": _localize_truth(cls.conn),
            "bundle": _bundle_truth(cls.conn),
        }
        cls.payloads = {}
        for mode in EVAL_MODES:
            cls.payloads[mode] = run_eval(cls.conn, REPO, mode)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.conn.close()
        cls._td.cleanup()

    def _mode_records(self, mode: str, tag: str) -> list:
        payload = self.payloads[mode]
        self.assertIn(
            "attribution",
            payload,
            f"{tag}: the {mode} payload carries no `attribution` block",
        )
        attribution = payload["attribution"]
        self.assertIsInstance(attribution, dict, f"{tag}")
        records = _records(attribution)
        self.assertTrue(records, f"{tag}: the {mode} attribution block carries"
                              " no per-instance records")
        return records

    def _assert_exact(self, mode: str, tag: str) -> None:
        records = self._mode_records(mode, tag)
        identities = _mode_identities(mode, records, tag)
        expected = self.truth[mode]
        self.assertTrue(
            expected,
            f"{tag}: the fixture carries no {mode} truth — the check would"
            " be vacuous",
        )
        self.assertEqual(
            set(identities),
            expected,
            f"{tag}: the {mode} attribution does not identify EXACTLY the"
            f" store's {mode} truth — expected {sorted(expected, key=str)},"
            f" got {sorted(set(identities), key=str)}",
        )
        self.assertEqual(
            len(identities),
            len(expected),
            f"{tag}: the {mode} attribution carries {len(identities)}"
            f" instances for {len(expected)} truth instances — an instance"
            " must be attributed exactly once",
        )

    def test_triage_mode_attributes_exactly_the_triage_truth(self) -> None:
        """The triage mode's attribution identifies every (pr, issue) truth
        instance of the store, and nothing else."""
        self._assert_exact("triage", "AC6-MODE-TRIAGE-EXACT")

    def test_similar_mode_attributes_exactly_the_similar_truth(self) -> None:
        """The similar mode's attribution identifies every (target, partner)
        duplicate truth instance of the store, and nothing else."""
        self._assert_exact("similar", "AC6-MODE-SIMILAR-EXACT")

    def test_localize_mode_attributes_exactly_the_localize_truth(self) -> None:
        """The localize mode's attribution identifies every (pr, path)
        touched-file truth instance of the store, and nothing else."""
        self._assert_exact("localize", "AC6-MODE-LOCALIZE-EXACT")

    def test_bundle_mode_attributes_exactly_the_bundle_truth(self) -> None:
        """The bundle mode's attribution identifies every (pr, issue_a,
        issue_b) co-member truth pair of the store, and nothing else."""
        self._assert_exact("bundle", "AC6-MODE-BUNDLE-EXACT")

    def test_every_mode_carries_the_reconciliation_core(self) -> None:
        """The same reconciliation core rides every eval mode.

        The per-mode problems are collected and reported together (no
        ``subTest``): a sub-test failure is not a test failure under
        pytest, so a check that only failed inside a sub-test would not
        make the leg RED.
        """
        problems = []
        for mode in EVAL_MODES:
            payload = self.payloads[mode]
            if "attribution" not in payload:
                problems.append(
                    f"AC6-MODE-ATTRIBUTION: the {mode} payload carries no"
                    " `attribution` block"
                )
                continue
            attribution = payload["attribution"]
            if not attribution.get("exactly_once"):
                problems.append(
                    f"AC6-MODE-ATTRIBUTION: the {mode} payload's attribution"
                    " block does not claim exactly-once attribution"
                )
            records = _records(attribution)
            counts = _stage_counts(records)
            if not counts:
                problems.append(
                    f"AC6-MODE-ATTRIBUTION: the {mode} payload's attribution"
                    " block carries no per-stage counts"
                )
            for stage in counts:
                if stage not in STAGES:
                    problems.append(
                        f"AC6-MODE-ATTRIBUTION: the {mode} payload's"
                        f" attribution uses the unknown stage {stage!r}"
                    )
            if counts and sum(counts.values()) != len(records):
                problems.append(
                    f"AC6-MODE-ATTRIBUTION: the {mode} payload's per-stage"
                    " counts do not reconcile with its records"
                )
            if "disclosures" not in payload:
                problems.append(
                    f"AC6-MODE-ATTRIBUTION: the {mode} payload carries no"
                    " `disclosures` block"
                )
        self.assertEqual(
            problems,
            [],
            "AC6-MODE-ATTRIBUTION: the reconciliation core does not ride"
            " every eval mode:\n  " + "\n  ".join(problems),
        )


if __name__ == "__main__":
    unittest.main()
