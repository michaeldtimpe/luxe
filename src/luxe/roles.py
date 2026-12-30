"""Role-config transforms shared across front-ends.

`make_read_only_role` is used by gitkit (every read-only analysis), the chat
turn (read-only until `/write`), and the `luxe serve` read-only pipeline
(cli/maint.py). It lived in `mcp/server.py` until 2026-10, which made
those callers import the MCP server module to strip three tool names;
`luxe.mcp.server` still re-exports both names. Root tier: imports only the
native tool registry (`agents/single.py`), never a front-end.
"""

from __future__ import annotations

from typing import Any

from luxe.agents.single import mutation_tool_names, native_tool_names

#: Tools `make_read_only_role` strips, besides any other the registry holds as
#: writing (`mutation_tool_names`). `git_diff` is read-only and stays.
MUTATION_TOOL_NAMES = {
    "write_file", "edit_file", "bash",
}


def make_read_only_role(role_cfg) -> Any:
    """Return a copy of role_cfg with mutation tools stripped from `tools`.
    A role with no allowlist (None = every tool) gets an explicit one: every
    native tool that does not write. An empty list, or one that held only
    mutation tools, comes back empty = no native tool; never None, which would
    hand the mutation tools back."""
    drop = MUTATION_TOOL_NAMES | mutation_tool_names()
    tools = native_tool_names() if role_cfg.tools is None else role_cfg.tools
    new_tools = [t for t in tools if t not in drop]
    return role_cfg.model_copy(update={"tools": new_tools})
