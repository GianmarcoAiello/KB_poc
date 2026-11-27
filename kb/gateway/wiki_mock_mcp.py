"""A mocked *external* wiki MCP server (read-only), reached only through the MCP gateway registry."""

from __future__ import annotations

from fastmcp import FastMCP

from kb.connectors.sources import WikiDocConnector

wiki_mcp = FastMCP("wiki-mock")
_pages = WikiDocConnector()


@wiki_mcp.tool
def get_page(id: str) -> dict:
    """Fetch one wiki page with its space permissions (record is null if it does not exist)."""
    rec = _pages.get(id)
    return {"record": rec, "permissions": _pages.acl(id) if rec else None}
