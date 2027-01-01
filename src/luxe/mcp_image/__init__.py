"""luxe image tools — an opt-in stdio MCP server.

Not part of the benchmark tool surface. `luxe.mcp_image.ops` holds the plain
functions (importable and testable without an MCP session);
`luxe.mcp_image.server` wraps them as MCP tools behind the `luxe-image-mcp`
console script.
"""

from luxe.mcp_image.ops import ImageToolError

__all__ = ["ImageToolError"]
