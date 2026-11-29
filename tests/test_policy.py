"""Permission-leak matrix: every persona, every read tool. A release gate (D-070)."""

import json

import pytest

from kb.gateway import service
from kb.gateway.policy import Caller

UK_DEALS = {"deal:006A2", "deal:006A4"}
AGENT = "roadmap-agent"


def evidence_deals(result) -> set:
    return {e.split("@")[0] for r in result["rows"] for e in r["evidence"]}


def test_sales_rep_only_sees_own_region():
    caller = Caller("sales_rep", AGENT, "t")
    assert evidence_deals(service.feature_demand(caller)) <= UK_DEALS
    assert service.get_object(caller, "deal:006A1")["object"] is None           # EMEA deal invisible
    assert service.get_object(caller, "deal:006A2")["object"] is not None


def test_engineer_never_receives_commercial_amounts():
    caller = Caller("eng_ic", AGENT, "t")
    payloads = [service.feature_demand(caller), service.roadmap_gaps(caller),
                service.get_object(caller, "deal:006A1"), service.neighbors(caller, "fr:enterprise-sso-saml-oidc")]
    blob = json.dumps(payloads)
    for amount in ("120000", "105300", "60000", "103590"):
        assert amount not in blob
    assert "***masked***" in blob


def test_search_respects_document_acl():
    assert service.search(Caller("eng_ic", AGENT, "t"), "audit log export")["hits"] == []   # SALES-12 is Sales-only
    assert service.search(Caller("sales_rep", AGENT, "t"), "audit log export")["hits"][0]["doc"].startswith("doc:SALES-12")


def test_agent_scope_limits_tools():
    with pytest.raises(service.PolicyDenied):
        service.get_object(Caller("pm", "unknown-agent", "t"), "deal:006A1")


def test_every_read_is_audited():
    service.get_object(Caller("pm", AGENT, "audit-test"), "deal:006A1")
    from kb.db import session
    with session() as conn:
        row = conn.execute("SELECT * FROM audit WHERE run_id='audit-test'").fetchone()
    assert row["tool"] == "get_object" and row["decision"] == "allow"


# ── Regression tests from the code review (docs/ai-sdlc.md §5) ──────────────
def test_linked_epic_and_doc_follow_their_own_acl():
    # sales_rep sees UK deals but not the Product/Eng-only epic PROD-311 or PRD-77
    rows = service.feature_demand(Caller("sales_rep", AGENT, "t"))["rows"]
    sso = next(r for r in rows if r["feature_request_id"] == "fr:enterprise-sso-saml-oidc")
    assert sso["epic"] is None and sso["epic_hidden"] and sso["doc"] is None
    assert all(g["feature_request_id"] != sso["feature_request_id"]
               for g in service.roadmap_gaps(Caller("sales_rep", AGENT, "t"))["gaps"])  # no duplicate-epic proposal


def test_neighbors_of_an_invisible_object_reveal_nothing():
    out = service.neighbors(Caller("sales_rep", AGENT, "t"), "deal:006A1")   # EMEA deal
    assert out["links"] == [] and out["reason"] == "not found or not visible"


def test_live_get_is_generic_and_policy_checked():
    pm, eng, rep = (Caller(u, AGENT, "t") for u in ("pm", "eng_ic", "sales_rep"))
    assert service.live_get(pm, "epic:PROD-311")["record"]["priority"] == 3          # typed like the KB copy
    assert service.live_get(rep, "epic:PROD-311")["record"] is None                 # live ACL enforced
    assert service.live_get(eng, "deal:006A1")["record"]["amount_eur"] == "***masked***"
    assert service.live_get(pm, "doc:PRD-77")["record"]["title"]                     # any object type, same tool


def test_search_filters_before_limiting():
    hits = service.search(Caller("sales_rep", AGENT, "t"), "audit log export sso saml", limit=1)["hits"]
    assert len(hits) == 1


# ── Tool visibility: tools/list shows only the agent's scope (call-time checks remain) ──
def _listed(agent: str) -> set:
    import asyncio
    from kb.gateway.mcp_client import list_tools
    return set(asyncio.run(list_tools(f"kb:{agent}")))


def test_roadmap_agent_sees_exactly_its_scope():
    from kb.config import AGENTS
    scope = AGENTS["roadmap-agent"]
    assert _listed("roadmap-agent") == set(scope["read_tools"]) | {"propose_action", "execute_action"}


def test_read_only_agent_sees_fewer_tools():
    seen = _listed("briefing-agent")
    assert seen == {"get_object", "search"}
    assert seen < _listed("roadmap-agent")
    assert _listed("no-such-agent") == set()


def test_hidden_tool_called_directly_is_still_denied_and_audited():
    from kb.db import session
    from kb.gateway.mcp_client import call_tool_sync
    assert "propose_action" not in _listed("briefing-agent")
    out = call_tool_sync("kb", "propose_action", {"user": "pm", "agent": "briefing-agent", "run_id": "hid-1",
                                                  "action_type": "create_epic", "params": {"summary": "x"}, "rationale": "x"})
    assert out["status"] == "denied" and "agent_scope" in out["decision_note"]
    out = call_tool_sync("kb", "feature_demand", {"user": "pm", "agent": "briefing-agent", "run_id": "hid-1"})
    assert out["denied"] is True and "agent_scope" in out["rule"]
    with session() as conn:
        rows = conn.execute("SELECT decision FROM audit WHERE run_id='hid-1' AND decision='deny'").fetchall()
    assert len(rows) >= 2


def test_roadmap_gaps_do_not_depend_on_masking():
    """The threshold is applied to the real score: a caller who cannot see amounts gets the same gaps as one who can."""
    pm = service.roadmap_gaps(Caller("pm"))["gaps"]
    eng = service.roadmap_gaps(Caller("eng_ic"))["gaps"]
    assert {g["feature_request_id"] for g in eng} == {g["feature_request_id"] for g in pm}
    assert eng and all(g["score"] == "***masked***" and g["lost_eur"] == "***masked***" for g in eng)   # amounts stay masked
    assert all(isinstance(g["score"], int) for g in pm)


def test_denied_roadmap_gaps_computes_and_audits_nothing_else():
    from kb.db import session

    with session() as conn:
        before = conn.execute("SELECT count(*) n FROM audit WHERE tool='feature_demand'").fetchone()["n"]
    with pytest.raises(service.PolicyDenied):
        service.roadmap_gaps(Caller("pm", "briefing-agent", "gap-1"))   # the read-only agent has no roadmap_gaps tool
    with session() as conn:
        assert conn.execute("SELECT count(*) n FROM audit WHERE tool='feature_demand'").fetchone()["n"] == before
