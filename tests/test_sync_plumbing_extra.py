"""Supplementary coverage for issue #23 (non-frozen; ships with the fix).

Where the frozen checks in test_sync_plumbing.py pin each acceptance
criterion's headline behavior, these tests pin the surrounding contract the
plan committed to: probe fail-open + fetch_log trails, the persisted
capability cache and its invalidation, the null-section REST fallback
guardrail, targeted-sync state rules (fresh/incomplete, interrupted-full,
stale-error clearing, watermarkless fallback, stamps untouched), gone-bundle
replay fidelity, and duplicated-sidecar dedup. RED at base is implied by the
frozen checks; here every test is GREEN on the fixed tree and each names the
mutation that would kill it in its docstring.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from fixtures import REPO, FakeGitHubSource, TempDBTest, comment, issue, pr_file, pull, ts
from fixtures_bulk import PageShapedBulkSource, add_page_prs
from zaxbygraph.db import connect, get_meta, init_schema
from zaxbygraph.github import GitHubError
from zaxbygraph.graphql import GraphQLSource
from zaxbygraph.sync import _gh_host, _gh_version, sync_repo
from test_sync_plumbing import (
    _FULL_SCHEMA,
    _BundleSource,
    _FakeGhHost,
    _listing_item,
    _page_payload,
)


def _capabilities_key(version: str | None = None) -> str:
    """The meta key sync derives, or an explicitly different one."""
    if version is None:
        version = _gh_version(sys.executable)
    return f"capability_probe:v3:{_gh_host()}:{version}"


class _GoneBulkSource(PageShapedBulkSource):
    """Bulk source whose fetch_children reports item 2 as a recorded
    deletion, exactly as a sidecar replay serves a gone bundle."""

    def fetch_children(self, items) -> dict:
        out = super().fetch_children(items)
        if any(int(r["number"]) == 2 for r in items if isinstance(r, dict)):
            out[2] = {"gone": True, "gone_status": 404}
        return out


class ProbeTrailTests(TempDBTest):
    """Probe fail-open, omitted-field rows, and drop notes in fetch_log."""

    def test_probe_failure_fails_open(self) -> None:
        """A probe that raises must not fail the sync: the run completes with
        the full field set and one fetch_log graphql_probe row names the
        failure. Killed by: propagating the probe error out of sync_repo."""
        host = _FakeGhHost()
        host.write_schema(_FULL_SCHEMA)
        host.write_graphql_responses([_page_payload([1])])
        # One stable listing page, walked TWICE (the always-second-pass
        # re-drain, issue #65 AC1), then releases once at the end of the run.
        host.write_rest_responses(
            [
                [issue(1, title="one", comments=1, updated_at=ts(10))],
                [issue(1, title="one", comments=1, updated_at=ts(10))],
                [],
            ]
        )
        with host:
            src = host.source()

            def boom(self):
                raise GitHubError("introspection denied", status=403)

            with patch.object(GraphQLSource, "probe_capabilities", boom):
                result = sync_repo(self.conn, src, REPO)
        self.assertIsNone(result["last_error"])
        self.assertEqual(result["ingested"], 1)
        notes = [
            r["note"]
            for r in self.conn.execute(
                "SELECT note FROM fetch_log WHERE resource = 'graphql_probe'"
            ).fetchall()
        ]
        self.assertTrue(
            any("probe failed" in (n or "") for n in notes),
            "the probe failure must be recorded in fetch_log",
        )

    def test_omitted_fields_recorded(self) -> None:
        """A schema missing timelineItems must leave one fetch_log row per
        omitted field (resource graphql_probe, note 'omitted <field>') and
        still complete. Killed by: dropping the omission logging block."""
        host = _FakeGhHost()
        host.write_schema(
            {"Issue": ["databaseId", "comments"], "PullRequest": _FULL_SCHEMA["PullRequest"]}
        )
        host.write_graphql_responses([_page_payload([1])])
        # One stable listing page, walked twice (the always-second-pass
        # re-drain, issue #65 AC1), then releases once at the end of the run.
        host.write_rest_responses(
            [
                [issue(1, title="one", comments=1, updated_at=ts(10))],
                [issue(1, title="one", comments=1, updated_at=ts(10))],
                [],
            ]
        )
        with host:
            src = host.source()
            result = sync_repo(self.conn, src, REPO)
        self.assertIsNone(result["last_error"])
        notes = [
            r["note"]
            for r in self.conn.execute(
                "SELECT note FROM fetch_log WHERE resource = 'graphql_probe'"
            ).fetchall()
        ]
        # exact: one row per omitted field, no spurious rows (a mutant that
        # records omissions for fields it still selects would add rows here).
        # v10 (issue #27): the old-shape host schema also lacks the four link
        # fields, so the probe omits all five.
        self.assertEqual(
            notes,
            [
                "omitted blockedBy",
                "omitted closedByPullRequestsReferences",
                "omitted duplicateOf",
                "omitted parent",
                "omitted timelineItems",
            ],
        )

    def test_drop_note_recorded(self) -> None:
        """A section-scoped FORBIDDEN must leave a fetch_log note naming the
        dropped section (mirrors frozen C2's scenario). Killed by: removing
        the per-drop fetch_log write in sync_repo."""
        host = _FakeGhHost()
        host.write_schema(_FULL_SCHEMA)
        host.write_graphql_responses(
            [
                {
                    "data": {
                        "rateLimit": {"remaining": 4321, "resetAt": "2026-10-03T13:00:00Z"},
                        "repository": {
                            "i1": {
                                "databaseId": 10_001,
                                "comments": None,
                            },
                        },
                    },
                    "errors": [
                        {
                            "type": "FORBIDDEN",
                            "message": "mocked per-field FORBIDDEN on i1 comments",
                            "path": ["repository", "i1", "comments"],
                        }
                    ],
                }
            ]
        )
        # listing page, the per-item REST fallback for the dropped
        # section, the verification pass's listing page, then releases.
        host.write_rest_responses(
            [
                [issue(1, title="one", comments=1, updated_at=ts(10))],
                [comment(50_001, "fallback")],
                [issue(1, title="one", comments=1, updated_at=ts(10))],
                [],
            ]
        )
        with host:
            result = sync_repo(self.conn, host.source(), REPO)
        self.assertIsNone(result["last_error"])
        notes = [
            r["note"]
            for r in self.conn.execute("SELECT note FROM fetch_log").fetchall()
        ]
        self.assertTrue(
            any(
                (n or "").startswith("dropped comments: FORBIDDEN")
                for n in notes
            ),
            "the dropped section must be named in fetch_log",
        )


class NullSectionGuardTests(TempDBTest):
    """The presence-vs-nullness guardrail (issue #23 localization finding)."""

    def test_null_section_falls_back_to_rest(self) -> None:
        """A GraphQL node whose comments key is present but None (permission
        mask) must degrade to the per-item REST fallback instead of storing a
        silently empty complete section. Killed by: reverting the null guard
        to a bare `'comments' in node` presence check."""
        host = _FakeGhHost()
        host.write_schema(_FULL_SCHEMA)
        host.write_graphql_responses(
            [
                {
                    "data": {
                        "rateLimit": {"remaining": 4321, "resetAt": "2026-10-03T13:00:00Z"},
                        "repository": {
                            "i1": {"databaseId": 10_001, "comments": None},
                        },
                    }
                }
            ]
        )
        # listing page, the per-item REST fallback for the null section,
        # the verification pass's listing page, then releases.
        host.write_rest_responses(
            [
                [issue(1, title="one", comments=1, updated_at=ts(10))],
                [comment(50_001, "fallback comment")],
                [issue(1, title="one", comments=1, updated_at=ts(10))],
                [],
            ]
        )
        with host:
            result = sync_repo(self.conn, host.source(), REPO)
            rest_paths = host.rest_paths()
        self.assertIsNone(result["last_error"])
        self.assertEqual(result["ingested"], 1)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM comments WHERE repo = ?", (REPO,)
            ).fetchone()[0],
            1,
            "the masked section must be completed over REST, not stored empty",
        )
        self.assertTrue(
            any(p.startswith("repos/acme/forgegate/issues/1/comments") for p in rest_paths)
        )


