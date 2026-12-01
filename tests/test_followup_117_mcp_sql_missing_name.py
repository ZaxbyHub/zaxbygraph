"""Acceptance checks for issue #118's MCP SQL error-code follow-up.

The SQL tool must distinguish missing tables and columns while preserving the
existing actionable hints.  Other SQLite execution failures remain generic
runtime errors.  The test uses the real stdio MCP surface over an offline,
seeded store so it cannot pass by calling a lower-level helper directly.
"""

from __future__ import annotations

from pathlib import Path

from fixtures import REPO, TempDBTest
from test_mcp import McpSession, pin_env_for, seed_small_db, tool_envelope


class TestMcpSqlMissingNameErrors(TempDBTest):
    """Issue #118 AC2: classify SQLite missing-name failures at MCP."""

    def test_missing_names_are_coded_and_unknown_function_stays_runtime(self) -> None:
        seed_small_db(self.db_path)
        pin_env_for(self, Path(self._td.name), db=self.db_path)
        session = McpSession(self, cwd=str(self._td.name))
        self.addCleanup(session.stop)
        session.initialize()

        cases = (
            (
                "SELECT * FROM no_such_table",
                "no_such_table",
                "no_such_table",
                "tables in this store:",
            ),
            (
                "SELECT no_such_column FROM items",
                "no_such_column",
                "no_such_column",
                "zaxbygraph://schema",
            ),
            (
                "SELECT unknown_function(number) FROM items",
                "runtime",
                "unknown_function",
                "zaxbygraph://schema",
            ),
        )

        for statement, expected_code, message_fragment, hint_fragment in cases:
            with self.subTest(statement=statement):
                response = session.call_tool(
                    "sql", {"repo": REPO, "statement": statement}
                )
                result, envelope = tool_envelope(self, response, "MCP118")
                self.assertIs(
                    result.get("isError"),
                    True,
                    f"MCP118: SQL failure must set isError for {statement!r}",
                )
                self.assertIs(
                    envelope.get("ok"),
                    False,
                    f"MCP118: SQL failure must return ok:false for {statement!r}",
                )
                error = envelope.get("error")
                self.assertIsInstance(
                    error, dict, "MCP118: failure must carry an error object"
                )
                self.assertEqual(
                    error.get("code"),
                    expected_code,
                    f"MCP118: unexpected code for {statement!r}: {error!r}",
                )
                self.assertIn(
                    message_fragment,
                    str(error.get("message", "")),
                    f"MCP118: message should identify {message_fragment!r}",
                )
                self.assertIn(
                    hint_fragment,
                    str(error.get("hint", "")),
                    f"MCP118: existing hint missing for {statement!r}",
                )
