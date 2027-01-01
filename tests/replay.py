"""JsonlReplaySource: replay a recorded `sync --jsonl` sidecar through the
real sync/ingest path (issue #23 AC7; observation fidelity extended by #25).

The sidecar's `item_bundle` record (written per ingested item by
zaxbygraph.sync) carries the owning number, the exact list payload, the
exact section lists ingest saw, and — since #25 — the exact
`children_complete` map. Feeding bundles back through sync_repo reproduces
items, children, edges, AND revision history row for row.

Recording contract (changed by #25; do NOT key observations by
`(number, item.updated_at)` — that pair is NOT unique and a LAST-WINS rule
silently discards same-timestamp history):

- Bundles are observations in append order. ADJACENT records for one number
  whose COMPLETE bundle payload (item, pull, every section list, timeline,
  children_complete, gone, gone_status, gone_note, gone_verdict) compares
  equal collapse — a resumed sync re-records the same observation.
  Nonconsecutive repetitions NEVER collapse: a byte-identical A→B→A keeps
  all three observations, so the revert revision survives.
- `list_issues` yields pages with at most one version of each number, and
  every page producer (`list_issues` AND `get_issues`, the targeted-refresh
  path) registers the exact bundles behind it on a page cursor;
  `fetch_children` consumes that cursor so each version re-ingests with its
  OWN children — including two versions whose item payloads are
  byte-identical but whose children differ. The cursor is replay-only
  machinery: live sources have none, and `_resolve_children` never sees it.
- Bundles recorded before #25 lack `children_complete`; the reader injects
  an all-False map (fail closed) so replay can never fabricate deletion
  evidence the original run did not observe. `_resolve_children` applies a
  present recorded map verbatim and treats an absent key exactly as before,
  so live bulk responses are unaffected.

A gone bundle is served as `{"gone": True, ...}` with its recorded deletion
metadata (status, note, verdict): sync routes it through the same
first-sighting 404/410 ingest-and-mark path a live 404 takes, so `state`,
`state_reason`, and `raw_json` reproduce exactly. This source has no probe
methods and no `check_deleted`: sync's duck-typed guards skip both.
"""
from __future__ import annotations

import json
from collections import deque
from pathlib import Path

#: The bulk child sections a bundle records, plus the GraphQL-only keys the
#: recorded completeness map also covers. v10 (issue #27) adds the links and
#: pr_commits payloads (None = never carried, preserved verbatim) and the
#: per-connection completeness keys.
_RECORDED_SECTIONS = ("issue_comments", "review_comments", "reviews", "files")
_RECORDED_COMPLETENESS_KEYS = (
    *_RECORDED_SECTIONS,
    "pull",
    "timeline",
    "links_blocked_by",
    "links_parent",
    "links_duplicate_of",
    "links_open_prs",
    "pr_commits",
)


def _absent_completeness() -> dict[str, bool]:
    """Fail-closed map for bundles recorded before #25: nothing the original
    run did not observe may become deletion evidence on replay."""
    return {name: False for name in _RECORDED_COMPLETENESS_KEYS}


def _bundle_identity(payload: dict) -> bytes:
    """Byte identity of a COMPLETE bundle payload — every field, deletion
    metadata included, so two deletions with different notes/verdicts never
    compare equal."""
    return json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")


