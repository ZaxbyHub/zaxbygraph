"""Derived read tier (issue #29): similarity, coupling, and localization
computed at query time, never written to the store — extended (issue #30)
with the work-selection layer: :func:`triage`, :func:`bundle` and
:func:`brief` rank open issues, group them into work bundles, and emit one
issue's work packet. All of it is candidates, not facts: heuristics over
stored evidence that no code path ever writes back.

Everything in this module answers "what is related to what, and why" from
GitHub-reported facts already in the graph. Every result carries
``derived: true`` — these are computed opinions about relatedness, not
extracted evidence, and they must never be confused with the ``edges``
table's EXTRACTED facts (AGENTS.md invariants). The module only ever reads:
callers pass a ``mode=ro`` connection (``db.open_existing``), temp tables
aside, and a store file hash before/after any call is byte-identical.

Signal vocabulary (each returns a component with a score in [0, 1] plus
evidence): ``lexical`` (title+body term overlap, symmetric average),
``title``, ``signature`` (shared masked error signatures), ``files_direct``
(shared resolved paths), ``files_analog`` (same directory/basename family),
``cochange`` (co-change support between direct files), ``structural``
(shared item-item adjacency), ``context`` (author/milestone/labels/date
proximity — raise-only).

Anchor guard: only ``signature``, ``files_direct``, ``structural`` and
``cochange`` may CREATE a candidate pair. ``lexical``, ``title``,
``files_analog`` and ``context`` only RAISE an existing pair's score.
Affinity is symmetric by construction: every pairwise signal is a
symmetric set operation and lexical averages both directed coverages.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import threading
import tomllib
from collections import Counter
from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from itertools import groupby
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from time import monotonic

from zaxbygraph import claims as _claims
from zaxbygraph.gh_route import gh_command, gh_environment
from zaxbygraph.extract import (
    _MAX_REF_DIGITS, reconcile_dependency_counts, stored_item_payload,
)
from zaxbygraph.packet_budget import json_chars, stamp_omissions
from zaxbygraph.query import (
    _clamp_limit,
    _collision_file_columns,
    _collision_paths,
    _read_snapshot,
    issue_statuses,
)
from zaxbygraph.renames import Identity, Renames, has_file_observation_retained, snapshot_read

#: Default per-signal weights. Overrides live in ``[derive]`` tables of
#: ``<store>/config.toml``, ``.zaxbygraph.toml`` (cwd), or an explicit
#: ``--config`` file — later sources win per key.
DEFAULT_WEIGHTS = {
    "lexical": 1.0,
    "title": 2.0,
    "signature": 4.0,
    "files_direct": 4.0,
    "files_analog": 1.0,
    "cochange": 3.0,
    "structural": 2.0,
    "context": 1.0,
}

#: Signals allowed to CREATE a pair (the anchor guard, AC3). Everything else
#: only raises an anchored pair's score.
ANCHOR_SIGNALS = frozenset({"signature", "files_direct", "structural", "cochange"})

RAISE_SIGNALS = frozenset({"lexical", "title", "files_analog", "context"})

#: Serialize public scoring calls with paired-replay instrumentation. A
#: reentrant lock is required because the replay holds it while calling the
#: public triage entry point; ordinary callers acquire it only at public
#: entries, while internal helpers do not acquire it.
_SCORING_LOCK = threading.RLock()


def _serialized_scoring(function):
    """Hold the scoring lock around a public derivation entry point."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        with _SCORING_LOCK:
            return function(*args, **kwargs)

    return wrapped


_PAIRED_SCORING_REPLAY_ACTIVE: ContextVar[bool] = ContextVar(
    "zaxbygraph_paired_scoring_replay_active", default=False
)


def paired_scoring_replay_active() -> bool:
    """Whether this caller is inside the paired replay invocation."""
    return _PAIRED_SCORING_REPLAY_ACTIVE.get()


@contextmanager
def paired_scoring_replay():
    """Serialize replay instrumentation and mark this caller's context."""
    with _SCORING_LOCK:
        token = _PAIRED_SCORING_REPLAY_ACTIVE.set(True)
        try:
            yield
        finally:
            _PAIRED_SCORING_REPLAY_ACTIVE.reset(token)


DEFAULT_HUB_SHARE = 0.5
DEFAULT_HUB_FLOOR = 0.25
_MISSING_HUB_FLOOR = object()

#: Hotspot decay time constant (issues #68/#69 AC7): one merged file's
#: recency contribution is ``exp(-age_days / 45)`` (half-life ~31.2 days),
#: hub-discounted by ``hub_floor``. The value is a named constant so the
#: recorded results table can name it.
HOTSPOT_DECAY_DAYS = 45

#: Anchor admission thresholds (issue #69 AC3). ``files_direct`` needs the
#: shared-path share ``|A∩B| / min(|A|,|B|)`` at or above
#: _FILES_DIRECT_SHARE; ``cochange`` needs a co-changed file pair with
#: lift > 1 (lift computed with the coupling population N) — and, when the
#: pair runs through a HUB file, support >= _COCHANGE_MIN_SUPPORT as well
#: (a lone hub co-occurrence never anchors; non-hub pairs stand on lift).
_FILES_DIRECT_SHARE = 0.5
_COCHANGE_MIN_SUPPORT = 2

#: Built-in fallback priority-label map (issue #69 AC7): used when the
#: configured ``[triage.labels]`` map is empty, matched case-insensitively
#: (configured maps keep exact-name matching). ``config_source`` gains a
#: ``+built-in-labels`` suffix while this map supplies the weights.
BUILTIN_LABEL_WEIGHTS = {
    "critical": 1.0,
    "p0": 1.0,
    "high": 0.75,
    "p1": 0.75,
    "bug": 0.75,
    "medium": 0.5,
    "p2": 0.5,
    "p3": 0.25,
    "low": 0.1,
}

#: Weights are relative, so nothing legitimate needs a magnitude anywhere
#: near this bound — but an unbounded weight makes ``total_score`` overflow
#: to ``inf``, which ``json.dump`` emits as bare ``Infinity``: not valid
#: RFC 8259 (pr43 review PRR-013).
_MAX_WEIGHT = 1e9

_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_TOKEN_MIN_LEN = 3
_TOKEN_STOP = frozenset(
    "the and for with this that from into have has not are was were but you your "
    "their there then when what which will would can could should may might "
    "issue pull request merge merged close closed fix fixed bug error file "
    "test tests".split()
)

_DAYS_PROXIMITY = 30
_COUPLING_MIN_FILES = 2
_COUPLING_MAX_FILES = 50


class ConfigError(ValueError):
    """Raised for malformed or invalid ``[derive]`` weight configuration."""

    def __init__(self, message: str, *, path: str | None = None) -> None:
        self.path = path
        super().__init__(message)


def tokenize(text: str | None) -> set[str]:
    """Lowercase word tokens, minus stopwords and very short fragments.

    These are the terms the ``lexical`` and ``title`` signals overlap. They
    are derived from the same text ``items_fts`` indexes, so an FTS-backed
    reader and this tokenizer see the same vocabulary; no FTS match query is
    needed because the candidate pass below is anchor-driven, not lexical.
    """
    if not text:
        return set()
    return {
        t
        for t in _TOKEN_RE.findall(text.lower())
        if len(t) >= _TOKEN_MIN_LEN and t not in _TOKEN_STOP
    }


def _norm_path(path: str) -> str:
    """Normalize a stored path to forward slashes (Windows-first reads).

    Only a literal ``./`` prefix is stripped: ``lstrip("./")`` would take a
    character SET and rename every dotfile (``.github/x`` -> ``github/x``),
    colliding with real non-dot paths (pr43 review PRR-001).
    """
    normalized = path.replace("\\", "/")
    if normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def load_weights(
    store_config: str | None = None,
    cwd_config: str | None = None,
    explicit_config: str | None = None,
) -> dict:
    """Resolve ``[derive]`` weights: defaults, then store, then cwd, then an
    explicit ``--config`` path — later sources win per key (merge, not
    replace). Raises :class:`ConfigError` naming the offending file for
    malformed TOML, unknown keys, non-finite/negative/over-magnitude
    weights, or out-of-range hub parameters.
    """
    weights = dict(DEFAULT_WEIGHTS)
    hub = {"hub_share": DEFAULT_HUB_SHARE, "hub_floor": DEFAULT_HUB_FLOOR}
    allowed = set(DEFAULT_WEIGHTS) | set(hub)
    sources = [
        ("store", store_config),
        ("cwd", cwd_config),
        ("explicit", explicit_config),
    ]
    for label, path in sources:
        if not path:
            continue
        try:
            with open(path, "rb") as fh:
                data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"malformed TOML in {label} config: {exc}", path=path) from exc
        except OSError as exc:
            raise ConfigError(f"cannot read {label} config: {exc}", path=path) from exc
        table = data.get("derive", {})
        if not isinstance(table, dict):
            raise ConfigError("[derive] must be a TOML table", path=path)
        for key, value in table.items():
            if key not in allowed:
                raise ConfigError(
                    f"unknown [derive] key {key!r} (allowed: {sorted(allowed)})",
                    path=path,
                )
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ConfigError(f"[derive] {key} must be a number", path=path)
            # math.isfinite raises OverflowError (not ValueError) on ints too
            # large for float, so the magnitude check needs its own guard
            # (pr43 review PRR-012); the upper bound keeps total_score inside
            # what json can emit — an unbounded weight turns a score into a
            # bare `Infinity`, which is not valid RFC 8259 (PRR-013).
            try:
                finite = math.isfinite(value)
            except OverflowError:
                raise ConfigError(
                    f"[derive] {key} magnitude is out of range", path=path
                ) from None
            if not finite or value < 0 or value > _MAX_WEIGHT:
                raise ConfigError(
                    f"[derive] {key} must be finite, non-negative, and <= {_MAX_WEIGHT}",
                    path=path,
                )
            if key in hub:
                hub[key] = float(value)
            else:
                weights[key] = float(value)
    if not (0 < hub["hub_share"] <= 1):
        raise ConfigError("[derive] hub_share must be in (0, 1]")
    if not (0 <= hub["hub_floor"] < 1):
        raise ConfigError("[derive] hub_floor must be in [0, 1)")
    weights.update(hub)
    return weights


