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
