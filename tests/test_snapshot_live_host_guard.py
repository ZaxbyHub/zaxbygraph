"""Snapshot sampling follows the approved canonical live-host refusal."""
import json
import unittest
from unittest.mock import patch
from test_claim_cmd import _run_cli
from test_host_mismatch_guards import HOST, SLUG, canonical_store, noncanonical_host_looking_store
from zaxbygraph import cli

class SnapshotLiveHostGuardTests(unittest.TestCase):
    def run_pull(self, path, *, verify, explicit_repo=True):
        args = ["snapshot", "pull", "offline-snapshot-fixture", "--db", str(path), "--verify-sample", str(verify), "--format", "json"]
        if explicit_repo:
            args += ["--repo", SLUG]
        return _run_cli(args)

    def test_mismatched_sampling_refuses_before_snapshot_transport(self):
        for stored_host, explicit_repo in ((HOST, True), ("github.com", False)):
            with self.subTest(stored_host=stored_host), canonical_store(stored_host) as (_root, path):
                with patch.object(cli, "remote_info", return_value=(HOST, SLUG)), patch.object(
                    cli, "snapshot_pull", return_value={"fixture": True}
                ) as pull:
                    code, out, err = self.run_pull(path, verify=1, explicit_repo=explicit_repo)
                self.assertEqual(code, 2, (out, err))
                self.assertEqual(json.loads(out)["error"]["code"], "bad_request")
                pull.assert_not_called()

    def test_no_live_sampling_preserves_existing_pull_behavior(self):
        with canonical_store(HOST) as (_root, path):
            with patch.object(cli, "snapshot_pull", return_value={"fixture": True}) as pull:
                code, out, err = self.run_pull(path, verify=0)
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(pull.call_args.kwargs["verify_sample"], 0)

    def test_matching_sampling_keeps_selected_enterprise_host(self):
        with canonical_store(HOST) as (_root, path):
            with patch.object(cli, "remote_info", return_value=(HOST, SLUG)), patch.object(
                cli, "snapshot_pull", return_value={"fixture": True}
            ) as pull:
                code, out, err = self.run_pull(path, verify=1, explicit_repo=False)
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(pull.call_args.kwargs["expected_host"], HOST)

    def test_noncanonical_path_does_not_infer_a_host(self):
        with noncanonical_host_looking_store() as (_root, path):
            with patch.object(cli, "snapshot_pull", return_value={"fixture": True}) as pull:
                code, out, err = self.run_pull(path, verify=1)
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(pull.call_args.kwargs["expected_host"], "github.com")