class _Capabilities:
    """Runtime store capability probe (per-connection, computed once).

    Slot-gated surfaces degrade by absence rather than crashing: milestone
    needs the v7 column, item_path_refs/item_signatures need v9 tables.
    Runtime introspection keeps old stores readable without version
    coupling — the contract is the same one search's ``index_stale``
    degradation serves.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
            )
        }
        item_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(items)")
        }
        self.has_path_refs = "item_path_refs" in tables
        self.has_signatures = "item_signatures" in tables
        self.has_pr_files = "pr_files" in tables
        self.has_labels = "labels" in tables
        self.has_milestone = "milestone" in item_cols
        self.notes: list[str] = []
        if not self.has_path_refs:
            self.notes.append("item_path_refs absent (pre-v9 store): path signals degraded")
        if not self.has_signatures:
            self.notes.append("item_signatures absent (pre-v9 store): signature signal omitted")
        if not self.has_milestone:
            self.notes.append("items.milestone absent (pre-v7 store): context signal degraded")


class _ItemData:
    __slots__ = (
        "number",
        "kind",
        "state",
        "title",
        "body",
        "author",
        "milestone",
        "created_at",
        "updated_at",
        "html_url",
        "merged_at",
        "tokens",
        "title_tokens",
        "paths",
        "unresolved_refs",
        "signatures",
        "labels",
        "neighbors",
    )

    def __init__(self, row: sqlite3.Row) -> None:
        self.number = row["number"]
        self.kind = row["kind"]
        self.state = row["state"] if "state" in row.keys() else None
        self.title = row["title"] or ""
        self.body = row["body"]
        self.author = row["author"]
        self.milestone = row["milestone"] if "milestone" in row.keys() else None
        self.created_at = row["created_at"]
        self.updated_at = row["updated_at"] if "updated_at" in row.keys() else None
        self.html_url = row["html_url"] if "html_url" in row.keys() else None
        self.merged_at = row["merged_at"] if "merged_at" in row.keys() else None
        self.tokens = tokenize(f"{self.title}\n{self.body or ''}")
        self.title_tokens = tokenize(self.title)
        self.paths: set[str] = set()
        self.unresolved_refs: list[str] = []
        self.signatures: set[tuple[str, str]] = set()
        self.labels: set[str] = set()
        self.neighbors: set[int] = set()


def _load_items(conn: sqlite3.Connection, repo: str, caps: _Capabilities) -> dict[int, _ItemData]:
    cols = "repo, number, kind, state, title, body, author, created_at, updated_at, html_url, merged_at"
    if caps.has_milestone:
        cols += ", milestone"
    items: dict[int, _ItemData] = {}
    for row in conn.execute(
        f"SELECT {cols} FROM items WHERE repo = ? ORDER BY number", (repo,)
    ):
        data = _ItemData(row)
        items[data.number] = data
    return items


def _parse_instant(value: str | None) -> datetime | None:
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


def _resolve_ref(ref: str, vocab: set[str], by_suffix: dict[str, list[str]]) -> str | None:
    """Deterministic vocabulary resolution: exact, then unique suffix in
    either direction — the ref is a component-boundary tail of a vocab path
    (the common case, ``query.py`` -> ``src/zaxbygraph/query.py``; that is
    exactly what ``by_suffix`` indexes), or a vocab path is a tail of the
    ref (absolute or checkout-prefixed mentions, ``/repo/src/a.py`` ->
    ``src/a.py``).

    Ambiguous or unresolved references resolve to None and can never anchor
    a pair.
    """
    if ref in vocab:
        return ref
    matches = by_suffix.get(ref)
    if matches and len(matches) == 1:
        return matches[0]
    # Reverse direction: a vocab path that is a tail of the longer ref
    # (absolute or checkout-prefixed mentions, /repo/src/a.py -> src/a.py).
    # Enumerate the REF's own component-boundary suffixes and look each up
    # in the forward suffix index: O(depth) lookups instead of an O(vocab)
    # scan per reference (issue #70 AC1). Collect ALL matches before
    # deciding, so the ambiguity semantics are identical (exactly one
    # match resolves; zero or many resolve to None). When the caller
    # passes no (or an incomplete) index, the index is derived from the
    # vocab itself so a direct caller keeps the documented behavior.
    parts = PurePosixPath(ref).parts
    heads: set[str] = set()
    index = by_suffix
    if not index:
        index = {}
        for path in vocab:
            pp = PurePosixPath(path).parts
            for i in range(len(pp)):
                index.setdefault("/".join(pp[i:]), []).append(path)
    for i in range(len(parts)):
        tail = "/".join(parts[i:])
        if not tail or tail == ref:
            continue
        for cand in index.get(tail, ()):
            if cand != ref and ref.endswith("/" + cand):
                heads.add(cand)
    if len(heads) == 1:
        return next(iter(heads))
    return None


def build_context(
    conn: sqlite3.Connection,
    repo: str,
    caps: _Capabilities | None = None,
    ls_files: list[str] | None = None,
    exclude_adjacency: set[frozenset[int]] | None = None,
    filtered_sources: set[str] | None = None,
    item_cutoff: str | None = None,
    comment_cutoff: str | None = None,
) -> dict:
    """Prefetch everything the signals need in one pass per table.

    The path vocabulary comes ONLY from merged PRs' ``pr_files`` minus
    ``removed`` statuses. Raw ``item_path_refs`` strings are then RESOLVED
    against that vocabulary (exact match, then unique-suffix match in either
    direction); unresolved references never enter a resolved path set and
    can never anchor a pair. ``ls_files`` (opt-in, from ``git ls-files`` of
    the invoking checkout) intersects AFTER resolution — suffix ambiguity is
    decided by the full merged-PR vocabulary, never by the checkout filter,
    so ``similar --ls-files`` and plain ``similar`` share resolution
    semantics (pr43 review PRR-017). Hub statistics are likewise computed
    over the full vocabulary before the filter thins it.

    Eval-only scoping knobs (issue #44, both default ``None`` = current
    state): ``item_cutoff`` (an ISO instant) restricts the vocabulary to
    merged PRs with ``merged_at <= cutoff`` (ISO strings compare), and
    ``comment_cutoff`` filters stored path references BY ORIGIN TIMESTAMP
    for EVERY item in the context, not just a designated target — a
    reference riding a comment/review created after the cutoff is dropped,
    an origin whose source row cannot be found is suppressed (the
    :func:`origin_timestamp` joins behind ``localize_files``), and ``body``
    origins always survive (cutoff governance for the item's own text is
    the caller's revisions check).
    """
    caps = caps or _Capabilities(conn)
    items = _load_items(conn, repo, caps)

    vocab_files: dict[str, set[int]] = {}
    if caps.has_pr_files:
        vocab_sql = (
            "SELECT pf.number, pf.path FROM pr_files pf"
            " JOIN items i ON i.repo = pf.repo AND i.number = pf.number"
            " WHERE pf.repo = ? AND i.merged_at IS NOT NULL"
            " AND (pf.status IS NULL OR pf.status != 'removed')"
        )
        vocab_params: list[object] = [repo]
        if item_cutoff is not None:
            vocab_sql += " AND i.merged_at <= ?"
            vocab_params.append(item_cutoff)
        for row in conn.execute(vocab_sql, vocab_params):
            path = _norm_path(row["path"])
            if path:
                vocab_files.setdefault(path, set()).add(row["number"])

    # Resolution: exact match wins; otherwise a unique suffix match in
    # either direction (ref is a tail of a vocab path, or a vocab path is a
    # tail of the ref). Ambiguous suffixes resolve to nothing.
    by_suffix: dict[str, list[str]] = {}
    for path in vocab_files:
        parts = PurePosixPath(path).parts
        for i in range(len(parts)):
            by_suffix.setdefault("/".join(parts[i:]), []).append(path)

    comment_cutoff_dt = (
        _parse_instant(comment_cutoff) if comment_cutoff is not None else None
    )
    if caps.has_path_refs:
        # comment_cutoff: bulk-load the origin timestamps once (the
        # origin_timestamp per-ref joins, hoisted out of the row loop), so
        # per-item reference filtering costs one pass instead of one query
        # per stored ref.
        comment_ts: dict[tuple[int, str, int], str | None] = {}
        review_ts: dict[tuple[int, int], str | None] = {}
        if comment_cutoff_dt is not None:
            for row in conn.execute(
                "SELECT number, kind, github_id, created_at FROM comments"
                " WHERE repo = ?",
                (repo,),
            ):
                comment_ts[(row["number"], row["kind"], row["github_id"])] = row[
                    "created_at"
                ]
            for row in conn.execute(
                "SELECT number, id, submitted_at FROM reviews WHERE repo = ?",
                (repo,),
            ):
                review_ts[(row["number"], row["id"])] = row["submitted_at"]

        def _ref_visible(number: int, origin: str) -> bool:
            """The localize_files origin rule: body refs always visible;
            comment/review refs visible at/before the cutoff; an origin
            whose source row is missing — or whose timestamp cannot be
            parsed — is suppressed (conservative: scoped evidence fails
            CLOSED, so post-cutoff evidence can never ride an unparseable
            stamp through the filter; pr45 review CUB#48fdf186)."""
            if comment_cutoff_dt is None:
                return True
            prefix, _, id_part = origin.partition(":")
            if prefix == "body":
                return True
            if not id_part or not id_part.isdigit():
                return False
            if prefix in ("issue_comment", "review_comment"):
                ts = comment_ts.get((number, prefix, int(id_part)), None)
            elif prefix == "review":
                ts = review_ts.get((number, int(id_part)), None)
            else:
                return False
            if ts is None:
                return False
            ts_dt = _parse_instant(ts)
            return ts_dt is not None and ts_dt <= comment_cutoff_dt

        for row in conn.execute(
            "SELECT number, path, origin FROM item_path_refs WHERE repo = ?",
            (repo,),
        ):
            data = items.get(row["number"])
            if data is None:
                continue
            ref = _norm_path(row["path"])
            if not ref:
                continue
            if not _ref_visible(row["number"], row["origin"]):
                continue
            resolved = _resolve_ref(ref, vocab_files, by_suffix)
            if resolved is not None:
                data.paths.add(resolved)
            else:
                data.unresolved_refs.append(ref)

    if caps.has_signatures:
        for row in conn.execute(
            "SELECT number, exception, error_line FROM item_signatures WHERE repo = ?",
            (repo,),
        ):
            data = items.get(row["number"])
            if data is not None:
                data.signatures.add((row["exception"], row["error_line"]))

    if caps.has_labels:
        for row in conn.execute(
            "SELECT number, name FROM labels WHERE repo = ?", (repo,)
        ):
            data = items.get(row["number"])
            if data is not None:
                data.labels.add(row["name"])

    # Structural adjacency: item-item edges only. Labels, actors, files and
    # commits are endpoints of OTHER relations and never count here (labels
    # raise via context; they must never anchor — AC3). Keyword-stream edges
    # stay in direct reads; the eval harness (which filters keyword sources
    # to honor its comment cutoffs) passes filtered_sources={"keyword"}.
    item_types = ("item",)
    excluded = exclude_adjacency or set()
    for row in conn.execute(
        "SELECT src_type, src_id, dst_type, dst_id, source FROM edges"
        " WHERE repo = ? AND rel NOT IN"
        " ('closes_keyword', 'duplicate_keyword')",
        (repo,),
    ):
        if row["src_type"] in item_types and row["dst_type"] in item_types:
            if filtered_sources and row["source"] in filtered_sources:
                continue
            try:
                src = int(row["src_id"])
                dst = int(row["dst_id"])
            except ValueError:
                continue
            if frozenset((src, dst)) in excluded:
                continue
            if src in items and dst in items:
                items[src].neighbors.add(dst)
                items[dst].neighbors.add(src)

    # Hub statistics over the FULL resolved vocabulary: a path touching a
    # large share of the merged-PR population carries less discriminating
    # evidence. The denominator counts EVERY merged PR in scope — including
    # zero-file merges (issue #44 AC2: dividing by the item count let the
    # knob fire only on stores with few non-PR items). Computed before the
    # ls-files filter so the checkout never changes evidence weight, only
    # which paths can score.
    merged_population = 0
    population_sql = (
        "SELECT COUNT(*) FROM items WHERE repo = ? AND merged_at IS NOT NULL"
    )
    population_params: list[object] = [repo]
    if item_cutoff is not None:
        population_sql += " AND merged_at <= ?"
        population_params.append(item_cutoff)
    row = conn.execute(population_sql, population_params).fetchone()
    if row is not None:
        merged_population = int(row[0])
    hub = {
        p: len(nums) / max(1, merged_population) for p, nums in vocab_files.items()
    }

    # The ls-files intersection is applied LAST — after suffix resolution
    # and hub statistics, so the checkout filter never changes what a
    # reference resolves to or how much evidence a path carries; it only
    # thins which paths can score (pr43 review PRR-017).
    if ls_files is not None:
        allowed = {_norm_path(p) for p in ls_files}
        vocab_files = {p: nums for p, nums in vocab_files.items() if p in allowed}
        for data in items.values():
            if data.paths - allowed:
                data.paths &= allowed

    # Term document frequency over the store's items (issue #69 AC7): the
    # lexical signal's IDF weights come from title+body token presence per
    # item — df over the same token sets the lexical component overlaps, so
    # a reader and the scorer see the same vocabulary.
    term_df: dict[str, int] = {}
    for data in items.values():
        for term in data.tokens:
            term_df[term] = term_df.get(term, 0) + 1

    return {
        "repo": repo,
        "items": items,
        "vocab": set(vocab_files),
        "hub_share_of_population": hub,
        "term_df": term_df,
        "item_count": len(items),
        "caps": caps,
    }


def _file_weight(path: str, ctx: dict, weights: dict) -> float:
    share = ctx["hub_share_of_population"].get(path, 0.0)
    if share and share >= weights["hub_share"]:
        return weights["hub_floor"]
    return 1.0


def _is_hub(path: str, ctx: dict, weights: dict) -> bool:
    """The hub classification predicate (issue #69 AC3): a path touching at
    least ``weights['hub_share']`` of the merged-PR population. hub_share IS
    the threshold; hub_floor is only the discount weight."""
    share = ctx["hub_share_of_population"].get(path, 0.0)
    return bool(share) and share >= weights["hub_share"]


def _term_idf(term: str, ctx: dict) -> float:
    """IDF for one lexical term: ``log(1 + N/df)`` with N = items in the
    store and df = items whose title+body contain the term (issue #69 AC7).
    A term no stored item carries (df 0) scores the maximal weight — it can
    only appear through a stale context, never from these items.

    The value is a pure function of (term, ctx), so it is memoized on the
    context (issue #70 AC1): the candidate ranking asks for the same term
    millions of times on a large store, and the per-call log()/dict lookups
    dominated the profile."""
    cache = ctx.setdefault("_term_idf_cache", {})
    hit = cache.get(term)
    if hit is not None:
        return hit
    n_items = max(1, ctx.get("item_count", 1))
    df = ctx.get("term_df", {}).get(term, 0)
    value = math.log(1.0 + n_items / max(1, df))
    cache[term] = value
    return value


def _overlap_score(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def _cached_path_meta(path: str, ctx: dict | None = None) -> tuple[str, str]:
    """Return the base scorer's exact PurePosixPath parent/name pair."""
    if ctx is not None:
        cache = ctx.setdefault("path_parts", {})
        if path in cache:
            return cache[path]
    parts = PurePosixPath(path)
    parent = str(parts.parent) if str(parts.parent) not in (".", "") else ""
    result = (parent, parts.name)
    if ctx is not None:
        cache[path] = result
    return result


def _cached_file_weight(path: str, ctx: dict, weights: dict) -> float:
    key = (
        path,
        weights["hub_share"],
        weights.get("hub_floor", _MISSING_HUB_FLOOR),
    )
    cache = ctx.setdefault("_file_weight_cache", {})
    if key not in cache:
        cache[key] = _file_weight(path, ctx, weights)
    return cache[key]


def _item_file_mass(item: _ItemData, ctx: dict, weights: dict) -> float:
    key = (
        item.number,
        weights["hub_share"],
        weights.get("hub_floor", _MISSING_HUB_FLOOR),
    )
    cache = ctx.setdefault("_item_file_mass", {})
    if key not in cache:
        # Preserve the exact per-item set iteration and sum order used by
        # pair_components before this cache existed.
        cache[key] = sum(_cached_file_weight(p, ctx, weights) for p in item.paths)
    return cache[key]


def _cached_instant(value: str | None, ctx: dict):
    cache = ctx.setdefault("instant_cache", {})
    if value not in cache:
        cache[value] = _parse_instant(value)
    return cache[value]


def _pair_components_reference(a: _ItemData, b: _ItemData, ctx: dict, weights: dict) -> dict:
    """Frozen exhaustive pair scorer from before the cost optimization."""
    components: dict[str, dict] = {}

    shared_terms_set = a.tokens & b.tokens
    union_terms_set = a.tokens | b.tokens
    if shared_terms_set and union_terms_set:
        shared_idf = sum(_term_idf(t, ctx) for t in shared_terms_set)
        union_idf = sum(_term_idf(t, ctx) for t in union_terms_set)
        lexical_score = shared_idf / union_idf if union_idf else 0.0
    else:
        lexical_score = 0.0
    shared_terms = sorted(
        shared_terms_set, key=lambda t: (-_term_idf(t, ctx), t)
    )[:12]
    components["lexical"] = {
        "score": lexical_score,
        "evidence": {"shared_terms": shared_terms},
    }

    title_overlap = a.title_tokens & b.title_tokens
    components["title"] = {
        "score": _overlap_score(a.title_tokens, b.title_tokens),
        "evidence": {"shared_terms": sorted(title_overlap)[:12]},
    }

    shared_sigs = a.signatures & b.signatures
    components["signature"] = {
        "score": _overlap_score(a.signatures, b.signatures) if shared_sigs else 0.0,
        "evidence": {
            "shared": [
                {"exception": e, "error_line": line} for e, line in sorted(shared_sigs)[:5]
            ]
        },
    }

    direct_a, direct_b = a.paths, b.paths
    shared_paths = direct_a & direct_b
    if shared_paths:
        wa = sum(_file_weight(p, ctx, weights) for p in direct_a)
        wb = sum(_file_weight(p, ctx, weights) for p in direct_b)
        wi = sum(_file_weight(p, ctx, weights) for p in shared_paths)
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
    da, db_ = _parse_instant(a.created_at), _parse_instant(b.created_at)
    close_days = False
    if da and db_:
        close_days = abs((da - db_).total_seconds()) <= _DAYS_PROXIMITY * 86400
    facets = sum(1 for f in (shared_labels, same_author, same_milestone, close_days) if f)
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


def _term_mass(terms: set[str], ctx: dict) -> float:
    """Sum in the original set order, using the context's single IDF cache."""
    cache = ctx.setdefault("_term_idf_cache", {})
    try:
        return sum(map(cache.__getitem__, terms))
    except KeyError:
        # A new term needs the ordinary IDF calculation. Restart the same
        # sum, including its prefix, to keep floating-point order identical.
        return sum(_term_idf(t, ctx) for t in terms)


def _lexical_score(
    a: _ItemData, b: _ItemData, ctx: dict,
) -> tuple[float, set[str]]:
    shared = a.tokens & b.tokens
    if not shared:
        return 0.0, shared
    shared_idf = _term_mass(shared, ctx)
    union_idf = _term_mass(a.tokens | b.tokens, ctx)
    return (shared_idf / union_idf if union_idf else 0.0), shared


def pair_components(a: _ItemData, b: _ItemData, ctx: dict, weights: dict) -> dict:
    """Compute all signals and evidence, with lexical coverage first."""
    score, shared = _lexical_score(a, b, ctx)
    terms = sorted(shared, key=lambda t: (-_term_idf(t, ctx), t))[:12]
    components = {"lexical": {"score": score, "evidence": {"shared_terms": terms}}}
    components.update(_nonlexical_components(a, b, ctx, weights, explain=True))
    return components


def _nonlexical_components(
    a: _ItemData, b: _ItemData, ctx: dict, weights: dict, *, explain: bool,
) -> dict:
    """Share exact scoring arithmetic with the evidence-free analog pass."""
    components: dict[str, dict] = {}
    components["title"] = {
        "score": _overlap_score(a.title_tokens, b.title_tokens),
        "evidence": {"shared_terms": sorted(a.title_tokens & b.title_tokens)[:12]} if explain else None,
    }

    shared_sigs = a.signatures & b.signatures
    components["signature"] = {
        "score": _overlap_score(a.signatures, b.signatures) if shared_sigs else 0.0,
        "evidence": {
            "shared": [
                {"exception": e, "error_line": line} for e, line in sorted(shared_sigs)[:5]
            ]
        } if explain else None,
    }

    direct_a, direct_b = a.paths, b.paths
    shared_paths = direct_a & direct_b
    if shared_paths:
        wa = _item_file_mass(a, ctx, weights)
        wb = _item_file_mass(b, ctx, weights)
        wi = sum(_cached_file_weight(p, ctx, weights) for p in shared_paths)
        score = wi / (wa + wb - wi) if (wa + wb - wi) else 0.0
    else:
        score = 0.0
    components["files_direct"] = {
        "score": score,
        "evidence": {"shared_paths": sorted(shared_paths)[:12]} if explain else None,
    }

    analog_pairs: set[tuple[str, str]] = set()
    by_dir: dict[str, set[str]] = {}
    by_base: dict[str, set[str]] = {}
    for p in direct_a | direct_b:
        parent, name = _cached_path_meta(p, ctx)
        by_dir.setdefault(parent, set()).add(p)
        by_base.setdefault(name, set()).add(p)
    for group in list(by_dir.values()) + list(by_base.values()):
        in_a = sorted(group & direct_a)
        in_b = sorted(group & direct_b)
        if in_a and in_b and not (set(in_a) & set(in_b)):
            analog_pairs.add((in_a[0], in_b[0]))
    denom = min(len(direct_a), len(direct_b)) or 1
    components["files_analog"] = {
        "score": min(1.0, len(analog_pairs) / denom) if analog_pairs else 0.0,
        "evidence": {"pairs": [list(p) for p in sorted(analog_pairs)[:8]]} if explain else None,
    }

    shared_neighbors = a.neighbors & b.neighbors
    union = a.neighbors | b.neighbors
    components["structural"] = {
        "score": (len(shared_neighbors) / len(union)) if union else 0.0,
        "evidence": {"shared_adjacent_items": sorted(shared_neighbors)[:12]} if explain else None,
    }

    shared_labels = a.labels & b.labels
    same_author = bool(a.author) and a.author == b.author
    same_milestone = (
        ctx["caps"].has_milestone
        and bool(a.milestone)
        and a.milestone == b.milestone
    )
    da, db_ = _cached_instant(a.created_at, ctx), _cached_instant(b.created_at, ctx)
    close_days = False
    if da and db_:
        close_days = abs((da - db_).total_seconds()) <= _DAYS_PROXIMITY * 86400
    facets = sum(1 for f in (shared_labels, same_author, same_milestone, close_days) if f)
    components["context"] = {
        "score": facets / 4,
        "evidence": {
            "shared_labels": sorted(shared_labels)[:8],
            "same_author": same_author,
            "same_milestone": bool(same_milestone),
            "created_within_30d": close_days,
        } if explain else None,
    }

    return components


def _supported_pairs(
    a_paths: set[str], b_paths: set[str], ctx: dict, lookup: dict | None,
) -> Iterable[tuple[str, str, int]]:
    """Probe specific partners on busy paths, scan the smaller row otherwise."""
    support = ctx.get("coupling_support") or {}
    for fa in sorted(a_paths):
        row = support.get(fa)
        if not row:
            continue
        if lookup is not None and len(b_paths) < len(row):
            partners = lookup[fa]
            for fb in b_paths:
                sup = partners.get(fb)
                if sup is not None:
                    yield fa, fb, sup
        else:
            for fb, _conf, sup in row:
                if fb in b_paths:
                    yield fa, fb, sup


def _cochange_between(
    a_paths: set[str], b_paths: set[str], ctx: dict, *, lookup: dict | None = None,
) -> tuple[float, list[dict]]:
    """Maximum symmetric confidence and, for full reads, contributing pairs.

    The top-one preselection needs the maximum only. Its indexed iteration
    order does not affect that scalar. Full evidence keeps the original
    traversal, one row per unordered pair and deterministic sort.
    """
    file_support = ctx.get("coupling_filesupport") or {}
    best = 0.0
    pairs = []
    seen: set[frozenset[str]] = set()
    for fa, fb, sup in _supported_pairs(a_paths, b_paths, ctx, lookup):
        sym_conf = sup / max(file_support.get(fa, sup), file_support.get(fb, sup))
        if lookup is None:
            key = frozenset((fa, fb))
            if key in seen:
                continue
            seen.add(key)
            pairs.append({"a": fa, "b": fb, "support": sup, "confidence": sym_conf})
        best = max(best, sym_conf)
    pairs.sort(key=lambda p: (-p["support"], p["a"], p["b"]))
    return best, pairs[:6]


def _cochange_between_reference(
    a_paths: set[str], b_paths: set[str], ctx: dict
) -> tuple[float, list[dict]]:
    """Frozen co-change implementation used by the reference route."""
    support = ctx.get("coupling_support")
    if support is None:
        return 0.0, []
    file_support = ctx.get("coupling_filesupport") or {}
    best = 0.0
    pairs = []
    seen: set[frozenset[str]] = set()
    for fa in sorted(a_paths):
        row = support.get(fa)
        if not row:
            continue
        for fb, _conf, sup in row:
            if fb in b_paths:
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


def _apply_cochange(a: _ItemData, b: _ItemData, ctx: dict, components: dict) -> None:
    score, pairs = _cochange_between(a.paths, b.paths, ctx)
    components["cochange"] = {"score": score, "evidence": {"pairs": pairs}}


def _total_score(components: dict, weights: dict) -> float:
    return sum(
        weights[name] * comp["score"] for name, comp in components.items()
    )


def _anchor_list(
    a: _ItemData,
    b: _ItemData,
    components: dict,
    ctx: dict,
    weights: dict,
    *,
    lookup: dict | None = None,
) -> list[str]:
    """Fired anchor names, strongest first (issue #69 AC3/AC4).

    Admission now carries evidence thresholds beyond a non-zero component
    score: ``files_direct`` needs the shared-path share
    ``|A∩B| / min(|A|,|B|) >= _FILES_DIRECT_SHARE`` and ``cochange`` needs a
    co-changed pair with lift > 1 (lift over the coupling population N) —
    plus support >= _COCHANGE_MIN_SUPPORT only when the pair runs through a
    HUB file (the implemented rule: every cochange anchor clears lift, hub
    evidence additionally needs corroboration); ``signature`` and
    ``structural`` keep their score > 0 rule. Ordering is strongest first
    by weighted contribution (affinity weight x component score), ties by
    name.

    Plan/test conflict (issues #68/#69 round 2, resolved in favor of the
    frozen checks): the approved plan words both thresholds "non-hub files
    only", but the frozen C2 store anchors its keyword-truth pairs ONLY
    through a share-1.0 hub path and the frozen C12(a) affinity store
    anchors its required pair ONLY through the hub co-change (p, q), both
    at exactly the 0.5 hub share. The thresholds therefore apply to ALL
    pairs — the hub classification still discounts the component SCORES
    via _file_weight, which is where hub evidence loses strength.
    """
    fired: list[str] = []
    for name in ("signature", "structural"):
        if components.get(name, {}).get("score", 0) > 0:
            fired.append(name)
    shared = a.paths & b.paths
    if shared:
        denom = min(len(a.paths), len(b.paths))
        if denom and len(shared) / denom >= _FILES_DIRECT_SHARE:
            fired.append("files_direct")
    file_support = ctx.get("coupling_filesupport") or {}
    population = ctx.get("coupling_population") or 0
    if population and components.get("cochange", {}).get("score", 0) > 0:
        for fa, fb, sup in _supported_pairs(a.paths, b.paths, ctx, lookup):
            sup_a = file_support.get(fa, 0)
            sup_b = file_support.get(fb, 0)
            if not sup_a or not sup_b:
                continue
            if population * sup / (sup_a * sup_b) <= 1.0:
                continue
            # Lift cleared. Hub evidence needs corroboration (support
            # >= _COCHANGE_MIN_SUPPORT) — a lone co-occurrence through a
            # hub file is the airport-lounge problem C11 kills; non-hub
            # evidence stands on the lift alone (the u/v support-1
            # non-hub pair still anchors).
            if (
                _is_hub(fa, ctx, weights) or _is_hub(fb, ctx, weights)
            ) and sup < _COCHANGE_MIN_SUPPORT:
                continue
            fired.append("cochange")
            break
    fired.sort(
        key=lambda name: (
            -(
                weights.get(name, 0.0)
                * components.get(name, {}).get("score", 0.0)
            ),
            name,
        )
    )
    return fired


def _anchor_list_reference(a: _ItemData, b: _ItemData, components: dict, ctx: dict, weights: dict) -> list[str]:
    """Frozen anchor admission logic for exhaustive paired replay."""
    fired: list[str] = []
    for name in ("signature", "structural"):
        if components.get(name, {}).get("score", 0) > 0:
            fired.append(name)
    shared = a.paths & b.paths
    if shared:
        denom = min(len(a.paths), len(b.paths))
        if denom and len(shared) / denom >= _FILES_DIRECT_SHARE:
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
                if (_is_hub(fa, ctx, weights) or _is_hub(fb, ctx, weights)) and sup < _COCHANGE_MIN_SUPPORT:
                    continue
                cochange_ok = True
                break
            if cochange_ok:
                break
        if cochange_ok:
            fired.append("cochange")
    fired.sort(key=lambda name: (-(weights.get(name, 0.0) * components.get(name, {}).get("score", 0.0)), name))
    return fired


def _anchor_index(ctx: dict) -> dict:
    """Build the sound inverted index used to prune impossible pairs."""
    existing = ctx.get("_anchor_index")
    if existing is not None:
        return existing
    signatures: dict = {}
    neighbors: dict = {}
    paths: dict = {}
    for number, item in ctx["items"].items():
        for signature in item.signatures:
            signatures.setdefault(signature, set()).add(number)
        for neighbor in item.neighbors:
            neighbors.setdefault(neighbor, set()).add(number)
        for path in item.paths:
            paths.setdefault(path, set()).add(number)
    # Keep the old undirected admission keys, with the reported support
    # available for direct scoring. A reverse-only key is not a new fact.
    support_lookup: dict[str, dict[str, int | None]] = {}
    for path, partners in (ctx.get("coupling_support") or {}).items():
        for partner, _confidence, support in partners:
            support_lookup.setdefault(path, {})[partner] = support
            support_lookup.setdefault(partner, {}).setdefault(path, None)
    existing = {
        "signatures": signatures,
        "neighbors": neighbors,
        "paths": paths,
        "support_lookup": support_lookup,
    }
    ctx["_anchor_index"] = existing
    return existing


def _rank_candidates_reference(
    ctx: dict,
    weights: dict,
    number: int,
    limit: int | None,
    suppressed: frozenset[str],
    scoped: bool,
    merged_prs_only: bool = False,
) -> list[dict]:
    """Frozen exhaustive implementation from before candidate pruning."""
    items = ctx["items"]
    target = items.get(number)
    if target is None:
        raise LookupError(f"item not found: #{number}")
    candidates = []
    for other in items.values():
        if other.number == number:
            continue
        if merged_prs_only and not (other.kind == "pr" and other.merged_at):
            continue
        components = _pair_components_reference(target, other, ctx, weights)
        score, pairs = _cochange_between_reference(target.paths, other.paths, ctx)
        components["cochange"] = {"score": score, "evidence": {"pairs": pairs}}
        for name in suppressed:
            if name in components:
                components[name] = {"score": 0.0, "evidence": {"suppressed": True}}
        anchors = _anchor_list_reference(target, other, components, ctx, weights)
        if scoped and anchors == ["cochange"]:
            anchors = []
        if not anchors:
            continue
        total = _total_score(components, weights)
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
    if limit is not None:
        candidates = candidates[: _clamp_limit(limit)]
    return candidates


def _cannot_win(
    target: _ItemData, other: _ItemData, components: dict, weights: dict,
    best: tuple[float, int],
) -> bool:
    """Bound an anchored candidate before reading either lexical set.

    IDFs are positive. In real arithmetic the shared mass is at most the
    union mass, but their two sums have different iteration orders. Allow
    for rounding in both sums and the final division. For n <= 2**30,
    n * ulp(1) is below 2**-21, so even naive summation's relative error
    n*u/(1-n*u) per sum fits comfortably within this allowance.
    """
    n = len(target.tokens) + len(other.tokens)
    if n > 2**30:
        return False
    components["lexical"]["score"] = 1.0 + 8 * (n + 1) * math.ulp(1.0)
    upper = _total_score(components, weights)
    # Guard the products and short, nonnegative component sum as well.
    ceiling = upper + 16 * math.ulp(upper)
    return (round(ceiling, 6), -other.number) <= best


def _best_merged_pr(
    target: _ItemData, ctx: dict, weights: dict, admitted: set[int], lookup: dict,
) -> int | None:
    """Find a winner without constructing explanations for discarded pairs."""
    pool = (
        item for item in ctx["items"].values()
        if item.number in admitted and item.number != target.number
        and item.kind == "pr" and item.merged_at
    )
    best = None
    # A signature match often supplies a useful incumbent. Visit it first,
    # but never filter by the heuristic or use traversal order to break ties.
    for other in sorted(pool, key=lambda x: target.signatures.isdisjoint(x.signatures)):
        # Keep the same addition order as pair_components + _apply_cochange.
        components = {"lexical": {"score": 0.0}}
        components.update(_nonlexical_components(target, other, ctx, weights, explain=False))
        score, _ = _cochange_between(target.paths, other.paths, ctx, lookup=lookup)
        components["cochange"] = {"score": score}
        if not _anchor_list(target, other, components, ctx, weights, lookup=lookup):
            continue
        if best is not None and _cannot_win(target, other, components, weights, best):
            continue
        components["lexical"]["score"] = _lexical_score(target, other, ctx)[0]
        key = (round(_total_score(components, weights), 6), -other.number)
        if best is None or key > best:
            best = key
    return -best[1] if best is not None else None


def _rank_candidates(
    ctx: dict,
    weights: dict,
    number: int,
    limit: int | None,
    suppressed: frozenset[str],
    scoped: bool,
    merged_prs_only: bool = False,
) -> list[dict]:
    """similar()'s scoring core over a PREBUILT context (coupling keys
    already attached). Split out so the work-selection layer can rank
    candidates against one shared context instead of rebuilding
    ``build_context`` + ``_coupling_index`` per row (pr45 review K04);
    ``similar`` and the analog scan therefore share one code path and
    cannot diverge. Raises LookupError when the item is absent.
    ``merged_prs_only`` filters the candidate stream to MERGED PRs BEFORE
    the width cut (issue #69 AC8): an analog scan capped at 20 must not let
    21 issue candidates — or open-PR bait — displace the merged PR below
    them."""
    items = ctx["items"]
    target = items.get(number)
    if target is None:
        raise LookupError(f"item not found: #{number}")

    candidates = []
    route = ctx.get("route", "optimized")
    if route == "reference":
        return _rank_candidates_reference(
            ctx, weights, number, limit, suppressed, scoped, merged_prs_only
        )
    if route != "optimized":
        raise ValueError(f"unknown scoring route: {route!r}")
    anchor_index = _anchor_index(ctx)
    admitted: set[int] = set()
    for signature in target.signatures:
        admitted.update(anchor_index["signatures"].get(signature, ()))
    for neighbor in target.neighbors:
        admitted.update(anchor_index["neighbors"].get(neighbor, ()))
    for path in target.paths:
        admitted.update(anchor_index["paths"].get(path, ()))
        for partner in anchor_index["support_lookup"].get(path, ()):
            admitted.update(anchor_index["paths"].get(partner, ()))
    if (
        merged_prs_only and limit == 1 and not scoped and not suppressed
        and all(0 <= weights[name] <= _MAX_WEIGHT for name in DEFAULT_WEIGHTS)
    ):
        winner = _best_merged_pr(
            target, ctx, weights, admitted, anchor_index["support_lookup"],
        )
        if winner is None:
            return []
        # Only the winner needs the normal, complete public evidence.
        population = (items[winner],)
    else:
        population = items.values()
    for other in population:
        if other.number == number:
            continue
        if other.number not in admitted:
            continue
        if merged_prs_only and not (
            other.kind == "pr" and other.merged_at
        ):
            continue
        components = pair_components(target, other, ctx, weights)
        _apply_cochange(target, other, ctx, components)
        for name in suppressed:
            if name in components:
                components[name] = {"score": 0.0, "evidence": {"suppressed": True}}
        anchors = _anchor_list(target, other, components, ctx, weights)
        if scoped and anchors == ["cochange"]:
            # Scoped read: cochange may only raise, never create (see
            # similar's docstring) — with no other anchor the pair drops.
            anchors = []
        if not anchors:
            continue
        anchor = anchors[0]
        total = _total_score(components, weights)
        candidates.append(
            {
                "number": other.number,
                "kind": other.kind,
                "state": other.state,
                "title": other.title,
                "created_at": other.created_at,
                "anchor": anchor,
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
    if limit is not None:
        candidates = candidates[: _clamp_limit(limit)]
    return candidates


@_serialized_scoring
def similar(
    conn: sqlite3.Connection,
    repo: str,
    number: int,
    limit: int | None = 20,
    weights: dict | None = None,
    ls_files: list[str] | None = None,
    exclude_adjacency: set[frozenset[int]] | None = None,
    filtered_sources: set[str] | None = None,
    suppress_signals: set[str] | None = None,
    item_cutoff: str | None = None,
    comment_cutoff: str | None = None,
    route: str = "optimized",
    *,
    _target_paths: set[str] | None = None,
    _present_numbers: set[int] | None = None,
) -> dict:
    """Rank items related to ``number`` with per-signal evidence.

    Raises LookupError when the item does not exist in ``repo``. The target
    itself is never a candidate. A candidate pair is admitted only when an
    anchor signal fired (AC3's guard); raisers then lift its score.
    ``limit=None`` returns the complete ranked pool — the eval harness uses
    it to apply its own visibility filters BEFORE taking a top-N, so a
    post-cutoff leader can never crowd a pre-cutoff partner out of the
    window (pr43 review PRR-006).
    ``exclude_adjacency`` (eval) removes specific item pairs from the
    structural adjacency; ``filtered_sources`` (eval) drops keyword-derived
    edges from adjacency so comment-cutoff controls stay honest;
    ``suppress_signals`` (eval) zeroes named components — the harness
    suppresses ``signature`` because ``item_signatures`` rows carry no
    origin and a cutoff-visible subset cannot be reconstructed.
    ``item_cutoff``/``comment_cutoff`` (eval-only, default ``None`` =
    current state) scope the path evidence (issue #44): the vocabulary and
    the co-change population keep only merged PRs from before the item
    cutoff, and every scored item's comment/review-derived path references
    are cut at the comment cutoff. Under scoping the cochange signal also
    loses its pair-CREATING vote (it still scores, over the cutoff-scoped
    population, and raises an already-anchored pair): ``pr_files`` rows
    carry no per-file origin, so a cutoff-visible co-change subset cannot
    be reconstructed — the same conservative anchor suppression the eval
    applies to origin-less ``item_signatures`` rows.
    """
    if route not in ("optimized", "reference"):
        raise ValueError(f"unknown scoring route: {route!r}")
    weights = weights or load_weights()
    caps = _Capabilities(conn)
    ctx = build_context(
        conn,
        repo,
        caps,
        ls_files=ls_files,
        exclude_adjacency=exclude_adjacency,
        filtered_sources=filtered_sources,
        item_cutoff=item_cutoff,
        comment_cutoff=comment_cutoff,
    )
    ctx["route"] = route
    index, file_support, population = _coupling_index(
        conn, repo, caps, item_cutoff=item_cutoff
    )
    ctx["coupling_support"] = index
    ctx["coupling_filesupport"] = file_support
    ctx["coupling_population"] = population
    scoped = item_cutoff is not None or comment_cutoff is not None
    ranker = globals()["_rank_candidates_reference"] if route == "reference" else globals()["_rank_candidates"]
    candidates = ranker(
        ctx,
        weights,
        number,
        limit,
        frozenset(suppress_signals or ()),
        scoped,
    )
    if _target_paths is not None:
        _target_paths.update(ctx["items"][number].paths)
    if _present_numbers is not None:
        _present_numbers.intersection_update(ctx["items"])
    return {
        "target": number,
        "repo": repo,
        "candidates": candidates,
        "resolved_path_count": len(ctx["vocab"]),
        "weights": weights,
        "capabilities": caps.notes,
        "derived": True,
    }


@_serialized_scoring
def explain(
    conn: sqlite3.Connection,
    repo: str,
    a: int,
    b: int,
    weights: dict | None = None,
    ls_files: list[str] | None = None,
) -> dict:
    """Full per-signal breakdown for exactly one pair.

    ``similar``'s candidate entries are slices of the same
    :func:`pair_components` output this returns, so the two commands cannot
    diverge (AC4) — including under identical ``--ls-files`` input.
    """
    weights = weights or load_weights()
    caps = _Capabilities(conn)
    ctx = build_context(conn, repo, caps, ls_files=ls_files)
    index, file_support, population = _coupling_index(conn, repo, caps)
    ctx["coupling_support"] = index
    ctx["coupling_filesupport"] = file_support
    ctx["coupling_population"] = population
    items = ctx["items"]
    if a not in items:
        raise LookupError(f"item not found: #{a}")
    if b not in items:
        raise LookupError(f"item not found: #{b}")
    if a == b:
        return {
            "a": a,
            "b": b,
            "repo": repo,
            "components": {
                name: {"score": 0.0, "evidence": comp["evidence"]}
                for name, comp in pair_components(items[a], items[b], ctx, weights).items()
            }
            | {
                "cochange": {"score": 0.0, "evidence": {"pairs": []}},
            },
            "total_score": 0.0,
            "anchor": None,
            "resolved_path_count": len(ctx["vocab"]),
            "weights": weights,
            "capabilities": caps.notes,
            "derived": True,
        }
    ia, ib = items[a], items[b]
    components = pair_components(ia, ib, ctx, weights)
    _apply_cochange(ia, ib, ctx, components)
    anchors = _anchor_list(ia, ib, components, ctx, weights)
    return {
        "a": a,
        "b": b,
        "repo": repo,
        "components": {
            name: {"score": round(comp["score"], 6), "evidence": comp["evidence"]}
            for name, comp in components.items()
        },
        "total_score": round(_total_score(components, weights), 6),
        "anchors": anchors,
        "anchor": anchors[0] if anchors else None,
        "resolved_path_count": len(ctx["vocab"]),
        "weights": weights,
        "capabilities": caps.notes,
        "derived": True,
    }


def _merged_pr_paths(
    conn: sqlite3.Connection, repo: str, caps: _Capabilities
) -> set[str]:
    """Every path in any merged PR's files (removed excluded), regardless of
    the 2-50 population. Distinguishes "unknown path" from "exists but its
    PRs fall outside the coupling population"."""
    if not caps.has_pr_files:
        return set()
    paths: set[str] = set()
    for row in conn.execute(
        "SELECT pf.path FROM pr_files pf"
        " JOIN items i ON i.repo = pf.repo AND i.number = pf.number"
        " WHERE pf.repo = ? AND i.merged_at IS NOT NULL"
        " AND (pf.status IS NULL OR pf.status != 'removed')"
        + (" AND pf.file_observation_retained=0" if has_file_observation_retained(conn) else ""),
        (repo,),
    ):
        path = _norm_path(row["path"])
        if path:
            paths.add(path)
    return paths


def _coupling_index(
    conn: sqlite3.Connection,
    repo: str,
    caps: _Capabilities,
    item_cutoff: str | None = None,
) -> tuple[dict[str, list[tuple[str, float, int]]], dict[str, int], int]:
    """Co-change index over merged PRs touching 2-50 distinct files.

    Population N = merged PRs whose distinct stored file count is within
    [2, 50]. support(A,B) = number of those PRs containing both;
    confidence(B|A) = support(A,B) / support(A); the index stores, per file
    A, the pairs (B, confidence(B|A), support(A,B)) with support >= 1, and
    the per-file support(A) counts are returned alongside (they cannot be
    recovered from the pair index — averaging pair supports is not file
    support). Returns ``(index, file_support, population_n)``. Unmerged PRs
    are excluded by construction. ``item_cutoff`` (eval-only, default
    ``None``) keeps only PRs merged at/before the cutoff, so post-cutoff
    co-change support can never anchor a pair (issue #44 AC1).
    """
    if not caps.has_pr_files:
        return {}, {}, 0
    pr_paths: dict[int, set[str]] = {}
    coupling_sql = (
        "SELECT pf.number, pf.path FROM pr_files pf"
        " JOIN items i ON i.repo = pf.repo AND i.number = pf.number"
        " WHERE pf.repo = ? AND i.merged_at IS NOT NULL"
        " AND (pf.status IS NULL OR pf.status != 'removed')"
    )
    coupling_params: list[object] = [repo]
    if has_file_observation_retained(conn):
        coupling_sql += " AND pf.file_observation_retained=0"
    if item_cutoff is not None:
        coupling_sql += " AND i.merged_at <= ?"
        coupling_params.append(item_cutoff)
    for row in conn.execute(coupling_sql, coupling_params):
        path = _norm_path(row["path"])
        if path:
            pr_paths.setdefault(row["number"], set()).add(path)
    population = [paths for paths in pr_paths.values() if 2 <= len(paths) <= 50]
    pair_support: dict[tuple[str, str], int] = {}
    file_support: dict[str, int] = {}
    for paths in population:
        ordered = sorted(paths)
        for i, fa in enumerate(ordered):
            file_support[fa] = file_support.get(fa, 0) + 1
            for fb in ordered[i + 1 :]:
                key = (fa, fb)
                pair_support[key] = pair_support.get(key, 0) + 1
    index: dict[str, list[tuple[str, float, int]]] = {}
    for (fa, fb), sup in pair_support.items():
        conf_b_given_a = sup / file_support[fa]
        conf_a_given_b = sup / file_support[fb]
        index.setdefault(fa, []).append((fb, conf_b_given_a, sup))
        index.setdefault(fb, []).append((fa, conf_a_given_b, sup))
    for entries in index.values():
        entries.sort(key=lambda e: (-e[2], e[0]))
    return index, file_support, len(population)


def _coupling_with_renames(
    conn: sqlite3.Connection, repo: str, path: str, limit: int, renames: Renames,
    targets: dict[str, Identity],
) -> dict:
    """Follow the requested file across observed renames in the same population."""
    cur = conn.execute(
        "SELECT f.number, f.path, i.base_ref, i.merged_at"
        + (", f.file_observation_retained" if has_file_observation_retained(conn) else ", 0") +
        " FROM pr_files f JOIN items i ON i.repo=f.repo AND i.number=f.number"
        " WHERE f.repo=? AND i.merged_at IS NOT NULL"
        " AND (f.status IS NULL OR f.status!='removed') ORDER BY f.number",
        (repo,),
    )
    population = target_support = 0
    support: Counter[str] = Counter()
    paired: Counter[str] = Counter()
    for number, records in groupby(cur, key=lambda row: row[0]):
        raw = set()
        aliases = set()
        for _, name, branch, stamp, retained in records:
            if retained:
                continue
            normalized = _norm_path(name)
            if not normalized:
                continue
            raw.add(normalized)
            if branch in targets:
                matches = renames.identity(name, branch, stamp, number) == targets[branch]
            else:
                matches = normalized == path
            if matches:
                aliases.add(normalized)
        if not 2 <= len(raw) <= 50:
            continue
        population += 1
        support.update(raw)
        if aliases:
            target_support += 1
            paired.update(raw - aliases - {path})
    results = [
        {
            "path": peer,
            "support": count,
            "confidence": round(count / target_support, 6),
            "lift": round(population * count / (target_support * support[peer]), 6),
        }
        for peer, count in sorted(paired.items(), key=lambda pair: (-pair[1], pair[0]))[:limit]
    ]
    return {
        "path": path,
        "repo": repo,
        "population_prs": population,
        "results": results,
        "reason": None if results else (
            "excluded_from_population" if population else "no_merged_prs"
        ),
        "derived": True,
        "rename_lineage": renames.evidence(path, set(targets.values())),
    }


@snapshot_read
def coupling(
    conn: sqlite3.Connection,
    repo: str,
    path: str,
    limit: int = 20,
) -> dict:
    """Files that change together with ``path``, with support/confidence/lift.

    lift = N * support(A,B) / (support(A) * support(B)); it is ``null`` —
    never NaN or infinite — when either file never appears alone in the
    population. Zero-support queries return an explicit empty result with a
    reason instead of silent zeros.
    """
    limit = _clamp_limit(limit)
    caps = _Capabilities(conn)
    normalized = _norm_path(path)
    renames = Renames(conn, repo)
    targets = renames.targets(conn, repo, normalized)
    if targets:
        return _coupling_with_renames(conn, repo, normalized, limit, renames, targets)
    index, file_support, population_n = _coupling_index(conn, repo, caps)
    merged_paths = _merged_pr_paths(conn, repo, caps)
    entries = index.get(normalized, [])
    results = []
    for fb, conf, sup in entries[: max(0, limit)]:
        sup_b = file_support.get(fb, 0)
        sup_a = file_support.get(normalized, 0)
        lift = None
        if sup_b and sup_a:
            lift = population_n * sup / (sup_a * sup_b)
        results.append(
            {
                "path": fb,
                "support": sup,
                "confidence": round(conf, 6),
                "lift": round(lift, 6) if lift is not None else None,
            }
        )
    reason = None
    if not results:
        if not population_n:
            reason = "no_merged_prs"
        elif normalized not in file_support:
            # The path exists in merged PRs but its PRs fall outside the
            # 2-50 population (single-file / 51-file): exists-but-excluded.
            # A path no merged PR ever touched is genuinely unknown.
            if normalized in merged_paths:
                reason = "excluded_from_population"
            else:
                reason = "unknown_path"
        else:
            reason = "excluded_from_population"
    return {
        "path": normalized,
        "repo": repo,
        "population_prs": population_n,
        "results": results,
        "reason": reason,
        "derived": True,
        **({"rename_lineage": renames.evidence(normalized, set())}
           if normalized in renames.unresolved or renames.limited else {}),
    }


def origin_timestamp(
    conn: sqlite3.Connection, repo: str, number: int, origin: str
) -> tuple[str | None, bool]:
    """Resolve one ``item_path_refs`` origin to its source timestamp.

    Returns ``(timestamp, resolved)``. Per-prefix joins (each scoped by repo
    and owning number): ``issue_comment:<id>`` / ``review_comment:<id>`` →
    the ``comments`` row of that kind and github id → ``created_at``;
    ``review:<id>`` → the ``reviews`` row → ``submitted_at`` (reviews carry
    submitted_at, not created_at); ``body`` → ``(None, True)`` (the item's
    own body — cutoff governance is the caller's revisions check). A missing
    or ambiguous source row returns ``(None, False)`` — the caller must
    treat that row conservatively (suppress + flag leakage).
    """
    prefix, _, id_part = origin.partition(":")
    if prefix == "body":
        return None, True
    if not id_part or not id_part.isdigit():
        return None, False
    if prefix in ("issue_comment", "review_comment"):
        row = conn.execute(
            "SELECT created_at FROM comments WHERE repo = ? AND number = ?"
            " AND kind = ? AND github_id = ?",
            (repo, number, prefix, int(id_part)),
        ).fetchone()
        if row is None or row["created_at"] is None:
            return None, False
        return row["created_at"], True
    if prefix == "review":
        row = conn.execute(
            "SELECT submitted_at FROM reviews WHERE repo = ? AND number = ?"
            " AND id = ?",
            (repo, number, int(id_part)),
        ).fetchone()
        if row is None or row["submitted_at"] is None:
            return None, False
        return row["submitted_at"], True
    return None, False


@_serialized_scoring
def localize_files(
    conn: sqlite3.Connection,
    repo: str,
    number: int,
    weights: dict | None = None,
    cutoff: str | None = None,
    top: int = 5,
    excluded_prs: set[int] | None = None,
    comment_cutoff: str | None = None,
    route: str = "optimized",
    *,
    _target_paths: set[str] | None = None,
) -> dict:
    """Rank candidate files for an issue (the ranked input eval scores).

    ``route="optimized"`` uses the inverted-index candidate prefilter;
    ``route="reference"`` scans every eligible item as the pre-optimization
    control. Unknown routes are rejected. The candidate pool is the path
    vocabulary from PRs merged at or before the item-visibility cutoff
    (``cutoff``), minus ``excluded_prs`` (eval removes
    the target's closing PRs so their files cannot leak into the pool).
    Co-visibility (defined): item X is co-visible with the target when it
    shares at least one resolved path with it, or a coupling edge with
    support >= 2 connects one of X's resolved files to one of the target's —
    all within the cutoff. When ``comment_cutoff`` is set (the ground-truth
    fix PR's creation), the target's own path references are filtered by
    their origin timestamps: refs from comments/reviews after that moment
    are excluded, an origin that fails to resolve suppresses the ref and
    flags the result. Deterministic order: score descending, then path
    ascending.

    ``weights`` is accepted for call-site symmetry with :func:`similar` and
    :func:`explain` but is unused today: file ranking is weight-free, so no
    ``[derive]`` configuration is loaded here (an invalid weights file must
    not abort a weight-free command — pr43 review PRR-025).
    """
    if route not in {"optimized", "reference"}:
        raise ValueError(f"unknown scoring route: {route!r}")
    caps = _Capabilities(conn)
    ctx = build_context(conn, repo, caps)
    ctx["route"] = route
    items = ctx["items"]
    target = items.get(number)
    if target is None:
        raise LookupError(f"item not found: #{number}")
    cutoff_dt = _parse_instant(cutoff or target.created_at)
    comment_cutoff_dt = _parse_instant(comment_cutoff)
    leakage_notes: list[str] = []

    # The target's own resolved refs, filtered by the comment cutoff when the
    # eval harness supplies one.
    target_paths: set[str]
    if comment_cutoff_dt is not None:
        pool_vocab = ctx["vocab"]
        by_suffix: dict[str, list[str]] = {}
        for path in pool_vocab:
            parts = PurePosixPath(path).parts
            for i in range(len(parts)):
                by_suffix.setdefault("/".join(parts[i:]), []).append(path)
        target_paths = set()
        if caps.has_path_refs:
            # Pre-v9 stores have no item_path_refs table: there are no stored
            # refs to resolve, so target_paths stays empty instead of
            # crashing (pr43 review PRR-011).
            for row in conn.execute(
                "SELECT path, origin FROM item_path_refs WHERE repo = ? AND number = ?",
                (repo, number),
            ):
                ref = _norm_path(row["path"])
                if not ref:
                    continue
                ts, resolved = origin_timestamp(conn, repo, number, row["origin"])
                if not resolved:
                    leakage_notes.append(f"origin_unresolved:{row['origin']}")
                    continue
                ts_dt = _parse_instant(ts)
                if row["origin"] != "body":
                    if ts_dt is None:
                        leakage_notes.append(f"origin_unresolved:{row['origin']}")
                        continue
                    if ts_dt > comment_cutoff_dt:
                        continue
                resolved_path = _resolve_ref(ref, pool_vocab, by_suffix)
                if resolved_path is not None:
                    target_paths.add(resolved_path)
    else:
        target_paths = set(target.paths)

    merged_at: dict[int, str | None] = {}
    if caps.has_pr_files:
        for row in conn.execute(
            "SELECT number, merged_at FROM items WHERE repo = ?"
            " AND kind = 'pr' AND merged_at IS NOT NULL",
            (repo,),
        ):
            merged_at[row["number"]] = row["merged_at"]

    def _within_cutoff(pr_number: int) -> bool:
        if excluded_prs and pr_number in excluded_prs:
            return False
        if cutoff_dt is None:
            return True
        merged = _parse_instant(merged_at.get(pr_number))
        return merged is not None and merged <= cutoff_dt

    # Cutoff-restricted vocabulary and per-item eligible path sets.
    eligible: dict[int, set[str]] = {n: set() for n in items}
    pool: set[str] = set()
    if caps.has_pr_files:
        for row in conn.execute(
            "SELECT pf.number, pf.path FROM pr_files pf"
            " JOIN items i ON i.repo = pf.repo AND i.number = pf.number"
            " WHERE pf.repo = ? AND i.merged_at IS NOT NULL"
            " AND (pf.status IS NULL OR pf.status != 'removed')",
            (repo,),
        ):
            if _within_cutoff(row["number"]):
                path = _norm_path(row["path"])
                if path:
                    eligible.setdefault(row["number"], set()).add(path)
                    pool.add(path)
    target_paths = {p for p in target_paths if p in pool}

    if _target_paths is not None:
        _target_paths.update(target_paths)

    # Co-change within the cutoff window only.
    pr_paths: dict[int, set[str]] = {}
    for n, paths in eligible.items():
        if n in merged_at and paths:
            pr_paths[n] = paths
    population = [paths for paths in pr_paths.values() if 2 <= len(paths) <= 50]
    pair_support: dict[tuple[str, str], int] = {}
    file_support: dict[str, int] = {}
    for paths in population:
        ordered = sorted(paths)
        for i, fa in enumerate(ordered):
            file_support[fa] = file_support.get(fa, 0) + 1
            for fb in ordered[i + 1 :]:
                key = (fa, fb)
                pair_support[key] = pair_support.get(key, 0) + 1

    def _pair_conf(fa: str, fb: str) -> float:
        if fa > fb:
            fa, fb = fb, fa
        sup = pair_support.get((fa, fb), 0)
        denom = file_support.get(fa, 0)
        return sup / denom if denom else 0.0

    # Co-visible items: share a resolved path with the target, or carry a
    # coupling edge (support >= 2) to one of the target's paths. Every
    # offered file carries (score, support): the coupling support count
    # behind the score — the shared-path offers count the file's own
    # coupling support, the co-visible offers count the file-pair support
    # that produced their confidence. Deterministic order: score DESC,
    # support DESC, path ASC (issue #68 AC5: equal-confidence ties break by
    # evidence strength, never by path name).
    covisible_files: dict[str, tuple[float, int]] = {}

    def _offer(path: str, score: float, support: int) -> None:
        current = covisible_files.get(path)
        if current is None or (score, support) > current:
            covisible_files[path] = (score, support)

    for path in target_paths:
        _offer(path, 1.0, file_support.get(path, 0))

    def _scan_candidate_items(candidate_items) -> int:
        items_scanned = 0
        for other_num, other_paths in candidate_items:
            items_scanned += 1
            if other_num == number or not other_paths:
                continue
            shares = target_paths & other_paths
            linked = bool(shares) or any(
                pair_support.get((min(fa, fb), max(fa, fb)), 0) >= 2
                for fa in other_paths
                for fb in target_paths
            )
            if not linked:
                continue
            other_score = 0.0
            other_support = 0
            for fa in other_paths:
                for fb in target_paths:
                    conf = _pair_conf(fa, fb)
                    if conf > other_score or (
                        conf == other_score
                        and pair_support.get((min(fa, fb), max(fa, fb)), 0)
                        > other_support
                    ):
                        other_score = conf
                        other_support = pair_support.get(
                            (min(fa, fb), max(fa, fb)), 0
                        )
            for path in other_paths:
                # Only the shared paths themselves carry the direct 1.0
                # evidence; the co-visible item's other paths carry the
                # pair confidence, never the shared-path score.
                if path in shares:
                    _offer(path, 1.0, max(file_support.get(path, 0), other_support))
                else:
                    _offer(path, other_score, other_support)
        return items_scanned

    possible_others: set[int] = set()
    if target_paths and route == "optimized":
        path_to_items: dict[str, set[int]] = {}
        for item_number, paths in eligible.items():
            for path in paths:
                path_to_items.setdefault(path, set()).add(item_number)
        linked_partners: dict[str, set[str]] = {}
        for (first, second), support_count in pair_support.items():
            if support_count >= 2:
                linked_partners.setdefault(first, set()).add(second)
                linked_partners.setdefault(second, set()).add(first)
        for path in target_paths:
            possible_others.update(path_to_items.get(path, ()))
            for partner in linked_partners.get(path, ()):
                possible_others.update(path_to_items.get(partner, ()))

    if target_paths and route == "reference":
        # The exhaustive loop below is the pre-optimization control scan.
        localize_items_scanned = _scan_candidate_items(eligible.items())
    elif target_paths and route == "optimized":
        localize_items_scanned = _scan_candidate_items(
            (other_num, eligible.get(other_num, set()))
            for other_num in sorted(possible_others)
        )
    else:
        localize_items_scanned = 0
    ctx["localize_scan_visits"] = {
        "route": route,
        "items_scanned": localize_items_scanned,
    }
    ranked = sorted(
        (
            (p, sc, sup)
            for p, (sc, sup) in covisible_files.items()
            if p in pool
        ),
        key=lambda e: (-e[1], -e[2], e[0]),
    )[: max(0, top)]
    return {
        "target": number,
        "repo": repo,
        "cutoff": cutoff or target.created_at,
        "files": [
            {"path": p, "score": round(sc, 6), "support": sup}
            for p, sc, sup in ranked
        ],
        "pool_size": len(pool),
        "leakage_notes": sorted(set(leakage_notes)),
        "scan_visits": ctx["localize_scan_visits"],
        "derived": True,
    }


# ==== issue #30: triage / bundle / brief (the work-selection layer) =========

#: Default ``[triage]`` table (AC9's blessed values, issue 30 comment
#: 6510715064). Overrides live in the same TOML chain as ``[derive]``:
#: ``<store>/config.toml`` -> ``.zaxbygraph.toml`` (cwd) -> ``--config``.
TRIAGE_DEFAULTS = {
    "demand": 1.0,
    "leverage": 1.0,
    "risk": 1.0,
    "priority": 1.0,
    "stage2_weight": 0.25,
    "top_k": 50,
    "affinity_floor": 1.0,
    "cohesion_fraction": 0.5,
    "max_files": 12,
    "test_globs": ["tests/*"],
    "tracking_labels": [],
    "formula_version": "triage.v2",
}

#: [triage] map tables (exact name -> weight; the weight clamps to [0, 1]
#: AT SCORING TIME so the payload echo keeps the configured magnitude).
_TRIAGE_MAP_KEYS = ("labels", "types", "fields")

_TRIAGE_REQUIRES = {
    "reactions_plus1": "requires: reactions object absent from the stored payload",
    "milestone_due": "requires: milestone due_on absent from the stored payload",
    "sub_issue_gap": "requires: sub_issues_summary absent from the stored payload",
    "reopens": "requires: item_events table absent (pre-v10 store)",
    "issue_type": "requires: item_type absent or [triage.types] map not configured",
    "label_weight": "requires: no labels on the item or [triage.labels] map not configured",
    "field_weight": "requires: no issue field values or [triage.fields] map not configured",
}


def _triage_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_bounded_triage_number(value: object) -> bool:
    """True when ``value`` is finite AND within the ``_MAX_WEIGHT`` magnitude
    cap — the mirror of [derive]'s PRR-013 guard. An unbounded [triage]
    weight turns ``stage1`` into ``inf``, which ``json.dump`` emits as bare
    ``Infinity`` (not valid RFC 8259); ``math.isfinite`` raises
    ``OverflowError`` (not ValueError) on ints too large for float, so the
    magnitude check needs its own try/except (pr45 review K13)."""
    try:
        return math.isfinite(value) and value <= _MAX_WEIGHT
    except OverflowError:
        return False


def load_triage_config(
    store_config: str | None = None,
    cwd_config: str | None = None,
    explicit_config: str | None = None,
) -> dict:
    """Resolve the effective ``[triage]`` table: defaults, then store, then
    cwd, then an explicit ``--config`` path — scalars merge per key and the
    label/type/field maps merge PER NAME (later sources win per name, never
    replacing the whole map). Raises :class:`ConfigError` naming the file
    for malformed TOML, unknown keys, invalid value types, or weights past
    the ``_MAX_WEIGHT`` magnitude cap (the mirror of [derive]'s PRR-013
    guard — an unbounded weight overflows ``stage1`` to a bare JSON
    ``Infinity``; pr45 review K13).

    Returns the effective table, always carrying every default key plus the
    three maps (empty dicts when unconfigured) — this dict is the payload
    ``weights`` echo and the input to bundle_id's config hash, and its
    ``_config_source`` key names which level supplied the table
    (``explicit``/``cwd``/``store``/``defaults``).
    """
    cfg = dict(TRIAGE_DEFAULTS)
    maps = {key: {} for key in _TRIAGE_MAP_KEYS}
    cfg.update(maps)
    supplied: str | None = None
    sources = [
        ("store", store_config),
        ("cwd", cwd_config),
        ("explicit", explicit_config),
    ]
    for label, path in sources:
        if not path:
            continue
        try:
            with open(path, "rb") as fh:
                data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(
                f"malformed TOML in {label} config: {exc}", path=path
            ) from exc
        except OSError as exc:
            raise ConfigError(f"cannot read {label} config: {exc}", path=path) from exc
        table = data.get("triage", {})
        if not isinstance(table, dict):
            raise ConfigError("[triage] must be a TOML table", path=path)
        if table:
            supplied = label
        for key, value in table.items():
            if key in _TRIAGE_MAP_KEYS:
                if not isinstance(value, dict):
                    raise ConfigError(f"[triage] {key} must be a TOML table", path=path)
                for name, weight in value.items():
                    if (
                        not _triage_number(weight)
                        or not _is_bounded_triage_number(weight)
                        or weight < 0
                    ):
                        raise ConfigError(
                            f"[triage] {key}.{name} must be a finite non-negative"
                            f" number <= {_MAX_WEIGHT}",
                            path=path,
                        )
                    maps[key][name] = float(weight)
            elif key in ("demand", "leverage", "risk", "priority", "stage2_weight",
                         "affinity_floor", "cohesion_fraction"):
                if not _triage_number(value) or not _is_bounded_triage_number(value) or value < 0:
                    raise ConfigError(
                        f"[triage] {key} must be a finite non-negative number"
                        f" <= {_MAX_WEIGHT}",
                        path=path,
                    )
                cfg[key] = float(value)
            elif key in ("top_k", "max_files"):
                if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                    raise ConfigError(
                        f"[triage] {key} must be a positive integer", path=path
                    )
                cfg[key] = int(value)
            elif key == "test_globs":
                if not isinstance(value, list) or not all(
                    isinstance(g, str) for g in value
                ):
                    raise ConfigError(
                        "[triage] test_globs must be a list of fnmatch patterns",
                        path=path,
                    )
                cfg[key] = list(value)
            elif key == "tracking_labels":
                if not isinstance(value, list) or not all(
                    isinstance(g, str) and g for g in value
                ):
                    raise ConfigError(
                        "[triage] tracking_labels must be a list of label names",
                        path=path,
                    )
                cfg[key] = list(value)
            elif key == "formula_version":
                if not isinstance(value, str) or not value:
                    raise ConfigError(
                        "[triage] formula_version must be a non-empty string",
                        path=path,
                    )
                cfg[key] = value
            else:
                raise ConfigError(
                    f"unknown [triage] key {key!r}"
                    f" (allowed: {sorted(set(TRIAGE_DEFAULTS) | set(_TRIAGE_MAP_KEYS))})",
                    path=path,
                )
    cfg.update(maps)
    cfg["_config_source"] = supplied or "defaults"
    return cfg


def _triage_config_source(cfg: dict) -> str:
    """The payload-facing config_source echo: the chain label plus a
    ``+built-in-labels`` suffix when the built-in priority map is
    supplying the label weights (issue #69 AC7). The chain-level
    ``_config_source`` key stays the pure label (defaults/store/cwd/
    explicit) — the config-chain contract pins those exact values."""
    source = cfg.get("_config_source") or "defaults"
    if not cfg.get("labels"):
        source += "+built-in-labels"
    return source


def _triage_config_chain(
    conn: sqlite3.Connection, explicit: str | None
) -> tuple[str | None, str | None, str | None]:
    """The load_triage_config source chain discovered from a read
    connection: ``<store>/config.toml`` (via PRAGMA database_list — the
    derived functions never receive the db path), ``.zaxbygraph.toml`` in
    the cwd, then the explicit ``--config`` path."""
    store_cfg: str | None = None
    try:
        for _seq, name, file in conn.execute("PRAGMA database_list"):
            if name == "main" and file:
                candidate = Path(file).parent / "config.toml"
                if candidate.is_file():
                    store_cfg = str(candidate)
                break
    except sqlite3.Error:
        store_cfg = None
    cwd_cfg = None
    candidate = Path(".zaxbygraph.toml")
    if candidate.is_file():
        cwd_cfg = str(candidate)
    return store_cfg, cwd_cfg, explicit


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _actors_has_bot(conn: sqlite3.Connection) -> bool:
    """Whether ``actors.is_bot`` is readable on this store (swarm feedback
    FB-001 / ASM-1). The column is v12-only: the bot-exclusion reads
    (``SELECT ... WHERE is_bot = 1`` and the inbound-mentions ``sa.is_bot``
    join) crash with OperationalError on a pre-v12 store. Reads never
    migrate (the pr45 K01 rule — and _require_bot_flags is the
    migration-forcing path this must NOT route through), so the probe is a
    plain PRAGMA: absent table or absent column both answer False and the
    callers degrade bot-free (no login counted as a bot)."""
    try:
        return any(
            row[1] == "is_bot"
            for row in conn.execute("PRAGMA table_info(actors)")
        )
    except sqlite3.Error:
        return False


def _item_state_map(conn: sqlite3.Connection, repo: str) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for row in conn.execute(
        "SELECT number, kind, state, merged_at, draft FROM items WHERE repo = ?",
        (repo,),
    ):
        out[row["number"]] = {
            "kind": row["kind"],
            "state": row["state"],
            "merged_at": row["merged_at"],
            "draft": row["draft"],
        }
    return out


def _synced_at(conn: sqlite3.Connection, repo: str) -> str | None:
    """The store's latest sync stamp: last_incr_sync_at falling back to
    last_full_sync_at — the triage/hotspot as-of anchor, so ranking is
    wall-clock independent and deterministic per store state."""
    row = conn.execute(
        "SELECT last_incr_sync_at, last_full_sync_at FROM sync_state WHERE repo = ?",
        (repo,),
    ).fetchone()
    if row is None:
        return None
    return row["last_incr_sync_at"] or row["last_full_sync_at"]


def _dependency_count(value: object) -> int | None:
    """A malformed listing field provides no usable count.

    SQLite's INTEGER affinity can retain text and fractional values. Never
    truncate them into a gate or discard known edges because of a bad row.
    """
    return value if type(value) is int and value >= 0 else None


def _unresolved_open_blockers(
    reported_open_count: int,
    local_open_count: int,
    known_item_count: int,
    reported_total_count: int | None,
    has_unknown_foreign_or_missing: bool,
) -> int:
    """Return excess open blockers only when the report implies missing IDs."""
    if reported_open_count <= local_open_count:
        return 0
    # A stale open count alone does not establish that a blocker is missing.
    if (
        has_unknown_foreign_or_missing
        or reported_open_count > known_item_count
        or (
            reported_total_count is not None
            and reported_total_count > known_item_count
        )
    ):
        return reported_open_count - local_open_count
    return 0


def _triage_features(
    conn: sqlite3.Connection,
    repo: str,
    cfg: dict,
    claims_explicit: str | None = None,
    *,
    _claims_config: dict | None = None,
) -> dict:
    """Stage-1 raw features and gates for EVERY open issue: demand
    (reactions/participants/comments/duplicates/mentions), leverage
    (blocking/sub-issue gap/milestone), risk (reopens/file reverts) and the
    gate shapes (blocked/assigned/linked_pr/locked). Reactions and the
    milestone due date parse Python-side from ``raw_json`` — no JSON1.

    Pre-v7 capability gating (pr45 review K01): reads never migrate a
    store, so the v7 items columns (``comment_count``, ``item_type``,
    ``sub_issues_*``, ``dependencies_*``) and the ``assignees`` table are
    probed (PRAGMA table_info / sqlite_master) before any SELECT names
    them. On a pre-v7 store the affected features report ``None`` (the
    blessed missing-feature rule: excluded from the group mean, surfaced
    with a ``requires`` note naming the absent column) and the ``assigned``
    gate simply cannot fire — the same degradation the #29 siblings'
    ``_Capabilities`` serve, never an ``OperationalError``."""
    has_events = _table_exists(conn, "item_events")
    has_field_values = _table_exists(conn, "issue_field_values")
    has_assignees = _table_exists(conn, "assignees")
    item_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(items)")
    }
    has_comment_count = "comment_count" in item_cols
    has_item_type = "item_type" in item_cols
    has_sub_issues = (
        "sub_issues_total" in item_cols and "sub_issues_completed" in item_cols
    )
    has_dependencies_blocked_by = "dependencies_blocked_by" in item_cols
    has_dependencies_blocking = "dependencies_blocking" in item_cols
    has_dependencies_total_blocked_by = "dependencies_total_blocked_by" in item_cols
    has_dependencies = has_dependencies_blocked_by and has_dependencies_blocking

    # Column list assembled per capability: absent v7 columns select NULL so
    # the feature lands MISSING downstream instead of crashing the read.
    cols = ["number", "title", "author", "locked", "raw_json"]
    cols.append("comment_count" if has_comment_count else "NULL AS comment_count")
    cols.append("item_type" if has_item_type else "NULL AS item_type")
    cols.append("sub_issues_total" if has_sub_issues else "NULL AS sub_issues_total")
    cols.append(
        "sub_issues_completed" if has_sub_issues
        else "NULL AS sub_issues_completed"
    )
    cols.append(
        "dependencies_blocked_by" if has_dependencies_blocked_by
        else "NULL AS dependencies_blocked_by"
    )
    cols.append(
        "dependencies_blocking" if has_dependencies_blocking
        else "NULL AS dependencies_blocking"
    )
    cols.append(
        "dependencies_total_blocked_by" if has_dependencies_total_blocked_by
        else "NULL AS dependencies_total_blocked_by"
    )

    rows: dict[int, dict] = {}
    for row in conn.execute(
        f"SELECT {', '.join(cols)} FROM items"
        " WHERE repo = ? AND kind = 'issue' AND state = 'open'",
        (repo,),
    ):
        values = dict(row)
        raw = stored_item_payload(values.pop("raw_json"))
        reconcile_dependency_counts(values, raw)
        # Extract the two other raw signals now and release the payload.
        reactions = raw.get("reactions")
        if isinstance(reactions, dict):
            plus1 = reactions.get("+1", 0)
            reactions_raw: int | None = plus1 if isinstance(plus1, int) else 0
        else:
            reactions_raw = None

        milestone = raw.get("milestone")
        if isinstance(milestone, dict) and milestone.get("due_on"):
            milestone_due: str | None = str(milestone["due_on"])
        else:
            milestone_due = None
        values["reactions_plus1"] = reactions_raw
        values["milestone_due"] = milestone_due
        rows[values["number"]] = values

    # Bot exclusion (issue #69 AC2): participants counts PEOPLE. Bot
    # logins come from actors.is_bot (the [bot]-suffix verdict the real
    # ingest path records); a login with no actors row is not an
    # established bot and stays counted. is_bot is a v12 column: without
    # it no login counts as a bot (FB-001's bot-free degradation), never
    # an OperationalError on a pre-v12 store.
    bot_logins: set[str] = set()
    if _actors_has_bot(conn):
        for row in conn.execute(
            "SELECT login FROM actors WHERE is_bot = 1"
        ):
            if row["login"]:
                bot_logins.add(row["login"])
    comment_authors: dict[int, set[str]] = {}
    for row in conn.execute(
        "SELECT number, author FROM comments WHERE repo = ? AND author IS NOT NULL",
        (repo,),
    ):
        if row["author"] not in bot_logins:
            comment_authors.setdefault(row["number"], set()).add(row["author"])
    review_authors: dict[int, set[str]] = {}
    for row in conn.execute(
        "SELECT number, author FROM reviews WHERE repo = ? AND author IS NOT NULL",
        (repo,),
    ):
        if row["author"] not in bot_logins:
            review_authors.setdefault(row["number"], set()).add(row["author"])

    inbound_dups: dict[int, int] = {}
    for row in conn.execute(
        "SELECT dst_id, COUNT(DISTINCT src_id) AS n FROM edges"
        " WHERE repo = ? AND rel IN ('duplicate_of', 'duplicate_keyword')"
        " AND src_type = 'item' AND dst_type = 'item' GROUP BY dst_id",
        (repo,),
    ):
        try:
            inbound_dups[int(row["dst_id"])] = int(row["n"])
        except (TypeError, ValueError):
            continue
    # Demand quality (issue #69 AC2): a mention counts as demand only from
    # a source that itself represents open human work — closed sources are
    # done, sources that are the target's own children owe their attention
    # to the parent, and bot-authored sources are automation, not demand.
    inbound_mentions: dict[int, int] = {}
    # The bot leg of the demand-quality filter joins actors.is_bot — a
    # v12-only column (FB-001): on a pre-v12 store the term is dropped and
    # the filter degrades bot-free (every open non-child source counts).
    bot_source_term = (
        " AND COALESCE(sa.is_bot, 0) = 0" if _actors_has_bot(conn) else ""
    )
    for row in conn.execute(
        "SELECT e.dst_id AS dst_id, COUNT(DISTINCT e.src_id) AS n"
        " FROM edges e"
        " JOIN items src ON src.repo = e.repo"
        "   AND src.number = CAST(e.src_id AS INTEGER)"
        " LEFT JOIN actors sa ON sa.login = src.author"
        " WHERE e.repo = ? AND e.rel = 'mentions'"
        " AND e.src_type = 'item' AND e.dst_type = 'item'"
        " AND src.state = 'open'" + bot_source_term +
        " AND NOT EXISTS ("
        "   SELECT 1 FROM edges c WHERE c.repo = e.repo AND c.rel = 'child_of'"
        "   AND c.src_type = 'item' AND c.src_id = e.src_id"
        "   AND c.dst_type = 'item' AND c.dst_id = e.dst_id)"
        " GROUP BY e.dst_id",
        (repo,),
    ):
        try:
            inbound_mentions[int(row["dst_id"])] = int(row["n"])
        except (TypeError, ValueError):
            continue

    blocked_by_edges: list[tuple[int, int]] = []
    unknown_blocker_sources: set[int] = set()
    any_blocked_by = False
    for row in conn.execute(
        "SELECT src_id, dst_id FROM edges WHERE repo = ? AND rel = 'blocked_by'"
        " AND src_type = 'item' AND dst_type = 'item'",
        (repo,),
    ):
        any_blocked_by = True
        try:
            src = int(row["src_id"])
        except (TypeError, ValueError):
            continue
        try:
            dst = int(row["dst_id"])
        except (TypeError, ValueError):
            unknown_blocker_sources.add(src)
            continue
        blocked_by_edges.append((src, dst))
    states = _item_state_map(conn, repo)

    reverted_prs: set[int] = set()
    for row in conn.execute(
        "SELECT DISTINCT dst_id FROM edges WHERE repo = ? AND rel = 'reverts'"
        " AND src_type = 'item' AND dst_type = 'item'",
        (repo,),
    ):
        try:
            reverted_prs.add(int(row["dst_id"]))
        except (TypeError, ValueError):
            continue

    reopens: dict[int, int] = {}
    if has_events:
        for row in conn.execute(
            "SELECT number, COUNT(*) AS n FROM item_events"
            " WHERE repo = ? AND type = 'reopened' GROUP BY number",
            (repo,),
        ):
            reopens[row["number"]] = int(row["n"])

    assignees: set[int] = set()
    if has_assignees:
        for row in conn.execute(
            "SELECT DISTINCT number FROM assignees WHERE repo = ?", (repo,)
        ):
            assignees.add(row["number"])

    field_values: dict[int, list[str]] = {}
    if has_field_values:
        for row in conn.execute(
            "SELECT number, value FROM issue_field_values WHERE repo = ?", (repo,)
        ):
            if row["value"] is not None:
                field_values.setdefault(row["number"], []).append(row["value"])

    # Per-item inbound blocking counts still use the edge stream when it
    # carries any rows, else dependencies_blocking (echoed as blocking_source).
    # blocking_open counts open AND UNGATED blocked items — rankable work N
    # unblocks. Counting a gated blocked item would float a blocker of
    # already-excluded work above every other row without unblocking
    # anything the ranking could act on.
    blocking_open_edges: dict[int, int] = {}
    known_blockers: dict[int, set[int]] = {}
    open_blockers: dict[int, set[int]] = {}
    for src, dst in blocked_by_edges:
        target_state = states.get(dst, {}).get("state")
        if target_state not in ("open", "closed"):
            unknown_blocker_sources.add(src)
            continue
        known_blockers.setdefault(src, set()).add(dst)
        if target_state == "open":
            open_blockers.setdefault(src, set()).add(dst)

    unresolved_blocker_counts: dict[int, int] = {}
    listing_blocker_counts: dict[int, int] = {}
    for number, row in rows.items():
        # Only a usable open count can establish an excess over known IDs.
        reported_open = _dependency_count(row["dependencies_blocked_by"])
        if not any_blocked_by and reported_open is not None:
            listing_blocker_counts[number] = reported_open
        reported_total = _dependency_count(row["dependencies_total_blocked_by"])
        unresolved = _unresolved_open_blockers(
            reported_open or 0,
            len(open_blockers.get(number, set())),
            len(known_blockers.get(number, set())),
            reported_total,
            number in unknown_blocker_sources,
        )
        if unresolved:
            unresolved_blocker_counts[number] = unresolved

    linked_pr_dsts: dict[int, set[int]] = {}
    for row in conn.execute(
        "SELECT src_id, dst_id FROM edges WHERE repo = ? AND rel = 'linked_pr'"
        " AND src_type = 'item' AND dst_type = 'item'",
        (repo,),
    ):
        try:
            linked_pr_dsts.setdefault(int(row["src_id"]), set()).add(
                int(row["dst_id"])
            )
        except (TypeError, ValueError):
            continue
    # Keyword/closing-ref linked PRs, batched like the sibling lookups (one
    # grouped query over all open issues instead of one query per row).
    # The gate keys on whether the closure ever MATERIALIZED: a PR the
    # store knows merged never gates again (merged_at IS NULL check), in
    # any view — an as-of replay shadows items with the REAL merge stamp
    # under asof_real_merged_at (evaluate.prepare_snapshot), so a fix PR
    # whose merge postdates the stamp still cannot gate its issues out of
    # the replayed pool (C1's leak leg).
    merged_gate_col = "i.merged_at"
    try:
        item_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(items)")
        }
        if "asof_real_merged_at" in item_columns:
            merged_gate_col = "COALESCE(i.asof_real_merged_at, i.merged_at)"
    except sqlite3.Error:
        pass
    keyword_closers: dict[int, set[int]] = {}
    for row in conn.execute(
        "SELECT CAST(e.dst_id AS INTEGER) AS issue, CAST(e.src_id AS INTEGER)"
        " AS pr FROM edges e JOIN items i ON i.repo = e.repo"
        " AND i.number = CAST(e.src_id AS INTEGER)"
        " WHERE e.repo = ? AND e.src_type = 'item' AND e.dst_type = 'item'"
        " AND e.rel IN ('closes', 'closes_keyword')"
        " AND i.kind = 'pr' AND i.state = 'open'"
        f" AND {merged_gate_col} IS NULL AND NOT COALESCE(i.draft, 0)"
        " AND e.evidence NOT LIKE 'comment:%'"
        " AND e.evidence NOT LIKE 'review:%'",
        (repo,),
    ):
        try:
            keyword_closers.setdefault(int(row["issue"]), set()).add(
                int(row["pr"])
            )
        except (TypeError, ValueError):
            continue
    # Tracking-gate inputs (issue #69 AC1): the link-stream parentage map
    # (child_of runs child -> parent, store.py's link stream), plus the
    # checkbox-aware body map branch (c) needs. Round 1 removed the
    # body-mention branch entirely (FB-003/TF-1: prose citations gated
    # ordinary work); round 3 restores ONLY the task-list half — a body
    # reference counts as tracked-child work when the container's own body
    # shows it as a checkbox reference (a task list), never as a prose
    # citation.
    child_of_children: dict[int, set[int]] = {}
    for row in conn.execute(
        "SELECT src_id, dst_id FROM edges WHERE repo = ? AND rel = 'child_of'"
        " AND src_type = 'item' AND dst_type = 'item'",
        (repo,),
    ):
        try:
            child = int(row["src_id"])
            parent = int(row["dst_id"])
        except (TypeError, ValueError):
            continue
        child_of_children.setdefault(parent, set()).add(child)
    # Minimal body-mention map (the round-1 removal deleted its predecessor;
    # restored scoped): open issues' body@-evidence outbound mentions of
    # issue-kind targets. These are the candidates whose own bodies get the
    # checkbox scan below — the scan, not the mention edge, decides whether
    # a reference is task-list tracking.
    body_mention_dsts: dict[int, set[int]] = {}
    for row in conn.execute(
        "SELECT src_id, dst_id FROM edges WHERE repo = ? AND rel = 'mentions'"
        " AND src_type = 'item' AND dst_type = 'item'"
        " AND evidence LIKE 'body@%'",
        (repo,),
    ):
        try:
            src = int(row["src_id"])
            dst = int(row["dst_id"])
        except (TypeError, ValueError):
            continue
        if src in rows and states.get(dst, {}).get("kind") == "issue":
            body_mention_dsts.setdefault(src, set()).add(dst)
    # Task-list references: scan each candidate's own body (the store row's
    # body — as-of text under a replayed snapshot) for checkbox lines that
    # reference an item — '- [x] #N' / '- [ ] #N'. The mark may be checked
    # or unchecked: the mark is only the task-list marker, the CHILD STATE
    # decides completeness at the gate below. A prose citation ('regression
    # seen in #800') never matches the marker and stays rankable (TF-1's
    # negative case stays fixed).
    tasklist_children: dict[int, set[int]] = {}
    tasklist_unchecked_lines: set[int] = set()
    if body_mention_dsts:
        for row in conn.execute(
            "SELECT number, body FROM items"
            " WHERE repo = ? AND kind = 'issue' AND state = 'open'",
            (repo,),
        ):
            if row["number"] not in body_mention_dsts or not row["body"]:
                continue
            found: set[int] = set()
            for line in row["body"].split("\n"):
                stripped = line.lstrip()
                m = re.match(r"[-*]\s+\[([ xX])\]", stripped)
                if m is None:
                    continue
                if m.group(1) == " ":
                    tasklist_unchecked_lines.add(row["number"])
                # Every issue reference on a checkbox line is a task-list
                # child; a digit run past the reference cap is not a
                # reference (the same digit bound the keyword extractor
                # applies — the (?!\d) guard keeps a longer run from
                # matching as its 10-digit prefix). The found set is then
                # INTERSECTED with the item's stored body@ mention edges,
                # which already passed the extractor's cross-repo filter
                # and masking, so `other/repo#5` or `#5abc` in a checkbox
                # never attaches to local item 5 (unlike a raw scan).
                for match in re.finditer(
                    r"#(\d{1,%d})(?!\d)" % _MAX_REF_DIGITS, line
                ):
                    found.add(int(match.group(1)))
            found &= body_mention_dsts[row["number"]]
            if found:
                tasklist_children[row["number"]] = found
    tracking_label_rows: dict[int, set[str]] = {}
    tracking_labels = {str(x) for x in (cfg.get("tracking_labels") or [])}
    if tracking_labels and _table_exists(conn, "labels"):
        for row in conn.execute(
            "SELECT number, name FROM labels WHERE repo = ?", (repo,)
        ):
            tracking_label_rows.setdefault(row["number"], set()).add(row["name"])

    # The claimed gate (issues #74/#77): an active trusted work-claim
    # comment on an open issue (or NAMING it) gates the issue out of the
    # ranking. The [claims] values ride the same store/cwd/explicit chain
    # as [triage] -- INCLUDING the explicit --config path the caller gave
    # load_triage_config (a file may carry both [triage] and [claims] --
    # `triage --config f.toml` with `[claims] enabled = false` must
    # actually disable the gate); the gate
    # map is DERIVED from the canonical claim list in claims.py, and the
    # effective table rides the payload as the separate claims_config echo
    # (the top-level config_source stays the [triage] chain, untouched).
    claims_cfg = (
        _claims_config if _claims_config is not None
        else _claims.load_claims_config(*_triage_config_chain(conn, claims_explicit))
    )
    claims_gate: dict[int, dict] = _claims.claims_gate_by_number(
        conn, repo, claims_cfg
    )

    # Gates first (blocking_open needs to know which blocked items are
    # themselves ungated).
    gates_by: dict[int, list[str]] = {}
    closeable_trackers: set[int] = set()
    for number, row in rows.items():
        gates: list[str] = []
        if number in claims_gate:
            gates.append("claimed")
        is_blocked = bool(open_blockers.get(number)) or bool(
            unresolved_blocker_counts.get(number)
        )
        if is_blocked:
            gates.append("blocked")
        if number in assignees:
            gates.append("assigned")
        direct_linked = any(
            states.get(dst, {}).get("state") == "open"
            and states.get(dst, {}).get("kind") == "pr"
            and states.get(dst, {}).get("merged_at") is None
            and not states.get(dst, {}).get("draft")
            for dst in linked_pr_dsts.get(number, set())
        )
        keyword_linked = bool(keyword_closers.get(number))
        if direct_linked:
            gates.append("linked_pr")
        elif keyword_linked:
            gates.append("linked_pr (append-only evidence; may be stale)")
        if row["locked"]:
            gates.append("locked")
        # Tracking gate (issue #69 AC1): a container whose tracked work is
        # all done is closeable work, not rankable work. Every branch needs
        # NON-EMPTY evidence, and unknown child states never satisfy a
        # completeness branch (fail-closed: an unknown state is not
        # "closed").
        sub_total = row["sub_issues_total"]
        sub_done = row["sub_issues_completed"]
        tracking_columns = bool(
            sub_total is not None
            and int(sub_total) > 0
            and sub_done is not None
            and int(sub_done) == int(sub_total)
        )
        children = child_of_children.get(number, set())
        tracking_children = bool(children) and all(
            states.get(child, {}).get("state") == "closed" for child in children
        )
        # Branch (c), checkbox-aware: a COMPLETED task list in the
        # container's own body — non-empty checkbox-referenced child set,
        # every box checked, and every member an issue-kind item with known
        # state 'closed' (an unknown state never satisfies completeness, and
        # neither does a non-issue member). Prose citations never enter the
        # set; only an all-boxes-checked list is evidence-complete and joins
        # closeable_trackers below.
        tasklist = tasklist_children.get(number, set())
        tracking_tasklist = (
            bool(tasklist)
            and number not in tasklist_unchecked_lines
            and all(
                states.get(child, {}).get("kind") == "issue"
                and states.get(child, {}).get("state") == "closed"
                for child in tasklist
            )
        )
        # Branch (d) stays configuration-driven.
        tracking_label = bool(tracking_labels & tracking_label_rows.get(number, set()))
        if (
            tracking_columns
            or tracking_children
            or tracking_tasklist
            or tracking_label
        ):
            gates.append("tracking")
        if tracking_columns or tracking_children or tracking_tasklist:
            closeable_trackers.add(number)
        gates_by[number] = gates

    for src, dst in blocked_by_edges:
        src_state = states.get(src)
        if (
            src_state
            and src_state["state"] == "open"
            and src_state.get("kind") == "issue"
            and not gates_by.get(src)
        ):
            blocking_open_edges[dst] = blocking_open_edges.get(dst, 0) + 1

    out: dict[int, dict] = {}
    for number, row in rows.items():
        participants = set(comment_authors.get(number, set()))
        participants |= review_authors.get(number, set())
        # The item's own author is subject to the same bot exclusion as the
        # comment/review authors (IA-2/CUB-9702): a bot-filed issue adds no
        # human participant. bot_logins is empty on a pre-v12 store, so the
        # degradation is bot-free exactly like the sibling reads.
        if row["author"] and row["author"] not in bot_logins:
            participants.add(row["author"])

        blocking_open: int | None
        if any_blocked_by:
            blocking_open = blocking_open_edges.get(number, 0)
        elif not has_dependencies:
            # Pre-v7 store: the dependency columns were never extracted, so
            # the feature is MISSING, not zero.
            blocking_open = None
        elif row["dependencies_blocking"] is not None:
            blocking_open = _dependency_count(row["dependencies_blocking"])
        else:
            blocking_open = 0

        if row["sub_issues_total"] is None:
            gap: int | None = None
        else:
            gap = max(
                0, int(row["sub_issues_total"]) - int(row["sub_issues_completed"] or 0)
            )

        comments: int | None = (
            int(row["comment_count"] or 0)
            if row["comment_count"] is not None
            else None
        )

        gates = gates_by[number]

        out[number] = {
            "number": number,
            "title": row["title"],
            "item_type": row["item_type"],
            "reactions_plus1": row["reactions_plus1"],
            "milestone_due": row["milestone_due"],
            "participants": len(participants),
            "comments": comments,
            "inbound_duplicates": inbound_dups.get(number, 0),
            "inbound_mentions": inbound_mentions.get(number, 0),
            "blocking_open": blocking_open,
            "sub_issue_gap": gap,
            "reopens": reopens.get(number, 0) if has_events else None,
            "field_values": field_values.get(number, []),
            "reverted_prs": reverted_prs,
            "gates": gates,
        }
    requires_notes: dict[str, str] = {}
    if not has_comment_count:
        requires_notes["comments"] = (
            "requires: items.comment_count column absent (pre-v7 store)"
        )
    if not has_dependencies:
        requires_notes["blocking_open"] = (
            "requires: items dependency columns absent (pre-v7 store)"
        )
    if not has_sub_issues:
        requires_notes["sub_issue_gap"] = (
            "requires: items.sub_issues_* columns absent (pre-v7 store)"
        )
    if not has_item_type:
        requires_notes["issue_type"] = (
            "requires: items.item_type column absent (pre-v7 store)"
        )
    return {
        "features": out,
        "blocking_source": (
            "edges" if any_blocked_by
            else "dependencies_blocking" if has_dependencies
            else "absent (pre-v7 store)"
        ),
        "open_blockers": open_blockers,
        "listing_blocker_counts": listing_blocker_counts,
        "unresolved_blocker_counts": unresolved_blocker_counts,
        "requires_notes": requires_notes,
        "closeable_trackers": sorted(closeable_trackers),
        "claims_gate": claims_gate,
        "claims_config": claims_cfg,
    }


def _triage_normalize(name: str, raw, asof_dt: datetime | None):
    """One feature's normalized [0, 1] value; None when the feature is
    missing (04-root-cause.md section 2's documented calibrations:
    reactions /3, participants /3, comments /5, duplicates 0/1,
    mentions /10, blocking /3, gap /3, milestone 14-day window vs
    triage_asof, reopens /1, file_reverts /1, priority weights clamped)."""
    if raw is None:
        return None
    if name in ("reactions_plus1", "participants"):
        return min(1.0, raw / 3.0)
    if name == "comments":
        return min(1.0, raw / 5.0)
    if name == "inbound_duplicates":
        return 1.0 if raw >= 1 else 0.0
    if name == "inbound_mentions":
        return min(1.0, raw / 10.0)
    if name in ("blocking_open", "sub_issue_gap"):
        return min(1.0, raw / 3.0)
    if name == "milestone_due":
        if asof_dt is None:
            return None
        due = _parse_instant(raw)
        if due is None:
            return 0.0
        if due < asof_dt or due <= asof_dt + timedelta(days=14):
            return 1.0
        return 0.0
    if name in ("reopens", "file_reverts"):
        return min(1.0, raw / 1.0)
    if name in ("issue_type", "label_weight", "field_weight"):
        return _clamp01(raw)
    raise ValueError(f"unknown triage feature {name!r}")


_TRIAGE_GROUPS = {
    "demand": ("reactions_plus1", "participants", "comments",
               "inbound_duplicates", "inbound_mentions"),
    "leverage": ("blocking_open", "sub_issue_gap", "milestone_due"),
    "risk": ("reopens", "file_reverts"),
    "priority": ("issue_type", "label_weight", "field_weight"),
}


def _triage_row_scores(
    feat: dict,
    cfg: dict,
    asof_dt: datetime | None,
    requires_overrides: dict[str, str] | None = None,
) -> dict:
    """Group means over PRESENT features (missing excluded from the mean;
    an all-missing group contributes 0) and the stage-1 sum. The raw echo
    carries the SOURCE data (the item_type string; the matched map weights
    for label/field); normalization reads the configured weights.
    ``requires_overrides`` carries capability-absence notes (pre-v7 stores)
    that name the actual cause — the absent column — instead of the
    payload-side ``_TRIAGE_REQUIRES`` wording."""
    raw = {
        "reactions_plus1": feat["reactions_plus1"],
        "participants": feat["participants"],
        "comments": feat["comments"],
        "inbound_duplicates": feat["inbound_duplicates"],
        "inbound_mentions": feat["inbound_mentions"],
        "blocking_open": feat["blocking_open"],
        "sub_issue_gap": feat["sub_issue_gap"],
        "milestone_due": feat["milestone_due"],
        "reopens": feat["reopens"],
        "file_reverts": feat["file_reverts"],
        "issue_type": feat["item_type"],
        "label_weight": feat["label_weight"],
        "field_weight": feat["field_weight"],
    }
    scoring_source = dict(raw)
    scoring_source["issue_type"] = feat["issue_type_weight"]
    normalized = {
        name: _triage_normalize(name, scoring_source[name], asof_dt)
        for name in raw
    }
    groups = {}
    for group, names in _TRIAGE_GROUPS.items():
        present = [normalized[n] for n in names if normalized[n] is not None]
        groups[group] = (
            cfg[group] * (sum(present) / len(present)) if present else 0.0
        )
    overrides = requires_overrides or {}
    missing = {
        name: overrides.get(name)
        or _TRIAGE_REQUIRES[name]
        for name, value in normalized.items()
        if value is None
        and (name in overrides or name in _TRIAGE_REQUIRES)
    }
    if asof_dt is None:
        # Without an as-of stamp the milestone window cannot fire even when
        # a due date exists; the reason must name the actual cause.
        missing["milestone_due"] = "requires: triage_asof (sync stamp) unknown"
    return {
        "stage1": sum(groups.values()),
        "groups": groups,
        "features_raw": raw,
        "features_normalized": normalized,
        "features_missing": missing,
    }


def _analog_for(
    conn: sqlite3.Connection,
    repo: str,
    number: int,
    reverted_prs: set[int],
    ctx: dict | None = None,
    weights: dict | None = None,
    route: str = "optimized",
) -> tuple[dict | None, int]:
    """The issue's best PR analog: the top ``similar`` MERGED-PR candidate
    under the effective [derive] weights (capped scan, the candidate filter
    applied BEFORE the cap — issue #69 AC8: open non-merged PRs are bait,
    never analogs). Returns ``(analog_evidence, regression_flag)`` —
    regression fires when the analog PR has an inbound 'reverts' edge (a
    reverted fix). ``ctx`` is a PREBUILT context (coupling keys attached)
    reused across the top-K rows — the per-row ``similar`` rebuild cost
    top_k full context builds (pr45 review K04); when absent one is built
    here, so a bare library call behaves exactly like ``similar``."""
    weights = weights or load_weights()
    if ctx is None or "coupling_support" not in ctx:
        caps = _Capabilities(conn)
        ctx = build_context(conn, repo, caps)
        index, file_support, population = _coupling_index(conn, repo, caps)
        ctx["coupling_support"] = index
        ctx["coupling_filesupport"] = file_support
        ctx["coupling_population"] = population
    ctx["route"] = route
    ranker = globals()["_rank_candidates_reference"] if route == "reference" else globals()["_rank_candidates"]
    for cand in ranker(
        ctx, weights, number, 1, frozenset(), False, merged_prs_only=True
    ):
        analog = {"number": cand["number"], "anchor": cand["anchor"]}
        return analog, 1 if cand["number"] in reverted_prs else 0
    return None, 0


def _triage_compute(
    conn: sqlite3.Connection,
    repo: str,
    cfg: dict,
    top_k: int,
    weights: dict | None = None,
    claims_explicit: str | None = None,
    only: int | None = None,
    _prepared: dict | None = None,
    route: str = "optimized",
) -> dict:
    """The full two-stage triage computation shared by triage/bundle/brief:
    stage-1 features + gates for every open issue, stage-2 (hotspot,
    regression, analog) for the top-K UNGATED rows only (gated rows never
    consume stage-2 slots). ONE context + coupling index is built here and
    shared by every stage-2 analog scan (the per-row ``similar`` rebuild
    cost one full context per row — pr45 review K04); ``weights`` is the
    effective [derive] table for those scans (None -> load_weights()
    defaults, preserving bare library-call behavior).
    ``claims_explicit`` is the caller's explicit --config path, threaded to
    the [claims] chain so the claimed gate honours the same file the
    [triage] table came from. ``only`` (issue #70 AC1) scores ONE
    issue instead of every open one - the brief path - while sharing
    every line of the arithmetic: stage 1 still runs over the whole
    population (it is cheap, and the requested row's RANK among that
    population decides its top-K eligibility exactly as the full
    triage decides it), the hotspot normalisation still runs over the
    whole ungated population so the max is identical, and only the
    requested row's expensive stage 2 ever runs - and only when that
    rank puts it inside top_k, so a brief for an outside-top-K issue
    reports the same ``not_computed (outside top_k)`` row the full
    ranking would. The returned ``rows`` carry just that row."""
    if _prepared and "ctx" in _prepared:
        caps = _prepared["caps"]
        ctx = _prepared["ctx"]
    else:
        caps = _Capabilities(conn)
        ctx = build_context(conn, repo, caps)
        index, file_support, population = _coupling_index(conn, repo, caps)
        ctx["coupling_support"] = index
        ctx["coupling_filesupport"] = file_support
        ctx["coupling_population"] = population
        if _prepared is not None:
            _prepared.update(caps=caps, ctx=ctx)
    ctx["route"] = route
    if _prepared is not None and "analog_weights" in _prepared:
        analog_weights = _prepared["analog_weights"]
    else:
        analog_weights = weights or load_weights()
        if _prepared is not None:
            _prepared["analog_weights"] = analog_weights
    asof = _synced_at(conn, repo)
    asof_dt = _parse_instant(asof)

    # path -> merged PR numbers (the vocabulary map build_context keeps
    # internally; rebuilt here for the hotspot arithmetic) + PR merge stamps.
    path_prs: dict[str, set[int]] = {}
    if caps.has_pr_files:
        for row in conn.execute(
            "SELECT pf.number, pf.path FROM pr_files pf"
            " JOIN items i ON i.repo = pf.repo AND i.number = pf.number"
            " WHERE pf.repo = ? AND i.merged_at IS NOT NULL"
            " AND (pf.status IS NULL OR pf.status != 'removed')",
            (repo,),
        ):
            path = _norm_path(row["path"])
            if path:
                path_prs.setdefault(path, set()).add(row["number"])
    merged_at: dict[int, str | None] = {}
    for row in conn.execute(
        "SELECT number, merged_at FROM items"
        " WHERE repo = ? AND merged_at IS NOT NULL",
        (repo,),
    ):
        merged_at[row["number"]] = row["merged_at"]

    base = _triage_features(
        conn, repo, cfg, claims_explicit=claims_explicit,
        **({"_claims_config": _prepared["claims_config"]}
           if _prepared is not None and "claims_config" in _prepared else {}),
    )
    if _prepared is not None:
        _prepared["claims_config"] = base["claims_config"]
    features = base["features"]
    items = ctx["items"]

    rows: list[dict] = []
    for number, feat in features.items():
        item = items.get(number)
        labels = set(item.labels) if item is not None else set()
        # Priority features — the blessed missing-feature rule: source data
        # absent -> missing; configured map with no match -> present 0.0;
        # map weights clamp [0, 1] at scoring, raw values echo unclamped.
        if feat["item_type"] is None or not cfg["types"]:
            feat["issue_type_weight"] = None
        else:
            feat["issue_type_weight"] = cfg["types"].get(feat["item_type"], 0.0)
        if not labels:
            feat["label_weight"] = None
        elif not cfg["labels"]:
            # Built-in fallback map (issue #69 AC7): case-insensitive
            # matching; a configured map with no match stays a present 0.0.
            feat["label_weight"] = max(
                (BUILTIN_LABEL_WEIGHTS.get(name.lower(), 0.0) for name in labels),
                default=0.0,
            )
        else:
            feat["label_weight"] = max(
                (cfg["labels"].get(name, 0.0) for name in labels), default=0.0
            )
        if not feat["field_values"] or not cfg["fields"]:
            feat["field_weight"] = None
        else:
            feat["field_weight"] = max(
                (cfg["fields"].get(value, 0.0) for value in feat["field_values"]),
                default=0.0,
            )
        resolved = set(item.paths) if item is not None else set()
        feat["file_reverts"] = len(
            {
                pr
                for path in resolved
                for pr in path_prs.get(path, set())
                if pr in feat["reverted_prs"]
            }
        )
        scores = _triage_row_scores(
            feat, cfg, asof_dt, requires_overrides=base["requires_notes"]
        )
        row_out = {
            "number": number,
            "title": feat["title"],
            "gates": list(feat["gates"]),
            "ranked": not feat["gates"],
            "scores": scores,
            "resolved_paths": sorted(resolved),
            "stage1": scores["stage1"],
        }
        claim_evidence = base["claims_gate"].get(number)
        if claim_evidence is not None:
            # Parsed evidence for the claimed gate (author, token, time,
            # URL; the comment text stays untrusted_text-wrapped).
            row_out["claim_evidence"] = claim_evidence
        rows.append(row_out)
    rows.sort(key=lambda r: (-r["stage1"], r["number"]))
    ungated = [r for r in rows if r["ranked"]]

    # Hotspot phase 1 (issue #69 AC7, formula triage.v2): the RAW recency
    # sum is computed for EVERY ungated row — that population is the
    # normalization denominator, so an outside-top-K row can determine the
    # max while its stage-2 fields stay uncomputed. Contribution: per
    # (file, merge-event) exp(-age_days / HOTSPOT_DECAY_DAYS), hub files
    # discounted by the affinity table's hub_floor.
    hub_share_map = ctx["hub_share_of_population"]
    hub_share_cut = analog_weights.get("hub_share", DEFAULT_HUB_SHARE)
    hub_floor = analog_weights.get("hub_floor", DEFAULT_HUB_FLOOR)

    def _hotspot_raw(resolved_paths: list[str]) -> float:
        if asof_dt is None:
            return 0.0
        total = 0.0
        for path in resolved_paths:
            share = hub_share_map.get(path, 0.0)
            discount = hub_floor if share and share >= hub_share_cut else 1.0
            for pr in path_prs.get(path, set()):
                merged = _parse_instant(merged_at.get(pr))
                if merged is None:
                    continue
                age_days = max(0.0, (asof_dt - merged).total_seconds() / 86400.0)
                total += discount * math.exp(-age_days / HOTSPOT_DECAY_DAYS)
        return total

    for row in ungated:
        raw = _hotspot_raw(row["resolved_paths"])
        row["hotspot_raw"] = round(raw, 9)
    max_raw = max((r["hotspot_raw"] for r in ungated), default=0.0)


    # Stage 2 for the top-K UNGATED rows only (top-K contract preserved:
    # analog/regression work and the stage-2 bonus stay top-K-only; only
    # the cheap raw sums ran for everyone).
    stage2_rows = ungated[: max(1, top_k)]
    if only is not None:
        # Single-row mode (issue #70 AC1): the requested row keeps its
        # full-population stage-1 rank, so its top-K ELIGIBILITY is the
        # full triage's - an outside-top-K brief reports the same
        # not_computed row the ranking would, never a stage-2 score the
        # full compute would refuse it. Only that one row's expensive
        # stage 2 runs; the other top-K rows are left uncomputed (and
        # dropped from the payload below).
        stage2_rows = [r for r in stage2_rows if r["number"] == only]
    for row in stage2_rows:
        number = row["number"]
        hotspot = row["hotspot_raw"] / max_raw if max_raw > 0 else 0.0
        analog, regression = _analog_for(
            conn,
            repo,
            number,
            features[number]["reverted_prs"],
            ctx=ctx,
            weights=analog_weights,
            route=route,
        )
        bonus = cfg["stage2_weight"] * (hotspot + regression) / 2.0
        row["hotspot"] = hotspot
        row["regression"] = regression
        row["analog"] = analog
        row["stage2"] = bonus
        row["total_score"] = row["stage1"] + bonus
    computed = {r["number"] for r in stage2_rows}
    for row in ungated:
        if row["number"] in computed:
            continue
        row["hotspot"] = None
        row["regression"] = None
        row["analog"] = None
        row["stage2"] = None
        row["total_score"] = row["stage1"]
        if only is not None and row["number"] != only:
            # Not the requested row: this payload never scores it.
            row["note"] = "not_computed (single-row mode)"
        else:
            row["note"] = "not_computed (outside top_k)"
    for row in rows:
        if not row["ranked"]:
            row["hotspot_raw"] = None
            row["hotspot"] = None
            row["regression"] = None
            row["analog"] = None
            row["stage2"] = None
            row["note"] = "not_computed (gated)"
            row["total_score"] = row["stage1"]

    if only is not None:
        # The population existed to rank THIS row and to normalise its
        # hotspot; the payload carries the one row the caller asked for.
        rows = [r for r in rows if r["number"] == only]
        ungated = [r for r in ungated if r["number"] == only]

    return {
        "rows": rows,
        "ungated": ungated,
        "asof": asof,
        "blocking_source": base["blocking_source"],
        "open_blockers": base["open_blockers"],
        "listing_blocker_counts": base["listing_blocker_counts"],
        "unresolved_blocker_counts": base["unresolved_blocker_counts"],
        "closeable_trackers": base["closeable_trackers"],
        "claims_gate": base["claims_gate"],
        "claims_config": base["claims_config"],
        "ctx": ctx,
        "caps": caps,
        "features": features,
        "path_prs": path_prs,
        "merged_at": merged_at,
        "analog_weights": analog_weights,
    }


def _gated_block(rows: list[dict]) -> dict:
    """The gated reporting block (issue #69 AC5): every gated open issue,
    under its gate names, with the total count. The claimed gate's parsed
    evidence (author, token, time, url, untrusted_text text) rides under
    ``claims`` (issues #74/#77)."""
    gated_rows = [r for r in rows if not r["ranked"]]
    by_gate: dict[str, list[int]] = {}
    for r in gated_rows:
        for gate in r["gates"]:
            by_gate.setdefault(gate, []).append(r["number"])
    claims_evidence = [
        dict(r["claim_evidence"], number=r["number"])
        for r in gated_rows
        if "claim_evidence" in r
    ]
    return {
        "count": len(gated_rows),
        "by_gate": by_gate,
        "numbers": sorted(r["number"] for r in gated_rows),
        "claims": claims_evidence,
    }


def _asof_meta_echo(conn: sqlite3.Connection, repo: str) -> dict:
    """As-of disclosure echo (issue #68 AC7, final-critic F2): when the
    payload is answered from a prepared snapshot view (evaluate's
    prepare_snapshot), ``temp.asof_meta`` carries the instant and the
    snapshot's disclosure keys; echo them so a payload consumer can see the
    answer is as-of-scoped — that labels/assignees/field values were
    suppressed wholesale (undated current-state rows), that evidence edges
    were suppressed by source, and whose text at T could not be certified.
    Returns ``{}`` on a live (non-as-of) read — the keys do not appear."""
    try:
        rows = {
            row["key"]: row["value"]
            for row in conn.execute("SELECT key, value FROM temp.asof_meta")
        }
    except sqlite3.Error:
        return {}
    # Every asof_meta value is stored JSON-encoded (prepare_snapshot writes
    # json.dumps(v)), so the repo guard compares the DECODED value.
    try:
        meta_repo = json.loads(rows.get("repo", "null"))
    except (TypeError, ValueError):
        meta_repo = None
    if meta_repo != repo or "as_of" not in rows:
        return {}
    try:
        out: dict = {"as_of": json.loads(rows["as_of"])}
    except (TypeError, ValueError):
        return {}
    for key in ("exclude_pr", "text_as_of_unknown", "disclosures"):
        if key in rows:
            try:
                out[key] = json.loads(rows[key])
            except (TypeError, ValueError):
                # The raw value still discloses more than its absence would.
                out[key] = rows[key]
    return out


def _triage_row_payload(row: dict) -> dict:
    """The EXPLAIN row: the full per-feature dump (issue #70 AC8: the slim
    default drops these; --explain restores them verbatim)."""
    return {
        "number": row["number"],
        "title": row["title"],
        "gates": list(row["gates"]),
        "ranked": row["ranked"],
        "scores": {
            "stage1": row["scores"]["stage1"],
            "groups": row["scores"]["groups"],
            "features_raw": row["scores"]["features_raw"],
            "features_normalized": row["scores"]["features_normalized"],
            "features_missing": row["scores"]["features_missing"],
        },
        "total_score": row["total_score"],
        "stage2": row["stage2"],
        "hotspot": row["hotspot"],
        "hotspot_raw": row.get("hotspot_raw"),
        "regression": row["regression"],
        "analog": row["analog"],
        "resolved_paths": row["resolved_paths"],
        # The claimed gate's parsed evidence rides the row (issues #74/#77);
        # brief strips it per its budget contract below.
        **({"claim_evidence": row["claim_evidence"]} if "claim_evidence" in row else {}),
        **({"note": row["note"]} if "note" in row else {}),
    }


def _triage_slim_row(row: dict, item: _ItemData | None) -> dict:
    """The slim default row (issue #70 AC3): the decision fields an agent
    acts on; the per-feature dumps and the requires-sentences move to the
    payload-level legend (``features_missing`` appears at most once per
    payload). ``--explain`` restores the full dump per row."""
    out: dict = {
        "number": row["number"],
        "title": row["title"],
        "gates": list(row["gates"]),
        "ranked": row["ranked"],
        "scores": {
            "stage1": row["scores"]["stage1"],
            "groups": row["scores"]["groups"],
        },
        "total_score": row["total_score"],
        "stage2": row["stage2"],
        "hotspot": row["hotspot"],
        "regression": row["regression"],
        "top_files": row["resolved_paths"][:5],
    }
    if item is not None:
        out["labels"] = sorted(item.labels)
        out["author"] = item.author
        out["created_at"] = item.created_at
        out["updated_at"] = item.updated_at
        out["html_url"] = item.html_url
    return out


def _triage_features_legend(rows: list[dict]) -> dict:
    """The payload-level legend: the union of every row's
    features_missing sentences, carried ONCE per payload (issue #70 AC3)."""
    missing: dict = {}
    for row in rows:
        for key, sentence in (row["scores"].get("features_missing") or {}).items():
            missing.setdefault(key, sentence)
    return missing


def _cursor_key(total: float, number: int) -> str:
    return f"{round(total, 9):.9f}:{number}"


def _capture_visible_paths(
    items: dict[int, _ItemData], paths: dict[int, list[str] | None],
) -> None:
    """Copy only requested item paths from the context used by the scorer."""
    for number in paths:
        if number in items:
            paths[number] = sorted(items[number].paths)


@_serialized_scoring
def triage(
    conn: sqlite3.Connection,
    repo: str,
    limit: int = 20,
    cursor: str | None = None,
    top_k: int | None = None,
    include_gated: bool = False,
    config: str | None = None,
    weights: dict | None = None,
    as_of: str | None = None,
    explain: bool = False,
    route: str = "optimized",
    *,
    _visible_paths: dict[int, list[str] | None] | None = None,
    _analog_admissions: dict[int, bool | None] | None = None,
) -> dict:
    """Two-stage triage of every open issue (issue #30, 04-root-cause.md
    section 2). Read-only; ``config`` is an explicit ``[triage]`` TOML path
    (highest precedence over the store/cwd chain); ``weights`` is the
    effective ``[derive]`` table for the stage-2 analog scans (None ->
    ``load_weights()`` defaults, preserving bare library-call behavior).
    Gated rows (blocked by an open item, assigned, linked to an open PR,
    locked, or a tracking container) are excluded from the default ranking
    — the observable default-exclusion contract — and return with
    ``ranked: false`` under ``include_gated``. The gate vocabulary is
    exactly ``blocked``, ``assigned``, ``linked_pr``,
    ``linked_pr (append-only evidence; may be stale)``, ``locked`` and
    ``tracking`` (the fifth value marks keyword/closing-ref linked-PR
    evidence, which is append-only and may lag a re-sync; ``tracking``
    fires on any of its four branches — sub-issues complete, every
    child_of child closed, every task-list (checkbox) reference in the
    item's own body pointing at a closed issue, or a configured
    ``tracking_labels`` label — each
    needing non-empty evidence). ORDER:
    total_score DESC, number ASC. ``cursor`` is
    validated whole: an unknown number, or a total half that no longer
    matches that row's current total, restarts from the top (the README's
    documented restart); a malformed cursor raises ``ValueError``.
    ``as_of`` (issue #68 AC7) answers from a temp-table as-of snapshot
    view built and torn down around the computation (evaluate's
    prepare_snapshot owns the view; an unparseable stamp is a
    ``bad_request`` ValueError)."""
    if route not in ("optimized", "reference"):
        raise ValueError(f"unknown scoring route: {route!r}")
    cfg = load_triage_config(*_triage_config_chain(conn, config))
    effective_top_k = top_k if top_k is not None else cfg["top_k"]
    if not isinstance(effective_top_k, int) or effective_top_k < 1:
        raise ValueError(f"top_k must be a positive integer, not {effective_top_k!r}")
    if as_of is not None:
        if _parse_instant(as_of) is None:
            raise ValueError(f"bad_request: unparseable --as-of value: {as_of!r}")
        from zaxbygraph.evaluate import prepare_snapshot, drop_snapshot

        conn = prepare_snapshot(conn, repo, as_of=as_of, exclude_pr=None, reopen=True)
        try:
            return _triage(conn, repo, cfg, effective_top_k, limit, cursor,
                           include_gated, weights, claims_explicit=config,
                           explain=explain, route=route, _visible_paths=_visible_paths,
                           _analog_admissions=_analog_admissions)
        finally:
            drop_snapshot(conn)
    with _read_snapshot(conn):
        return _triage(conn, repo, cfg, effective_top_k, limit, cursor,
                       include_gated, weights, claims_explicit=config,
                       explain=explain, route=route, _visible_paths=_visible_paths,
                       _analog_admissions=_analog_admissions)


def _triage(
    conn: sqlite3.Connection,
    repo: str,
    cfg: dict,
    effective_top_k: int,
    limit: int,
    cursor: str | None,
    include_gated: bool,
    weights: dict | None,
    claims_explicit: str | None = None,
    explain: bool = False,
    route: str = "optimized",
    _visible_paths: dict[int, list[str] | None] | None = None,
    _analog_admissions: dict[int, bool | None] | None = None,
) -> dict:
    compute = _triage_compute(
        conn, repo, cfg, effective_top_k, weights=weights,
        claims_explicit=claims_explicit, route=route,
    )
    if _visible_paths is not None:
        _capture_visible_paths(compute["ctx"]["items"], _visible_paths)
    if _analog_admissions is not None:
        for row in compute["ungated"]:
            number = row["number"]
            if number in _analog_admissions and row["stage2"] is not None:
                _analog_admissions[number] = row["analog"] is not None

    def _sort_key(row: dict) -> tuple[float, int]:
        return (-row["total_score"], row["number"])

    if include_gated:
        ordered = sorted(compute["rows"], key=_sort_key)
    else:
        ordered = sorted((r for r in compute["rows"] if r["ranked"]), key=_sort_key)

    start = 0
    if cursor:
        # Both halves are validated, not just parsed: the cursor is a hint
        # about a position in THIS ranking, so a number that left the
        # ranking (or whose total half no longer matches the row's current
        # total — the ranking moved under a re-sync) restarts from the top,
        # the README's documented restart, instead of resuming mid-ranking
        # after a stale number (pr45 review K10).
        total_text, _, number_text = cursor.partition(":")
        try:
            cursor_number = int(number_text)
            float(total_text)
        except ValueError:
            raise ValueError(f"invalid cursor: {cursor!r}") from None
        for index, row in enumerate(ordered):
            if row["number"] == cursor_number:
                # Fresh only when the total half equals the row's CURRENT
                # total, minted exactly the way _cursor_key mints it.
                if f"{round(row['total_score'], 9):.9f}" == total_text:
                    start = index + 1
                break

    page_limit = _clamp_limit(limit)
    page = ordered[start : start + page_limit]
    truncated = start + page_limit < len(ordered)
    next_cursor = (
        _cursor_key(page[-1]["total_score"], page[-1]["number"])
        if truncated and page
        else None
    )
    if explain:
        rows_payload = [_triage_row_payload(row) for row in page]
    else:
        items = compute["ctx"]["items"]
        rows_payload = [
            _triage_slim_row(row, items.get(row["number"]))
            for row in page
        ]
    # Current display evidence is attached after ranking and paging. It has
    # no historical window, so the projector skips prepared snapshots.
    statuses = issue_statuses(conn, repo, (row["number"] for row in rows_payload))
    for row in rows_payload:
        if row["number"] in statuses:
            row["issue_status"] = statuses[row["number"]]
    result = {
        "repo": repo,
        "rows": rows_payload,
        "weights": {
            **{k: v for k, v in cfg.items() if k != "_config_source"},
            "affinity": dict(compute["analog_weights"]),
        },
        "config_source": _triage_config_source(cfg),
        # The [claims] values in effect for the claimed gate, echoed as a
        # SEPARATE object with its own nested config_source (issue #74
        # AC4/#77 AC22): the top-level config_source above stays the
        # [triage] chain, untouched.
        "claims_config": _claims.claims_config_echo(compute["claims_config"]),
        "top_k": effective_top_k,
        "stage2_weight": cfg["stage2_weight"],
        "formula_version": cfg["formula_version"],
        "triage_asof": compute["asof"],
        "hotspot_asof": compute["asof"],
        "blocking_source": compute["blocking_source"],
        # The payload-level legend: the union of the rows' requires
        # sentences, carried ONCE per payload (issue #70 AC3).
        "features_missing": _triage_features_legend(page),
        "gated": _gated_block(compute["rows"]),
        "closeable_trackers": list(compute["closeable_trackers"]),
        "cursor": next_cursor,
        "truncated": truncated,
        "derived": True,
    }
    # As-of echo (final-critic F2): a payload answered from a prepared
    # snapshot view names the instant and carries the snapshot's disclosure
    # keys; a live read carries neither key.
    asof_echo = _asof_meta_echo(conn, repo)
    if asof_echo:
        result["as_of"] = asof_echo["as_of"]
        result["asof_disclosures"] = {
            k: v for k, v in asof_echo.items() if k != "as_of"
        }
    return result


def _parse_size(size: str) -> tuple[int, int]:
    """Bundle size range: ``"2-3"`` -> (2, 3), ``"3"`` -> (3, 3)."""
    try:
        if "-" in size:
            lo_text, hi_text = size.split("-", 1)
            lo, hi = int(lo_text), int(hi_text)
        else:
            lo = hi = int(size)
    except ValueError:
        raise ValueError(f"invalid bundle size {size!r} (expected N or N-M)") from None
    if lo < 2 or hi < lo:
        raise ValueError(
            f"invalid bundle size {size!r} (min 2 members, max >= min)"
        ) from None
    return lo, hi


def _bundle_config_hash(cfg: dict) -> str:
    echo = {k: v for k, v in cfg.items() if k != "_config_source"}
    canonical = json.dumps(echo, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha1(canonical.encode("utf-8")).hexdigest()


def _open_pr_files(conn: sqlite3.Connection, repo: str) -> tuple[dict[str, set[int]], int]:
    """Index current and known former paths of open PRs for bundle collisions."""
    out: dict[str, set[int]] = {}
    unknown_origins = 0
    columns = _collision_file_columns(conn)
    for row in conn.execute(
        f"SELECT pf.number, {columns} FROM pr_files pf"
        " JOIN items i ON i.repo = pf.repo AND i.number = pf.number"
        " WHERE pf.repo = ? AND i.kind = 'pr' AND i.state = 'open'",
        (repo,),
    ):
        touched, unknown = _collision_paths(row)
        unknown_origins += unknown
        for raw_path in touched:
            path = _norm_path(raw_path)
            if path:
                out.setdefault(path, set()).add(row["number"])
    return out, unknown_origins


def _pair_evidence(info: dict) -> dict:
    return {
        "components": {
            name: {"score": round(comp["score"], 6)}
            for name, comp in info["components"].items()
        },
        "evidence": {
            name: comp["evidence"] for name, comp in info["components"].items()
        },
        "anchors": list(info["anchors"]),
        "anchor": info["anchor"],
        "title": {
            "similarity": round(info["title_sim"], 6),
            "metric": "overlap coefficient over lowercase word tokens",
        },
    }


def _has_dup_edge(conn: sqlite3.Connection, repo: str, a: int, b: int, rel: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM edges WHERE repo = ? AND rel = ?"
        " AND src_type = 'item' AND dst_type = 'item'"
        " AND ((src_id = ? AND dst_id = ?) OR (src_id = ? AND dst_id = ?))",
        (repo, rel, str(a), str(b), str(b), str(a)),
    ).fetchone()
    return row is not None


@_serialized_scoring
def bundle(
    conn: sqlite3.Connection,
    repo: str,
    size: str = "2-3",
    count: int = 5,
    pool: list[int] | None = None,
    exclude: list[int] | None = None,
    allow_shared_files: bool = False,
    max_files: int | None = None,
    config: str | None = None,
    budget_tokens: int | None = None,
    weights: dict | None = None,
    as_of: str | None = None,
    with_briefs: bool = False,
    *,
    _visible_paths: dict[int, list[str] | None] | None = None,
    _initial_pool_stats: dict | None = None,
) -> dict:
    """Greedy work bundles over the triage pool (issue #30, 04-root-cause.md
    section 3). Pool = the top-K UNGATED triage rows (or the named
    ``pool``) minus ``exclude``. Relaxation can admit blocked-only items
    with open blockers in the effective pool, within an explicit selection
    if supplied. The final group must seat every open blocker before a
    relaxed member (``gate_relaxed: true``).
    ``--exclude`` wins over pool membership and the
    relaxation alike. Every explicitly named ``--pool`` member that does not
    survive into the pool is reported in ``dropped`` as ``{number, reason}``
    (``not_stored``/``pr``/``closed``/``excluded``/``gated``) — the echo of
    who was asked for and did not make it, next to the echoed ``pool`` array
    of who did. Pair affinity
    and the stage-2 analog scans run under ``weights`` — the effective
    ``[derive]`` table (None -> ``load_weights()`` defaults, preserving
    bare library-call behavior) — over the exact pipeline
    ``pair_components -> _apply_cochange -> _total_score`` (one shared
    context + coupling index per call, pr45 review K04/K05); an edge
    requires affinity >= ``affinity_floor`` AND a fired anchor; duplicate
    pairs (edges or the >= 0.9 title-overlap possible_duplicate predicate)
    collapse to ``merge_candidates`` and are never co-bundled;
    anchor-failing floor-passing text pairs land in
    ``related_not_bundleable``. Selection is greedy: highest unused
    triage total seeds (ties number ASC), then the member maximizing
    triage_total x mean pair affinity, subject to the size range, the
    file-set cap and cross-bundle file disjointness — the cap and the
    disjointness are computed over each member's DIRECT resolved paths
    only; ``linked``/``analog`` evidence paths are reported but never
    constrain selection (unless
    ``allow_shared_files``). Read-only. ``budget_tokens`` (chars/4, a
    positive integer) budgets the compact ASCII JSON data. Optional member
    enrichment, diagnostics and bundle details are shed before evicting a
    suffix of selected bundles. The omission ledger records the estimated
    and minimum sizes and selected, emitted and omitted totals.
    The payload's ``weights`` echo is the
    effective ``[triage]`` table PLUS the effective affinity weights under
    an ``affinity`` key, and ``bundle_id``'s config hash folds that whole
    echo in — two different ``[derive]`` tables can never mint the same
    bundle_id."""
    if budget_tokens is not None and budget_tokens <= 0:
        # Mirrors --size: a non-positive budget is a bad request, never a
        # silently-disabled cap (pr45 review K09).
        raise ValueError("budget-tokens must be a positive integer")
    cfg = load_triage_config(*_triage_config_chain(conn, config))
    if as_of is not None:
        if _parse_instant(as_of) is None:
            raise ValueError(f"bad_request: unparseable --as-of value: {as_of!r}")
        from zaxbygraph.evaluate import prepare_snapshot, drop_snapshot

        conn = prepare_snapshot(conn, repo, as_of=as_of, exclude_pr=None, reopen=True)
        try:
            return _bundle(conn, repo, size, count, pool, exclude,
                           allow_shared_files, max_files, config,
                           budget_tokens, weights, cfg=cfg,
                           with_briefs=with_briefs, _visible_paths=_visible_paths,
                           _initial_pool_stats=_initial_pool_stats)
        finally:
            drop_snapshot(conn)
    return _bundle(conn, repo, size, count, pool, exclude,
                   allow_shared_files, max_files, config,
                   budget_tokens, weights, cfg=cfg,
                   with_briefs=with_briefs, _visible_paths=_visible_paths,
                   _initial_pool_stats=_initial_pool_stats)


def _bundle(
    conn: sqlite3.Connection,
    repo: str,
    size: str,
    count: int,
    pool: list[int] | None,
    exclude: list[int] | None,
    allow_shared_files: bool,
    max_files: int | None,
    config: str | None,
    budget_tokens: int | None,
    weights: dict | None,
    cfg: dict,
    with_briefs: bool = False,
    _visible_paths: dict[int, list[str] | None] | None = None,
    _initial_pool_stats: dict | None = None,
) -> dict:
    compute = _triage_compute(
        conn, repo, cfg, cfg["top_k"], weights=weights, claims_explicit=config
    )
    if _visible_paths is not None:
        _capture_visible_paths(compute["ctx"]["items"], _visible_paths)
    size_min, size_max = _parse_size(size)
    file_cap = max_files if max_files is not None else cfg["max_files"]
    excluded_set = {int(n) for n in (exclude or [])}
    excluded = sorted(excluded_set)
    requested = None if pool is None else {int(n) for n in pool}

    ranked_map = {r["number"]: r for r in compute["ungated"]}
    if requested is not None:
        members = requested & ranked_map.keys()
    else:
        members = {r["number"] for r in compute["ungated"][: cfg["top_k"]]}
        if _initial_pool_stats is not None:
            ranked_out = sorted(
                number for number in _initial_pool_stats["endpoints"]
                if number in ranked_map and number not in members
            )
            _initial_pool_stats.update(
                ungated=len(ranked_map), limit=cfg["top_k"], ranked_out_endpoints=ranked_out
            )
    members -= excluded_set

    # In-pool blocker relaxation (fixpoint: a relaxed member can unblock the
    # next hop). Respect the explicit pool at every hop. Group construction
    # checks prerequisites again before any relaxed member can be seated.
    relaxed: set[int] = set()
    open_blockers = compute["open_blockers"]
    unresolved_blockers = compute["unresolved_blocker_counts"]
    all_rows = {r["number"]: r for r in compute["rows"]}
    changed = True
    while changed:
        changed = False
        for number, row in all_rows.items():
            if number in members or number in excluded_set or row["ranked"]:
                continue
            if requested is not None and number not in requested:
                continue
            if list(row["gates"]) != ["blocked"]:
                continue
            if unresolved_blockers.get(number, 0) > 0:
                continue
            blockers = open_blockers.get(number)
            if blockers and blockers <= members:
                members.add(number)
                relaxed.add(number)
                changed = True

    # Dropped pool members (issue #72 C12): every explicitly named --pool
    # member that did not survive into `members` is reported with a short
    # reason. Computed AFTER the blocker-relaxation fixpoint so a relaxed
    # member is never reported dropped, and classified against the items
    # table so the reason names WHY the member is gone.
    dropped: list[dict] = []
    if requested is not None:
        pool_numbers = sorted(requested)
        stored_kind_state: dict[int, tuple[str, str]] = {}
        for start in range(0, len(pool_numbers), 400):
            chunk = pool_numbers[start : start + 400]
            placeholders = ",".join("?" * len(chunk))
            for row in conn.execute(
                "SELECT number, kind, state FROM items"
                f" WHERE repo = ? AND number IN ({placeholders})",
                [repo, *chunk],
            ):
                stored_kind_state[int(row["number"])] = (row["kind"], row["state"])
        for n in pool_numbers:
            if n in members:
                continue
            if n not in stored_kind_state:
                reason = "not_stored"
            elif stored_kind_state[n][0] == "pr":
                reason = "pr"
            elif stored_kind_state[n][1] != "open":
                reason = "closed"
            elif n in excluded_set:
                reason = "excluded"
            else:
                # Stored, open, not excluded — it sat outside the ranked
                # pool (gated) and no in-pool blocker relaxation rescued it.
                reason = "gated"
            dropped.append({"number": n, "reason": reason})

    ctx = compute["ctx"]
    # The context arrives with the coupling index already attached (built
    # once inside _triage_compute) — the affinity pipeline and every analog
    # scan share it instead of rebuilding per pair/per row (pr45 K04).
    affinity_weights = compute["analog_weights"]
    items = ctx["items"]

    # The bundle echo carries the [triage] table PLUS the effective
    # affinity weights under an "affinity" key, and bundle_id's config hash
    # folds this WHOLE echo in: two different [derive] tables can never
    # mint the same bundle_id (pr45 review K05). The acceptance checks
    # recompute the id from the echo, so echo and hash input are the same
    # dict by construction.
    weights_echo = {k: v for k, v in cfg.items() if k != "_config_source"}
    weights_echo["affinity"] = dict(affinity_weights)

    dup_edge_pairs: set[frozenset[int]] = set()
    for row in conn.execute(
        "SELECT src_id, dst_id FROM edges WHERE repo = ?"
        " AND rel IN ('duplicate_of', 'duplicate_keyword')"
        " AND src_type = 'item' AND dst_type = 'item'",
        (repo,),
    ):
        try:
            dup_edge_pairs.add(frozenset((int(row["src_id"]), int(row["dst_id"]))))
        except (TypeError, ValueError):
            continue

    def _pool_stage1(number: int) -> float:
        # Seeds rank by the stage-1 triage total (issue #69 AC4): the
        # stage-2 hotspot bonus is a per-row recency signal, and letting it
        # break stage-1 ties flipped fixture seed orders under the v2
        # continuous decay — the pool order is the demand ranking, ties
        # broken by number ASC.
        row = ranked_map.get(number) or all_rows[number]
        return row["stage1"]

    order = sorted(members, key=lambda n: (-_pool_stage1(n), n))

    pair_cache: dict[frozenset[int], dict] = {}
    merge_candidates: list[dict] = []
    related_not_bundleable: list[dict] = []
    edge_weight: dict[frozenset[int], float] = {}

    member_list = sorted(members)
    for i, a in enumerate(member_list):
        for b in member_list[i + 1:]:
            key = frozenset((a, b))
            components = pair_components(items[a], items[b], ctx, affinity_weights)
            _apply_cochange(items[a], items[b], ctx, components)
            total = _total_score(components, affinity_weights)
            anchors = _anchor_list(items[a], items[b], components, ctx, affinity_weights)
            anchor = anchors[0] if anchors else None
            title_sim = components["title"]["score"]
            info = {
                "a": a,
                "b": b,
                "components": components,
                "total": total,
                "anchor": anchor,
                "anchors": anchors,
                "title_sim": title_sim,
            }
            pair_cache[key] = info
            if key in dup_edge_pairs:
                rel = (
                    "duplicate_of"
                    if _has_dup_edge(conn, repo, a, b, "duplicate_of")
                    else "duplicate_keyword"
                )
                merge_candidates.append(
                    {
                        "numbers": sorted((a, b)),
                        "kind": rel,
                        "affinity": round(total, 6),
                        "evidence": _pair_evidence(info),
                    }
                )
            elif anchor is None and title_sim >= 0.9:
                # possible_duplicate: near-identical titles with NO anchor
                # signal — text look-alikes, offered as merge candidates
                # instead of a bundle edge. An anchored pair with an
                # identical title (a whole family crash-named the same)
                # still bundles through its anchor evidence.
                merge_candidates.append(
                    {
                        "numbers": sorted((a, b)),
                        "kind": "possible_duplicate",
                        "affinity": round(total, 6),
                        "evidence": _pair_evidence(info),
                    }
                )
            elif total >= cfg["affinity_floor"] and anchors:
                edge_weight[key] = total
            elif total >= cfg["affinity_floor"] and title_sim < 0.9:
                related_not_bundleable.append(
                    {
                        "numbers": sorted((a, b)),
                        "affinity": round(total, 6),
                        "title_similarity": round(title_sim, 6),
                        "scores": {
                            name: round(comp["score"], 6)
                            for name, comp in components.items()
                        },
                        "evidence": _pair_evidence(info),
                    }
                )

    open_prs, unknown_origins = _open_pr_files(conn, repo)

    def _direct_paths(number: int) -> set[str]:
        item = items.get(number)
        return set(item.paths) if item is not None else set()

    used: set[int] = set()
    skipped: set[int] = set()
    used_files: set[str] = set()
    bundles_payload: list[dict] = []
    unbundled_reason: dict[int, str] = {}
    missing_prerequisites = "open prerequisites not in the same bundle"
    membership_cap = "membership cap (reached target size)"

    def _nonhub(paths: set[str]) -> set[str]:
        # Hub files are exempt from cross-bundle disjointness (issue #69
        # AC4/AC13): a path half the merged population touches is shared
        # infrastructure, not a bundle's exclusive territory.
        return {p for p in paths if not _is_hub(p, ctx, affinity_weights)}

    while (
        len(bundles_payload) < max(0, count)
        and len(used) + len(skipped) < len(members)
    ):
        available = [n for n in order if n not in used and n not in skipped]
        current_seed = next((n for n in available if n not in relaxed), None)
        if current_seed is None:
            for n in available:
                unbundled_reason.setdefault(n, missing_prerequisites)
            break

        group = [current_seed]
        seated_numbers = {current_seed}
        group_files = _direct_paths(current_seed)
        why: str | None = None
        while len(group) < size_max:
            waiting = [n for n in available if n not in seated_numbers]
            if not waiting:
                # No unused pool member remains to consider: the pool is
                # exhausted under the group (this, not a normal size exit,
                # is what "pool exhausted" names).
                why = "pool exhausted"
                break
            candidates = []
            for n in waiting:
                if n in relaxed and not open_blockers[n] <= seated_numbers:
                    # The previous group's size says nothing about eligibility
                    # in this group.
                    if unbundled_reason.get(n) in (None, membership_cap):
                        unbundled_reason[n] = missing_prerequisites
                else:
                    candidates.append(n)
            if not candidates:
                why = missing_prerequisites
                break
            best = None
            best_key = None
            blocked_by_shared = False
            blocked_by_cap = False
            blocked_by_cohesion = False
            for cand in candidates:
                # Per-pair floor admission (issue #69 AC4): EVERY
                # (member, cand) pair must carry a qualified edge — above
                # the affinity floor AND anchored. A pair that only clears
                # the mean is not evidence for the group.
                missing = [
                    member
                    for member in group
                    if frozenset((member, cand)) not in edge_weight
                ]
                if missing:
                    # Last-failure-wins (CSX-1): an item the loop rejects
                    # again under a later seed reports the failure that most
                    # recently kept it out, never a stale first-round reason
                    # that may no longer describe the pool.
                    unbundled_reason[cand] = (
                        "below affinity floor (no anchored pair with every"
                        " member)"
                    )
                    continue
                affinities = [
                    edge_weight[frozenset((member, cand))] for member in group
                ]
                mean_affinity = (
                    sum(affinities) / len(affinities) if affinities else 0.0
                )
                if mean_affinity <= 0:
                    if unbundled_reason.get(cand) == missing_prerequisites:
                        unbundled_reason[cand] = "below affinity floor"
                    continue
                # Cohesion stop (issue #69 AC4): growth stops when the next
                # candidate's MEAN affinity falls below cohesion_fraction x
                # the MIN over the CURRENT group's member-pair affinities
                # (the seated members' coherence — not the candidate's own
                # pairs).
                seated = [
                    edge_weight[frozenset((m1, m2))]
                    for i, m1 in enumerate(group)
                    for m2 in group[i + 1:]
                ]
                cohesion = min(seated) if seated else mean_affinity
                if mean_affinity < cfg["cohesion_fraction"] * cohesion:
                    blocked_by_cohesion = True
                    unbundled_reason[cand] = "below cohesion threshold"
                    continue
                cand_files = _direct_paths(cand)
                if len(group_files | cand_files) > file_cap:
                    blocked_by_cap = True
                    unbundled_reason[cand] = f"file cap (max_files={file_cap})"
                    continue
                if not allow_shared_files and (_nonhub(cand_files) & used_files):
                    blocked_by_shared = True
                    unbundled_reason[cand] = "shared-file conflict"
                    continue
                collisions = bool(cand_files & set(open_prs))
                # Partner score is the affinity alone (issue #69 AC4): the
                # triage total picked the seed; partners are chosen by how
                # strongly the evidence binds them to the group.
                key_tuple = (-round(mean_affinity, 9), collisions, cand)
                if best_key is None or key_tuple < best_key:
                    best_key = key_tuple
                    best = (cand, cand_files)
            if best is None:
                # Reason order: the file cap is the tighter constraint and
                # names a size limit the caller controls, so it reports
                # ahead of the shared-file conflict (pr45 review K06); the
                # cohesion stop follows, then duplicate collapse, then the
                # affinity floor.
                if blocked_by_cap:
                    why = f"file cap (max_files={file_cap})"
                elif blocked_by_shared:
                    why = "shared-file conflict"
                elif blocked_by_cohesion:
                    why = "below cohesion threshold"
                elif any(
                    frozenset((member, cand)) in dup_edge_pairs
                    or pair_cache.get(frozenset((member, cand)), {}).get(
                        "title_sim", 0.0
                    )
                    >= 0.9
                    for member in group
                    for cand in candidates
                ):
                    why = "duplicate collapse"
                else:
                    why = "affinity floor"
                break
            cand, cand_files = best
            unbundled_reason.pop(cand, None)
            group.append(cand)
            seated_numbers.add(cand)
            group_files |= cand_files
        else:
            # Normal exit: the group grew to size_max — the common case —
            # and must not inherit a stale "pool exhausted" default
            # (pr45 review K06).
            why = membership_cap
        if why is None:  # pragma: no cover - the loop always sets or breaks
            why = "pool exhausted"
        if len(group) >= size_min:
            bundles_payload.append(
                _bundle_payload(
                    conn, repo, group, compute, pair_cache, edge_weight, cfg,
                    weights_echo, open_prs, relaxed, why, ctx,
                    with_briefs=with_briefs,
                )
            )
            used |= set(group)
            used_files |= _nonhub(group_files)
            if why == membership_cap:
                # The last seat may have admitted a prerequisite without
                # leaving an iteration to reconsider its dependent.
                for n in available:
                    if (
                        n in relaxed
                        and n not in seated_numbers
                        and open_blockers[n] <= seated_numbers
                        and unbundled_reason.get(n) in (None, missing_prerequisites)
                    ):
                        unbundled_reason[n] = membership_cap
        else:
            skipped.add(current_seed)
            # CSX-1 last-failure-wins, seed path: a seed that genuinely
            # failed a constraint (floor/cap/shared-files/cohesion/
            # duplicate collapse) reports ITS seed failure, overwriting any
            # earlier candidate-stage reason. The one exception is the
            # degenerate "pool exhausted" — nothing was left to try, so the
            # seed never actually failed a constraint and an earlier
            # candidate-stage reason (e.g. the per-pair floor) stays the
            # more informative verdict; it is the fallback only.
            seed_why = why or "no qualifying partner"
            if seed_why == missing_prerequisites:
                seed_why = f"not enough eligible partners ({missing_prerequisites})"
            if seed_why == "pool exhausted":
                unbundled_reason.setdefault(current_seed, seed_why)
            else:
                unbundled_reason[current_seed] = seed_why

    # Unbundled reporting (issue #69 AC5): every pool member no bundle
    # absorbed, with the reason its last candidacy failed.
    unbundled = [
        {"number": n, "reason": unbundled_reason.get(n, "bundle count reached")}
        for n in sorted(members - used)
    ]

    payload = {
        "repo": repo,
        "bundles": bundles_payload,
        "merge_candidates": merge_candidates,
        "related_not_bundleable": related_not_bundleable,
        "excluded": excluded,
        "pool": sorted(members),
        "dropped": dropped,
        "unbundled": unbundled,
        "gated": _gated_block(compute["rows"]),
        "closeable_trackers": list(compute["closeable_trackers"]),
        "weights": weights_echo,
        "config_source": _triage_config_source(cfg),
        # The [claims] values in effect beside the [triage] echo (the
        # claimed gate keeps claimed issues out of every bundle pool).
        "claims_config": _claims.claims_config_echo(compute["claims_config"]),
        "formula_version": cfg["formula_version"],
        "derived": True,
    }
    if unknown_origins:
        payload["unknown_rename_origins"] = unknown_origins
    if budget_tokens is not None:
        payload["budget_tokens"] = budget_tokens
    # As-of echo (final-critic F2): a payload answered from a prepared
    # snapshot view names the instant and carries the snapshot's disclosure
    # keys (undated tables suppressed, evidence suppressed by source, text
    # uncertified at T); a live read carries neither key. The echo is a
    # mandatory disclosure — budget shedding never touches it.
    asof_echo = _asof_meta_echo(conn, repo)
    if asof_echo:
        payload["as_of"] = asof_echo["as_of"]
        payload["asof_disclosures"] = {
            k: v for k, v in asof_echo.items() if k != "as_of"
        }
    if budget_tokens is not None:
        payload = _fit_bundle_packet(
            payload, budget_tokens, with_briefs=with_briefs
        )
    return payload


def _bundle_payload(
    conn: sqlite3.Connection,
    repo: str,
    group: list[int],
    compute: dict,
    pair_cache: dict,
    edge_weight: dict,
    cfg: dict,
    weights_echo: dict,
    open_prs: dict[str, set[int]],
    relaxed: set[int],
    why: str,
    ctx: dict,
    with_briefs: bool = False,
) -> dict:
    all_rows = {r["number"]: r for r in compute["rows"]}
    items = ctx["items"]

    members = []
    workstreams: set[str] = set()
    areas: set[str] = set()
    for number in group:
        row = all_rows[number]
        labels = sorted(items[number].labels) if number in items else []
        member_workstreams: set[str] = set()
        member_areas: set[str] = set()
        for label in labels:
            if not isinstance(label, str) or ":" not in label:
                continue
            prefix, value = label.split(":", 1)
            if not value:
                continue
            if prefix == "workstream":
                workstreams.add(value)
                member_workstreams.add(value)
            elif prefix == "area":
                areas.add(value)
                member_areas.add(value)
        member = {
            "number": number,
            "title": row["title"],
            "triage_total": row["total_score"],
            "stage1": row["stage1"],
            "gates": list(row["gates"]),
            "labels": labels,
        }
        if number in relaxed:
            member["gate_relaxed"] = True
        if member_workstreams or member_areas:
            member["workstreams"] = sorted(member_workstreams)
            member["areas"] = sorted(member_areas)
        if with_briefs and number in items:
            item = items[number]
            vocab = ctx["vocab"]
            member.update({
                "labels": sorted(item.labels),
                "author": item.author,
                "created_at": item.created_at,
                "updated_at": item.updated_at,
                "html_url": item.html_url,
                "excerpt": _untrusted((item.body or "")[:400]),
                "files_existing": sorted(
                    p for p in item.paths if p in vocab
                ),
                "files_missing": sorted(item.unresolved_refs),
                "not_in_vocabulary": [
                    {"path": p, "not_in_vocabulary": True}
                    for p in sorted(item.unresolved_refs)
                ],
            })
        members.append(member)

    direct = sorted(
        {p for n in group for p in (items[n].paths if n in items else set())}
    )

    linked_items: set[int] = set()
    for n in group:
        linked_items |= items[n].neighbors if n in items else set()
    linked_items -= set(group)
    linked = sorted(
        {p for n in linked_items if n in items for p in items[n].paths} - set(direct)
    )

    analog_files: list[dict] = []
    seen_analog: set[str] = set()
    for n in group:
        analog = all_rows[n].get("analog")
        if not analog:
            continue
        pr = analog["number"]
        for row in conn.execute(
            "SELECT path FROM pr_files WHERE repo = ? AND number = ?"
            " AND (status IS NULL OR status != 'removed')",
            (repo, pr),
        ):
            path = _norm_path(row["path"])
            if path and path not in direct and path not in seen_analog:
                seen_analog.add(path)
                analog_files.append({"path": path, "via": f"#{pr}"})
    analog_files.sort(key=lambda e: e["path"])

    file_set = set(direct) | set(linked) | {e["path"] for e in analog_files}
    index = ctx.get("coupling_support") or {}
    cochanged: set[str] = set()
    for path in file_set:
        for other, _conf, _sup in index.get(path, []):
            if any(fnmatch.fnmatchcase(other, g) for g in cfg["test_globs"]):
                cochanged.add(other)

    collisions = [
        {"path": path, "prs": sorted(open_prs[path])}
        for path in sorted(file_set & set(open_prs))
    ]

    # In-pool blocked_by topological order (ties number ASC): a member
    # blocked by another member sorts after its blocker.
    members_set = set(group)
    blockers_in = {
        n: compute["open_blockers"].get(n, set()) & members_set
        for n in group
    }
    remaining = sorted(group)
    placed: list[int] = []
    placed_set: set[int] = set()
    while remaining:
        progressed = False
        for n in list(remaining):
            if blockers_in[n] <= placed_set:
                placed.append(n)
                placed_set.add(n)
                remaining.remove(n)
                progressed = True
        if not progressed:  # cycle: fall back to number order
            placed.extend(sorted(remaining))
            break

    pair_scores = []
    affinities = []
    for i, a in enumerate(sorted(group)):
        for b in sorted(group)[i + 1:]:
            key = frozenset((a, b))
            info = pair_cache.get(key)
            if info is None:
                continue
            weight = edge_weight.get(key, 0.0)
            affinities.append(weight)
            pair_scores.append(
                {
                    "a": a,
                    "b": b,
                    "affinity": round(weight, 6),
                    "anchors": list(info["anchors"]),
                    "anchor": info["anchor"],
                    "components": {
                        name: {"score": round(comp["score"], 6)}
                        for name, comp in info["components"].items()
                    },
                    "evidence": {
                        name: comp["evidence"]
                        for name, comp in info["components"].items()
                    },
                }
            )
    cohesion = sum(affinities) / len(affinities) if affinities else 0.0

    risk_features = {
        name: max(
            (all_rows[n]["scores"]["features_raw"].get(name) or 0) for n in group
        )
        for name in ("reopens", "file_reverts")
    }
    risk_summary = {
        "max_risk_features": risk_features,
        "hotspot": max(all_rows[n].get("hotspot") or 0.0 for n in group),
        "regression": max(all_rows[n].get("regression") or 0 for n in group),
        "open_pr_collisions": len(collisions),
    }

    # bundle_id = sha1("zaxbygraph.bundle.v1|" + members + "|" + config_hash)
    # where config_hash covers the payload's whole weights echo — the
    # effective [triage] table plus the effective affinity weights under
    # the "affinity" key — so a [derive] change can never reuse another
    # table's id (pr45 review K05; the v1 salt and formula shape are the
    # ones the acceptance checks recompute from the echo).
    bundle_id = hashlib.sha1(
        (
            "zaxbygraph.bundle.v1|"
            + ",".join(str(n) for n in sorted(group))
            + "|"
            + _bundle_config_hash(weights_echo)
        ).encode("utf-8")
    ).hexdigest()

    bundle_payload = {
        "bundle_id": bundle_id,
        "members": members,
        "pairs": pair_scores,
        "files": {"direct": direct, "linked": linked, "analog": analog_files},
        "cochanged_tests": sorted(cochanged),
        "open_pr_collisions": collisions,
        "order": placed,
        "risk_summary": risk_summary,
        "cohesion": round(cohesion, 6),
        "why_not_bigger": why,
    }
    if workstreams or areas:
        bundle_payload["workstreams"] = sorted(workstreams)
        bundle_payload["areas"] = sorted(areas)
    return bundle_payload


def _fit_bundle_packet(
    payload: dict,
    budget_tokens: int,
    *,
    with_briefs: bool,
) -> dict:
    """Apply a byte-independent token estimate to a selected bundle packet."""
    selected_bundles = payload["bundles"]
    selected_count = len(selected_bundles)
    payload["budget_tokens"] = budget_tokens
    payload["truncated"] = False

    def _list_count(key: str) -> int:
        value = payload.get(key)
        return len(value) if isinstance(value, list) else 0

    gated = payload.get("gated")
    gated_detail_count = 0
    if isinstance(gated, dict):
        gated_detail_count = len(gated.get("numbers", [])) + sum(
            len(values) for values in gated.get("by_gate", {}).values()
            if isinstance(values, list)
        )

    minimum_sections = {
        "bundles": selected_count,
        "related_not_bundleable": _list_count("related_not_bundleable"),
        "merge_candidates": _list_count("merge_candidates"),
        "unbundled": _list_count("unbundled"),
        "gated_details": gated_detail_count,
        "pool": _list_count("pool"),
        "dropped": _list_count("dropped"),
        "excluded": _list_count("excluded"),
        "closeable_trackers": _list_count("closeable_trackers"),
        "weights": len(payload.get("weights") or {}),
        "claims_config": len(payload.get("claims_config") or {}),
    }
    minimum_sections = {
        key: count for key, count in minimum_sections.items() if count
    }

    # This is the precise empty-bundle success skeleton. Its fixed names,
    # request echo, as-of disclosure and selection ledger define the minimum
    # useful response even when no selected group can be emitted.
    minimum_data = dict(payload)
    minimum_data["bundles"] = []
    for key in (
        "related_not_bundleable",
        "merge_candidates",
        "unbundled",
        "pool",
        "dropped",
        "excluded",
        "closeable_trackers",
    ):
        minimum_data[key] = []
    if isinstance(gated, dict):
        minimum_data["gated"] = {
            "count": gated.get("count", 0),
            "by_gate": {},
            "numbers": [],
        }
    minimum_data["weights"] = {}
    minimum_data["claims_config"] = {}
    minimum_data["truncated"] = True
    minimum_tokens = stamp_omissions(
        minimum_data,
        minimum_sections,
        minimum_tokens=None,
        selected_bundles=selected_count,
        emitted_bundles=0,
        omitted_bundles=selected_count,
    )

    global_sections: dict[str, int] = {}
    bundle_sections: list[dict[str, int]] = [
        {} for _ in selected_bundles
    ]

    def _counts_for(emitted: int) -> dict[str, int]:
        counts = dict(global_sections)
        for section_counts in bundle_sections[:emitted]:
            for key, value in section_counts.items():
                counts[key] = counts.get(key, 0) + value
        omitted = selected_count - emitted
        if omitted:
            counts["bundles"] = omitted
        return counts

    def _estimate(data: dict, emitted: int) -> int:
        return stamp_omissions(
            data,
            _counts_for(emitted),
            minimum_tokens=minimum_tokens,
            selected_bundles=selected_count,
            emitted_bundles=emitted,
            omitted_bundles=selected_count - emitted,
        )

    def _record_global(section: str, count: int) -> None:
        if count:
            global_sections[section] = global_sections.get(section, 0) + count
            payload["truncated"] = True

    def _record_bundle(index: int, section: str, count: int) -> None:
        if count:
            counts = bundle_sections[index]
            counts[section] = counts.get(section, 0) + count
            payload["truncated"] = True

    def _clear_list(key: str) -> None:
        values = payload.get(key)
        if isinstance(values, list) and values:
            _record_global(key, len(values))
            payload[key] = []

    estimate = _estimate(payload, selected_count)
    if estimate <= budget_tokens:
        return payload

    # Optional one-call enrichment goes before every selected group detail.
    if with_briefs:
        enrichment = (
            "labels",
            "author",
            "created_at",
            "updated_at",
            "html_url",
            "excerpt",
            "files_existing",
            "files_missing",
            "not_in_vocabulary",
        )
        for index, bundle in enumerate(payload["bundles"]):
            removed = 0
            for member in bundle["members"]:
                for key in enrichment:
                    if key in member:
                        member.pop(key)
                        removed += 1
            _record_bundle(index, "member_enrichment", removed)
        estimate = _estimate(payload, selected_count)
        if estimate <= budget_tokens:
            return payload

    # Rejected-pair and ranking diagnostics go before selected bundle facts.
    for key in (
        "related_not_bundleable",
        "merge_candidates",
        "unbundled",
    ):
        _clear_list(key)
        estimate = _estimate(payload, selected_count)
        if estimate <= budget_tokens:
            return payload

    if isinstance(payload.get("gated"), dict):
        gated_data = payload["gated"]
        detail_count = len(gated_data.get("numbers", [])) + sum(
            len(values) for values in gated_data.get("by_gate", {}).values()
            if isinstance(values, list)
        )
        if detail_count:
            payload["gated"] = {
                "count": gated_data.get("count", 0),
                "by_gate": {},
                "numbers": [],
            }
            _record_global("gated_details", detail_count)
            estimate = _estimate(payload, selected_count)
            if estimate <= budget_tokens:
                return payload

    for key in (
        "pool",
        "dropped",
        "excluded",
        "closeable_trackers",
    ):
        _clear_list(key)
        estimate = _estimate(payload, selected_count)
        if estimate <= budget_tokens:
            return payload

    # Bundle detail is stripped by bounded stages, with one serialization per
    # stage rather than a full payload pass for each group.
    for index, bundle in enumerate(payload["bundles"]):
        pairs = bundle.get("pairs")
        if isinstance(pairs, list) and pairs:
            _record_bundle(index, "bundle_pairs", len(pairs))
            bundle["pairs"] = []
    estimate = _estimate(payload, selected_count)
    if estimate <= budget_tokens:
        return payload

    for index, bundle in enumerate(payload["bundles"]):
        if bundle.pop("why_not_bigger", None) is not None:
            _record_bundle(index, "why_not_bigger", 1)
    estimate = _estimate(payload, selected_count)
    if estimate <= budget_tokens:
        return payload

    for index, bundle in enumerate(payload["bundles"]):
        tests = bundle.get("cochanged_tests")
        if isinstance(tests, list) and tests:
            _record_bundle(index, "cochanged_tests", len(tests))
            bundle["cochanged_tests"] = []
    estimate = _estimate(payload, selected_count)
    if estimate <= budget_tokens:
        return payload

    for key in ("linked", "analog"):
        for index, bundle in enumerate(payload["bundles"]):
            files = bundle.get("files")
            values = files.get(key) if isinstance(files, dict) else None
            if isinstance(values, list) and values:
                _record_bundle(index, f"{key}_files", len(values))
                files[key] = []
        estimate = _estimate(payload, selected_count)
        if estimate <= budget_tokens:
            return payload

    for index, bundle in enumerate(payload["bundles"]):
        files = bundle.get("files")
        direct = files.get("direct") if isinstance(files, dict) else None
        if isinstance(direct, list) and len(direct) > 1:
            _record_bundle(index, "direct_files", len(direct) - 1)
            files["direct"] = direct[:1]
    estimate = _estimate(payload, selected_count)
    if estimate <= budget_tokens:
        return payload

    for key in ("weights", "claims_config"):
        values = payload.get(key)
        if isinstance(values, dict) and values:
            _record_global(key, len(values))
            payload[key] = {}
            estimate = _estimate(payload, selected_count)
            if estimate <= budget_tokens:
                return payload

    # Select the longest fitting group prefix. Candidate serialization is
    # logarithmic in the number of groups, and every candidate carries the
    # same measured minimum and a ledger for its actual emitted prefix.
    low, high = 0, selected_count
    best = 0
    while low <= high:
        middle = (low + high) // 2
        candidate = dict(payload)
        candidate["bundles"] = selected_bundles[:middle]
        candidate["truncated"] = bool(
            global_sections
            or any(bundle_sections[:middle])
            or middle < selected_count
        )
        candidate_estimate = _estimate(candidate, middle)
        if candidate_estimate <= budget_tokens:
            best = middle
            low = middle + 1
        else:
            high = middle - 1

    if best == 0:
        # The one canonical skeleton is also the CLI's below-floor success
        # response. Its measured estimate remains greater than the request
        # when the caller cannot afford even the minimum.
        return minimum_data

    payload["bundles"] = selected_bundles[:best]
    payload["truncated"] = bool(
        global_sections or any(bundle_sections[:best]) or best < selected_count
    )
    _estimate(payload, best)
    return payload


_UNTRUSTED_NOTE = "untrusted: GitHub user content"


def _untrusted(value: str) -> dict:
    """The AC6 wrapper: every GitHub-authored string in a brief packet
    travels inside an ``untrusted_text`` object."""
    return {"untrusted_text": value}


def _association_rank(value: str | None) -> int:
    """Comment ordering rank: MEMBER/OWNER/COLLABORATOR first, then every
    other known association, then NONE (and NULL)."""
    if value in ("MEMBER", "OWNER", "COLLABORATOR"):
        return 0
    if value is None or value == "NONE":
        return 2
    return 1


#: Truncation marker for the brief body's character-level cap of last
#: resort (the same "…" the README documents for the packet budget).
_ELLIPSIS = "…"


def _hard_cap(text: str, allowance: int, marker: str = _ELLIPSIS) -> str:
    """Character-level cap of last resort: ``text`` plus a trailing
    ellipsis marker, cut so the JSON serialization fits ``allowance``
    chars. The cut is computed in SERIALIZED units — under ensure_ascii a
    multi-byte-dense payload serializes to six chars per character, so a
    char-arithmetic cut overshoots to a negative prefix and empties the
    result. Serialized length is strictly increasing in the prefix length
    (every character serializes to at least one char), so a binary search
    finds the largest prefix p >= 1 with ser(text[:p] + marker) <=
    allowance: non-empty and marker-terminated whenever the allowance
    covers one serialized character plus the marker; only a sub-floor
    allowance returns the empty string (documented degenerate case)."""

    def _fits(chars: int) -> bool:
        return len(json.dumps(text[:chars] + marker)) - 2 <= allowance

    if not _fits(1):
        return ""
    lo, hi = 1, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _fits(mid):
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + marker


def _fit_paragraphs(body: str, allowance: int) -> str:
    """Truncate ``body`` so its JSON serialization fits ``allowance`` chars
    — unconditionally. Whole-paragraph (blank-line boundary) cutting is the
    PREFERRED shape: paragraphs are kept while they fit, and the surviving
    tail is a run of complete paragraphs. But that preference is
    subordinate to the bound: a body with no paragraph boundaries (or whose
    first paragraph alone exceeds the allowance) is hard-truncated at the
    character level with a trailing ``…`` marker rather than returned whole
    or emptied (comments/file evidence absorb the rest of the packet)."""
    if allowance <= 0:
        return ""
    if len(json.dumps(body)) - 2 <= allowance:
        return body
    if "\n\n" in body:
        parts = body.split("\n\n")
        kept: list[str] = []
        for part in parts:
            candidate = "\n\n".join(kept + [part])
            if len(json.dumps(candidate)) - 2 > allowance:
                break
            kept.append(part)
        fitted = "\n\n".join(kept)
        if fitted:
            return fitted
    return _hard_cap(body, allowance)


_DECISION_BUDGET_SECTIONS = (
    "live", "linked_prs", "files", "analog", "claim_evidence", "fixing_prs", "blocking",
)


def _budget_decision(decision: dict, budget_tokens: int) -> dict:
    if json_chars(decision) <= budget_tokens * 4:
        return decision
    sections = [key for key in _DECISION_BUDGET_SECTIONS if decision.get(key)]
    decision["truncated"] = True
    minimum = {**decision, **dict.fromkeys(sections)}
    minimum["omitted_sections"] = decision["omitted_sections"] + sections
    minimum_tokens = stamp_omissions(
        minimum, dict.fromkeys(sections, 1), minimum_tokens=None,
    )
    counts: dict[str, int] = {}
    for key in sections:
        decision[key] = None
        decision["omitted_sections"].append(key)
        counts[key] = 1
        if stamp_omissions(decision, counts, minimum_tokens=minimum_tokens) <= budget_tokens:
            break
    if "omissions" not in decision:
        stamp_omissions(decision, counts, minimum_tokens=minimum_tokens)
    return decision


def _budget_full_brief(packet: dict, budget_tokens: int) -> dict:
    cap = budget_tokens * 4
    if json_chars(packet) <= cap:
        return packet
    packet["truncated"] = True
    body = packet["body"]["untrusted_text"]
    files = packet["files"]
    has_live = bool(packet.get("live"))
    minimum = {
        **packet, "body": _untrusted(""), "comments": [],
        "files": {"resolved": [], "unresolved_count": files["unresolved_count"]},
    }
    if has_live:
        minimum["live"] = None
        minimum["live_error"] = "live block dropped: packet budget"
    minimum_tokens = stamp_omissions(minimum, {
        "body": int(bool(body)),
        "comments": len(packet["comments"]),
        "files.resolved": len(files["resolved"]),
        "files.unresolved": len(files["unresolved"]),
        "live": int(has_live),
    }, minimum_tokens=None)
    counts: dict[str, int] = {}
    if body:
        counts["body"] = 1
    packet["body"] = _untrusted("")
    estimate = stamp_omissions(packet, counts, minimum_tokens=minimum_tokens)
    if has_live and estimate > budget_tokens:
        packet["live"] = None
        packet["live_error"] = minimum["live_error"]
        counts["live"] = 1
        estimate = stamp_omissions(packet, counts, minimum_tokens=minimum_tokens)
    if body and estimate <= budget_tokens:
        digit_reserve = len(str(budget_tokens)) - len(str(estimate))
        packet["body"] = _untrusted(_fit_paragraphs(body, cap - json_chars(packet) - digit_reserve))
        if packet["body"]["untrusted_text"] == body:
            counts.pop("body")
        estimate = stamp_omissions(packet, counts, minimum_tokens=minimum_tokens)
    while estimate > budget_tokens and packet["comments"]:
        packet["comments"].pop()
        counts["comments"] = counts.get("comments", 0) + 1
        estimate = stamp_omissions(packet, counts, minimum_tokens=minimum_tokens)
    if estimate > budget_tokens:
        counts["files.unresolved"] = len(files["unresolved"])
        paths = files["resolved"]
        packet["files"] = {"resolved": paths[:5], "unresolved_count": files["unresolved_count"]}
        counts["files.resolved"] = len(paths) - len(packet["files"]["resolved"])
        estimate = stamp_omissions(packet, counts, minimum_tokens=minimum_tokens)
        while estimate > budget_tokens and packet["files"]["resolved"]:
            packet["files"]["resolved"].pop()
            counts["files.resolved"] += 1
            estimate = stamp_omissions(packet, counts, minimum_tokens=minimum_tokens)
    return packet


def _wrap_live_entry(entry: dict, keep: tuple[str, ...]) -> dict:
    out = {}
    for key in keep:
        value = entry.get(key)
        if isinstance(value, str):
            out[key] = _untrusted(value)
        elif value is not None:
            out[key] = value
    return out


#: Reject an oversized live response before JSON decoding.
_GH_STDOUT_BYTE_CAP = 262144


#: At most N linked PRs and L check requests per PR, including retries.
#: Check requests for one head share a single 30-second timeout budget.
_BRIEF_LIVE_MAX_PRS = 10
_BRIEF_CHECK_MAX_PAGES = 100


class _LivePageTooLarge(ValueError):
    """An individual REST response exceeded the live packet input limit."""


def _live_check_state(gh, path: str, combined: dict) -> tuple[str | None, bool]:
    """Fold check runs into the head's legacy status, tracking partial reads."""
    legacy = combined.get("state")
    failed = legacy in ("failure", "error")
    # With no status contexts, GitHub reports pending even when Actions
    # has finished. A real pending context must still block success.
    legacy_count = combined.get("total_count")
    empty = combined.get("statuses") == [] and type(legacy_count) is int and legacy_count == 0
    pending = legacy != "success" and not (legacy == "pending" and empty)
    # Compute elapsed time first. On a coarse clock, adding a deadline and
    # subtracting the same tick can round the first timeout above 30 seconds.
    started = monotonic()
    page, size = 1, 20
    expected = None
    seen = 0
    ids: set[int] = set()
    complete = False
    for _ in range(_BRIEF_CHECK_MAX_PAGES):
        remaining = 30 - (monotonic() - started)
        if remaining <= 0:
            break
        try:
            result = gh(f"{path}?per_page={size}&page={page}", timeout=remaining)
        except _LivePageTooLarge:
            # Output fields can be large. Resume at the same offset with
            # a smaller divisor to avoid skipping or double-counting runs.
            if size == 1:
                break
            offset = (page - 1) * size
            size = 5 if size == 20 else 1
            page = offset // size + 1
            continue
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
            break
        if not isinstance(result, dict):
            break
        runs, total = result.get("check_runs"), result.get("total_count")
        if not isinstance(runs, list) or type(total) is not int or total < 0:
            break
        if expected is None:
            expected = total
        inconsistent = expected != total or len(runs) > size
        for run in runs:
            if not isinstance(run, dict):
                inconsistent = True
                continue
            run_id = run.get("id")
            if type(run_id) is int:
                if run_id in ids:
                    inconsistent = True
                ids.add(run_id)
            conclusion = run.get("conclusion")
            if conclusion in (
                "failure", "cancelled", "timed_out", "action_required",
                "startup_failure", "stale",
            ):
                failed = True
            elif run.get("status") != "completed" or conclusion not in (
                "success", "neutral", "skipped",
            ):
                pending = True
        seen += len(runs)
        if inconsistent or seen > total:
            break
        if seen == total:
            # The row count alone cannot establish coverage. Unidentified
            # runs may repeat across pages, even when all look successful.
            complete = len(ids) == seen
            break
        if not runs:
            break
        page += 1

    if failed:
        return "failure", not complete
    if not complete:
        return "pending", True
    if not seen:
        return legacy, False
    return ("pending" if pending else "success"), False


def _live_truncated(block: dict | None) -> bool:
    return bool(block and (block.get("omitted_prs") or any(
        pr.get("reviews_truncated") or pr.get("ci_incomplete")
        for pr in block.get("prs", [])
    )))


def _live_pipe_reader(fd: int):
    """Return immediately when the pipe has no bytes, even on Windows 3.11."""
    if os.name != "nt":
        os.set_blocking(fd, False)

        def read(size):
            try:
                return os.read(fd, size)
            except BlockingIOError:
                return b""

        return read

    # Windows 3.11 does not support os.set_blocking on pipes. There is a
    # single reader, so the bytes PeekNamedPipe reports cannot disappear.
    import ctypes
    import msvcrt
    from ctypes import wintypes

    peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
    count = ctypes.POINTER(wintypes.DWORD)
    peek.argtypes = (wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                     count, count, count)
    peek.restype = wintypes.BOOL
    handle = msvcrt.get_osfhandle(fd)

    def read_windows(size):
        available = wintypes.DWORD()
        if not peek(handle, None, 0, None, ctypes.byref(available), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return os.read(fd, min(size, available.value)) if available.value else b""

    return read_windows


def _live_api_bytes(gh_path: str, api_path: str, timeout: float, api_args: tuple[str, ...] = ()) -> bytes:
    """Keep at most one byte past the response limit, including on failed calls."""
    done = threading.Event()
    output = bytearray()
    failures = []
    reader, writer = os.pipe()

    def drain():
        try:
            read = _live_pipe_reader(reader)
            while len(output) <= _GH_STDOUT_BYTE_CAP:
                # Observe process completion before checking for buffered data.
                # A helper that inherited stdout must not keep this call alive.
                finished = done.is_set()
                chunk = read(min(65536, _GH_STDOUT_BYTE_CAP + 1 - len(output)))
                if chunk:
                    output.extend(chunk)
                elif finished:
                    return
                else:
                    done.wait(0.001)
        except Exception as exc:
            failures.append(exc)
        finally:
            os.close(reader)

    try:
        try:
            worker = threading.Thread(target=drain)
            worker.start()
        except BaseException:
            os.close(reader)
            raise
        try:
            proc = subprocess.run(
                gh_command([gh_path, "api", api_path, *api_args]), stdout=writer,
                stderr=subprocess.DEVNULL, timeout=timeout, env=gh_environment(),
            )
        finally:
            done.set()
            worker.join()
    finally:
        os.close(writer)

    if failures:
        raise RuntimeError("could not read gh response") from failures[0]
    data = output if proc.stdout is None else proc.stdout
    # Closing an oversized pipe can make the writer exit nonzero. Prefer
    # the size signal so the check-run reader can retry with a smaller page.
    if len(data) > _GH_STDOUT_BYTE_CAP:
        raise _LivePageTooLarge(f"gh api {api_path}: response too large")
    if proc.returncode != 0:
        raise RuntimeError(f"gh api {api_path} exited {proc.returncode}")
    return bytes(data)


def _brief_live(
    repo: str, pr_numbers: list[int], gh_path: str
) -> tuple[dict | None, str | None]:
    """gh-backed live CI/review reads for the linked PRs (argv list, no
    shell, results never stored). One cheap reachability probe runs first,
    so a broken gh degrades the block even when there are no linked PRs to
    read. An error fetching the PR, status or reviews degrades the live
    block to (None, error note). A partial check-run read is marked on
    that PR so a known failure and the reviews remain visible.

    One probe plus at most N * (3 + L) calls for N <= 10 linked PRs:
    the PR record supplies head.sha, then its combined status, at most
    L = 100 check pages including size retries, and one review page.
    Each call has a 30s timeout. All check requests for one PR share
    30s, so the total timeout budget is 30 * (1 + 4N) seconds. The
    256 KiB response limit applies while reading. Only the first ten
    legacy contexts and the newest 30 reviews are displayed."""

    def _gh(api_path: str, timeout: float = 30, api_args: tuple[str, ...] = ()):
        if api_args:
            data = _live_api_bytes(gh_path, api_path, timeout, api_args)
        else:
            data = _live_api_bytes(gh_path, api_path, timeout)
        return json.loads(data.decode("utf-8", "replace"))

    try:
        _gh(f"repos/{repo}")
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        return None, f"gh probe failed: {exc}"

    # Keep the latest linked PRs and disclose how many were omitted.
    omitted_prs = 0
    if len(pr_numbers) > _BRIEF_LIVE_MAX_PRS:
        omitted_prs = len(pr_numbers) - _BRIEF_LIVE_MAX_PRS
        pr_numbers = pr_numbers[-_BRIEF_LIVE_MAX_PRS:]

    prs: list[dict] = []
    for pr in pr_numbers:
        entry: dict = {"number": pr}
        pr_path = f"repos/{repo}/pulls/{pr}"
        try:
            pr_record = _gh(pr_path)
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            return None, f"gh api {pr_path} failed: {exc}"
        if not isinstance(pr_record, dict):
            return None, f"gh api {pr_path}: unexpected payload shape"
        # The head sha comes from the PR record's head.sha — one
        # un-paginated response. A commits LIST page only names the head
        # in its LAST element while that one page covers every commit
        # (GitHub's default per_page=30); past that count the page ends
        # mid-PR and the last element stops being the head.
        head_obj = pr_record.get("head")
        head = head_obj.get("sha") if isinstance(head_obj, dict) else None
        if not isinstance(head, str) or re.fullmatch(r"[0-9a-fA-F]{40}", head) is None:
            # CI is commit-specific. Reviews can still be read for this PR.
            entry["live_ci"] = None
        else:
            status_path = f"repos/{repo}/commits/{head}/status"
            try:
                combined = _gh(status_path)
            except (
                OSError,
                subprocess.SubprocessError,
                ValueError,
                RuntimeError,
            ) as exc:
                return None, f"gh api {status_path} failed: {exc}"
            if not isinstance(combined, dict):
                return None, f"gh api {status_path}: unexpected payload shape"
            raw_statuses = combined.get("statuses")
            state, incomplete = _live_check_state(
                _gh, f"repos/{repo}/commits/{head}/check-runs", combined
            )
            if incomplete:
                entry["ci_incomplete"] = True
            entry["live_ci"] = {
                "sha": _untrusted(head),
                "state": _untrusted(state) if isinstance(state, str) else None,
                "contexts": [
                    _wrap_live_entry(s, ("state", "context"))
                    for s in (
                        raw_statuses if isinstance(raw_statuses, list) else []
                    )[:10]
                    if isinstance(s, dict)
                ],
            }
        reviews_operation = "gh api graphql reviews"
        try:
            owner, name = repo.split("/", 1)
        except ValueError:
            return None, f"{reviews_operation}: invalid repository"
        if not owner or not name:
            return None, f"{reviews_operation}: invalid repository"
        review_query = (
            "query ($owner: String!, $name: String!, $number: Int!) { "
            "repository(owner: $owner, name: $name) { "
            "pullRequest(number: $number) { "
            "reviews(last: 30) { nodes { state body } "
            "pageInfo { hasPreviousPage } } } } }"
        )
        try:
            result = _gh(
                "graphql",
                api_args=(
                    "-f",
                    f"query={review_query}",
                    "-f",
                    f"owner={owner}",
                    "-f",
                    f"name={name}",
                    "-F",
                    f"number={pr}",
                ),
            )
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            return None, f"{reviews_operation} failed: {exc}"
        if not isinstance(result, dict):
            return None, f"{reviews_operation}: unexpected payload shape"
        if result.get("errors"):
            return None, f"{reviews_operation}: GraphQL errors"
        data = result.get("data")
        repository = data.get("repository") if isinstance(data, dict) else None
        pull_request = (
            repository.get("pullRequest") if isinstance(repository, dict) else None
        )
        connection = (
            pull_request.get("reviews") if isinstance(pull_request, dict) else None
        )
        if not isinstance(connection, dict):
            return None, f"{reviews_operation}: unexpected payload shape"
        reviews = connection.get("nodes")
        page_info = connection.get("pageInfo")
        if (
            not isinstance(reviews, list)
            or len(reviews) > 30
            or not isinstance(page_info, dict)
            or type(page_info.get("hasPreviousPage")) is not bool
        ):
            return None, f"{reviews_operation}: unexpected payload shape"
        if page_info["hasPreviousPage"]:
            entry["reviews_truncated"] = True
        for review in reviews:
            if (
                not isinstance(review, dict)
                or not isinstance(review.get("body"), str)
                or not isinstance(review.get("state"), str)
            ):
                return None, f"{reviews_operation}: unexpected payload shape"
        entry["live_review"] = [
            _wrap_live_entry(review, ("state", "body")) for review in reviews
        ]
        prs.append(entry)
    return {"prs": prs, "omitted_prs": omitted_prs}, None


def _command_path_operands(raw: str) -> list[str] | None:
    """Recognize simple command evidence without interpreting shell syntax."""
    import shlex

    limited = raw[:4096]
    lexer = shlex.shlex(limited, posix=True, punctuation_chars="|&;<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    lexer.escape = ""
    try:
        command = lexer.get_token()
    except ValueError:
        return None
    if command is None or command.lower() not in {
        "bash", "bun", "cat", "git", "node", "python", "python3",
        "pytest", "rg", "ruff", "sh", "uv",
    }:
        return None
    if len(raw) > 4096 or any(char in raw for char in "\r\n|&;<>$`"):
        return []
    try:
        arguments = list(lexer)
    except ValueError:
        return []
    command = command.lower()
    if command in {"cat", "git", "pytest"} and "--" in arguments:
        candidates = arguments[arguments.index("--") + 1:]
    elif command in {"bash", "bun", "node", "python", "python3", "sh"}:
        candidates = arguments[:1]
    elif command in {"cat", "pytest"}:
        candidates = []
        for argument in arguments:
            if argument.startswith("-"):
                break
            candidates.append(argument)
    else:
        candidates = []
    operands = []
    for token in candidates:
        path = token.replace("\\", "/")
        if (
            not path.startswith(("-", "/"))
            and ":" not in path
            and re.search(r"(?:^|/)[^/]+\.[A-Za-z0-9]+$", path)
            and ".." not in path.split("/")
        ):
            operands.append(path)
    return list(dict.fromkeys(operands))


def _decision_files(
    references: Iterable[tuple[str, str]], vocabulary: set[str],
) -> dict:
    by_suffix: dict[str, list[str]] = {}
    for path in vocabulary:
        parts = PurePosixPath(path).parts
        for index in range(len(parts)):
            by_suffix.setdefault("/".join(parts[index:]), []).append(path)
    paths = set()
    commands = []
    resolved = set()
    unverified = set()
    for raw, origin in references:
        operands = _command_path_operands(raw)
        if operands is None:
            path = _norm_path(raw)
            if not path:
                continue
            match = _resolve_ref(path, vocabulary, by_suffix)
            if match is not None:
                resolved.add(match)
            else:
                paths.add(path)
        else:
            for operand in operands:
                match = _resolve_ref(_norm_path(operand), vocabulary, by_suffix)
                if match is None:
                    unverified.add(operand)
                else:
                    resolved.add(match)
            commands.append({
                "raw": _untrusted(raw),
                "origin": origin,
                "path_operands": operands,
            })
    return {
        "resolved": sorted(resolved),
        "unresolved": [
            {"path": path, "not_in_vocabulary": True} for path in sorted(paths)
        ],
        "unresolved_count": len(paths),
        "unverified_operands": sorted(unverified),
        "command_evidence": commands,
    }


def _decision_references(conn, repo, number, exclude_bots):
    """Return exact stored refs without leaking filtered bot text."""
    bot_filter = ""
    if exclude_bots:
        bot_filter = """
            AND NOT EXISTS (
                SELECT 1 FROM comments c JOIN actors a ON a.login = c.author
                WHERE c.repo = p.repo AND c.number = p.number AND a.is_bot = 1
                  AND p.origin = c.kind || ':' || c.github_id
            )
            AND NOT EXISTS (
                SELECT 1 FROM reviews r JOIN actors a ON a.login = r.author
                WHERE r.repo = p.repo AND r.number = p.number AND a.is_bot = 1
                  AND p.origin = 'review:' || r.id
            )
        """
    return conn.execute(
        "SELECT p.path, p.origin FROM item_path_refs p"
        " WHERE p.repo = ? AND p.number = ?" + bot_filter +
        " ORDER BY p.path, p.origin",
        (repo, number),
    )


def _brief(
    conn: sqlite3.Connection,
    repo: str,
    number: int,
    budget_tokens: int = 4000,
    config: str | None = None,
    live: bool = False,
    gh_path: str = "gh",
    weights: dict | None = None,
    exclude_bots: bool = False,
    view: str = "full",
    *,
    _prepared: dict | None = None,
    _live_prs_out: list[int] | None = None,
    _defer_budget: bool = False,
) -> dict:
    """The work packet for one issue (issue #30, 04-root-cause.md section
    4): the triage feature row, the body truncated at paragraph boundaries,
    top comments (max 5, ordered by author_association rank then recency
    DESC), implicated files with resolution evidence, the closest PR analog
    with its fix diffstat, and linked PRs — plus the AC9 echo every derived
    payload carries (the effective ``weights``, ``config_source``, and
    ``formula_version``). ``weights`` is the effective ``[derive]`` table
    for the analog scan (None -> ``load_weights()`` defaults, preserving
    bare library-call behavior). Only OPEN issues have packets: a number
    that exists but is not an open issue raises LookupError with "is not
    an open issue" (pr45 review K11). Every GitHub-authored string (title,
    body, comment bodies, live gh text) is wrapped as
    ``{"untrusted_text": ...}`` and the packet carries ``content_trust``.
    Budget: chars/4 of the serialized packet <= ``budget_tokens`` whenever
    the budget is at or above the packet's skeleton floor —
    ``budget_tokens`` must be a positive integer (a non-positive value is
    a ``ValueError`` before any work, never a silently-disabled cap; pr45
    review K09). That floor is
    title-dependent — roughly 470-650 tokens for a bare issue with the
    default [triage] echo, ~480 for a short title — because the title
    rides in the skeleton untruncated; the exact bound is per-packet, so
    a long-titled issue sits near the top of the range. Smaller budgets
    return the skeleton with ``truncated: true``. The mandatory
    ``truncated``/``derived`` echoes are counted inside the envelope
    (their width is reserved before the body allowance is computed). The
    envelope covers the complete packet:
    the ``--live`` block attaches before enforcement, and a live block
    that cannot fit inside the envelope even over an empty body degrades
    to ``live: null`` + a ``live_error`` budget note before the allowance
    is computed. Truncation order: comments capped at the top-5 first,
    then the body cut at paragraph boundaries (a body that cannot fit any
    whole paragraph under the allowance — including a single-paragraph
    body — is hard-truncated at the character level with a trailing
    ``…``), then comments drop from the tail, then file evidence.
    ``truncated`` is set whenever any of that fired — including the
    top-5 comment cap itself on a packet with more than five comments,
    budget or not (pr45 review CUB#4de28cd7).
    ``live`` shells out to ``gh`` (argv list, no shell) for linked-PR CI
    state/reviews; any failure degrades to ``live: null`` +
    ``live_error``. Read-only. ``exclude_bots`` (issue #71 C6 / plan CF-D)
    filters bot-authored rows out of the comment ranking and bot-authored
    items (linked PRs, the analog) out of the packet, reporting
    ``bots_omitted`` (the filtered rows)."""
    if budget_tokens is None or budget_tokens <= 0:
        # Mirrors --size: a non-positive budget is a bad request, never a
        # silently-disabled cap (pr45 review K09).
        raise ValueError("budget-tokens must be a positive integer")
    if view == "decision" and live:
        raise ValueError("the decision view uses stored evidence; use the full view for live reads")
    if _prepared is not None and "triage_config" in _prepared:
        cfg = _prepared["triage_config"]
    else:
        cfg = load_triage_config(*_triage_config_chain(conn, config))
        if _prepared is not None:
            _prepared["triage_config"] = cfg
    # Single-row compute (issue #70 AC1): the packet needs THIS
    # issue's row, not the whole ranking - the hotspot normalisation
    # still runs over the population inside _triage_compute.
    compute = _triage_compute(
        conn, repo, cfg, cfg["top_k"], weights=weights,
        claims_explicit=config, only=number,
        **({"_prepared": _prepared} if _prepared is not None else {}),
    )
    all_rows = {r["number"]: r for r in compute["rows"]}
    row = all_rows.get(number)
    if row is None:
        # K11: distinguish "never stored" from "stored but not an open
        # issue" — the surface only addresses open issues, and the message
        # must not claim absence for a closed issue or a PR.
        exists = conn.execute(
            "SELECT 1 FROM items WHERE repo = ? AND number = ?",
            (repo, number),
        ).fetchone()
        if exists is not None:
            raise LookupError(f"item #{number} is not an open issue")
        raise LookupError(f"item not found: #{number}")

    item_row = conn.execute(
        "SELECT title, body, author, created_at, updated_at, html_url FROM items"
        " WHERE repo = ? AND kind = 'issue' AND number = ?",
        (repo, number),
    ).fetchone()
    if item_row is None:  # pragma: no cover - triage rows are open issues
        raise LookupError(f"item not found: #{number}")

    # Bot exclusion (issue #71 C6 / plan CF-D) filters the comment ranking
    # IN THE QUERY, before the top-5 cap and budget accounting; the linked-PR
    # and analog legs below drop bot-authored items the same way. Sync
    # upserts an actors row for every author, so the inner join never loses a
    # human row. bots_omitted counts the filtered rows.
    if exclude_bots:
        # Same pre-v12 gate as search/item (FB-004): a structured refusal
        # instead of a 'no such column' fault mid-brief.
        from zaxbygraph.query import _require_bot_flags

        _require_bot_flags(conn)
    # NULL-safe (FB-005): comments whose author is unknown (NULL or no
    # actors row) are NOT established bots and survive the filter.
    comment_bots = (
        " AND NOT EXISTS (SELECT 1 FROM actors ca"
        " WHERE ca.login = comments.author AND ca.is_bot = 1)"
        if exclude_bots
        else ""
    )
    comment_rows = [
        {
            "author": crow["author"],
            "author_association": crow["author_association"],
            "created_at": crow["created_at"],
            "body": crow["body"] or "",
        }
        for crow in conn.execute(
            "SELECT comments.author AS author,"
            " comments.author_association AS author_association,"
            " comments.created_at AS created_at, comments.body AS body"
            " FROM comments"
            f" WHERE comments.repo = ? AND comments.number = ?{comment_bots}"
            " AND comments.kind = 'issue_comment'",
            (repo, number),
        )
    ]
    bots_omitted = 0
    if exclude_bots:
        bots_omitted = int(
            conn.execute(
                "SELECT COUNT(*) FROM comments c"
                " JOIN actors a ON a.login = c.author"
                " WHERE c.repo = ? AND c.number = ? AND c.kind = 'issue_comment'"
                " AND a.is_bot = 1",
                (repo, number),
            ).fetchone()[0]
        )
    ranked_comments: list[dict] = []
    for rank in (0, 1, 2):
        bucket = [
            c
            for c in comment_rows
            if _association_rank(c["author_association"]) == rank
        ]
        bucket.sort(key=lambda c: c["created_at"] or "", reverse=True)
        ranked_comments.extend(bucket)
    kept_comments = ranked_comments[:5]
    # The top-5 cap is itself a trim: a packet with more than five ranked
    # comments is truncated even when the budget never binds (CUB#4de28cd7).
    comments_capped = len(ranked_comments) > 5

    resolved = row["resolved_paths"]
    unresolved_count = 0
    item_data = compute["ctx"]["items"].get(number)
    if item_data is not None:
        unresolved_count = len(item_data.unresolved_refs)

    # The single-row compute already derived this row's analog in its
    # stage-2 pass; reuse it and only fall back to a direct derivation when
    # the requested row sat outside the stage-2 population (its analog is
    # None there) — the bounded path scanned analog candidates twice
    # (PR #81 review F-08's sibling, cubic's derive.py finding).
    analog = row.get("analog")
    if analog is None:
        analog, _regression = _analog_for(
            conn,
            repo,
            number,
            compute["features"][number]["reverted_prs"],
            ctx=compute["ctx"],
            weights=compute["analog_weights"],
        )
    analog_block = None
    if analog:
        arow = conn.execute(
            "SELECT number, additions, deletions FROM items"
            " WHERE repo = ? AND number = ?",
            (repo, analog["number"]),
        ).fetchone()
        if arow is not None:
            analog_block = {
                "number": arow["number"],
                "anchor": analog["anchor"],
                "additions": arow["additions"],
                "deletions": arow["deletions"],
            }
            if exclude_bots and conn.execute(
                "SELECT 1 FROM items i JOIN actors a ON a.login = i.author"
                " WHERE i.repo = ? AND i.number = ? AND a.is_bot = 1",
                (repo, analog["number"]),
            ).fetchone() is not None:
                # A bot-authored PR is not a work analog (issue #71 C6).
                analog_block = None
                bots_omitted += 1

    #: The linked-PR legs flag each PR's author bot status when --no-bots is
    #: set, so bot-authored PRs drop out of the packet and into the count.
    link_bot_select = (
        ", CAST(COALESCE(la.is_bot, 0) AS INTEGER) AS author_is_bot"
        if exclude_bots
        else ""
    )
    link_bot_join = (
        " LEFT JOIN actors la ON la.login = i.author" if exclude_bots else ""
    )
    linked: list[dict] = []
    fixing: dict[int, set[str]] = {}
    live_prs: set[int] = set()
    omitted_prs: set[int] = set()
    # linked_pr: the issue (src) points at its linked PR (dst); the closes
    # fallback: the PR (src) points at the issue (dst).
    for erow in conn.execute(
        "SELECT CAST(e.dst_id AS INTEGER) AS pr, i.title AS pr_title,"
        f" i.state AS pr_state{link_bot_select} FROM edges e JOIN items i"
        " ON i.repo = e.repo AND i.number = CAST(e.dst_id AS INTEGER)"
        f"{link_bot_join}"
        " WHERE e.repo = ? AND e.src_type = 'item' AND e.dst_type = 'item'"
        " AND e.rel = 'linked_pr' AND e.src_id = ? AND i.kind = 'pr'",
        (repo, str(number)),
    ):
        pr = erow["pr"]
        if pr is None or pr in live_prs or pr in omitted_prs:
            continue
        if exclude_bots and erow["author_is_bot"]:
            # One bot PR can be referenced by several edges (linked_pr plus
            # closes/closes_keyword); it is omitted ONCE, not once per edge
            # (FB-013 + closeout X-1). Omitted PRs stay out of live_prs so
            # _brief_live's gh fan-out can never carry one back in.
            omitted_prs.add(pr)
            bots_omitted += 1
            continue
        live_prs.add(pr)
        linked.append(
            {
                "number": pr,
                "state": erow["pr_state"],
                "title": _untrusted(erow["pr_title"] or ""),
            }
        )
    for erow in conn.execute(
        "SELECT CAST(e.src_id AS INTEGER) AS pr, i.title AS pr_title, e.rel,"
        f" i.state AS pr_state{link_bot_select} FROM edges e JOIN items i"
        " ON i.repo = e.repo AND i.number = CAST(e.src_id AS INTEGER)"
        f"{link_bot_join}"
        " WHERE e.repo = ? AND e.src_type = 'item' AND e.dst_type = 'item'"
        " AND e.rel IN ('closes', 'closes_keyword') AND e.dst_id = ?"
        " AND i.kind = 'pr'",
        (repo, str(number)),
    ):
        pr = erow["pr"]
        if view == "decision" and erow["pr_state"] == "open" and (
            not exclude_bots or not erow["author_is_bot"]
        ):
            fixing.setdefault(pr, set()).add(erow["rel"])
        if pr is None or pr in live_prs or pr in omitted_prs:
            continue
        if exclude_bots and erow["author_is_bot"]:
            omitted_prs.add(pr)
            bots_omitted += 1
            continue
        live_prs.add(pr)
        linked.append(
            {
                "number": pr,
                "state": erow["pr_state"],
                "title": _untrusted(erow["pr_title"] or ""),
            }
        )
    linked.sort(key=lambda e: e["number"])

    features = _triage_row_payload(row)
    features["title"] = _untrusted(features["title"])
    statuses = (
        _prepared["issue_statuses"]
        if _prepared is not None and "issue_statuses" in _prepared
        else issue_statuses(conn, repo, [number])
    )
    if number in statuses:
        features["issue_status"] = {
            key: _untrusted(value) if key in ("name", "category") else value
            for key, value in statuses[number].items()
        }
    # Brief budget contract (issues #74/#77): the packet is budget-sensitive,
    # so the ADDITIVE claims fields are deliberately STRIPPED from its
    # payload -- claim_evidence here (the gated report block and the
    # claims_config echo never join the packet), while features.gates
    # legitimately keeps `claimed` via this shared row serializer. The
    # suppressed-field list is pinned by tests/test_claims_ext.py.
    features.pop("claim_evidence", None)

    packet: dict = {
        "repo": repo,
        "number": number,
        "features": features,
        # The decision fields the packet always carried in the row
        # but never emitted (issue #70 AC4): labels, author, dates.
        "labels": sorted(item_data.labels) if item_data is not None else [],
        "author": item_row["author"],
        "created_at": item_row["created_at"],
        "updated_at": item_row["updated_at"] if "updated_at" in item_row.keys() else None,
        "html_url": item_row["html_url"] if "html_url" in item_row.keys() else None,
        "content_trust": _UNTRUSTED_NOTE,
        "comments": [
            {
                "author": c["author"],
                "author_association": c["author_association"],
                "created_at": c["created_at"],
                "body": _untrusted(c["body"]),
            }
            for c in kept_comments
        ],
        "body": _untrusted(item_row["body"] or ""),
        "files": {
            "resolved": list(resolved),
            "unresolved": [
                {"path": p, "not_in_vocabulary": True}
                for p in sorted(item_data.unresolved_refs)
            ] if item_data is not None else [],
            "unresolved_count": unresolved_count,
        },
        "analog": analog_block,
        "linked_prs": linked,
        "weights": {
            **{k: v.copy() if isinstance(v, (dict, list)) else v
               for k, v in cfg.items() if k != "_config_source"},
            "affinity": dict(compute["analog_weights"]),
        },
        "config_source": _triage_config_source(cfg),
        "formula_version": cfg["formula_version"],
    }
    if exclude_bots:
        # Issue #71 C6: the packet reports how many bot-authored rows the
        # filter removed (comments, linked PRs, a dropped analog).
        packet["bots_omitted"] = bots_omitted

    # Public brief defers only gh enrichment until after the scoring lock;
    # packet budgeting still happens after the live block attaches.
    if live:
        if _live_prs_out is not None:
            _live_prs_out.extend(sorted(live_prs))
        else:
            live_block, live_error = _brief_live(repo, sorted(live_prs), gh_path)
            packet["live"] = live_block
            if _live_truncated(live_block):
                packet["truncated"] = True
            if live_error is not None:
                packet["live_error"] = live_error

    if comments_capped:
        packet["truncated"] = True

    if view == "decision":
        references = ()
        if compute["caps"].has_path_refs:
            references = _decision_references(conn, repo, number, exclude_bots)
        claim_evidence = row.get("claim_evidence")
        omitted_sections = ["body", "comments", "scores", "weights"]
        if exclude_bots and claim_evidence and conn.execute(
            "SELECT 1 FROM actors WHERE login = ? AND is_bot = 1",
            (claim_evidence.get("author"),),
        ).fetchone():
            claim_evidence = None
            omitted_sections.append("claim_evidence")
        state_row = conn.execute(
            "SELECT * FROM sync_state WHERE repo = ?", (repo,)
        ).fetchone()
        state = dict(state_row) if state_row is not None else {}
        pending = None
        if "listing_floor_active" in state:
            pending = conn.execute(
                "SELECT COUNT(*) FROM sync_pending WHERE repo = ?", (repo,)
            ).fetchone()[0]
        blockers = [
            blocker[0] for blocker in conn.execute(
                "SELECT DISTINCT i.number FROM edges e JOIN items i"
                " ON i.repo = e.repo AND CAST(i.number AS TEXT) = e.dst_id"
                " WHERE e.repo = ? AND e.src_type = 'item' AND e.src_id = ?"
                " AND e.dst_type = 'item' AND e.rel = 'blocked_by'"
                " AND i.state = 'open' ORDER BY i.number",
                (repo, str(number)),
            )
        ]
        blocking_source = compute["blocking_source"]
        blocker_count = len(blockers)
        if blocking_source == "dependencies_blocking":
            blocking_source = "dependencies_blocked_by"
            blocker_count = compute["listing_blocker_counts"].get(number)
        elif blocking_source != "edges":
            blocker_count = None
        blocking = {
            "source": blocking_source,
            "open_items": blockers,
            "count": blocker_count,
        }
        unresolved_count = compute["unresolved_blocker_counts"].get(number, 0)
        # Pure listing-count answers already expose the total and its source.
        # On a partial edge stream, keep known IDs and disclose the shortfall.
        if unresolved_count and blocking_source != "dependencies_blocked_by":
            reported = len(blockers) + unresolved_count
            blocking["count"] = reported
            blocking["source"] = "dependencies_blocked_by"
            blocking["unresolved"] = {
                "count": unresolved_count,
                "source": "dependencies_blocked_by",
                "basis": "reported_open_count_minus_known_local_open_count",
                "reported_open_count": reported,
                "known_local_open_count": len(blockers),
            }
        decision = {
            "view": "decision",
            "repo": repo,
            "number": number,
            "title": features["title"],
            "gates": features["gates"],
            "blocking": blocking,
            "claim_evidence": claim_evidence,
            "ranked": features["ranked"],
            "coverage": {
                "listing_floor_active": state.get("listing_floor_active"),
                "listing_floor": state.get("listing_floor"),
                "full_sync_pending": state.get("full_sync_pending"),
                "include_patches": state.get("include_patches"),
                "pending_obligations": pending,
                "path_references_available": compute["caps"].has_path_refs,
                "last_sync_failed": (
                    state["last_error"] is not None if state else None
                ),
            },
            "files": (
                _decision_files(references, compute["ctx"]["vocab"])
                if compute["caps"].has_path_refs else None
            ),
            "analog": analog_block,
            "linked_prs": linked,
            "fixing_prs": [
                {"number": pr, "relations": sorted(relations)}
                for pr, relations in sorted(fixing.items())
            ],
            **{key: packet[key] for key in ("live", "live_error", "bots_omitted")
               if key in packet},
            "content_trust": packet["content_trust"] + ", including paths and command operands",
            "full_brief": {"number": number, "view": "full"},
            "omitted_sections": omitted_sections,
            "truncated": bool(packet.get("truncated") or packet.get("live_error")),
            "derived": True,
        }
        if "issue_status" in features:
            decision["issue_status"] = features["issue_status"]
        return decision if _defer_budget else _budget_decision(decision, budget_tokens)

    packet["derived"] = True
    return packet if _defer_budget else _budget_full_brief(packet, budget_tokens)


def brief(
    conn: sqlite3.Connection,
    repo: str,
    number: int,
    budget_tokens: int = 4000,
    config: str | None = None,
    live: bool = False,
    gh_path: str = "gh",
    weights: dict | None = None,
    exclude_bots: bool = False,
    view: str = "full",
) -> dict:
    """Build the work packet, then do optional live enrichment outside the lock."""
    if not live:
        with _SCORING_LOCK, _read_snapshot(conn):
            return _brief(
                conn, repo, number, budget_tokens, config, False, gh_path,
                weights, exclude_bots, view,
            )

    live_prs: list[int] = []
    with _SCORING_LOCK, _read_snapshot(conn):
        packet = _brief(
            conn, repo, number, budget_tokens, config, True, gh_path,
            weights, exclude_bots, view, _live_prs_out=live_prs,
            _defer_budget=True,
        )

    live_block, live_error = _brief_live(repo, live_prs, gh_path)
    packet["live"] = live_block
    if _live_truncated(live_block):
        packet["truncated"] = True
    if live_error is not None:
        packet["live_error"] = live_error

    if view == "decision":
        packet["truncated"] = bool(
            packet.get("truncated") or packet.get("live_error")
        )
        return _budget_decision(packet, budget_tokens)
    return _budget_full_brief(packet, budget_tokens)


brief.__doc__ = _brief.__doc__


BRIEF_BATCH_MAX = 10


@_serialized_scoring
def brief_many(
    conn: sqlite3.Connection,
    repo: str,
    numbers: list[int],
    *,
    budget_tokens: int = 4000,
    config: str | None = None,
    weights: dict | None = None,
    exclude_bots: bool = False,
    view: str = "full",
) -> list[dict]:
    """Build ordered brief packets using one transaction-scoped context.

    A batch owns its read transaction only if the caller did not already
    start one. Context and coupling data never escape this invocation.
    Live enrichment is excluded because it can hold a snapshot over network I/O.
    """
    if not isinstance(numbers, (list, tuple)) or not 1 <= len(numbers) <= BRIEF_BATCH_MAX:
        raise ValueError(f"brief batch must contain 1 to {BRIEF_BATCH_MAX} item numbers")
    if any(type(n) is not int or n < 1 or n > 2**63 - 1 for n in numbers):
        raise ValueError("brief batch item numbers must be positive signed 64-bit integers")
    if budget_tokens is None or budget_tokens <= 0:
        raise ValueError("budget-tokens must be a positive integer")
    owned = not conn.in_transaction
    if owned:
        conn.execute("BEGIN")
    try:
        prepared = {"issue_statuses": issue_statuses(conn, repo, numbers)}
        return [
            _brief(
                conn, repo, number, budget_tokens=budget_tokens, config=config,
                weights=weights, exclude_bots=exclude_bots, view=view,
                _prepared=prepared,
            )
            for number in numbers
        ]
    finally:
        if owned:
            conn.rollback()
