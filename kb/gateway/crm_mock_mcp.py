"""A mocked *external* CRM MCP server (read-only), reached only through the MCP gateway registry.

Same contract as the Jira mock: the record plus its source-native permissions.
"""

from __future__ import annotations

from fastmcp import FastMCP

from kb.connectors.sources import CrmAccountConnector, CrmOpportunityConnector

crm_mcp = FastMCP("crm-mock")
_opportunities, _accounts = CrmOpportunityConnector(), CrmAccountConnector()


@crm_mcp.tool
def get_opportunity(id: str) -> dict:
    """Fetch one CRM opportunity (deal) with its sharing rules (record is null if it does not exist)."""
    rec = _opportunities.get(id)
    return {"record": rec, "permissions": _opportunities.acl(id) if rec else None}


@crm_mcp.tool
def get_account(id: str) -> dict:
    """Fetch one CRM account (customer) with its sharing rules (record is null if it does not exist)."""
    rec = _accounts.get(id)
    return {"record": rec, "permissions": _accounts.acl(id) if rec else None}
