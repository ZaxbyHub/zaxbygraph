"""Portable controls for public, enterprise, proxy, and SSH-alias origins."""
from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from zaxbygraph import paths, repo, resolve


class TestRemoteOriginControls(unittest.TestCase):
    def origin(self, url: str) -> tuple[str, str]:
        calls: list[list[str]] = []

        def discover(argv: list[str], **kwargs) -> CompletedProcess[str]:
            self.assertFalse(argv and argv[0].lower() == "ssh", "SSH must never run")
            calls.append(argv)
            return CompletedProcess(argv, 0, url + "\n", "")

        with patch.object(repo.subprocess, "run", side_effect=discover):
            result = repo.remote_info()
        self.assertEqual(calls, [["git", "remote", "get-url", "origin"]])
        return result

    def test_public_folds_and_default_port_boundaries(self) -> None:
        for url in (
            "https://github.com/O/R.git",
            "http://www.github.com/O/R.git",
            "ssh://git@www.github.com/O/R.git",
            "ssh://git@ssh.github.com/O/R.git",
            "ssh://git@ssh.github.com:443/O/R.git",
            "git@ssh.github.com:O/R.git",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.origin(url), ("github.com", "o/r"))

        self.assertEqual(
            self.origin("https://github.com:443/O/R.git"),
            ("github.com_443", "o/r"),
        )
        self.assertEqual(
            self.origin("ssh://git@github.com:22/O/R.git"),
            ("github.com_22", "o/r"),
        )

    def test_enterprise_authorities_keep_their_exact_www_host_and_port(self) -> None:
        self.assertEqual(
            self.origin("https://ghe.example.org/Owner/Repo.git"),
            ("ghe.example.org", "owner/repo"),
        )
        self.assertEqual(
            self.origin("https://www.ghe.example.org/Owner/Repo.git"),
            ("www.ghe.example.org", "owner/repo"),
        )
        self.assertEqual(
            self.origin("ssh://git@ghe.example.org:443/Owner/Repo.git"),
            ("ghe.example.org_443", "owner/repo"),
        )

    def test_trailing_slash_suffix_and_proxy_modes(self) -> None:
        self.assertEqual(
            self.origin("https://github.com/O/R.git/"), ("github.com", "o/r")
        )
        proxy_url = "http://name:secret@127.0.0.1:41233/git/O/R.git/"
        with patch.dict(repo.os.environ, {repo._PROXY_ENV_VAR: "ghe.example.org"}):
            self.assertEqual(self.origin(proxy_url), ("ghe.example.org", "o/r"))
        with patch.dict(repo.os.environ, {repo._PROXY_ENV_VAR: ""}):
            with self.assertRaises(repo.RepoError) as caught:
                self.origin(proxy_url)
        self.assertIn("ZAXBYGRAPH_PROXY_FORGE_HOST", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))

        # The simple O/R.git case still looks like a valid slug even when
        # the attribution path forgets to strip the suffix. A separate .git
        # component would instead leave an invalid third path component.
        separate = "http://127.0.0.1:41233/git/O/R/.git/"
        with patch.dict(repo.os.environ, {repo._PROXY_ENV_VAR: "ghe.example.org"}):
            self.assertEqual(self.origin(separate), ("ghe.example.org", "o/r"))
        with patch.dict(repo.os.environ, {repo._PROXY_ENV_VAR: ""}):
            with self.assertRaisesRegex(repo.RepoError, "ZAXBYGRAPH_PROXY_FORGE_HOST"):
                self.origin(separate)

    def test_single_label_http_hosts_remain_valid_and_case_folds(self) -> None:
        self.assertEqual(
            self.origin("https://GHE/Owner/Repo.git"), ("ghe", "owner/repo")
        )
        self.assertEqual(
            self.origin("http://GHE.EXAMPLE.ORG/O/R.git"),
            ("ghe.example.org", "o/r"),
        )

    def test_ssh_alias_errors_are_structured_and_credential_safe(self) -> None:
        for url in (
            "ssh://build-user:top-secret@GH-WORK/O/R.git",
            "git@GH-WORK:O/R.git",
            "developer@GH-WORK:O/R.git",
        ):
            with self.subTest(url=url):
                with self.assertRaises(repo.RemoteAliasError) as caught:
                    self.origin(url)
                error = caught.exception
                self.assertEqual(error.alias, "gh-work")
                self.assertEqual(error.slug, "o/r")
                self.assertIn("hostname", str(error).lower())
                self.assertIn("https://HOST/o/r.git", str(error))
                self.assertNotIn("build-user", str(error))
                self.assertNotIn("top-secret", str(error))

    def test_alias_guidance_is_scoped_to_the_requested_repo(self) -> None:
        alias_error = repo.RemoteAliasError("GH-WORK", "Owner/Repo")
        with patch.object(repo, "remote_info", side_effect=alias_error):
            with self.assertRaises(repo.RemoteAliasError):
                paths._cwd_origin_host(None, "owner/repo")
            self.assertIsNone(paths._cwd_origin_host(None, "other/repo"))
            with (
                patch.object(paths.Path, "exists", return_value=False),
                patch.object(paths, "legacy_db_paths", return_value=[]),
                patch.object(
                    paths,
                    "store_db_path",
                    side_effect=lambda host, slug: Path("store")
                    / host
                    / Path(*slug.split("/"))
                    / "history.db",
                ),
            ):
                with self.assertRaises(repo.RemoteAliasError):
                    paths.resolve_db("owner/repo", cwd=Path("checkout"))
                unrelated, _chain = paths.resolve_db(
                    "other/repo", cwd=Path("checkout")
                )
                self.assertEqual(
                    unrelated,
                    Path("store") / repo.DEFAULT_HOST / "other" / "repo" / "history.db",
                )

        conn = sqlite3.connect(":memory:")
        try:
            with patch.object(resolve, "remote_info", side_effect=alias_error):
                with self.assertRaises(repo.RemoteAliasError):
                    resolve._host_from_db(conn, "owner/repo", None)
                self.assertEqual(
                    resolve._host_from_db(conn, "other/repo", None),
                    repo.DEFAULT_HOST,
                )
                self.assertEqual(
                    resolve._host_from_db(conn, "owner/repo", "ghe.example.org"),
                    "ghe.example.org",
                )
                with self.assertRaises(repo.RemoteAliasError):
                    resolve._legacy_destination("github.com", "owner/repo")
                self.assertIsNone(
                    resolve._legacy_destination("github.com", "other/repo")
                )
        finally:
            conn.close()

    def test_explicit_database_path_does_not_consult_cwd_origin(self) -> None:
        selected = Path("selected-history.db")
        with patch.object(
            paths,
            "_cwd_origin_host",
            side_effect=AssertionError("explicit database should win"),
        ):
            self.assertEqual(
                paths.resolve_db(
                    "owner/repo", cwd=Path("checkout"), explicit=selected
                ),
                (selected, ["--db"]),
            )


if __name__ == "__main__":
    unittest.main()
