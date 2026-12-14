"""GraphQLSource unit tests (issue #5): bulk-children mapping, batching,
incomplete flags, the deletion oracle, and rate-limit error enrichment."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from fixtures import REPO, BulkNestedSource, TempDBTest, add_bulk_prs, issue, pr_file
from zaxbygraph.github import GitHubError, GitHubTransportError
from zaxbygraph.graphql import (
    GRAPHQL_CHILDREN_PAGE,
    GraphQLSource,
    _page_rendered_faithfully,
    _timeline_event,
)
from zaxbygraph.store import ingest_item
from zaxbygraph.sync import _degradable_error, sync_repo

#: One GraphQL page response covering aliases i1..i25 / p26..p40 (chunk 1).
_CHUNK1_ITEMS = 40
_CHUNK2_ITEMS = 10  # total 50 -> ceil(50/40) == 2 graphql calls


def _issue_node(number: int) -> dict:
    return {
        "databaseId": 10_000 + number,
        "comments": {
            "totalCount": 1,
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {
                    "databaseId": 900_000 + number,
                    "body": f"comment {number}",
                    "createdAt": "2026-01-01T00:00:00Z",
                    "updatedAt": "2026-01-01T00:00:01Z",
                    "url": f"https://github.com/{REPO}/issues/{number}#issuecomment-{number}",
                    "author": {"login": "alice", "url": "https://github.com/alice"},
                }
            ],
        },
    }


def _pull_node(number: int, *, comments_overflow: bool = False) -> dict:
    node = _issue_node(number)
    node.update(
        {
            "additions": 3,
            "deletions": 1,
            "changedFiles": 1,
            "commits": {"totalCount": 2},
            "mergedAt": None,
            "mergeCommit": {"oid": "abc123"},
            "baseRefName": "main",
            "headRefName": f"feat/{number}",
            "isDraft": False,
            "reviews": {
                "totalCount": 1,
                "pageInfo": {"hasNextPage": False},
                "nodes": [
                    {
                        "databaseId": 800_000 + number,
                        "state": "APPROVED",
                        "body": "ok",
                        "submittedAt": "2026-01-02T00:00:00Z",
                        "url": f"https://github.com/{REPO}/pull/{number}#review",
                        "author": {"login": "bob"},
                        "comments": {
                            "totalCount": 1,
                            "pageInfo": {"hasNextPage": number == 26},
                            "nodes": [
                                {
                                    "databaseId": 700_000 + number,
                                    "body": "inline",
                                    "createdAt": "2026-01-02T00:00:00Z",
                                    "updatedAt": "2026-01-02T00:00:01Z",
                                    "url": f"https://github.com/{REPO}/pull/{number}#discussion",
                                    "replyTo": {"databaseId": 900_000 + number},
                                    "author": {"login": "bob", "url": "https://github.com/bob"},
                                }
                            ],
                        },
                    }
                ],
            },
            "files": {
                "totalCount": 1,
                "pageInfo": {"hasNextPage": False},
                "nodes": [
                    {
                        "path": f"src/mod{number}.py",
                        "additions": 3,
                        "deletions": 1,
                        "changeType": "MODIFIED",
                    }
                ],
            },
        }
    )
    if number == 26:
        node["isDraft"] = True  # after update(): the literal above sets False
    if comments_overflow:
        node["comments"]["pageInfo"]["hasNextPage"] = True
    return node


def _graphql_payloads_for_listing(count: int) -> list[dict]:
    """Canned responses covering every size-bounded chunk a listing of
    `count` items produces under the source's batching rule."""
    return [_graphql_payload_for(r) for r in _chunk_ranges(count)]


def _chunk_ranges(count: int) -> list[list[int]]:
    """Chunk boundaries the source's size-bounded batching rule produces for
    `count` listing items (numbers >25 are PRs). Mirrors
    GraphQLSource._chunk_query_len's documented formula: flush at
    GRAPHQL_CHILDREN_PAGE numbers or at _MAX_QUERY_CHARS rendered chars."""
    from zaxbygraph.graphql import _ISSUE_FIELDS, _MAX_QUERY_CHARS, _PULL_FIELDS

    ranges: list[list[int]] = []
    chunk: list[int] = []

    def rendered(numbers: list[int]) -> int:
        total = 120
        for n in numbers:
            fields = _PULL_FIELDS if n > 25 else _ISSUE_FIELDS
            total += len(fields) + 80
        return total

    for n in range(1, count + 1):
        chunk.append(n)
        if len(chunk) >= GRAPHQL_CHILDREN_PAGE or rendered(chunk) >= _MAX_QUERY_CHARS:
            ranges.append(chunk)
            chunk = []
    if chunk:
        ranges.append(chunk)
    return ranges


def _graphql_payload_for(numbers: list[int]) -> dict:
    repository: dict = {}
    for n in numbers:
        alias = "p" if n > 25 else "i"
        node = _pull_node(n) if n > 25 else _issue_node(n)
        repository[f"{alias}{n}"] = node
    return {
        "data": {
            "rateLimit": {"remaining": 4321, "resetAt": "2026-10-03T13:00:00Z"},
            "repository": repository,
        }
    }


