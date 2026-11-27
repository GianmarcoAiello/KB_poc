"""A mocked *external* Jira MCP server.

It stands in for a vendor MCP server that the KB gateway calls through the MCP gateway
registry: writes on behalf of the user (after approval) and live reads. A write changes the
mock Jira database, so an executed action flows back into the knowledge base through normal
ingestion (closing the loop). Agents never talk to this server: only the KB gateway does.

Read tools return the record together with its source-native permissions, as a vendor API
would (record + permission scheme); the KB gateway checks them and normalizes the record.
"""

from __future__ import annotations

from fastmcp import FastMCP

from kb.connectors.sources import JiraIssueConnector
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


# ── Read tools ───────────────────────────────────────────────────────────────
_jira = JiraIssueConnector()


@jira_mcp.tool
def get_issue(key: str) -> dict:
    """Fetch one Jira issue with its project permissions (record is null if it does not exist)."""
    rec = _jira.get(key)
    return {"record": rec, "permissions": _jira.acl(key) if rec else None}


@jira_mcp.tool
def search_issues(query: str, limit: int = 5) -> dict:
    """Free-text search over issue key, summary, description and labels (any word matches)."""
    words = [w.lower() for w in query.replace("-", " ").split() if len(w) > 2] or [query.lower()]
    hits = []
    for key in _jira.list_ids():
        rec = _jira.get(key)
        text = " ".join(str(rec[f]) for f in ("key", "summary", "description", "labels")).lower()
        if any(w in text for w in words):
            hits.append({"record": rec, "permissions": _jira.acl(key)})
    return {"hits": hits[:limit]}
