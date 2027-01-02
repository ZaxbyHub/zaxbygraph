"""Regression coverage for newest-first live review capture."""

import json
import os
import subprocess
import unittest
from unittest.mock import patch

from fixtures import REPO
from zaxbygraph import derive


PR = 206
HEAD = "a" * 40


def _review(number):
    return {
        "id": number,
        "state": "COMMENTED",
        "body": f"review {number}",
        "submitted_at": f"2026-12-{number:02d}T00:00:00Z",
    }


class ReviewTail(unittest.TestCase):
    def _read(
        self, all_reviews, *, has_previous, bad_page_info=False,
        bad_body=None, graphql_errors=False,
    ):
        calls = []

        def response(argv, **kwargs):
            calls.append(list(argv))
            endpoint = argv[2]
            if endpoint == f"repos/{REPO}":
                payload = {}
            elif endpoint == f"repos/{REPO}/pulls/{PR}":
                payload = {"head": {"sha": HEAD}}
            elif endpoint == f"repos/{REPO}/commits/{HEAD}/status":
                payload = {"state": "pending", "statuses": [], "total_count": 0}
            elif endpoint.startswith(f"repos/{REPO}/commits/{HEAD}/check-runs"):
                payload = {"total_count": 0, "check_runs": []}
            elif endpoint == "graphql":
                query = next(arg for arg in argv if arg.startswith("query="))
                self.assertIn("reviews(last: 30)", query)
                if graphql_errors:
                    payload = {"errors": [{"message": "fixture error"}]}
                else:
                    nodes = [dict(review) for review in all_reviews[-30:]]
                    if bad_body == "missing":
                        nodes[0].pop("body", None)
                    elif bad_body == "null":
                        nodes[0]["body"] = None
                    elif bad_body == "wrong_type":
                        nodes[0]["body"] = 7
                    page_info = None if bad_page_info else {
                        "hasPreviousPage": has_previous,
                    }
                    payload = {
                        "data": {
                            "repository": {
                                "pullRequest": {
                                    "reviews": {
                                        "nodes": nodes,
                                        "pageInfo": page_info,
                                    }
                                }
                            }
                        }
                    }
            elif endpoint.startswith(f"repos/{REPO}/pulls/{PR}/reviews"):
                # The old implementation reaches this path and reads page 1.
                payload = all_reviews[:31]
            else:
                raise AssertionError(f"unexpected gh api endpoint: {endpoint}")

            data = json.dumps(payload).encode("utf-8")
            offset = 0
            while offset < len(data):
                offset += os.write(kwargs["stdout"], data[offset:])
            return subprocess.CompletedProcess(argv, 0)

        with patch("subprocess.run", side_effect=response):
            live, error = derive._brief_live(REPO, [PR], "offline-gh")
        return live, error, calls

    def test_reads_newest_30_and_marks_omissions(self):
        # The provider returns a chronological 45-review list's final 30.
        reviews = [_review(number) for number in range(1, 46)]
        live, error, calls = self._read(reviews, has_previous=True)
        self.assertIsNone(error)
        pr = live["prs"][0]
        self.assertEqual(
            [review["body"]["untrusted_text"] for review in pr["live_review"]],
            [f"review {number}" for number in range(16, 46)],
        )
        self.assertIs(pr["reviews_truncated"], True)
        graphql = [argv for argv in calls if argv[2] == "graphql"]
        self.assertEqual(len(graphql), 1)

    def test_exactly_30_reviews_do_not_mark_omissions(self):
        reviews = [_review(number) for number in range(1, 31)]
        live, error, calls = self._read(reviews, has_previous=False)
        self.assertIsNone(error)
        pr = live["prs"][0]
        self.assertEqual(len(pr["live_review"]), 30)
        self.assertNotIn("reviews_truncated", pr)
        self.assertEqual(sum(argv[2] == "graphql" for argv in calls), 1)

    def test_missing_page_info_is_not_treated_as_complete(self):
        reviews = [_review(number) for number in range(1, 4)]
        live, error, _ = self._read(
            reviews, has_previous=False, bad_page_info=True,
        )
        self.assertIsNone(live)
        self.assertIn("reviews", error)


    def test_graphql_errors_are_not_treated_as_complete(self):
        reviews = [_review(1)]
        live, error, _ = self._read(
            reviews, has_previous=False, graphql_errors=True,
        )
        self.assertIsNone(live)
        self.assertIsNotNone(error)
        self.assertIn("reviews", error)

    def test_graphql_review_bodies_must_be_strings(self):
        reviews = [_review(1)]
        for bad_body in ("missing", "null", "wrong_type"):
            with self.subTest(bad_body=bad_body):
                live, error, _ = self._read(
                    reviews, has_previous=False, bad_body=bad_body,
                )
                self.assertIsNone(live)
                self.assertIsNotNone(error)
                self.assertIn("reviews", error)



if __name__ == "__main__":
    unittest.main()
