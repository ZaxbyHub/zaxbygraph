"""Offline brief live regressions for check runs and paginated reviews."""
from contextlib import closing
from copy import deepcopy
import json
import sqlite3
import subprocess
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from fixtures import REPO, FakeGitHubSource, issue, pull, review
from zaxbygraph.db import init_schema
from zaxbygraph.derive import brief
from zaxbygraph.sync import sync_repo

ITEM, PR, SHA = 961, 962, "deadbeef" * 5


class BriefSource(FakeGitHubSource):
    def __init__(self):
        super().__init__()
        self.links = {}

    def fetch_children(self, items):
        out = {}
        for raw in items:
            n = int(raw["number"])
            child = {
                "issue_comments": deepcopy(self.issue_comments.get(n, [])),
                "review_comments": deepcopy(self.review_comments.get(n, [])),
                "reviews": deepcopy(self.reviews.get(n, [])),
                "files": deepcopy(self.files.get(n, [])),
            }
            if n in self.pulls:
                child["pull"] = deepcopy(self.pulls[n])
            if n in self.links:
                child["links"] = deepcopy(self.links[n])
            out[n] = child
        return out


class Rest:
    """Offline in-memory fake for the REST paths used by brief live mode."""

    def __init__(self, runs=None, status="pending", reviews=None, *, head=SHA):
        self.runs, self.status = list(runs or []), status
        self.head = head
        self.reviews = list(reviews or [])

    @staticmethod
    def page(rows, query):
        page = int(query.get("page", ["1"])[0])
        size = int(query.get("per_page", ["30"])[0])
        start = (page - 1) * size
        return rows[start:start + size]

    def __call__(self, argv, *args, **kwargs):
        if not isinstance(argv, (list, tuple)) or len(argv) < 3 or argv[1] != "api":
            raise AssertionError(f"unexpected offline gh argv: {argv!r}")
        split = urlsplit(argv[2])
        route, query = split.path, parse_qs(split.query)
        if route == f"repos/{REPO}":
            data = {}
        elif route == f"repos/{REPO}/pulls/{PR}":
            data = {"head": {"sha": self.head}}
        elif route == f"repos/{REPO}/commits/{SHA}/status":
            data = {"state": self.status, "statuses": [], "total_count": 0}
        elif route == f"repos/{REPO}/commits/{SHA}/check-runs":
            data = {"total_count": len(self.runs), "check_runs": self.page(self.runs, query)}
        elif route == "graphql":
            owner, name = REPO.split("/", 1)
            api_args = list(argv[3:])
            if (
                len(api_args) != 8
                or api_args[0] != "-f"
                or not api_args[1].startswith("query=")
                or "reviews(last: 30)" not in api_args[1]
                or "repository(owner: $owner, name: $name)" not in api_args[1]
                or "pullRequest(number: $number)" not in api_args[1]
                or api_args[2:6] != [
                    "-f", f"owner={owner}", "-f", f"name={name}",
                ]
                or api_args[6:] != ["-F", f"number={PR}"]
            ):
                raise AssertionError(
                    f"unexpected offline gh GraphQL args: {api_args!r}"
                )
            data = {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviews": {
                                "nodes": self.reviews[-30:],
                                "pageInfo": {
                                    "hasPreviousPage": len(self.reviews) > 30
                                },
                            }
                        }
                    }
                }
            }
        elif route == f"repos/{REPO}/pulls/{PR}/reviews":
            data = self.page(self.reviews, query)
        else:
            raise AssertionError(f"unexpected offline REST path: {argv[2]!r}")
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps(data).encode("utf-8"), stderr=b""
        )


def live_packet(runs=None, status="pending", reviews=None, *, head=SHA):
    source = BriefSource()
    source.add_issue(issue(ITEM, title="Live check coverage"))
    source.add_pr(issue(PR, title="Open linked PR", kind="pr"), pull(PR, merged=False))
    source.links[ITEM] = {
        "blocked_by": [], "parent": None, "duplicate_of": None,
        "open_prs": [{"number": PR, "repo": REPO}],
    }
    rest = Rest(runs, status, reviews, head=head)
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        init_schema(conn)
        sync_repo(conn, source, REPO)
        with patch("subprocess.run", side_effect=rest):
            packet = brief(conn, REPO, ITEM, budget_tokens=4000, live=True, gh_path="offline-gh")
    return packet