class _FakeGraphQLHost:
    """A fake `gh` for GraphQLSource: the extensionless `api` script answers
    `graphql` calls from numbered response files and `rate_limit` from a
    fixed budget file; a mode file can force a failing exit."""

    def __init__(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.cwd = Path(self._td.name)
        script = "\n".join([
            "import json, pathlib, sys",
            "d = pathlib.Path(__file__).parent",
            "argv = sys.argv[1:]",
            "query = ''",
            "if '--input' in argv:",
            "    i = argv.index('--input')",
            "    where = argv[i + 1] if i + 1 < len(argv) else '-'",
            "    body = sys.stdin.read() if where == '-' else pathlib.Path(where).read_text(encoding='utf-8')",
            "    try:",
            "        parsed = json.loads(body)",
            "        query = parsed.get('query', '') if isinstance(parsed, dict) else body",
            "    except ValueError:",
            "        query = body",
            "# The query travels on stdin (issue #23); the log keeps the",
            "# historical argv shape by appending the extracted query text.",
            "if query:",
            "    argv = argv + ['query=' + query]",
            "with (d / 'calls.log').open('a', encoding='utf-8') as fh:",
            "    fh.write(json.dumps(argv) + '\\n')",
            "mode = (d / 'mode.txt').read_text(encoding='utf-8').strip()",
            "if mode == 'fail403':",
            "    print('gh: HTTP 403 Forbidden (SSO)', file=sys.stderr)",
            "    raise SystemExit(1)",
            "if argv[0] == 'graphql':",
            "    counter = d / 'graphql_calls.txt'",
            "    n = int(counter.read_text()) if counter.exists() else 0",
            "    counter.write_text(str(n + 1))",
            "    response = d / f'graphql_response_{n + 1}.json'",
            "    body = response.read_text(encoding='utf-8')",
            "    print(body)",
            # Issue #82: real gh exits 1 for ANY errored GraphQL response,
            # writing the errors body to stdout and a one-line `gh: <first
            # error message>` diagnostic to stderr ('boom' when the body has
            # no parseable errors or the first carries no message).
            "    if mode == 'nonzero_errors':",
            "        msg = 'boom'",
            "        try:",
            "            parsed = json.loads(body)",
            "        except (ValueError, RecursionError):",
            "            parsed = None",
            "        if isinstance(parsed, dict):",
            "            errors = parsed.get('errors')",
            "            if isinstance(errors, list) and errors:",
            "                first = errors[0]",
            "                if isinstance(first, dict) and first.get('message'):",
            "                    msg = str(first['message'])",
            "        stderr_path = d / 'nonzero_stderr.txt'",
            "        if stderr_path.exists():",
            "            line = stderr_path.read_text(encoding='utf-8')",
            "            if line:",
            "                print(line, file=sys.stderr)",
            "        else:",
            "            print('gh: ' + msg, file=sys.stderr)",
            "        raise SystemExit(1)",
            "elif argv[0] == 'rate_limit':",
            "    print((d / 'rate_limit_response.json').read_text(encoding='utf-8'))",
            "else:",
            "    raise SystemExit(2)",
        ])
        (self.cwd / "api").write_text(script, encoding="utf-8")
        (self.cwd / "mode.txt").write_text("ok", encoding="utf-8")
        (self.cwd / "rate_limit_response.json").write_text(
            json.dumps({"resources": {"core": {"remaining": 0, "reset": 1799043600}}}),
            encoding="utf-8",
        )
        self._prev_cwd: Path | None = None

    def write_graphql_responses(self, payloads: list[dict]) -> None:
        for i, payload in enumerate(payloads, start=1):
            (self.cwd / f"graphql_response_{i}.json").write_text(
                json.dumps(payload), encoding="utf-8"
            )

    def graphql_calls(self) -> list[list[str]]:
        log = self.cwd / "calls.log"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    def __enter__(self) -> "_FakeGraphQLHost":
        self._prev_cwd = Path.cwd()
        os.chdir(self.cwd)
        return self

    def __exit__(self, *exc) -> None:
        os.chdir(self._prev_cwd)
        self._td.cleanup()

    def source(self) -> GraphQLSource:
        return GraphQLSource("acme", "forgegate", gh_bin=sys.executable)


def _listing_items(count: int) -> list[dict]:
    items: list[dict] = []
    for n in range(1, count + 1):
        item = {
            "id": 10_000 + n,
            "number": n,
            "title": f"item {n}",
            "state": "open",
            "user": {"login": "alice"},
            "labels": [],
            "comments": 1,
            "updated_at": f"2026-01-01T00:{n // 60:02d}:{n % 60:02d}Z",
            "html_url": f"https://github.com/{REPO}/issues/{n}",
            "url": f"https://api.github.com/repos/{REPO}/issues/{n}",
        }
        if n > 25:
            item["pull_request"] = {"url": "x"}
        items.append(item)
    return items


class GraphQLChildrenTests(unittest.TestCase):
    def test_fetch_children_batches_and_maps_rest_shapes(self) -> None:
        ranges = _chunk_ranges(50)
        self.assertGreaterEqual(len(ranges), 2, "50 items must batch")
        host = _FakeGraphQLHost()
        host.write_graphql_responses([_graphql_payload_for(r) for r in ranges])
        with host:
            src = host.source()
            children = src.fetch_children(_listing_items(50))
            graphql_calls = [c for c in host.graphql_calls() if c[0] == "graphql"]
        self.assertEqual(
            len(graphql_calls),
            len(ranges),
            "one size-bounded aliased query per children chunk",
        )
        self.assertEqual(src.rate_limit_remaining, 4321)
        self.assertEqual(src.rate_limit_reset_at, "2026-10-03T13:00:00Z")
        self.assertEqual(set(children), set(range(1, 51)))
        issue_children = children[1]
        self.assertEqual(issue_children["issue_comments"][0]["id"], 900_001)
        self.assertEqual(issue_children["issue_comments"][0]["user"]["login"], "alice")
        self.assertNotIn("pull", issue_children)
        pull_children = children[26]
        # the pull alias must surface PR issue comments AND the draft flag
        self.assertEqual(pull_children["issue_comments"][0]["id"], 900_026)
        self.assertIs(pull_children["pull"]["draft"], True)
        # a review whose comments page overflows flags the fallback
        self.assertIn("review_comments_incomplete", pull_children)
        self.assertEqual(pull_children["pull"]["changed_files"], 1)
        self.assertEqual(pull_children["pull"]["merge_commit_sha"], "abc123")
        self.assertEqual(pull_children["pull"]["base"], {"ref": "main"})
        review = pull_children["reviews"][0]
        self.assertEqual(review["state"], "APPROVED")
        review_comment = pull_children["review_comments"][0]
        self.assertEqual(review_comment["in_reply_to_id"], 900_026)
        graphql_file = pull_children["files"][0]
        self.assertEqual(graphql_file["filename"], "src/mod26.py")
        self.assertEqual(graphql_file["status"], "modified")
        self.assertEqual(graphql_file["changes"], 4)

    def test_pull_query_matches_the_real_graphql_schema(self) -> None:
        """Live-schema regression pin (issue #5 smoke): PullRequest has
        isDraft (not draft) and no top-level reviewComments connection -
        review comments ride under each review's comments connection."""
        from zaxbygraph.graphql import _PULL_FIELDS

        self.assertIn("isDraft", _PULL_FIELDS)
        self.assertNotIn("reviewComments", _PULL_FIELDS)

        # Build the actual query text for one PR alias and pin its shape.
        from zaxbygraph.graphql import _q

        alias_query = (
            "query { rateLimit { remaining resetAt } "
            f"repository(owner: {_q('acme')}, name: {_q('forgegate')}) {{ "
            f"p1: pullRequest(number: 1) {{{_PULL_FIELDS}}} }} }}"
        )
        self.assertIn("isDraft", alias_query)
        self.assertNotIn("reviewComments", alias_query)
        self.assertIn("reviews(first: 50)", alias_query)
        # PR issue comments must ride the same query (REST gets them from
        # /issues/{n}/comments; the pull alias must not drop them). TWO
        # comments connections must be requested: the PR's own issue
        # comments AND the per-review comments nested under reviews - a
        # single hit proves nothing because the nested one always matches.
        self.assertGreaterEqual(alias_query.count("comments(first: 100)"), 2)

    def test_overflowing_connection_is_flagged_for_rest_fallback(self) -> None:
        host = _FakeGraphQLHost()
        payload = _graphql_payloads_for_listing(1)[0]
        node = payload["data"]["repository"]["i1"]
        node["comments"]["pageInfo"]["hasNextPage"] = True
        host.write_graphql_responses([payload])
        with host:
            src = host.source()
            children = src.fetch_children(_listing_items(1))
        self.assertTrue(children[1]["issue_comments_incomplete"])
        self.assertNotIn("issue_comments_incomplete", children.get(2, {}))

    def test_check_deleted_reports_numbers_missing_from_both_nodes(self) -> None:
        host = _FakeGraphQLHost()
        repository = {
            "i1": {"number": 1},
            "p1": None,
            "i2": None,
            "p2": None,
        }
        host.write_graphql_responses([{"data": {"repository": repository}}])
        with host:
            src = host.source()
            gone = src.check_deleted([1, 2, 3])
        self.assertEqual(gone, {2: "deleted", 3: "deleted"})

    def test_rate_limited_error_enriched_when_budget_exhausted(self) -> None:
        host = _FakeGraphQLHost()
        host.write_graphql_responses(
            [{"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}]
        )
        with host:
            src = host.source()
            with self.assertRaises(GitHubError) as ctx:
                src.check_deleted([1])
        exc = ctx.exception
        self.assertEqual(getattr(exc, "rate_limit_remaining", None), 0)
        self.assertEqual(
            getattr(exc, "rate_limit_reset", None),
            datetime.fromtimestamp(1799043600, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
        )

    def test_error_with_budget_left_stays_unenriched(self) -> None:
        host = _FakeGraphQLHost()
        (host.cwd / "rate_limit_response.json").write_text(
            json.dumps({"resources": {"core": {"remaining": 4931, "reset": 1799043600}}}),
            encoding="utf-8",
        )
        host.write_graphql_responses(
            [{"errors": [{"type": "RATE_LIMITED", "message": "secondary limit"}]}]
        )
        with host:
            src = host.source()
            with self.assertRaises(GitHubError) as ctx:
                src.check_deleted([1])
        self.assertIsNone(getattr(ctx.exception, "rate_limit_remaining", None))

    def test_plain_403_fails_fast_without_enrichment(self) -> None:
        host = _FakeGraphQLHost()
        (host.cwd / "mode.txt").write_text("fail403", encoding="utf-8")
        with host:
            src = host.source()
            with self.assertRaises(GitHubError) as ctx:
                src.check_deleted([1])
        self.assertEqual(ctx.exception.status, 403)
        self.assertIsNone(getattr(ctx.exception, "rate_limit_remaining", None))


class SentQueryAndEdgeCaseTests(unittest.TestCase):
    """Pins from the PR-13 review: the query ACTUALLY SENT must carry the
    pinned schema shape (not just the constant), null sections must be
    omitted (so sync falls back to REST), NOT_FOUND-typed errors degrade to
    partial data, reviews>50 flags review comments incomplete, and a
    whole-chunk-null deletion probe refuses to mass-mark."""

    def test_sent_query_carries_the_pinned_shape(self) -> None:
        host = _FakeGraphQLHost()
        host.write_graphql_responses(_graphql_payloads_for_listing(1))
        with host:
            src = host.source()
            src.fetch_children(_listing_items(26))  # 26 is a PR in the fixture
            calls = host.graphql_calls()
        sent = [a for a in calls if a[0] == "graphql" for a in [next(
            frag[6:] for frag in a if frag.startswith("query="))]][0]
        self.assertIn("isDraft", sent)
        self.assertGreaterEqual(sent.count("comments(first: 100)"), 2)

    def test_null_section_is_omitted_not_empty(self) -> None:
        host = _FakeGraphQLHost()
        payload = _graphql_payloads_for_listing(1)[0]
        node = payload["data"]["repository"]["i1"]
        del node["comments"]  # permission mask / partial error shape
        host.write_graphql_responses([payload])
        with host:
            src = host.source()
            children = src.fetch_children(_listing_items(1))
        self.assertNotIn("issue_comments", children[1])

    def test_not_found_errors_degrade_to_partial_data(self) -> None:
        host = _FakeGraphQLHost()
        payload = _graphql_payloads_for_listing(1)[0]
        payload["errors"] = [
            {"type": "NOT_FOUND",
             "message": "Could not resolve to an issue with the number of 99."}
        ]
        host.write_graphql_responses([payload])
        with host:
            src = host.source()
            children = src.fetch_children(_listing_items(1))
        self.assertIn(1, children)  # partial data survived; nulls -> REST fallback

    def test_non_not_found_errors_still_raise(self) -> None:
        host = _FakeGraphQLHost()
        payload = _graphql_payloads_for_listing(1)[0]
        payload["errors"] = [{"type": "SOME_OTHER", "message": "boom"}]
        host.write_graphql_responses([payload])
        with host:
            src = host.source()
            with self.assertRaises(GitHubError):
                src.fetch_children(_listing_items(1))

    def test_mixed_not_found_and_rate_limited_raises_429(self) -> None:
        """PR-13 review pin: a payload mixing a per-alias NOT_FOUND with a
        RATE_LIMITED error must surface the rate-limit error (status 429) so
        sync's bounded sleep-retry sees it, instead of failing fast on the
        NOT_FOUND's None status."""
        host = _FakeGraphQLHost()
        payload = _graphql_payloads_for_listing(1)[0]
        payload["errors"] = [
            {"type": "NOT_FOUND",
             "message": "Could not resolve to an issue with the number of 1."},
            {"type": "RATE_LIMITED", "message": "API rate limit exceeded"},
        ]
        host.write_graphql_responses([payload])
        with host:
            src = host.source()
            with self.assertRaises(GitHubError) as ctx:
                src.fetch_children(_listing_items(1))
        self.assertEqual(ctx.exception.status, 429)

    def test_not_found_on_requested_alias_omits_it_sibling_survives(self) -> None:
        """The degrade path with the error on a REQUESTED alias: the nulled
        item is omitted (per-item REST fallback) while its sibling survives."""
        host = _FakeGraphQLHost()
        payloads = _graphql_payloads_for_listing(2)
        payloads[0]["data"]["repository"]["i1"] = None  # requested alias nulled
        payloads[0]["errors"] = [
            {"type": "NOT_FOUND",
             "message": "Could not resolve to an issue with the number of 1."}
        ]
        host.write_graphql_responses(payloads)
        with host:
            src = host.source()
            children = src.fetch_children(_listing_items(2))
        self.assertNotIn(1, children)
        self.assertIn(2, children)

    def test_reviews_over_first_page_flags_review_comments_incomplete(self) -> None:
        host = _FakeGraphQLHost()
        payloads = _graphql_payloads_for_listing(26)
        node = next(
            p["data"]["repository"]["p26"]
            for p in payloads
            if "p26" in p["data"]["repository"]
        )
        node["reviews"]["pageInfo"]["hasNextPage"] = True
        host.write_graphql_responses(payloads)
        with host:
            src = host.source()
            children = src.fetch_children(_listing_items(26))
        self.assertIn("reviews_incomplete", children[26])
        self.assertIn("review_comments_incomplete", children[26])

    def test_totalcount_overflow_flags_incomplete_without_hasnextpage(self) -> None:
        host = _FakeGraphQLHost()
        payload = _graphql_payloads_for_listing(1)[0]
        node = payload["data"]["repository"]["i1"]
        node["comments"]["totalCount"] = 5  # hasNextPage stays False
        host.write_graphql_responses([payload])
        with host:
            src = host.source()
            children = src.fetch_children(_listing_items(1))
        self.assertIn("issue_comments_incomplete", children[1])

    def test_message_based_rate_limit_detection(self) -> None:
        host = _FakeGraphQLHost()
        payload = {"errors": [{"message": "you have exceeded the rate limit"}]}
        host.write_graphql_responses([payload])
        with host:
            src = host.source()
            with self.assertRaises(GitHubError) as ctx:
                src.check_deleted([1])
        self.assertEqual(ctx.exception.status, 429)

    def test_all_null_chunk_refuses_mass_marking(self) -> None:
        host = _FakeGraphQLHost()
        payload = {"data": {"repository": {"i1": None, "p1": None}}}
        host.write_graphql_responses([payload])
        with host:
            src = host.source()
            with self.assertRaises(GitHubError):
                src.check_deleted([1])


class NonzeroExitClassificationTests(unittest.TestCase):
    """Issue #82: real `gh api graphql` exits NON-ZERO for every errored
    response (errors body on stdout, a one-line `gh:` diagnostic on stderr),
    so the classification the zero-exit path applies must also hold on the
    non-zero path - same soft NOT_FOUND degrade, same path-scoped section
    drop, same rate-limit surfacing, same fail-closed everything-else."""

    def test_not_found_on_nonzero_exit(self) -> None:
        """AC1: a NOT_FOUND on a requested alias served over a NON-ZERO exit
        omits the nulled item (per-item REST fallback) while its sibling
        survives, and records no section drop for it."""
        host = _FakeGraphQLHost()
        payloads = _graphql_payloads_for_listing(2)
        payloads[0]["data"]["repository"]["i1"] = None  # requested alias nulled
        payloads[0]["errors"] = [
            {"type": "NOT_FOUND",
             "message": "Could not resolve to an issue with the number of 1."}
        ]
        host.write_graphql_responses(payloads)
        (host.cwd / "mode.txt").write_text("nonzero_errors", encoding="utf-8")
        with host:
            src = host.source()
            children = src.fetch_children(_listing_items(2))
        self.assertNotIn(1, children)
        self.assertIn(2, children)
        self.assertNotIn(
            1, src.last_fetch_drops, "a NOT_FOUND is a soft omit, not a drop"
        )

    def test_section_error_on_nonzero_exit(self) -> None:
        """AC2: a FORBIDDEN scoped to [repository, i1, comments] on a
        NON-ZERO exit drops only that section - the item survives with no
        comments-derived key and the drop lands in last_fetch_drops[1]."""
        host = _FakeGraphQLHost()
        payloads = _graphql_payloads_for_listing(2)
        payloads[0]["data"]["repository"]["i1"] = {
            "databaseId": 10_001, "comments": None
        }
        payloads[0]["errors"] = [
            {"type": "FORBIDDEN",
             "message": "mocked per-field FORBIDDEN on i1 comments",
             "path": ["repository", "i1", "comments"]}
        ]
        host.write_graphql_responses(payloads)
        (host.cwd / "mode.txt").write_text("nonzero_errors", encoding="utf-8")
        with host:
            src = host.source()
            children = src.fetch_children(_listing_items(2))
        self.assertEqual(list(children), [1, 2])
        self.assertFalse(
            any(k.startswith("issue_comments") for k in children[1]),
            "the errored section must stay absent so REST answers it",
        )
        self.assertEqual(children[2]["issue_comments"][0]["id"], 900_002)
        drops = src.last_fetch_drops.get(1, [])
        self.assertTrue(any(e[0] == "comments" for e in drops))

    def test_plain_error_on_nonzero_exit_stays_fatal(self) -> None:
        """AC3: an unscoped error on a NON-ZERO exit keeps the exact
        GitHubError class (not the transport subclass), the stderr-derived
        message, a None status, and is NOT a degradable (whole-source REST)
        failure."""
        host = _FakeGraphQLHost()
        payload = _graphql_payloads_for_listing(1)[0]
        payload["errors"] = [{"type": "SOME_OTHER", "message": "boom"}]
        host.write_graphql_responses([payload])
        (host.cwd / "mode.txt").write_text("nonzero_errors", encoding="utf-8")
        with host:
            src = host.source()
            with self.assertRaises(GitHubError) as ctx:
                src.fetch_children(_listing_items(1))
        exc = ctx.exception
        self.assertNotIsInstance(exc, GitHubTransportError)
        self.assertIsNone(exc.status)
        self.assertFalse(_degradable_error(exc))
        self.assertEqual(str(exc), "gh: boom")

    def test_mixed_not_found_and_rate_limited_on_nonzero_exit(self) -> None:
        """A mixed payload on a NON-ZERO exit whose stderr carries only the
        NOT_FOUND first-error line must still surface status 429 (the
        classification, not the stderr wording) and engage the rate-budget
        enrichment: the fake's rate_limit endpoint reports remaining 0."""
        host = _FakeGraphQLHost()
        payload = _graphql_payloads_for_listing(1)[0]
        payload["errors"] = [
            {"type": "NOT_FOUND",
             "message": "Could not resolve to an issue with the number of 1."},
            {"type": "RATE_LIMITED", "message": "API rate limit exceeded"},
        ]
        host.write_graphql_responses([payload])
        (host.cwd / "mode.txt").write_text("nonzero_errors", encoding="utf-8")
        with host:
            src = host.source()
            with self.assertRaises(GitHubError) as ctx:
                src.fetch_children(_listing_items(1))
        exc = ctx.exception
        self.assertEqual(exc.status, 429)
        self.assertEqual(getattr(exc, "rate_limit_remaining", None), 0)
        self.assertTrue(getattr(exc, "rate_limit_reset", None))

    def test_null_data_rate_limited_on_nonzero_exit(self) -> None:
        """A data:null body with a hard RATE_LIMITED error on a NON-ZERO exit
        raises with status 429 and the budget enrichment - the stdout-derived
        classification, not a stderr-only status. The FIRST error (whose
        message becomes the fake's stderr line) names NO rate limit, so a
        mutant that gates before classification and derives status from
        stderr alone answers None here and is killed (PR review r1)."""
        host = _FakeGraphQLHost()
        host.write_graphql_responses(
            [
                {
                    "data": None,
                    "errors": [
                        {"type": "SOME_OTHER", "message": "boom"},
                        {"type": "RATE_LIMITED",
                         "message": "API rate limit exceeded"},
                    ],
                }
            ]
        )
        (host.cwd / "mode.txt").write_text("nonzero_errors", encoding="utf-8")
        with host:
            src = host.source()
            with self.assertRaises(GitHubError) as ctx:
                src.fetch_children(_listing_items(1))
        exc = ctx.exception
        self.assertEqual(str(exc), "gh: boom")
        self.assertEqual(exc.status, 429)
        self.assertEqual(getattr(exc, "rate_limit_remaining", None), 0)
        self.assertTrue(getattr(exc, "rate_limit_reset", None))

    def test_nonzero_fail_closed_matrix(self) -> None:
        """The fail-closed matrix for the non-zero path: unparseable stdout,
        non-dict JSON, a body with neither errors nor data, soft errors with
        null data (NOT soft success), a section error naming an UNKNOWN
        alias, a NON-LIST errors field, and an EMPTY errors list are all
        fatal with the stderr-derived message and a None status - the
        non-zero path never treats an unclassified body as success
        (PR review r1). The EMPTY-STDERR stdout-fallback case is driven by
        the fake's stderr override file (a data:dict body with a hard error
        whose stderr is empty answers with the stdout-fallback message)."""
        soft_not_found = json.dumps(
            {
                "data": None,
                "errors": [
                    {"type": "NOT_FOUND",
                     "message": "Could not resolve to an issue with the"
                                " number of 1."}
                ],
            }
        )
        unknown_alias = _graphql_payloads_for_listing(1)[0]
        unknown_alias["errors"] = [
            {"type": "FORBIDDEN",
             "message": "mocked per-field denial on iX comments",
             "path": ["repository", "iX", "comments"]}
        ]
        cases = [
            # (stdout body served by the fake, expected stderr-derived text)
            ("not json at all", "gh: boom"),
            ("42", "gh: boom"),
            (json.dumps({"foo": "bar"}), "gh: boom"),
            (soft_not_found,
             "gh: Could not resolve to an issue with the number of 1."),
            (json.dumps(unknown_alias),
             "gh: mocked per-field denial on iX comments"),
            # A NON-LIST errors field next to dict data: no classifiable
            # error -> unclassified non-zero failure -> fatal (PR review r1).
            (json.dumps({"data": {}, "errors": "x"}), "gh: boom"),
            # An EMPTY errors list next to dict data: same unclassified
            # failure -> fatal (PR review r1).
            (json.dumps({"data": {}, "errors": []}), "gh: boom"),
            # A NONEMPTY list of MALFORMED entries next to dict data: the
            # classifier skips every entry, so nothing is classifiable ->
            # fatal (PR review r2).
            (json.dumps({"data": {}, "errors": ["x"]}), "gh: boom"),
            # A MIXED list (a classifiable soft error next to a malformed
            # entry): the malformed entry must not turn a failed subprocess
            # into success -> fatal (PR review r2). The stderr line carries
            # the FIRST error's message.
            (json.dumps({"data": {}, "errors": [
                {"type": "NOT_FOUND",
                 "message": "Could not resolve to an issue with the"
                            " number of 1."},
                "x",
            ]}),
             "gh: Could not resolve to an issue with the number of 1."),
        ]
        host = _FakeGraphQLHost()
        (host.cwd / "mode.txt").write_text("nonzero_errors", encoding="utf-8")
        with host:
            src = host.source()
            for i, (body, expected_message) in enumerate(cases, start=1):
                with self.subTest(case_index=i):
                    (host.cwd / f"graphql_response_{i}.json").write_text(
                        body, encoding="utf-8"
                    )
                    with self.assertRaises(GitHubError) as ctx:
                        src.fetch_children(_listing_items(1))
                    self.assertIsNone(ctx.exception.status)
                    self.assertEqual(str(ctx.exception), expected_message)
            # Empty stderr (the fake's nonzero_stderr.txt override, empty
            # file -> NO stderr line): err falls back to the stdout body, so
            # the fatal GitHubError carries the stdout-fallback message
            # (PR review r1). Same with-host block: the fake's temp dir is
            # cleaned on context exit, so the host cannot be re-entered.
            hard_body = json.dumps(
                {
                    "data": {"repository": {}},
                    "errors": [{"type": "SOME_OTHER", "message": "boom"}],
                }
            )
            src2 = host.source()
            # Nine loop cases preceded this one, so the fake's call counter
            # is at 9 and the next served response file is _10.
            (host.cwd / "graphql_response_10.json").write_text(
                hard_body, encoding="utf-8"
            )
            (host.cwd / "nonzero_stderr.txt").write_text("", encoding="utf-8")
            with self.assertRaises(GitHubError) as ctx2:
                src2.fetch_children(_listing_items(1))
            self.assertIsNone(ctx2.exception.status)
            self.assertEqual(str(ctx2.exception), hard_body)

    def test_deeply_nested_body_nonzero_exit_fails_closed(self) -> None:
        """A pathologically nested stdout body raises RecursionError in
        json.loads, which is NOT a ValueError; _errors_payload must catch it
        so the non-zero exit fails closed through the classification
        (GitHubError with the stderr-derived message), not as an escaping
        RecursionError (PR #83 review F-B1)."""
        host = _FakeGraphQLHost()
        nested = "[" * 1_000_000 + "]" * 1_000_000
        # Precondition: the input must actually trigger the decoder's
        # RecursionError on THIS interpreter (3.14's reworked C-stack
        # recursion needs ~20000+ nesting; 1e6 covers every supported
        # version), or the assertions below pass vacuously (PR #83 critic).
        with self.assertRaises(RecursionError):
            json.loads(nested)
        (host.cwd / "graphql_response_1.json").write_text(nested, encoding="utf-8")
        (host.cwd / "nonzero_stderr.txt").write_text(
            "gh: deep nesting", encoding="utf-8"
        )
        (host.cwd / "mode.txt").write_text("nonzero_errors", encoding="utf-8")
        with host:
            src = host.source()
            with self.assertRaises(GitHubError) as ctx:
                src.fetch_children(_listing_items(1))
        self.assertIsNone(ctx.exception.status)
        self.assertEqual(str(ctx.exception), "gh: deep nesting")

    def test_deeply_nested_body_zero_exit_fails_closed(self) -> None:
        """The zero-exit parse site catches RecursionError the same way
        (PR #83 review F-B1: both sites together, or the paths diverge)."""
        host = _FakeGraphQLHost()
        nested = "[" * 1_000_000 + "]" * 1_000_000
        with self.assertRaises(RecursionError):
            json.loads(nested)  # interpreter precondition, see the sibling test
        (host.cwd / "graphql_response_1.json").write_text(nested, encoding="utf-8")
        with host:
            src = host.source()
            with self.assertRaises(GitHubError) as ctx:
                src.fetch_children(_listing_items(1))
        self.assertIsNone(ctx.exception.status)
        self.assertTrue(str(ctx.exception).startswith("unexpected graphql payload"))

    def test_nonzero_exit_reuses_shared_classification(self) -> None:
        """The shared-classification property: the SAME payload driven
        through a zero exit (mode ok) and a non-zero exit (mode
        nonzero_errors) yields IDENTICAL children maps and IDENTICAL
        last_fetch_drops - one classifier, two transports."""
        host = _FakeGraphQLHost()
        payload = _graphql_payloads_for_listing(2)[0]
        payload["data"]["repository"]["i1"] = None  # NOT_FOUND soft omit
        payload["data"]["repository"]["i2"]["comments"] = None  # section drop
        payload["errors"] = [
            {"type": "NOT_FOUND",
             "message": "Could not resolve to an issue with the number of 1."},
            {"type": "FORBIDDEN",
             "message": "mocked per-field FORBIDDEN on i2 comments",
             "path": ["repository", "i2", "comments"]},
        ]
        # One response file per transport run; the counter advances per call.
        (host.cwd / "graphql_response_1.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
        (host.cwd / "graphql_response_2.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
        (host.cwd / "mode.txt").write_text("ok", encoding="utf-8")
        with host:
            src = host.source()
            children_zero = src.fetch_children(_listing_items(2))
            drops_zero = {n: list(v) for n, v in src.last_fetch_drops.items()}
            (host.cwd / "mode.txt").write_text(
                "nonzero_errors", encoding="utf-8"
            )
            children_nonzero = src.fetch_children(_listing_items(2))
            drops_nonzero = {
                n: list(v) for n, v in src.last_fetch_drops.items()
            }
        # Both runs classified (not just both succeeded): the omit and the
        # drop are visible, so the identity assertions below discriminate.
        self.assertNotIn(1, children_zero)
        self.assertIn(2, drops_zero)
        self.assertEqual(children_zero, children_nonzero)
        self.assertEqual(drops_zero, drops_nonzero)


class IncludePatchesForcesRestTests(TempDBTest):
    """--include-patches must come from REST pulls/{n}/files even when the
    bulk payload carried the files (GraphQL has no patch field)."""

    def test_include_patches_fetches_files_over_rest(self) -> None:
        self.src = BulkNestedSource()
        add_bulk_prs(self.src, 5)
        result = self.sync(include_patches=True)
        self.assertEqual(result["ingested"], 5)
        self.assertEqual(self.src.files_fallback_numbers, [1, 2, 3, 4, 5])
        stored = self.count(
            "SELECT COUNT(*) FROM pr_files WHERE patch IS NOT NULL"
        )
        self.assertEqual(stored, 10)
        self.assertEqual(
            self.count("SELECT COUNT(*) FROM pr_files"),
            10,
        )

    def test_without_patches_no_files_fallback(self) -> None:
        self.src = BulkNestedSource()
        add_bulk_prs(self.src, 5)
        self.sync()
        self.assertEqual(self.src.files_fallback_numbers, [])


class StrictNumberAliasingTests(unittest.TestCase):
    """Review finding G1 (GraphQL seam): a boolean or float `number` must
    NOT be aliased as an item number. `int(True)` used to alias item 1 and
    `int(2.7)` item 2 — both through the kinds map and the chunk builder —
    so a malformed listing row could be classified as a different item."""

    def test_bool_and_float_numbers_are_not_aliased(self) -> None:
        host = _FakeGraphQLHost()
        host.write_graphql_responses([_graphql_payload_for([3])])
        with host:
            src = host.source()
            children = src.fetch_children([
                {"id": 1, "number": True, "title": "bool"},
                {"id": 2, "number": 2.7, "title": "float"},
                {
                    "id": 10_003, "number": 3, "title": "ok",
                    "state": "open", "user": {"login": "alice"},
                    "labels": [], "comments": 0,
                    "updated_at": "2026-01-01T00:00:03Z",
                    "html_url": f"https://github.com/{REPO}/issues/3",
                    "url": f"https://api.github.com/repos/{REPO}/issues/3",
                },
            ])
            calls = host.graphql_calls()
        self.assertEqual(set(children), {3})
        query = " ".join(str(part) for call in calls for part in call)
        self.assertNotIn("i1:", query)
        self.assertNotIn("i2:", query)
        self.assertIn("i3:", query)


class MalformedTimelinePreservationTests(TempDBTest):
    def test_missing_typename_cannot_authorize_replacing_reopen_history(self) -> None:
        """A carried dict with no discriminator is not a complete timeline page.

        Mapping it to an "unknown" event and claiming completeness would
        replace a previously stored reopen event with an empty event set.
        """
        number = 1
        listing = issue(number, updated_at="2026-01-01T00:00:00Z")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            ingest_item(
                self.conn, REPO, listing, pull_raw=None, issue_comments=[],
                review_comments=[], reviews=[], files=[], include_patches=False,
                timeline=[{"type": "reopened", "created_at": "2026-01-01T00:00:00Z"}],
                children_complete={"timeline": True},
            )
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

        raw = {
            "nodes": [{"createdAt": "2026-01-02T00:00:00Z"}],
            "pageInfo": {"hasNextPage": False},
            "totalCount": 1,
        }
        faithful = _page_rendered_faithfully(raw, initial=True, kind="issue")
        normalized = _timeline_event(raw["nodes"][0])
        self.assertFalse(
            faithful,
            "a timeline node without __typename must make the carried page incomplete",
        )
        self.assertEqual(normalized["type"], "unknown")

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            ingest_item(
                self.conn, REPO, listing, pull_raw=None, issue_comments=[],
                review_comments=[], reviews=[], files=[], include_patches=False,
                timeline=[normalized], children_complete={"timeline": faithful},
            )
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise
        self.assertEqual(
            self.count(
                "SELECT COUNT(*) FROM item_events WHERE repo = ? AND number = ? AND type = 'reopened'",
                (REPO, number),
            ),
            1,
            "malformed timeline evidence must not retract a retained reopen event",
        )

    def test_unrecognized_timeline_type_is_incomplete_on_both_page_paths(self) -> None:
        for initial in (True, False):
            with self.subTest(initial=initial):
                page = {
                    "nodes": [{"__typename": "UnexpectedEvent"}],
                    "pageInfo": {"hasNextPage": False},
                    "totalCount": 1,
                }
                self.assertFalse(_page_rendered_faithfully(page, initial=initial))
                page["nodes"] = [{"__typename": "ReopenedEvent", "createdAt": "2026-01-01T00:00:00Z"}]
                self.assertTrue(_page_rendered_faithfully(page, initial=initial))


if __name__ == "__main__":
    unittest.main()
