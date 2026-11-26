"""A mocked *external* Jira MCP server.

It stands in for a vendor MCP server that the action gateway calls on behalf of
the user. It writes to the mock Jira database, so an executed action flows back
into the knowledge base through normal ingestion (closing the loop).
Agents never talk to this server: only the action gateway does.
"""

from __future__ import annotations

from fastmcp import FastMCP

from sources import mutate

jira_mcp = FastMCP("jira-mock")


@jira_mcp.tool
def update_issue_priority(key: str, priority: str, on_behalf_of: str) -> dict:
    """Set the priority of a Jira issue (e.g. 'P1')."""
    mutate.set_epic_priority(key, priority)
    return {"ok": True, "key": key, "priority": priority, "actor": on_behalf_of}


@jira_mcp.tool
def create_epic(summary: str, description: str, priority: str, on_behalf_of: str) -> dict:
    """Create a new epic in project PROD."""
    key = mutate.create_epic(summary, description, priority)
    return {"ok": True, "key": key, "actor": on_behalf_of}
