"""Guardrail for the issue #7 defect class (Phase 4.2).

Class: a consumer surface gains a capability that has no counterpart on
the typed agent surface, so every agent session re-derives the capability
by hand. The guard is a two-directional mapping table between the CLI
read commands and the MCP tool/resource surface. Every CLI read command
must appear in a mapping cell — as a tool, as the schema resource, or as
an explicit documented gap — and every tool must map back to a CLI
command. Removing a mapping entry (or registering a read command without
adding a cell) turns this red, which is the demonstration that it bites.
"""

from __future__ import annotations

import unittest

from zaxbygraph.cli import build_parser
from zaxbygraph import mcp_server

#: {CLI read command -> cell}. "resource" means the capability is served
#: by the zaxbygraph://schema resource instead of a tool. Documented gaps
#: are surface capabilities that are meaningful only from a shell (or are
#: themselves about maintaining the DB), recorded here so the decision is
#: visible and revisitable rather than silent.
CLI_TO_SURFACE = {
    "changes": "changes",
    "status": "graph_status",
    "search": "search",
    "item": "get_item",
    "related": "related",
    "resolve-ref": "resolve_ref",
    "path": "path",
    "overlap": "pr_overlap",
    "file-history": "file_history",
    "what-closed": "what_closed",
    "open": "open_items",
    "sql": "sql",
    "schema": "resource",
    # Documented gaps: export-graph is a bulk export for graph viewers, not
    # an agent query; `where` and `doctor` are host-resolution/maintenance
    # commands for the human operating a shell. (churn left the gap list in
    # issue #32: it is the churn tool now.)
    "churn": "churn",
    "export-graph": "documented-gap: bulk export for graph viewers, not an agent query",
    "export-corpus": "documented-gap: deterministic canonical-JSONL corpus snapshot for pins/audits, written by a shell; not an agent query",
    "where": "documented-gap: prints the resolution chain for a shell checkout",
    "doctor": "documented-gap: store maintenance for a human",
    # Derived reads (issue #29): similar is the similar_items tool as of
    # issue #32; explain/coupling/eval stay CLI-only documented gaps.
    "similar": "similar_items",
    "explain": "documented-gap: derived-read tier (issue #29); MCP surfacing is a future lane",
    "coupling": "documented-gap: derived-read tier (issue #29); MCP surfacing is a future lane",
    "eval": "documented-gap: derived-read tier (issue #29); MCP surfacing is a future lane",
    # Work-selection reads (issue #30): exposed by issue #32.
    "triage": "triage",
    "bundle": "bundle",
    "brief": "brief",
    "sync": "sync",
    # Claim lifecycle (issues #77/#74): claim/release write GitHub
    # comments through gh (never the store); pr-guard and claims are reads.
    "claim": "claim",
    "release": "release",
    "pr-guard": "pr_guard",
    "claims": "claims",
    "threads": "documented-gap: live GitHub review-thread coverage is CLI-only (issue #228)",
    # Snapshot transport (issue #34): a human-workflow surface (moves a
    # store between machines), not an agent read - the MCP gap is recorded.
    "snapshot": "documented-gap: snapshot transport (issue #34); MCP surfacing is a future lane",
    # First use and packaged-skill maintenance (issue #73): init drives gh
    # and the first sync from a shell; skill prints/installs/checks the
    # packaged skill file. These are human-workflow surfaces; #113 adds the
    # read-only resolve_ref tool.
    "init": "documented-gap: first-use bootstrap (issue #73); gh preflight + first sync + MCP line from a shell",
    "skill": "documented-gap: packaged-skill maintenance (issue #73); print/install/check from a shell",
}

#: {tool -> CLI command}. Every typed tool must stay reachable from the
#: CLI so the skill's fallback story stays true.
TOOL_TO_CLI = {
    "changes": "changes",
    "graph_status": "status",
    "search": "search",
    "get_item": "item",
    "related": "related",
    "resolve_ref": "resolve-ref",
    "path": "path",
    "pr_overlap": "overlap",
    "file_history": "file-history",
    "what_closed": "what-closed",
    "open_items": "open",
    "sql": "sql",
    "sync": "sync",
    "similar_items": "similar",
    "triage": "triage",
    "bundle": "bundle",
    "brief": "brief",
    "churn": "churn",
    # Claim lifecycle (issues #77/#74).
    "claim": "claim",
    "release": "release",
    "pr_guard": "pr-guard",
    "claims": "claims",
}