class NonzeroExitSyncTests(TempDBTest):
    """Issue #82 sync-level integration: the fake gh serves every errored
    GraphQL response the way the real binary does - body on stdout, a
    `gh: <first error>` stderr line, exit 1 - so these tests exercise the
    NON-ZERO classification, not the zero-exit one."""

    def test_not_found_nonzero_exit_degrades_per_item(self) -> None:
        """AC1 at the sync level: a NOT_FOUND nulled alias on a NON-ZERO exit
        degrades that one item to the per-item REST path (its stored comments
        match the REST fallback, not anything bulk) while the sibling stays
        on bulk GraphQL (its comments match the bulk payload), and the run
        finishes clean. Killed by: raising on the non-zero exit before the
        errors body is classified."""
        host = _FakeGhHost()
        host.write_schema(_FULL_SCHEMA)
        payload = _page_payload([1, 2])
        payload["data"]["repository"]["i1"] = None  # requested alias nulled
        payload["errors"] = [
            {
                "type": "NOT_FOUND",
                "message": "Could not resolve to an issue with the number of 1.",
            }
        ]
        host.write_graphql_responses([payload])
        # listing page, the per-item REST fallback for item 1's comments (the
        # bulk payload's i1 was null), the verification pass's listing page,
        # then releases.
        host.write_rest_responses(
            [
                [
                    issue(1, title="one", comments=1, updated_at=ts(10)),
                    issue(2, title="two", comments=1, updated_at=ts(20)),
                ],
                [comment(50_001, "rest fallback comment")],
                [
                    issue(1, title="one", comments=1, updated_at=ts(10)),
                    issue(2, title="two", comments=1, updated_at=ts(20)),
                ],
                [],
            ]
        )
        host.set_mode("nonzero_errors")
        with host:
            src = host.source()
            result = sync_repo(self.conn, src, REPO)
            rest_paths = host.rest_paths()
        self.assertIsNone(result["last_error"])
        self.assertEqual(
            self.count("SELECT COUNT(*) FROM items WHERE number IN (1, 2)"),
            2,
            "both items must be ingested",
        )
        rows1 = self.conn.execute(
            "SELECT body FROM comments WHERE number = 1"
        ).fetchall()
        self.assertEqual(
            [r["body"] for r in rows1],
            ["rest fallback comment"],
            "the omitted item's comments must come from per-item REST",
        )
        rows2 = self.conn.execute(
            "SELECT body FROM comments WHERE number = 2"
        ).fetchall()
        self.assertEqual(
            [r["body"] for r in rows2],
            ["comment 2"],
            "the sibling's comments must come from the bulk payload",
        )
        self.assertEqual(
            sum(
                1
                for p in rest_paths
                if p.startswith("repos/acme/forgegate/issues/1/comments")
            ),
            1,
            "exactly one per-item REST fetch for the omitted item",
        )

    def test_section_drop_nonzero_exit_no_whole_source_degradation(self) -> None:
        """AC2 at the sync level: a FORBIDDEN scoped to item 1's comments on
        a NON-ZERO exit drops only that section (REST answers it, the drop is
        logged) - the sibling keeps its bulk GraphQL section and NO
        whole-source 'graphql unavailable' degradation row appears, which is
        what the same 403-shaped exit triggered before the fix. Killed by:
        classifying the non-zero exit as a plain transport/permission
        failure."""
        host = _FakeGhHost()
        host.write_schema(_FULL_SCHEMA)
        payload = _page_payload([1, 2])
        payload["data"]["repository"]["i1"] = {
            "databaseId": 10_001,
            "comments": None,
        }
        payload["errors"] = [
            {
                "type": "FORBIDDEN",
                "message": "mocked per-field FORBIDDEN on i1 comments",
                "path": ["repository", "i1", "comments"],
            }
        ]
        host.write_graphql_responses([payload])
        # listing page, the per-item REST fallback for item 1's dropped
        # comments section, the verification pass's listing page, releases.
        host.write_rest_responses(
            [
                [
                    issue(1, title="one", comments=1, updated_at=ts(10)),
                    issue(2, title="two", comments=1, updated_at=ts(20)),
                ],
                [comment(50_001, "fallback comment")],
                [
                    issue(1, title="one", comments=1, updated_at=ts(10)),
                    issue(2, title="two", comments=1, updated_at=ts(20)),
                ],
                [],
            ]
        )
        host.set_mode("nonzero_errors")
        with host:
            src = host.source()
            result = sync_repo(self.conn, src, REPO)
            rest_paths = host.rest_paths()
        self.assertIsNone(result["last_error"])
        self.assertEqual(
            self.count("SELECT COUNT(*) FROM items WHERE number IN (1, 2)"),
            2,
            "both items must be ingested",
        )
        rows1 = self.conn.execute(
            "SELECT body FROM comments WHERE number = 1"
        ).fetchall()
        self.assertEqual(
            [r["body"] for r in rows1],
            ["fallback comment"],
            "the dropped section must be completed over per-item REST",
        )
        rows2 = self.conn.execute(
            "SELECT body FROM comments WHERE number = 2"
        ).fetchall()
        self.assertEqual(
            [r["body"] for r in rows2],
            ["comment 2"],
            "the sibling's comments must stay on bulk GraphQL",
        )
        notes = [
            r["note"]
            for r in self.conn.execute("SELECT note FROM fetch_log").fetchall()
        ]
        self.assertTrue(
            any(
                (n or "").startswith("dropped comments: FORBIDDEN") for n in notes
            ),
            "the dropped section must be named in fetch_log",
        )
        self.assertFalse(
            any("graphql unavailable" in (n or "") for n in notes),
            "the section drop must NOT degrade the whole GraphQL source",
        )
        self.assertFalse(
            any(p.startswith("repos/acme/forgegate/issues/2/comments") for p in rest_paths),
            "the unaffected item must keep its GraphQL-provided section",
        )