def live_pr(packet):
    live = packet.get("live")
    assert isinstance(live, dict), f"live brief did not return a live block: {packet!r}"
    prs = live.get("prs")
    assert isinstance(prs, list) and prs, f"live brief omitted the linked PR: {live!r}"
    return prs[0]


def live_ci(packet):
    ci = live_pr(packet).get("live_ci")
    assert isinstance(ci, dict), f"live brief omitted the head CI object: {ci!r}"
    assert set(ci) == {"sha", "state", "contexts"}, f"unexpected live_ci keys: {ci!r}"
    return ci


def plain(value):
    if isinstance(value, dict) and set(value) == {"untrusted_text"}:
        return value["untrusted_text"]
    return value


def check(n, result):
    return {"id": n, "name": f"check-{n}", "status": "completed", "conclusion": result}


def bodies(packet):
    out = []
    for entry in live_pr(packet).get("live_review", []):
        if isinstance(entry, dict):
            body = plain(entry.get("body"))
            if isinstance(body, str):
                out.append(body)
    return out


def omission_fields(value):
    found = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "live_ci":
                continue
            if any(word in str(key).lower() for word in ("omitted", "truncated", "incomplete")):
                found.append(child)
            found.extend(omission_fields(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(omission_fields(child))
    return found


def positive_notice(packet):
    return any(
        value is True or (
            isinstance(value, (int, float)) and not isinstance(value, bool) and value != 0
        )
        for value in omission_fields(live_pr(packet))
    )


def test_failed_check_run():
    packet = live_packet(runs=[check(1, "failure")])
    assert plain(live_ci(packet).get("state")) == "failure", (
        "a failed check run is reported as {'untrusted_text': 'pending'} (one)"
    )


def test_failed_check_after_successful_check():
    packet = live_packet(runs=[check(1, "success"), check(2, "failure")])
    assert plain(live_ci(packet).get("state")) == "failure", (
        "a failed check run after a successful run must keep CI failing"
    )


def test_failed_check_on_later_page():
    runs = [check(n, "success") for n in range(1, 102)] + [check(102, "failure")]
    packet = live_packet(runs=runs)
    assert plain(live_ci(packet).get("state")) == "failure", (
        "a failed check run on a later page must keep CI failing"
    )


def test_failed_commit_status_dominates_successful_check_runs():
    packet = live_packet(runs=[check(1, "success")], status="failure")
    assert plain(live_ci(packet).get("state")) == "failure", (
        "a failed commit status must remain failing when check runs succeed"
    )


def test_successful_check_runs_clear_pending_commit_status():
    packet = live_packet(runs=[check(1, "success")], status="pending")
    assert plain(live_ci(packet).get("state")) == "success", (
        "successful check runs must not inherit a pending empty commit status"
    )


def test_live_ci_keeps_current_packet_keys():
    assert set(live_ci(live_packet(runs=[check(1, "success")]))) == {
        "sha", "state", "contexts",
    }


def test_non_commit_head_omits_ci_without_losing_reviews():
    packet = live_packet(head="not-a-commit", reviews=[review(1, "APPROVED", author="bob")])
    observed = live_pr(packet)
    assert observed["live_ci"] is None
    assert len(observed["live_review"]) == 1


def test_newest_review():
    reviews = [review(n, "COMMENTED", body=f"review {n}") for n in range(1, 32)]
    packet = live_packet(reviews=reviews)
    assert "review 31" in bodies(packet) or live_pr(packet).get("reviews_truncated") is True, (
        "newest review of 31 absent and no truncation notice"
    )


def test_reviews_at_page_limit_have_no_omission_field():
    reviews = [review(n, "COMMENTED", body=f"review {n}") for n in range(1, 31)]
    packet = live_packet(reviews=reviews)
    assert len(bodies(packet)) == 30
    assert not omission_fields(live_pr(packet)), "30 reviews must not set an omission field"


def load_tests(loader, standard_tests, pattern):
    """Expose top-level pytest checks to stdlib unittest discovery."""
    del loader, pattern
    suite = unittest.TestSuite(standard_tests)
    for name in sorted(globals()):
        fn = globals()[name]
        if name.startswith("test_") and callable(fn):
            suite.addTest(unittest.FunctionTestCase(fn, description=name))
    return suite