class JsonlReplaySource:
    """A GitHubSource over a recorded events.jsonl sidecar."""

    def __init__(self, events_path: Path | str, expected_repo: str | None = None) -> None:
        self._path = Path(events_path)
        # When set, replay refuses a recording whose owning repository is not
        # this one, so a single-owner sidecar cannot be imported into a different
        # repository (issue #229 R25).
        self._expected_repo = expected_repo
        # The recording's owning repository, once parsed; sync_repo consults this
        # to refuse a replay into a different target (issue #229 R25/SC-9).
        self.owner_repo: str | None = None
        # Observations per number, append order, adjacent exact duplicates
        # collapsed (resume re-records); nonconsecutive repeats survive.
        observations: dict[int, list[dict]] = {}
        last_identity: dict[int, bytes] = {}
        releases: dict[object, dict] = {}
        # Release events are collected in FILE ORDER and applied in one
        # chronological sequence after the scan (issue #229 R38/R41): a legacy
        # "release" record accumulates, a tokenized "release_bundle" replaces the
        # set once its release_bundle_commit acknowledges it. Sharing one ordered
        # list keeps a legacy record that follows a snapshot from being silently
        # discarded, and an uncommitted snapshot is never replayed.
        release_events: list[tuple] = []
        release_acked: set[str] = set()
        # Commit-token protocol (issue #229): each item_bundle carries the token
        # bound to it in the same SQLite transaction; a post-commit
        # item_bundle_commit record acknowledges it. A trailing bundle whose
        # token was never acknowledged was orphaned by a crash before its
        # commit, so replay must refuse it rather than fabricate an observation
        # the committed store never had.
        acked_tokens: set[str] = set()
        last_bundle_token: str | None = None
        # Every tokenized bundle's token (issue #229 SC-4): a later
        # acknowledgement must never make an earlier unverified bundle eligible,
        # even when a concurrent writer appended behind it.
        all_tokens: list[str] = []
        # The owning repository of every bundle that carries one (issue #229
        # SC-9): a recording mixing more than one repository cannot be
        # attributed to a single target.
        owner_repos: set[str] = set()
        # A durable recovery obligation written when the sidecar could not carry
        # its own sentinel (issue #229 R15): the sibling marker file survives
        # even when the events.jsonl write failed.
        recovery_marker = self._path.parent / "events.jsonl.recovery"
        if recovery_marker.exists():
            raise ValueError(
                f"sidecar has an unresolved truncation recovery obligation at "
                f"{recovery_marker}; delete {recovery_marker} to clear"
            )
        text = self._path.read_text(encoding="utf-8")
        ends_with_newline = text.endswith("\n")
        # Split on PHYSICAL newlines only (issue #229 SC-7): str.splitlines()
        # also breaks at U+2028/U+2029 and other line boundaries inside a JSON
        # string, and the writer uses ensure_ascii=False, so a valid title or
        # comment containing one of those characters would be misread as a
        # malformed record.
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        for idx, raw in enumerate(lines):
            line = raw.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                # Only a demonstrably incomplete FINAL record is a torn write
                # (R18): tolerate it. Any other malformed line is interior
                # corruption and must fail closed, not be silently dropped.
                if idx == len(lines) - 1 and not ends_with_newline:
                    continue
                raise ValueError(
                    "sidecar has a malformed record that is not an incomplete tail"
                )
            resource = record.get("resource")
            payload = record.get("payload")
            if record.get("recovery") == "sidecar-truncation-failed":
                raise ValueError(
                    "sidecar has an unresolved in-band truncation recovery obligation; "
                    "the marker-file repair applies only when events.jsonl.recovery exists"
                )
            elif resource == "item_bundle" and isinstance(payload, dict):
                token = payload.get("token")
                if isinstance(token, str):
                    all_tokens.append(token)
                    last_bundle_token = token
                owner = payload.get("owner")
                if isinstance(owner, str) and "\x1f" in owner:
                    owner_repos.add(owner.split("\x1f", 1)[0])
                raw_number = payload.get("number")
                if isinstance(raw_number, bool) or not isinstance(raw_number, (int, str)):
                    continue
                try:
                    number = int(raw_number)
                    if number < 1:
                        continue
                except (TypeError, ValueError):
                    continue
                if not isinstance(payload.get("children_complete"), dict):
                    payload = {
                        **payload,
                        "children_complete": _absent_completeness(),
                    }
                identity = _bundle_identity(
                    {k: v for k, v in payload.items() if k != "token"}
                )
                if last_identity.get(number) == identity:
                    continue
                last_identity[number] = identity
                observations.setdefault(number, []).append(payload)
            elif resource == "item_bundle_commit" and isinstance(payload, dict):
                token = payload.get("token")
                if isinstance(token, str):
                    acked_tokens.add(token)
            elif resource == "release" and isinstance(payload, dict):
                # A release carries the same owner stamp as an item bundle, so a
                # foreign release is caught by the mixed-repository check even
                # when no item bundle carries the foreign owner (issue #229 SC-9).
                # The owner is recording metadata, not release evidence: strip it
                # before storage so a replayed releases.raw_json matches the
                # original GitHub payload instead of carrying a local database
                # path (issue #229 SC-9).
                rel = dict(payload)
                rel_owner = rel.pop("owner", None)
                if isinstance(rel_owner, str) and "\x1f" in rel_owner:
                    owner_repos.add(rel_owner.split("\x1f", 1)[0])
                release_events.append(("legacy", rel))
            elif resource == "release_bundle":
                if not isinstance(payload, dict):
                    # A release bundle whose payload is not an object is
                    # corruption; refuse it rather than silently omitting the
                    # snapshot (issue #229).
                    raise ValueError(
                        "sidecar has a malformed release_bundle "
                        "(payload is not an object)"
                    )
                # A release snapshot is a tokenized bundle (issue #229 R38):
                # collect it with its token; it is applied only once its
                # release_bundle_commit acknowledges it. The owner stamp feeds
                # the mixed-repository check; the release dicts carry no owner,
                # so a replayed releases.raw_json reproduces the original
                # GitHub payload (issue #229 SC-9).
                rel_owner = payload.get("owner")
                if isinstance(rel_owner, str) and "\x1f" in rel_owner:
                    owner_repos.add(rel_owner.split("\x1f", 1)[0])
                rels = payload.get("releases")
                if isinstance(rels, list):
                    release_events.append(("bundle", payload.get("token"), rels))
                else:
                    # A tokenized snapshot whose releases is not a list is
                    # corruption, not a no-op: refusing it keeps its token in the
                    # orphan/unacknowledged contract instead of silently dropping
                    # the bundle (issue #229).
                    raise ValueError(
                        "sidecar has a malformed release_bundle "
                        "(releases is not a list)"
                    )
            elif resource == "release_bundle_commit" and isinstance(payload, dict):
                tok = payload.get("token")
                if isinstance(tok, str):
                    release_acked.add(tok)
        # EVERY tokenized bundle whose token was never acknowledged is an orphan
        # the committed store never had (issue #229 SC-4): refuse rather than
        # replay it. Checking all tokens — not just the trailing one — means a
        # later acknowledgement can never make an earlier unverified bundle
        # eligible, even when a concurrent writer appended behind it. A legacy
        # sidecar (token None) predates the protocol and is accepted.
        for token in all_tokens:
            if token not in acked_tokens:
                raise ValueError(
                    "sidecar has an unacknowledged item_bundle "
                    "(orphaned before its commit)"
                )
        # Apply the release events in FILE ORDER (issue #229 R38/R41/SC-15). A
        # legacy record accumulates; an ACKED bundle is a full replace of the
        # release set (matching replace_releases), so the last acked bundle wins.
        # An UNACKED bundle is ambiguous: it may have committed with its
        # release_bundle_commit acknowledgement lost, or rolled back before its
        # token. Replay cannot tell the two apart, so it must not present a stale
        # snapshot as current — it REFUSES the unresolved recording instead of
        # skipping the snapshot. Settlement re-acknowledges a committed tail (or
        # truncates an orphan) at the next settlement — the next sync start —
        # not before every replay. A tokenless (legacy)
        # bundle is accepted. Sharing one ordered sequence keeps a legacy record
        # that follows a snapshot from being silently discarded.
        for ev in release_events:
            if ev[0] == "legacy":
                releases[ev[1].get("id")] = ev[1]
                continue
            _, tok, rels = ev
            if tok is not None and tok not in release_acked:
                raise ValueError(
                    "sidecar has an unacknowledged release_bundle "
                    "(commit status unknown)"
                )
            releases.clear()
            for rel in rels:
                if isinstance(rel, dict):
                    releases[rel.get("id")] = rel
        # A recording that mixes more than one owning repository cannot be
        # attributed to a single target, so replay refuses it rather than
        # importing another repository's evidence (issue #229 SC-9).
        if len(owner_repos) > 1:
            raise ValueError(
                "sidecar mixes item_bundles from more than one repository"
            )
        # A single-owner recording replayed into a DIFFERENT repository must be
        # refused, not imported as the target's evidence (issue #229 R25).
        if (
            self._expected_repo is not None
            and owner_repos
            and self._expected_repo not in owner_repos
        ):
            raise ValueError(
                "sidecar belongs to a different repository than the replay target"
            )
        # Bind the recording's owning repository to the source so sync_repo can
        # refuse a replay into a different target even when the caller did not
        # pass expected_repo (issue #229 R25/SC-9). The mixed-repository check
        # above already guaranteed at most one owner.
        self.owner_repo = next(iter(owner_repos)) if owner_repos else None
        # (updated_at, number, append order) — the replay contract. Equal
        # keys keep append order, so same-timestamp observations stay
        # sequenced.
        decorated = []
        for seq, (number, bundles) in enumerate(observations.items()):
            for offset, bundle in enumerate(bundles):
                decorated.append(
                    ((bundle.get("item") or {}).get("updated_at") or "", number, seq, offset, bundle)
                )
        decorated.sort(key=lambda entry: (entry[0], entry[1], entry[2], entry[3]))
        self._bundles = [entry[4] for entry in decorated]
        self._by_number: dict[int, dict] = {
            int(bundle["number"]): bundle for bundle in self._bundles
        }
        self._releases = list(releases.values())
        # Page cursor: one entry per listing/shells page, consumed by the
        # matching fetch_children call (sync fetches immediately after taking
        # a page).
        self._page_cursor: deque[dict[int, dict]] = deque()

    @staticmethod
    def _build_pages(bundles: list[dict]) -> list[list[dict]]:
        """Chunk bundles so each page carries at most one version of a
        number: sync's provided children map is keyed by number per page."""
        pages: list[list[dict]] = []
        page: list[dict] = []
        seen: set[int] = set()
        for bundle in bundles:
            number = int(bundle["number"])
            if number in seen:
                pages.append(page)
                page = []
                seen = set()
            page.append(bundle)
            seen.add(number)
        if page:
            pages.append(page)
        return pages

    def _enqueue(self, bundles: list[dict]) -> None:
        self._page_cursor.append(
            {int(bundle["number"]): bundle for bundle in bundles}
        )

    def list_issues(self, since: str | None):
        selected = [
            bundle
            for bundle in self._bundles
            if since is None or (bundle["item"].get("updated_at") or "") >= since
        ]
        for page in self._build_pages(selected):
            self._enqueue(page)
            yield [bundle["item"] for bundle in page]

    def get_issues(self, numbers: list[int]) -> dict[int, tuple[dict | None, int | None]]:
        """Exact-number shells from the recorded bundles (numbers mode).

        A number absent from the recording is `(None, None)` — unknown, not
        an HTTP 404 — so sync never fabricates a deletion reason the replay
        did not observe. Since issue #88 that shape is also a recorded
        malformed observation: the skip is logged, the recovery floor is
        pinned and the run answers incomplete instead of silently passing
        (a replay recording is a listing this seam cannot parse). The LATEST
        bundle per number is the shell, and the same latest bundles (gone
        included) are registered as the next cursor entry so the targeted
        path re-ingests with its own children."""
        out: dict[int, tuple[dict | None, int | None]] = {}
        registered: list[dict] = []
        for number in numbers:
            bundle = self._by_number.get(int(number))
            out[int(number)] = (None, None) if bundle is None else (bundle["item"], 200)
            if bundle is not None:
                registered.append(bundle)
        if registered:
            self._enqueue(registered)
        return out

    def advance_page(self) -> None:
        """Discard the cursor entry for a listing page whose children were skipped."""
        if self._page_cursor:
            self._page_cursor.popleft()

    def fetch_children(self, items) -> dict[int, dict]:
        page = self._page_cursor.popleft() if self._page_cursor else {}
        out: dict[int, dict] = {}
        for raw in items:
            if not isinstance(raw, dict) or "number" not in raw:
                continue
            try:
                number = int(raw["number"])
            except (TypeError, ValueError):
                continue
            bundle = page.get(number)
            if bundle is None:
                continue
            if bundle.get("gone"):
                served = {
                    "gone": True,
                    "gone_status": bundle.get("gone_status") or 404,
                }
                if bundle.get("gone_note"):
                    # The recorded note reproduces state_reason exactly for
                    # every deletion shape (HTTP status, oracle, targeted).
                    served["gone_note"] = bundle["gone_note"]
                if bundle.get("gone_verdict"):
                    # The oracle can report 'transferred' as well as 'deleted':
                    # the verdict travels so replay reproduces items.state.
                    served["gone_verdict"] = bundle["gone_verdict"]
                out[number] = served
                continue
            child: dict = {}
            for section in ("pull", *_RECORDED_SECTIONS):
                if bundle.get(section) is not None:
                    child[section] = bundle[section]
            # Presence semantics (issue #27): a bundle that recorded the
            # timeline carries it (list); a REST-recorded null/missing key
            # stays ABSENT so stored item_events survive the replay exactly
            # as a live REST re-ingest leaves them.
            if isinstance(bundle.get("timeline"), list):
                child["timeline"] = list(bundle["timeline"])
            # v10 sections ride with their PRESENCE semantics: a bundle that
            # recorded links/pr_commits carries them; an older bundle's
            # missing keys stay absent (None downstream), so stored link
            # edges, events and commit rows survive the replay untouched.
            for section in ("links", "pr_commits"):
                if bundle.get(section) is not None:
                    child[section] = bundle[section]
            if "links_incomplete" in bundle:
                child["links_incomplete"] = bundle["links_incomplete"]
            # The recorded completeness map rides the provided payload into
            # _resolve_children, which applies it verbatim (issue #25).
            child["children_complete"] = dict(
                bundle.get("children_complete") or _absent_completeness()
            )
            out[number] = child
        return out

    def list_releases(self) -> list[dict]:
        return list(self._releases)

    # -- deliberate REST-fallback absence ------------------------------------
    #
    # The recorded bundles ARE the child data; there is nothing to fall back
    # to. These stubs convert what would otherwise be a raw AttributeError
    # (sync's per-item REST fallback calling a missing method) into the
    # repo's standard GitHubError, so `--include-patches` replays and edge
    # shapes fail as a clean reported sync error instead of a traceback
    # (PR #37 review). With a recorded completeness map the resolver never
    # reaches these for recorded sections (issue #25).

    @staticmethod
    def _no_rest_fallback(name: str) -> None:
        from zaxbygraph.github import GitHubError

        raise GitHubError(
            f"replay source has no REST fallback ({name}): the recorded bundles "
            'are the child data; re-record the sidecar with the flags you need '
            "(e.g. --include-patches)"
        )

    def get_pull(self, number: int) -> dict:
        self._no_rest_fallback("get_pull")

    def list_issue_comments(self, number: int) -> list[dict]:
        self._no_rest_fallback("list_issue_comments")

    def list_reviews(self, number: int) -> list[dict]:
        self._no_rest_fallback("list_reviews")

    def list_review_comments(self, number: int) -> list[dict]:
        self._no_rest_fallback("list_review_comments")

    def list_pr_files(self, number: int) -> list[dict]:
        self._no_rest_fallback("list_pr_files")
