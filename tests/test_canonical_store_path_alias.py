"""Canonical store identity survives equivalent explicit database paths."""
from pathlib import Path
import json
import unittest
from unittest.mock import patch

from test_claim_cmd import _run_cli, FakeGh
from test_host_mismatch_guards import canonical_store, noncanonical_host_looking_store, HOST, SLUG
from zaxbygraph import cli, claims
from zaxbygraph.paths import RepoError
from zaxbygraph.resolve import require_live_store_host


def alternate(path):
    return path.parent / ".." / path.parent.name / path.name


class CanonicalStorePathTests(unittest.TestCase):
    def test_parent_components_do_not_hide_either_pinned_host(self):
        for pinned, selected in [("github.com", HOST), (HOST, "github.com")]:
            with self.subTest(pinned=pinned), canonical_store(pinned) as (_root, db):
                alias = alternate(db)
                self.assertEqual(alias.resolve(), db.resolve())
                with self.assertRaisesRegex(RepoError, "live host mismatch"):
                    require_live_store_host(alias, SLUG, selected)

    def test_cli_refuses_alias_before_live_transport(self):
        with canonical_store("github.com") as (_root, db):
            fake = FakeGh(SLUG)
            with patch.object(cli, "remote_info", return_value=(HOST, SLUG)), \
                 patch.object(claims, "run_gh", fake):
                code, out, err = _run_cli(
                    ["pr-guard", "5", "--db", str(alternate(db)), "--format", "json"])
            self.assertEqual(code, 2, (out, err))
            self.assertEqual(json.loads(out)["error"]["code"], "bad_request")
            self.assertEqual(fake.calls, [])

    def test_matching_alias_and_noncanonical_paths_remain_allowed(self):
        with canonical_store(HOST) as (_root, db):
            require_live_store_host(alternate(db), SLUG, HOST)
        with noncanonical_host_looking_store() as (_root, db):
            require_live_store_host(alternate(db), SLUG, "github.com")
