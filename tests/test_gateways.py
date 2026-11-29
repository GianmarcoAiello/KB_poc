"""MCP gateway stand-in (connection registry), model gateway stand-in (llm_calls, cap), /gateways page."""

import pytest
from fastapi.testclient import TestClient

from kb import config, llm, model_gateway
from kb.db import session
from kb.gateway import connections
from kb.gateway.mcp_client import call_external_sync
from kb.gateway.policy import Caller

CALLER = Caller("pm", "roadmap-agent", "gw-1")
SECRET = "s3cr3t-token-value-12345"


def _audit(**where):
    cond = " AND ".join(f"{k}=?" for k in where)
    with session() as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM audit WHERE {cond}", tuple(where.values()))]


@pytest.fixture
def registry(tmp_path, monkeypatch):
    f = tmp_path / "connections.yaml"
    f.write_text("servers:\n  jira:\n    transport: in-memory\n    target: kb.gateway.jira_mock_mcp:jira_mcp\n"
                 "    credential_ref: JIRA_MCP_TOKEN\n    owner: t\n    allowed_tools: [update_issue_priority]\n")
    reg = connections.ConnectionRegistry(f)
    monkeypatch.setattr(connections, "_registry", reg)
    return reg


def test_tool_outside_allow_list_is_denied_and_audited(registry):
    with pytest.raises(connections.ConnectionDenied, match="not in allow-list"):
        call_external_sync(CALLER, "jira", "create_epic", {"summary": "x", "description": "", "priority": "P2", "on_behalf_of": "pm"})
    rows = _audit(run_id="gw-1", event="mcp_gateway", decision="deny")
    assert rows and "create_epic" in rows[0]["rule"]


def test_unknown_server_and_non_action_gateway_principal_denied(registry):
    with pytest.raises(connections.ConnectionDenied, match="unknown server"):
        call_external_sync(CALLER, "mail", "send", {})
    with pytest.raises(connections.ConnectionDenied, match="no grant"):
        call_external_sync(CALLER, "jira", "update_issue_priority", {}, principal="roadmap-agent")
    assert len(_audit(run_id="gw-1", event="mcp_gateway", decision="deny")) == 2


def test_allowed_call_resolves_credential_from_env_without_leaking(registry, monkeypatch):
    monkeypatch.setenv("JIRA_MCP_TOKEN", SECRET)
    conn = registry.connections["jira"]
    assert conn.credential() == SECRET and conn.public()["credential_set"] is True
    out = call_external_sync(CALLER, "jira", "update_issue_priority", {"key": "PROD-311", "priority": "P2", "on_behalf_of": "pm"})
    assert out["ok"] is True
    rows = _audit(run_id="gw-1", event="mcp_gateway", decision="allow")
    assert rows and rows[0]["detail"].count("JIRA_MCP_TOKEN") == 1
    with session() as db:
        assert SECRET not in str([tuple(r) for r in db.execute("SELECT * FROM audit")])
    assert SECRET not in str(conn.public())
    assert SECRET not in TestClient(__import__("app.main", fromlist=["app"]).app).get("/gateways").text


def test_agents_cannot_reach_external_servers_directly():
    from kb.gateway.mcp_client import call_tool_sync
    with pytest.raises(ValueError):
        call_tool_sync("jira", "create_epic", {})


def test_llm_call_logged_in_fake_mode():
    out = llm.invoke("agent", "hello world", run_id="llm-1", fake=lambda: "memo text")
    assert out == "memo text"
    with session() as conn:
        r = dict(conn.execute("SELECT * FROM llm_calls WHERE run_id='llm-1'").fetchone())
    assert (r["role"], r["model"], r["status"], r["tokens_estimated"]) == ("agent", "fake", "ok", 1)
    assert r["prompt_tokens"] > 0 and r["completion_tokens"] > 0 and r["latency_ms"] >= 0


def test_pipeline_extraction_calls_are_logged_per_run():
    with session() as conn:  # the fixture already ran a full ingestion
        n = conn.execute("SELECT count(*) FROM llm_calls WHERE role='extraction' AND run_id LIKE 'ingest-%'").fetchone()[0]
    assert n > 0


def test_call_cap_exceeded_fails_and_is_audited(monkeypatch):
    monkeypatch.setattr(config, "LLM_MAX_CALLS_PER_RUN", 2)
    for _ in range(2):
        llm.invoke("agent", "p", run_id="cap-1", fake=lambda: "ok")
    with pytest.raises(model_gateway.CallCapExceeded, match="cap"):
        llm.invoke("agent", "p", run_id="cap-1", fake=lambda: "ok")
    llm.invoke("agent", "p", run_id="cap-other", fake=lambda: "ok")  # other runs are unaffected
    with session() as conn:
        assert conn.execute("SELECT count(*) FROM llm_calls WHERE run_id='cap-1' AND status='blocked'").fetchone()[0] == 1
    assert _audit(run_id="cap-1", event="llm_call", decision="deny")


def test_unknown_role_rejected():
    with pytest.raises(ValueError):
        llm.invoke("nope", "p", fake=lambda: "x")


def test_gateways_page_renders():
    from app.main import app
    from agent import runner
    runner.start("pm")  # produces agent llm calls
    html = TestClient(app).get("/gateways").text
    assert "update_issue_priority" in html and "JIRA_MCP_TOKEN" in html
    assert "briefing-agent" in html and "roadmap-agent" in html
    assert "agent" in html and "extraction" in html
    assert 'href="/gateways"' in TestClient(app).get("/").text


def test_gateways_page_explains_the_three_gateways_and_labels_mocks():
    html = TestClient(__import__("app.main", fromlist=["app"]).app).get("/gateways").text
    for anchor in ('id="kb"', 'id="mcp"', 'id="model"'):
        assert anchor in html
    assert html.index('id="kb"') < html.index('id="mcp"') < html.index('id="model"')   # call-path order
    assert "not needed (mock server)" in html and "design-only" in html
    assert "The cap applies to agent runs" in html                                        # what the cap really covers
    assert "cost cap" not in html.lower() and "budget" in html.lower()                # budgets only as design-only


def test_connection_target_never_shows_url_secrets():
    from app.main import _safe_target

    assert _safe_target("https://user:tok@vendor.example/mcp?token=SECRET#x") == "https://vendor.example/mcp"
    assert _safe_target("kb.gateway.jira_mock_mcp:jira_mcp") == "kb.gateway.jira_mock_mcp:jira_mcp"


def test_model_summary_reports_totals_and_calls_per_run():
    llm.invoke("agent", "hello", run_id="sum-1", fake=lambda: "x")
    llm.invoke("agent", "hello", run_id="sum-1", fake=lambda: "x")
    s = model_gateway.summary()
    assert s["total"] >= 2 and any(r["run_id"] == "sum-1" and r["calls"] == 2 for r in s["per_run"])


def test_call_cap_does_not_apply_to_ingestion_runs(monkeypatch):
    """Ingestion is one transaction: a cap there would roll the whole batch back, and every retry would fail again."""
    monkeypatch.setattr(config, "LLM_MAX_CALLS_PER_RUN", 2)
    for _ in range(5):
        llm.invoke("extraction", "p", run_id="ingest-xyz", fake=lambda: "ok")
    with session() as conn:
        assert conn.execute("SELECT count(*) FROM llm_calls WHERE run_id='ingest-xyz' AND status='ok'").fetchone()[0] == 5
        assert conn.execute("SELECT count(*) FROM llm_calls WHERE run_id='ingest-xyz' AND status='blocked'").fetchone()[0] == 0