def registered_read_commands() -> set[str]:
    parser = build_parser()
    sub_action = next(
        a
        for a in parser._actions
        if getattr(a, "dest", None) == "cmd" and getattr(a, "choices", None)
    )
    registered = set(sub_action.choices)
    # sync is a write, but it is mapped above on purpose (the MCP sync
    # tool starts the same locked background sync); mcp is the surface
    # itself, not a capability to mirror.
    registered.discard("mcp")
    return registered


class SurfaceMappingTests(unittest.TestCase):
    def test_every_cli_read_command_has_a_mapping_cell(self) -> None:
        registered = registered_read_commands()
        missing = registered - set(CLI_TO_SURFACE)
        self.assertFalse(
            missing,
            "CLI read commands with no MCP-surface mapping cell (add the "
            "tool, serve it as a resource, or record the gap): "
            + ", ".join(sorted(missing)),
        )
        stale = set(CLI_TO_SURFACE) - registered
        self.assertFalse(
            stale,
            "mapping table names commands build_parser no longer registers: "
            + ", ".join(sorted(stale)),
        )

    def test_every_tool_maps_to_a_cli_command(self) -> None:
        tools = {tool["name"] for tool in mcp_server._TOOLS}
        unmapped = tools - set(TOOL_TO_CLI)
        self.assertFalse(
            unmapped,
            "MCP tools with no CLI counterpart cell: " + ", ".join(sorted(unmapped)),
        )
        stale = set(TOOL_TO_CLI) - tools
        self.assertFalse(
            stale,
            "mapping table names tools the registry no longer serves: "
            + ", ".join(sorted(stale)),
        )

    def test_tool_to_cli_values_are_registered_commands(self) -> None:
        registered = registered_read_commands()
        for tool, command in TOOL_TO_CLI.items():
            self.assertIn(
                command,
                registered,
                f"TOOL_TO_CLI[{tool!r}] names {command!r}, which build_parser does not register",
            )

    def test_every_advertised_tool_has_a_handler(self) -> None:
        handlers = set(mcp_server._TOOL_HANDLERS)
        tools = {tool["name"] for tool in mcp_server._TOOLS}
        self.assertEqual(
            tools,
            handlers,
            "tools/list and the dispatch table disagree; one of them is a lie",
        )

    def test_triage_input_schema_declares_explain(self) -> None:
        """PR #81 review F-06: the triage handler reads an ``explain`` flag
        the CLI exposes as --explain; MCP discovery must advertise it too —
        ``additionalProperties: true`` keeps an informed caller working but
        schema-driven agents can only find fields through tools/list."""
        triage = next(t for t in mcp_server._TOOLS if t["name"] == "triage")
        props = triage.get("inputSchema", {}).get("properties", {})
        self.assertIn(
            "explain", props,
            "the triage inputSchema must declare the explain flag the"
            " handler reads (PR #81 review F-06)",
        )
        self.assertEqual(
            props["explain"].get("type"), "boolean",
            f"explain is a boolean argument (got {props['explain']!r})",
        )

    def test_triage_output_shape_declares_features_missing(self) -> None:
        """PR #81 review F-07 (as-002): the triage payload always carries
        ``features_missing`` (the slim-row requires legend); the declared
        output shape must name it — the shape registry's honesty rule says
        data_keys names the ALWAYS-present top-level keys."""
        shape = mcp_server._TOOL_SHAPES["triage"]
        self.assertIn(
            "features_missing", shape["data_keys"],
            "triage data_keys must name the always-present"
            " features_missing legend (PR #81 review F-07)",
        )

    def test_mapped_tools_really_exist_in_the_registry(self) -> None:
        tools = {tool["name"] for tool in mcp_server._TOOLS}
        for command, tool in CLI_TO_SURFACE.items():
            if isinstance(tool, str) and tool not in ("resource",) and not tool.startswith("documented-gap:"):
                self.assertIn(
                    tool,
                    tools,
                    f"CLI command {command} maps to tool {tool}, which the registry does not serve",
                )

    def test_schema_capability_is_served_as_the_resource(self) -> None:
        self.assertEqual(
            mcp_server._SCHEMA_RESOURCE_URI,
            "zaxbygraph://schema",
            "the schema capability's resource URI moved; update CLI_TO_SURFACE",
        )


if __name__ == "__main__":
    unittest.main()
