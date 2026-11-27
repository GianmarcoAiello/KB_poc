"""The knowledge gateway as an MCP server (D-030).

Agents (LangGraph here, but any MCP-capable framework works) see these tools.
Identity: in production the caller identity comes from an OAuth token validated
by the gateway. In the POC the agent runtime passes `user`, `agent` and `run_id`
explicitly; they are injected by the runtime, never chosen by the LLM.

Run standalone (e.g. to plug into an MCP client):  uv run python -m kb.gateway.mcp_server
"""

from __future__ import annotations

from fastmcp import FastMCP

from kb.gateway import service
from kb.gateway.policy import Caller, visible_tools


def _safe(fn) -> dict:
    """Policy denials are a normal, auditable answer, not a crash."""
    try:
        return fn()
    except service.PolicyDenied as exc:
        return {"denied": True, "rule": exc.rule}


def _c(user: str, agent: str, run_id: str) -> Caller:
    # Over MCP the caller is always an agent: an empty agent name is an unknown agent,
    # never "human direct access" (that path exists only inside the UI process).
    return Caller(user=user, agent=agent, run_id=run_id or None)


def get_object(user: str, agent: str, run_id: str, object_id: str) -> dict:
    """Get one ontology object (Customer, Deal, FeatureRequest, Epic, Doc) by id, policy-filtered."""
    return _safe(lambda: service.get_object(_c(user, agent, run_id), object_id))


def neighbors(user: str, agent: str, run_id: str, object_id: str) -> dict:
    """List typed links of an object (with confidence and review status), policy-filtered."""
    return _safe(lambda: service.neighbors(_c(user, agent, run_id), object_id))


def feature_demand(user: str, agent: str, run_id: str, top: int = 10) -> dict:
    """Governed metric: demand per feature request (weighted pipeline, lost revenue, customers)."""
    return _safe(lambda: service.feature_demand(_c(user, agent, run_id), top))


def roadmap_gaps(user: str, agent: str, run_id: str) -> dict:
    """Feature requests with high demand that are unplanned or under-prioritized."""
    return _safe(lambda: service.roadmap_gaps(_c(user, agent, run_id)))


def search(user: str, agent: str, run_id: str, query: str, limit: int = 5) -> dict:
    """Keyword (BM25) search over document sections, permission-filtered."""
    return _safe(lambda: service.search(_c(user, agent, run_id), query, limit))


def live_get(user: str, agent: str, run_id: str, object_id: str) -> dict:
    """Read any ontology object live from its source system (read-through, bypasses the KB copy).
    Same object ids, same typing, same policy as get_object."""
    return _safe(lambda: service.live_get(_c(user, agent, run_id), object_id))


def live_search(user: str, agent: str, run_id: str, source: str, query: str, limit: int = 5) -> dict:
    """Free-text search live in a source system (source = "jira"), through the MCP gateway.
    Same object ids, typing and policy as get_object; finds records the KB copy may not have yet."""
    return _safe(lambda: service.live_search(_c(user, agent, run_id), source, query, limit))


def propose_action(user: str, agent: str, run_id: str, action_type: str, params: dict, rationale: str) -> dict:
    """Propose a typed action (update_epic_priority | create_epic). Returns its status:
    denied, or pending_approval. Agents can never approve."""
    return _safe(lambda: service.propose_action(_c(user, agent, run_id), action_type, params, rationale))


def execute_action(user: str, agent: str, run_id: str, action_id: str) -> dict:
    """Execute an APPROVED action: verify-then-act against the source, then call the target system."""
    return _safe(lambda: service.execute_action(_c(user, agent, run_id), action_id))


_TOOLS = {f.__name__: f for f in (get_object, neighbors, feature_demand, roadmap_gaps, search, live_get,
                                  live_search, propose_action, execute_action)}


def build_server(agent: str | None = None) -> FastMCP:
    """The gateway as an MCP server. With `agent`, tools/list shows only that agent's scope
    (one filtered server per agent: the simplest per-caller filtering that works in-memory;
    in production the identity comes from the OAuth token and a middleware does the same filter).
    Hiding is UX/least-privilege only: every call is still policy-checked and audited in service.py."""
    server = FastMCP("kb-gateway" if agent is None else f"kb-gateway:{agent}")
    for name, fn in _TOOLS.items():
        if agent is None or name in visible_tools(agent):
            server.tool(fn)
    return server


kb_mcp = build_server()  # unfiltered: the gateway process itself; call-time policy still applies


if __name__ == "__main__":
    kb_mcp.run()