class CapabilityCacheTests(TempDBTest):
    """The persisted meta cache: reuse across sources, invalidation by
    host/gh-version, and no probe machinery for sources without the pair."""

    def test_non_lead_field_omitted_from_query(self) -> None:
        """Per-FIELD omission (issue #23 review finding 1): a probe reporting
        a NON-lead PullRequest field absent (closingIssuesReferences — not a
        fragment lead, buried mid-scalars at base granularity) must remove
        exactly that field from the page query and record the omission.
        Killed by: gating whole field blocks on their lead field only."""
        pr_fields = [f for f in _FULL_SCHEMA["PullRequest"] if f != "closingIssuesReferences"]
        host = _FakeGhHost()
        host.write_schema({"Issue": _FULL_SCHEMA["Issue"], "PullRequest": pr_fields})
        pr_node = {
            "databaseId": 10_001,
            "baseRefName": "main",
            "mergedAt": None,
            "additions": 1,
            "deletions": 0,
            "changedFiles": 0,
            "commits": {"totalCount": 1},
            "mergeCommit": None,
            "headRefName": "feature",
            "isDraft": False,
            "mergedBy": None,
        }
        host.write_graphql_responses(
            [
                {
                    "data": {
                        "rateLimit": {"remaining": 4321, "resetAt": "2026-10-03T13:00:00Z"},
                        "repository": {"p1": pr_node},
                    }
                }
            ]
        )
        pr_item = _listing_item(1)
        pr_item["pull_request"] = {"url": "https://api.github.com/repos/x"}  # PR-shaped alias
        with host:
            src = host.source()
            src.probe_capabilities()
            children = src.fetch_children([pr_item])
            calls = host.calls()
        self.assertIn(1, children)
        pages = [c for c in calls if not c["probe"]]
        self.assertGreaterEqual(len(pages), 1)
        for page in pages:
            self.assertNotIn(
                "closingIssuesReferences",
                page["query"],
                "a probed-absent NON-lead field must be omitted from the page query",
            )
            self.assertIn("isDraft", page["query"], "sibling fields must stay selected")
        self.assertIn("closingIssuesReferences", src.omitted_fields)

    def test_second_source_reuses_persisted_probe(self) -> None:
        """After one sync probed, a SECOND source over the same store must
        hydrate from meta: no additional introspection call, AND the hydrated
        map must actually filter the second source's page query (behavioral
        pin — a no-op attach_capabilities must fail this test; PR #37 review
        round 2)."""
        schema = {"Issue": ["databaseId", "comments"], "PullRequest": _FULL_SCHEMA["PullRequest"]}
        host = _FakeGhHost()
        host.write_schema(schema)
        # one GraphQL page per sync (the fake serves them by call counter)
        host.write_graphql_responses([_page_payload([1]), _page_payload([1])])
        # per sync: (since-filtered listing, releases) — 2 REST calls each
        listing = [issue(1, title="one", comments=1, updated_at=ts(10))]
        # Per sync: the listing page, the verification pass's listing page
        # (the second walk re-lists but does NOT re-fetch children), releases.
        host.write_rest_responses(
            [listing, listing, [], listing, listing, []]
        )
        with host:
            first = sync_repo(self.conn, host.source(), REPO)
            probes_after_first = sum(1 for c in host.calls() if c["probe"])
            second = sync_repo(self.conn, host.source(), REPO)
            probes_after_second = sum(1 for c in host.calls() if c["probe"])
            pages = [c for c in host.calls() if not c["probe"]]
        self.assertIsNone(first["last_error"])
        self.assertIsNone(second["last_error"])
        self.assertEqual(first["ingested"], 1)
        self.assertEqual(second["ingested"], 1, "the second sync must really re-ingest")
        # ONE logical probe, sent as the bounded introspection queries the
        # split renders under GitHub's 2-use-per-field cap (issue #65 AC9),
        # so the first sync's probe count is the split's width. What this
        # test pins is the DELTA: the second source adds no introspection
        # at all, because it hydrated the map from meta.
        self.assertGreaterEqual(
            probes_after_first, 1, "the first sync must probe once"
        )
        self.assertEqual(
            probes_after_second,
            probes_after_first,
            "the second source must hydrate capabilities from the meta cache",
        )
        # BEHAVIORAL pin: the second sync's page query was built from the
        # hydrated map (timelineItems absent from the schema) without any
        # second probe — an attach no-op would leave timelineItems selected.
        self.assertGreaterEqual(len(pages), 2)
        for page in pages:
            self.assertNotIn(
                "timelineItems",
                page["query"],
                "the hydrated capability map must filter the page query",
            )
        cached = get_meta(self.conn, _capabilities_key())
        self.assertIsNotNone(cached)
        self.assertIn("Issue", json.loads(cached))

    def test_version_change_forces_reprobe(self) -> None:
        """A cached row keyed by a DIFFERENT gh version must not be reused:
        the sync re-probes and writes the new key. Killed by: keying the meta
        row without the version (or ignoring the key mismatch)."""
        host = _FakeGhHost()
        host.write_schema({"Issue": ["databaseId", "comments"], "PullRequest": _FULL_SCHEMA["PullRequest"]})
        host.write_graphql_responses([_page_payload([1])])
        # One stable listing page, walked twice (the always-second-pass
        # re-drain, issue #65 AC1), then releases once.
        host.write_rest_responses(
            [
                [issue(1, title="one", comments=1, updated_at=ts(10))],
                [issue(1, title="one", comments=1, updated_at=ts(10))],
                [],
            ]
        )
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            (
                _capabilities_key(version="stale-version-string"),
                json.dumps({"Issue": ["databaseId"], "PullRequest": []}),
            ),
        )
        self.conn.commit()
        with host:
            result = sync_repo(self.conn, host.source(), REPO)
            probe_calls = sum(1 for c in host.calls() if c["probe"])
        self.assertIsNone(result["last_error"])
        # The version mismatch must force a re-probe; the split renders one
        # logical probe as several bounded introspection queries (issue #65
        # AC9), so the assertion is "at least one introspection ran" — a
        # mutant that hydrates the stale row probes zero times.
        self.assertGreaterEqual(probe_calls, 1, "a stale-keyed cache must not be reused")
        self.assertIsNotNone(get_meta(self.conn, _capabilities_key()))

    def test_sources_without_probe_pair_skip_metadata(self) -> None:
        """A source with neither probe_capabilities nor attach_capabilities
        must complete with NO capability meta row and NO graphql_probe rows.
        Killed by: calling the metadata path unguarded."""
        src = PageShapedBulkSource()
        add_page_prs(src, 1)
        result = sync_repo(self.conn, src, REPO)
        self.assertIsNone(result["last_error"])
        self.assertIsNone(get_meta(self.conn, _capabilities_key()))
        rows = self.conn.execute(
            "SELECT COUNT(*) FROM fetch_log WHERE resource = 'graphql_probe'"
        ).fetchone()[0]
        self.assertEqual(rows, 0)


class _NumberedSource(FakeGitHubSource):
    """A numbers-capable fake: get_issues serves exactly the requested
    numbers as (payload, status) tuples; missing numbers carry the status
    the caller states (404/410) or None when unknown.

    The repository itself is READABLE here (probe_repository, issue #66
    AC5), so an all-404 batch is a set of genuine per-item deletions
    rather than an access failure — the disambiguator the production
    source answers with one repository read."""

    def __init__(self) -> None:
        super().__init__()
        self.missing_status: dict[int, int | None] = {}

    def get_issues(self, numbers):
        out: dict[int, tuple[dict | None, int | None]] = {}
        for n in numbers:
            rec = self.issues.get(int(n))
            if rec is not None:
                out[int(n)] = (deepcopy(rec), 200)
            else:
                out[int(n)] = (None, self.missing_status.get(int(n), 404))
        return out

    def probe_repository(self) -> bool:
        return True


class NumbersModeStateTests(TempDBTest):
    """Targeted-sync state rules (plan rev 4, R2/R3/R5/R6)."""

    def _seed_state(self, *, since=None, pending=0, last_full=None, last_incr=None, error=None):
        self.conn.execute(
            "INSERT INTO sync_state(repo, issues_since, full_sync_pending, "
            "last_full_sync_at, last_incr_sync_at, last_error) VALUES (?, ?, ?, ?, ?, ?)",
            (REPO, since, pending, last_full, last_incr, error),
        )
        self.conn.commit()

    def _run_numbers(self, src, numbers):
        from zaxbygraph.cli import cmd_sync

        args = type(
            "Args",
            (),
            {
                "repo": REPO,
                "db": str(self.db_path),
                "force": False,
                "include_patches": False,
                "jsonl": None,
                "jsonl_flag": False,
                "format": "json",
                "source": "graphql",
                "wait": False,
                "numbers": numbers,
            },
        )()
        with patch("zaxbygraph.cli.GhApiSource", return_value=src):
            return cmd_sync(args)

    def test_fresh_targeted_store_stays_incomplete(self) -> None:
        """sync --numbers on a fresh store must leave full_sync_pending=1, so
        the corpus never reads complete without a real full sync. Killed by:
        skipping the never-full pending rule."""
        src = _NumberedSource()
        src.add_issue(issue(1, title="one", updated_at=ts(10)))
        code = self._run_numbers(src, "1")
        self.assertEqual(code, 0)
        row = self.conn.execute(
            "SELECT full_sync_pending, last_full_sync_at, issues_since FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertEqual(row["full_sync_pending"], 1)
        self.assertIsNone(row["last_full_sync_at"])
        self.assertIsNone(row["issues_since"])

    def test_interrupted_full_sync_state_preserved(self) -> None:
        """A targeted run on an interrupted-full store (pending=1) must keep
        the pending marker and null last_full_sync_at while clearing
        last_error. Killed by: routing numbers mode through the shared
        finalizer (which stamps and clears pending)."""
        src = _NumberedSource()
        src.add_issue(issue(1, title="one", updated_at=ts(10)))
        self._seed_state(since="2026-01-01T00:00:00Z", pending=1, error="boom")
        code = self._run_numbers(src, "1")
        self.assertEqual(code, 0)
        row = self.conn.execute(
            "SELECT full_sync_pending, last_full_sync_at, last_error, issues_since "
            "FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertEqual(row["full_sync_pending"], 1)
        self.assertIsNone(row["last_full_sync_at"])
        self.assertIsNone(row["last_error"])
        self.assertEqual(row["issues_since"], "2026-01-01T00:00:00Z")

    def test_stale_error_cleared_and_stamps_untouched(self) -> None:
        """A successful targeted run clears last_error but leaves BOTH
        freshness stamps and the watermark exactly as found. Killed by:
        stamping last_incr_sync_at (fakes whole-corpus freshness) or leaving
        last_error set."""
        src = _NumberedSource()
        src.add_issue(issue(1, title="one", updated_at=ts(10)))
        self._seed_state(
            since="2026-01-01T00:00:00Z",
            pending=0,
            last_full="2026-01-01T09:00:00Z",
            last_incr="2026-01-02T09:00:00Z",
            error="previous failure",
        )
        code = self._run_numbers(src, "1")
        self.assertEqual(code, 0)
        row = self.conn.execute(
            "SELECT issues_since, full_sync_pending, last_full_sync_at, "
            "last_incr_sync_at, last_error FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertIsNone(row["last_error"])
        self.assertEqual(row["issues_since"], "2026-01-01T00:00:00Z")
        self.assertEqual(row["full_sync_pending"], 0)
        self.assertEqual(row["last_full_sync_at"], "2026-01-01T09:00:00Z")
        self.assertEqual(row["last_incr_sync_at"], "2026-01-02T09:00:00Z")

    def test_numbers_404_marks_stored_and_skips_missing(self) -> None:
        """A requested number GitHub no longer has: a STORED item is marked
        deleted with the REAL reported status (no watermark movement); a
        never-stored number only leaves a fetch_log note; an unknown status
        (None) never fabricates an HTTP code in state_reason. Killed by:
        hardcoding 404 into the mark note regardless of the carried status."""
        src = _NumberedSource()
        src.add_issue(issue(1, title="kept", updated_at=ts(10)))
        src.missing_status = {2: 410, 3: None, 9: 404, 8: None}
        self._seed_state(since="2026-01-01T00:00:00Z")
        # pre-store items 2 and 3 so their absences mark them gone
        from zaxbygraph.store import ingest_item

        self.conn.execute("BEGIN IMMEDIATE")
        ingest_item(
            self.conn, REPO, issue(2, title="gone-410", updated_at=ts(5)),
            pull_raw=None, issue_comments=[], review_comments=[],
            reviews=[], files=[], include_patches=False,
            advance_watermark=False,
        )
        ingest_item(
            self.conn, REPO, issue(3, title="gone-unknown", updated_at=ts(6)),
            pull_raw=None, issue_comments=[], review_comments=[],
            reviews=[], files=[], include_patches=False,
            advance_watermark=False,
        )
        self.conn.commit()
        code = self._run_numbers(src, "1,2,3,8,9")
        self.assertEqual(code, 0)
        rows = {
            r["number"]: (r["state"], r["state_reason"])
            for r in self.conn.execute(
                "SELECT number, state, state_reason FROM items"
            ).fetchall()
        }
        self.assertEqual(rows[1][0], "open")
        self.assertEqual(rows[2][0], "deleted")
        self.assertIn("HTTP 410", rows[2][1], "the carried status must reach state_reason")
        self.assertEqual(rows[3][0], "open", "an unknown status must not mark a deletion")
        self.assertNotIn(8, rows)
        self.assertNotIn(9, rows)
        notes = [
            r["note"] for r in self.conn.execute("SELECT note FROM fetch_log").fetchall()
        ]
        self.assertTrue(any("skipped missing number" in (n or "") for n in notes))
        row = self.conn.execute(
            "SELECT issues_since FROM sync_state WHERE repo = ?", (REPO,)
        ).fetchone()
        self.assertEqual(row["issues_since"], "2026-01-01T00:00:00Z")

    def test_fallback_listing_ignores_watermark(self) -> None:
        """Without get_issues, the fallback listing must run UNFILTERED
        (since=None) so a requested item OLDER than the stored watermark is
        still refreshed; the watermark itself stays untouched. Killed by:
        passing the stored watermark to the fallback listing."""
        src = PageShapedBulkSource()  # no get_issues: fallback path
        add_page_prs(src, 2)
        self._seed_state(since="2099-01-01T00:00:00Z")
        from zaxbygraph.cli import cmd_sync

        args = type(
            "Args",
            (),
            {
                "repo": REPO,
                "db": str(self.db_path),
                "force": False,
                "include_patches": False,
                "jsonl": None,
                "jsonl_flag": False,
                "format": "json",
                "source": "graphql",
                "wait": False,
                "numbers": "1",
            },
        )()
        with patch("zaxbygraph.cli.GhApiSource", return_value=src):
            code = cmd_sync(args)
        self.assertEqual(code, 0)
        numbers = [r[0] for r in self.conn.execute("SELECT number FROM items").fetchall()]
        self.assertEqual(numbers, [1])
        row = self.conn.execute(
            "SELECT issues_since FROM sync_state WHERE repo = ?", (REPO,)
        ).fetchone()
        self.assertEqual(row["issues_since"], "2099-01-01T00:00:00Z")


class ReplayFidelityTests(TempDBTest):
    """Gone-bundle replay fidelity and duplicated-sidecar dedup."""

    def test_gone_bundle_replay_round_trip(self) -> None:
        """A recorded deletion must replay to the SAME state, state_reason,
        and raw_json: the gone bundle routes through the shared first-sighting
        404/410 handler with the carried status. Killed by: replaying gone
        bundles through check_deleted (excluded by seen_numbers; different
        note text)."""
        src = _GoneBulkSource()
        add_page_prs(src, 2)
        sidecar = Path(self._td.name) / "sidecar"
        original = sync_repo(self.conn, src, REPO, jsonl_path=sidecar)
        self.assertEqual(original["ingested"], 2)
        orig = self.conn.execute(
            "SELECT state, state_reason, raw_json FROM items WHERE number = 2"
        ).fetchone()
        self.assertEqual(orig["state"], "deleted")

        from replay import JsonlReplaySource

        replay_conn = connect(Path(self._td.name) / "replay.db")
        init_schema(replay_conn)
        try:
            replayed = sync_repo(
                replay_conn, JsonlReplaySource(sidecar / "events.jsonl"), REPO
            )
            self.assertEqual(replayed["ingested"], 2)
            got = replay_conn.execute(
                "SELECT state, state_reason, raw_json FROM items WHERE number = 2"
            ).fetchone()
            self.assertEqual(got["state"], orig["state"])
            self.assertEqual(got["state_reason"], orig["state_reason"])
            self.assertEqual(got["raw_json"], orig["raw_json"])
        finally:
            replay_conn.close()

    def test_duplicated_sidecar_replays_identically(self) -> None:
        """Appending duplicate bundle lines (a resumed sync's append-mode
        sidecar) must not change the replayed store. Killed by: ingesting
        duplicates as new items or raising on the release insert."""
        src = PageShapedBulkSource()
        add_page_prs(src, 2)
        sidecar = Path(self._td.name) / "sidecar"
        sync_repo(self.conn, src, REPO, jsonl_path=sidecar)
        events = sidecar / "events.jsonl"
        lines = events.read_text(encoding="utf-8").splitlines()
        events.write_text(
            "\n".join(lines + lines) + "\n", encoding="utf-8"
        )

        from replay import JsonlReplaySource

        replay_conn = connect(Path(self._td.name) / "replay.db")
        init_schema(replay_conn)
        try:
            result = sync_repo(
                replay_conn, JsonlReplaySource(events), REPO
            )
            self.assertEqual(result["ingested"], 2)
            items = replay_conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
            self.assertEqual(items, 2)
        finally:
            replay_conn.close()


class RestGetIssuesContractTests(unittest.TestCase):
    """The PRODUCTION REST getter behind `sync --numbers` (final-critic MAJOR):
    `GhApiSource.get_issues` payload/status mapping, mocked at `_api`."""

    def _source(self):
        from zaxbygraph.github import GhApiSource

        return GhApiSource("acme", "forgegate")

    def test_found_maps_to_payload_and_200(self) -> None:
        payload = issue(7, title="seven", updated_at=ts(7))
        with patch.object(type(self._source()), "_api", return_value=payload) as api:
            out = self._source().get_issues([7])
        api.assert_called_once_with("repos/acme/forgegate/issues/7")
        self.assertEqual(out, {7: (payload, 200)})

    def test_missing_maps_to_none_and_real_status(self) -> None:
        from zaxbygraph.github import GitHubError

        src = self._source()

        def api(path):
            raise GitHubError("HTTP 410 Gone", status=410)

        with patch.object(type(src), "_api", side_effect=api):
            out = src.get_issues([7])
        self.assertEqual(out, {7: (None, 410)})

    def test_non_dict_payload_is_unknown_not_404(self) -> None:
        with patch.object(type(self._source()), "_api", return_value="null body"):
            out = self._source().get_issues([7])
        self.assertEqual(out, {7: (None, None)})

    def test_other_errors_propagate(self) -> None:
        from zaxbygraph.github import GitHubError

        src = self._source()

        def api(path):
            raise GitHubError("HTTP 403 Forbidden (SSO)", status=403)

        with patch.object(type(src), "_api", side_effect=api):
            with self.assertRaises(GitHubError):
                src.get_issues([7])


class NumbersCliEdgeTests(TempDBTest):
    """The `--numbers` parse edges at the real cmd_sync boundary
    (final-critic MINOR 3): provided-but-empty, non-numeric, and the --force
    combination all exit 2 before any store access."""

    def _cmd(self, numbers, force=False):
        from zaxbygraph.cli import cmd_sync

        args = type(
            "Args",
            (),
            {
                "repo": REPO,
                "db": str(self.db_path),
                "force": force,
                "include_patches": False,
                "jsonl": None,
                "jsonl_flag": False,
                "format": "json",
                "source": "graphql",
                "wait": False,
                "numbers": numbers,
            },
        )()
        return cmd_sync(args)

    def test_empty_string_exits_2(self) -> None:
        self.assertEqual(self._cmd(""), 2)

    def test_non_numeric_exits_2(self) -> None:
        self.assertEqual(self._cmd("abc"), 2)

    def test_force_combination_exits_2(self) -> None:
        self.assertEqual(self._cmd("1,2", force=True), 2)

class FeedbackRoundTests(TempDBTest):
    """PR #37 post-publication review fixes (swarm-pr-review + critic)."""

    def test_probe_query_uses_include_deprecated_argument(self) -> None:
        """The probe must pass includeDeprecated as the ARGUMENT to fields()
        (deprecated-but-served fields must stay selected). Killed by: the
        regressive form 'fields { name includeDeprecated }' — selecting a
        nonexistent __Field subfield, which fails real introspection on every
        run (PR #37 feedback-round critic, live-verified)."""
        src = GraphQLSource("acme", "forgegate")
        captured: list[str] = []

        def fake_graphql(query, aliases=None):
            captured.append(query)
            return {
                "i": {"fields": [{"name": "databaseId"}]},
                "p": {"fields": [{"name": "comments"}]},
            }

        with patch.object(GraphQLSource, "_graphql", side_effect=fake_graphql):
            src.probe_capabilities()
        # The probe is ONE logical introspection, sent as the bounded
        # field-budget queries the split renders under GitHub's 2-use-per-
        # field cap (issue #65 AC9): every one of them must use the
        # ARGUMENT form, and none may regress to the __Field subfield.
        self.assertGreaterEqual(len(captured), 1, "the probe must introspect")
        # At least one captured query must introspect type fields: the old
        # loop skipped every query without `fields(`, so an enum-only probe
        # satisfied this test without ever evaluating its own assertion
        # (PR #76 review PRR-027).
        field_queries = [q for q in captured if "fields(" in q]
        self.assertGreaterEqual(
            len(field_queries), 1,
            "at least one probe query must introspect type fields by "
            "argument — the argument-form assertion below must actually run",
        )
        for query in field_queries:
            self.assertIn(
                "fields(includeDeprecated: true) { name }",
                query,
                "the probe must request deprecated-but-served fields by argument",
            )
            self.assertNotIn("name includeDeprecated", query)

    def test_rate_limited_section_error_surfaces(self) -> None:
        """A path-scoped RATE_LIMITED error must RAISE (engaging the sleep/
        retry ladder), never drop as a section. Killed by: removing the
        rate-limit gate from the section-error classifier."""
        from zaxbygraph.github import GitHubError as GHError

        host = _FakeGhHost()
        host.write_schema(_FULL_SCHEMA)
        host.write_graphql_responses(
            [
                {
                    "data": None,
                    "errors": [
                        {
                            "type": "RATE_LIMITED",
                            "message": "API rate limit exceeded",
                            "path": ["repository", "i1", "comments"],
                        }
                    ],
                }
            ]
        )
        with host:
            src = host.source()
            with self.assertRaises(GHError) as ctx:
                src.fetch_children([_listing_item(1)])
        self.assertIn("rate limit", str(ctx.exception).lower())

    def test_timeline_alias_scoped_error_degrades(self) -> None:
        """A section-scoped runtime error on a TIMELINE CONTINUATION page must
        degrade (drop the section, no events) instead of aborting the sync.
        Killed by: removing the aliases argument from _timeline_page."""
        host = _FakeGhHost()
        host.write_schema(_FULL_SCHEMA)
        host.write_graphql_responses(
            [
                {
                    "data": {
                        "rateLimit": {"remaining": 4321, "resetAt": "2026-10-03T13:00:00Z"},
                        "repository": {"i1": {"timelineItems": None}},
                    },
                    "errors": [
                        {
                            "type": "FORBIDDEN",
                            "message": "mocked timeline continuation denial",
                            "path": ["repository", "i1", "timelineItems"],
                        }
                    ],
                }
            ]
        )
        with host:
            src = host.source()
            events, info = src._timeline_page(1, "issue", "first: 50")
        self.assertEqual(events, [])
        self.assertEqual(info, {})

    def test_attach_capabilities_strict_entries(self) -> None:
        """A corrupt meta row must degrade to UNKNOWN (full field set), never
        to a stripped query; non-string entries are ignored individually.
        Killed by: str()-ing arbitrary entries back into the capability set."""
        src = GraphQLSource("acme", "forgegate")
        src.attach_capabilities({"Issue": [None, "comments", 123], "PullRequest": []})
        self.assertEqual(src._capabilities, {"Issue": {"comments"}})
        src.attach_capabilities({"Issue": [None], "PullRequest": ["comments"]})
        self.assertEqual(src._capabilities, {"PullRequest": {"comments"}})
        src.attach_capabilities({"Issue": [None], "PullRequest": []})
        self.assertIsNone(src._capabilities, "all-unknown entries must deactivate")

    def test_no_incomplete_note_for_structurally_na_sections(self) -> None:
        """A plain issue on the bulk path must not log 'children incomplete:
        files, pull, review_comments, reviews' — structurally-N/A sections
        are complete. Killed by: reverting the N/A completeness rule."""
        src = _BundleSource()
        src.add_issue(issue(1, title="one", comments=0, updated_at=ts(10)))
        dest = Path(self._td.name) / "sidecar"
        result = sync_repo(self.conn, src, REPO, jsonl_path=dest)
        self.assertIsNone(result["last_error"])
        notes = [
            r["note"] for r in self.conn.execute("SELECT note FROM fetch_log").fetchall()
        ]
        self.assertFalse(
            any((n or "").startswith("children incomplete") for n in notes),
            f"an issue has no N/A sections to report; got {notes}",
        )

    def test_targeted_noop_keeps_last_error(self) -> None:
        """A targeted run that ingests NOTHING must not clear a previous
        failure's last_error (no readiness laundering). Killed by: removing
        the ingested_count guard from the targeted finalizer."""
        from zaxbygraph.cli import cmd_sync

        self.conn.execute(
            "INSERT INTO sync_state(repo, issues_since, full_sync_pending, last_error) "
            "VALUES (?, ?, 0, 'previous failure')",
            (REPO, "2026-01-01T00:00:00Z"),
        )
        self.conn.commit()
        src = _NumberedSource()
        src.add_issue(issue(5, title="unrelated", updated_at=ts(50)))
        args = type(
            "Args",
            (),
            {
                "repo": REPO,
                "db": str(self.db_path),
                "force": False,
                "include_patches": False,
                "jsonl": None,
                "jsonl_flag": False,
                "format": "json",
                "source": "graphql",
                "wait": False,
                "numbers": "999999",
            },
        )()
        with patch("zaxbygraph.cli.GhApiSource", return_value=src):
            code = cmd_sync(args)
        self.assertEqual(code, 0)
        row = self.conn.execute(
            "SELECT last_error FROM sync_state WHERE repo = ?", (REPO,)
        ).fetchone()
        self.assertEqual(
            row["last_error"],
            "previous failure",
            "a no-op targeted run must not launder a failed sync's error",
        )

    def test_targeted_ingest_keeps_open_deletion_error(self) -> None:
        """A targeted run that DID ingest must not clear the error an OPEN
        deletion pass recorded: the durable pending set — not the ingest
        count — is what makes that error true (issue #66 AC4). Killed by:
        reverting the targeted finalizer to `ingested > 0` alone, which let
        `sync --numbers` erase the error a failed deletion pass wrote while
        the pending row (and the incomplete verdict) stayed."""
        from zaxbygraph.cli import cmd_sync

        self.conn.execute(
            "INSERT INTO sync_state(repo, issues_since, full_sync_pending,"
            " last_error) VALUES (?, ?, 1, ?)",
            (REPO, "2026-01-01T00:00:00Z",
             "deletion oracle unavailable HTTP 502"),
        )
        self.conn.execute(
            "INSERT INTO sync_pending(repo, number, reason) VALUES (?, ?, 'deletion')",
            (REPO, 7),
        )
        self.conn.commit()
        src = _NumberedSource()
        src.add_issue(issue(5, title="one", updated_at=ts(50)))
        args = type(
            "Args",
            (),
            {
                "repo": REPO,
                "db": str(self.db_path),
                "force": False,
                "include_patches": False,
                "jsonl": None,
                "jsonl_flag": False,
                "format": "json",
                "source": "graphql",
                "wait": False,
                "numbers": "5",
            },
        )()
        with patch("zaxbygraph.cli.GhApiSource", return_value=src):
            code = cmd_sync(args)
        self.assertEqual(code, 0)
        row = self.conn.execute(
            "SELECT last_error, full_sync_pending FROM sync_state WHERE repo = ?",
            (REPO,),
        ).fetchone()
        self.assertEqual(
            row["last_error"],
            "deletion oracle unavailable HTTP 502",
            "an ingested targeted run must not launder an open deletion"
            " pass's error",
        )
        self.assertEqual(row["full_sync_pending"], 1,
                         "the incomplete verdict stands with the error")

    def test_gone_bundle_for_already_stored_deletion(self) -> None:
        """A deletion of an ALREADY-STORED item must reach the sidecar and
        replay to the same state/state_reason (the HIGH finding of the PR #37
        review: replay used to resurrect the deleted item)."""
        from zaxbygraph.github import GitHubError as GHError

        class _Stored404Source(FakeGitHubSource):
            """Item 1 is stored, then its per-item pull fetch 404s: the
            exists-branch deletion with the listing payload in hand."""

            def get_pull(self, number: int) -> dict:
                if number == 1:
                    raise GHError("HTTP 410 Gone", status=410)
                return super().get_pull(number)

        src = _Stored404Source()
        src.add_pr(
            issue(1, title="gone-later", comments=0, kind="pr", updated_at=ts(10)),
            pull(1, changed_files=0),
        )
        sidecar = Path(self._td.name) / "sidecar"
        result = sync_repo(self.conn, src, REPO, jsonl_path=sidecar)
        self.assertIsNone(result["last_error"])
        orig = self.conn.execute(
            "SELECT state, state_reason FROM items WHERE number = 1"
        ).fetchone()
        self.assertEqual(orig["state"], "deleted")
        records = [
            json.loads(line)
            for line in (sidecar / "events.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        gone = [
            r for r in records
            if r.get("resource") == "item_bundle" and r["payload"].get("gone")
        ]
        self.assertEqual(len(gone), 1, "the already-stored deletion must be sidecar'd")

        from replay import JsonlReplaySource

        replay_conn = connect(Path(self._td.name) / "replay.db")
        init_schema(replay_conn)
        try:
            sync_repo(replay_conn, JsonlReplaySource(sidecar / "events.jsonl"), REPO)
            got = replay_conn.execute(
                "SELECT state, state_reason FROM items WHERE number = 1"
            ).fetchone()
            self.assertEqual(got["state"], "deleted", "replay must not resurrect")
            self.assertEqual(got["state_reason"], orig["state_reason"])
        finally:
            replay_conn.close()

    def test_gone_bundle_for_numbers_deletion(self) -> None:
        """A targeted refresh of a number GitHub no longer has must sidecar
        the deletion (from the stored payload) and replay to deleted."""
        src = _NumberedSource()
        src.missing_status = {2: 404}
        sidecar = Path(self._td.name) / "sidecar"
        from zaxbygraph.store import ingest_item

        self.conn.execute("BEGIN IMMEDIATE")
        ingest_item(
            self.conn, REPO, issue(2, title="stored", updated_at=ts(5)),
            pull_raw=None, issue_comments=[], review_comments=[],
            reviews=[], files=[], include_patches=False,
            advance_watermark=False,
        )
        self.conn.commit()
        result = sync_repo(self.conn, src, REPO, jsonl_path=sidecar, numbers=[2])
        self.assertIsNone(result["last_error"])
        self.assertEqual(
            self.conn.execute(
                "SELECT state FROM items WHERE number = 2"
            ).fetchone()[0],
            "deleted",
        )
        orig = self.conn.execute(
            "SELECT state_reason FROM items WHERE number = 2"
        ).fetchone()["state_reason"]
        records = [
            json.loads(line)
            for line in (sidecar / "events.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        gone = [
            r for r in records
            if r.get("resource") == "item_bundle" and r["payload"].get("gone")
        ]
        self.assertEqual(len(gone), 1)

        from replay import JsonlReplaySource

        replay_conn = connect(Path(self._td.name) / "replay.db")
        init_schema(replay_conn)
        try:
            sync_repo(replay_conn, JsonlReplaySource(sidecar / "events.jsonl"), REPO)
            got = replay_conn.execute(
                "SELECT state, state_reason FROM items WHERE number = 2"
            ).fetchone()
            self.assertEqual(got["state"], "deleted")
            self.assertEqual(got["state_reason"], orig)

            # A 'transferred' oracle verdict must survive the round trip too:
            # rewrite the bundle's verdict and confirm replay honors it
            # (PR #37 feedback-round critic — replay.py used to drop it).
            transferred_bundle = dict(gone[0])
            transferred_bundle["payload"] = {
                **gone[0]["payload"], "gone_verdict": "transferred"
            }
            transferred = Path(self._td.name) / "transferred.jsonl"
            # A tokenized bundle is only eligible once acknowledged (issue #229
            # SC-5): pair it with its post-commit ack, as a real sidecar does.
            transferred.write_text(
                json.dumps(transferred_bundle) + "\n"
                + json.dumps({
                    "resource": "item_bundle_commit",
                    "payload": {"token": transferred_bundle["payload"]["token"]},
                }) + "\n",
                encoding="utf-8",
            )
            replay_conn.execute("DELETE FROM items")
            replay_conn.commit()
            sync_repo(replay_conn, JsonlReplaySource(transferred), REPO)
            got_t = replay_conn.execute(
                "SELECT state, state_reason FROM items WHERE number = 2"
            ).fetchone()
            self.assertEqual(
                got_t["state"],
                "transferred",
                "the carried verdict must reach the replayed row",
            )
            self.assertIn("marked transferred", got_t["state_reason"])
        finally:
            replay_conn.close()

    def test_torn_pending_number_gone_resolves_the_obligation(self) -> None:
        """A torn-pending number the source now answers 404/410 is a
        DELETION, not a still-torn row: the item is marked gone through the
        same path every other deletion takes (the repository-read gate
        first, then the ingest-and-mark plus the sidecar bundle) and the
        pending row CLEARS — otherwise the number costs an exact-number
        fetch on every future run forever, and the plan's rule that a 404
        during the refresh follows the existing per-item error path (the
        item is not lost) never holds. Killed by: the retry's bare
        `continue` for every answer that is not a payload."""
        from zaxbygraph.store import ingest_item

        self.conn.execute("BEGIN IMMEDIATE")
        ingest_item(
            self.conn, REPO, issue(3, title="torn", updated_at=ts(5)),
            pull_raw=None, issue_comments=[], review_comments=[],
            reviews=[], files=[], include_patches=False,
            advance_watermark=False,
        )
        self.conn.commit()
        self.conn.execute(
            "INSERT INTO sync_pending(repo, number, reason) VALUES (?, ?, 'torn')",
            (REPO, 3),
        )
        self.conn.commit()
        src = _NumberedSource()
        src.missing_status = {3: 404}
        sidecar = Path(self._td.name) / "sidecar"
        result = sync_repo(self.conn, src, REPO, jsonl_path=sidecar)
        self.assertIsNone(result["last_error"])
        got = self.conn.execute(
            "SELECT state, state_reason FROM items WHERE repo = ? AND number = 3",
            (REPO,),
        ).fetchone()
        self.assertEqual(got["state"], "deleted",
                        "a 404 on a pending number is a deletion verdict")
        self.assertIn("404", got["state_reason"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM sync_pending WHERE repo = ?"
                " AND number = 3", (REPO,)
            ).fetchone()[0],
            0, "the pending obligation ends with the item",
        )
        gone = [
            json.loads(line)
            for line in (sidecar / "events.jsonl").read_text(
                encoding="utf-8"
            ).splitlines()
        ]
        self.assertTrue(
            any(r.get("resource") == "item_bundle"
                and r["payload"].get("gone") and r["payload"]["number"] == 3
                for r in gone),
            "the deletion must reach the sidecar so replay reproduces it",
        )

    def test_mid_refresh_degradation_never_stores_a_stale_row(self) -> None:
        """AC6's invariant on the narrow race the final critic found in
        `_resolve_torn_row`: refresh attempt 1 returns a STALE listing row,
        attempt 2 degrades (a mid-refresh 404). Returning the last stale
        row would hand the caller the stale half of the mixture to pair
        with the newer pull payload — the exact combination AC6 forbids —
        so the item must be SKIPPED into the durable pending set instead,
        where the retry resolves the 404 as a deletion. Killed by:
        `return current` on a non-dict refresh answer."""

        class _DegradingTornSource(FakeGitHubSource):
            """One stale refresh, then a 404: the tear cannot resolve."""

            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            def get_issues(self, numbers):
                self.calls += 1
                n = int(numbers[0])
                if self.calls == 1:
                    return {n: (deepcopy(self.issues[n]), 200)}
                return {n: (None, 404)}

        src = _DegradingTornSource()
        pull_raw = pull(3, changed_files=0)
        pull_raw.update(updated_at=ts(50), merged_at=ts(50),
                        merge_commit_sha="abc")
        src.add_pr(
            issue(3, title="p3", kind="pr", state="open", updated_at=ts(30),
                  comments=0),
            pull_raw, files=[],
        )
        result = sync_repo(self.conn, src, REPO)
        self.assertIsNone(result["last_error"])
        self.assertEqual(
            src.calls, 2,
            "the refresh is bounded at two attempts and both are spent",
        )
        self.assertIsNone(
            self.conn.execute(
                "SELECT state FROM items WHERE repo = ? AND number = 3",
                (REPO,),
            ).fetchone(),
            "the stale row must never be stored beside the newer pull"
            " payload — the refresh degraded instead of catching up",
        )
        self.assertEqual(
            self.count(
                "SELECT COUNT(*) FROM sync_pending WHERE repo = ?"
                " AND number = 3 AND reason = 'torn'", (REPO,)
            ),
            1, "the unresolved tear lands in the durable retry set",
        )
        self.assertEqual(
            self.count(
                "SELECT COUNT(*) FROM fetch_log WHERE repo = ?"
                " AND resource_id = '3' AND lower(note) LIKE"
                " '%torn_row_unresolved%'", (REPO,)
            ),
            1, "the skip leaves its trail",
        )

    def test_capability_cache_self_heals_after_fatal_error(self) -> None:
        """A fatal GitHubError while running on a CACHED capability map must
        delete the meta row so the next sync re-probes (no permanent
        post-probe-drift abort). Killed by: removing the invalidation from
        sync_repo's recorder path."""
        schema = {"Issue": ["databaseId", "comments"], "PullRequest": _FULL_SCHEMA["PullRequest"]}
        host = _FakeGhHost()
        host.write_schema(schema)
        listing = [issue(1, title="one", comments=1, updated_at=ts(10))]
        # sync1 ok; sync2's page is a VALIDATION error (data null -> hard,
        # no rate attrs -> fatal on the first attempt); sync3 must re-probe
        # (probe count 2) and recover off the third response.
        validation_error = {
            "data": None,
            "errors": [{"message": "Field 'comments' doesn't exist"}],
        }
        host.write_graphql_responses([_page_payload([1]), validation_error, _page_payload([1])])
        # sync1: listing, verification listing, releases (3 REST calls).
        # sync2: listing only - its page query is the validation error, so
        # the run dies before releases. sync3: re-probe, then listing,
        # verification listing, releases (3 more). 7 in total, and the
        # verification walk's page must be a real listing: an empty one
        # delivers nothing, so the pass sets never converge.
        host.write_rest_responses(
            [listing, listing, [], listing, listing, listing, []]
        )
        with host:
            r1 = sync_repo(self.conn, host.source(), REPO)
            self.assertIsNone(r1["last_error"])
            probes_after_first = sum(1 for c in host.calls() if c["probe"])
            from zaxbygraph.sync import SyncError

            with self.assertRaises(SyncError):
                sync_repo(self.conn, host.source(), REPO)
            row = self.conn.execute(
                "SELECT last_error FROM sync_state WHERE repo = ?", (REPO,)
            ).fetchone()
            self.assertIsNotNone(row["last_error"], "the drifted run must fail loudly")
            self.assertIsNone(
                get_meta(self.conn, _capabilities_key()),
                "the fatal error must have invalidated the cached map",
            )
            r3 = sync_repo(self.conn, host.source(), REPO)
            self.assertIsNone(r3["last_error"], "the next sync must re-probe and recover")
            probes_after_third = sum(1 for c in host.calls() if c["probe"])
        # TWO logical probes (the first sync's and the post-failure
        # re-probe), each rendered as the bounded introspection queries the
        # split sends under GitHub's 2-use-per-field cap (issue #65 AC9) —
        # so the assertion is on the DELTA, which is exactly one more
        # logical probe. A mutant that skips the invalidation hydrates the
        # cached row and adds none.
        self.assertGreaterEqual(
            probes_after_first, 1, "the first sync must probe once"
        )
        self.assertEqual(
            probes_after_third - probes_after_first,
            probes_after_first,
            "the fatal error must invalidate the cached map (exactly one re-probe)",
        )
        self.assertIsNotNone(get_meta(self.conn, _capabilities_key()))

    def test_mcp_runner_forwards_numbers(self) -> None:
        """The MCP default sync runner must forward `numbers` to sync_repo
        (an ignored numbers argument ran a FULL sync with the deletion
        oracle — the opposite of a targeted refresh)."""
        from zaxbygraph import mcp_server

        captured: dict = {}

        def fake_sync_repo(conn, source, repo, **kw):
            captured.update(kw)

        fake_conn = unittest.mock.MagicMock()
        with patch.object(mcp_server, "sync_repo", side_effect=fake_sync_repo), \
                patch.object(mcp_server, "init_schema"), \
                patch.object(mcp_server, "connect", return_value=fake_conn):
            mcp_server._default_sync_runner(
                Path(self._td.name) / "x.db", REPO, numbers=[2, 3]
            )
        self.assertEqual(captured.get("numbers"), [2, 3])

    def test_source_name_reports_the_effective_source(self) -> None:
        """The result's `source` key names the source this run actually
        used (issue #65's run summary): a REST-built run says `rest` and
        the default says `graphql` — the exact strings, not just their
        presence. (The third value, `rest (graphql unavailable)`, is pinned
        by the transport-degradation guardrail in
        tests/test_listing_guardrails.py; frozen C3 only matches
        substrings.) Killed by: dropping `source_name` from sync_repo's
        result."""
        src = _NumberedSource()
        src.add_issue(issue(5, title="five", updated_at=ts(50)))
        rest = sync_repo(self.conn, src, REPO, source_name="rest")
        self.assertEqual(rest["source"], "rest")
        graphql = sync_repo(self.conn, src, REPO, source_name="graphql")
        self.assertEqual(graphql["source"], "graphql")
        default = sync_repo(self.conn, src, REPO)
        self.assertEqual(default["source"], "graphql",
                         "an unstated source keeps the historical answer")

    def test_explicit_mcp_source_stamps_the_profile(self) -> None:
        """An explicit MCP `source` argument is reported as the effective
        source AND stamps the stored profile, exactly as the CLI's
        `--source` does; an omitted argument reports the inherited source
        and passes no stamp, so the profile is never rewritten (issue #48's
        rule, which the MCP runner must honour too — README says the tool
        follows the same rule). The stored-profile inheritance itself is
        pinned by frozen C4/C5; this pin covers the MCP wiring."""
        from zaxbygraph import mcp_server

        captured: dict = {}

        def fake_sync_repo(conn, source, repo, **kw):
            captured.update(kw)

        fake_conn = unittest.mock.MagicMock()
        fake_conn.execute.return_value.fetchone.return_value = {
            "include_patches": 0, "fetch_source": None,
        }
        patches = (
            patch.object(mcp_server, "sync_repo", side_effect=fake_sync_repo),
            patch.object(mcp_server, "init_schema"),
            patch.object(mcp_server, "connect", return_value=fake_conn),
        )
        with patches[0], patches[1], patches[2]:
            mcp_server._default_sync_runner(
                Path(self._td.name) / "x.db", REPO, source="rest"
            )
        self.assertEqual(captured.get("source_name"), "rest",
                         "the run reports the source it used")
        self.assertEqual(captured.get("fetch_source"), "rest",
                         "an explicit source re-stamps the profile")

        captured.clear()
        with patches[0], patches[1], patches[2]:
            mcp_server._default_sync_runner(
                Path(self._td.name) / "x.db", REPO
            )
        self.assertEqual(captured.get("source_name"), "graphql",
                         "an omitted source inherits the recorded profile")
        self.assertIsNone(captured.get("fetch_source"),
                          "an omitted source must never rewrite the stamp")


if __name__ == "__main__":
    unittest.main()
