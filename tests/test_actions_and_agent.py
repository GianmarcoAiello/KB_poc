"""Action gateway (policy, approval, verify-then-act, idempotency) and the agent scenarios."""

import pytest

from agent import runner
from kb.connectors.sources import JiraIssueConnector
from kb.gateway import service
from kb.gateway.policy import Caller
from sources import mutate

SSO = {"epic_key": "PROD-311", "new_priority": "P1", "feature_request_id": "fr:enterprise-sso-saml-oidc"}


def test_sales_rep_cannot_change_roadmap():
    a = service.propose_action(Caller("sales_rep", "roadmap-agent", "t"), "update_epic_priority", SSO, "x")
    assert a["status"] == "denied" and "lacks ['product']" in a["decision_note"]


def test_only_approvers_can_approve():
    a = service.propose_action(Caller("pm", "roadmap-agent", "t"), "update_epic_priority", SSO, "x")
    with pytest.raises(service.PolicyDenied):
        service.decide_action("eng_ic", a["action_id"], True)


def test_approved_action_executes_on_source_and_is_idempotent():
    caller = Caller("pm", "roadmap-agent", "t")
    a = service.propose_action(caller, "update_epic_priority", SSO, "x")
    assert service.propose_action(caller, "update_epic_priority", SSO, "x")["action_id"] == a["action_id"]
    service.decide_action("head_product", a["action_id"], True)
    assert service.execute_action(caller, a["action_id"])["status"] == "executed"
    assert service.execute_action(caller, a["action_id"])["status"] == "executed"   # no double write
    assert JiraIssueConnector().get("PROD-311")["priority"] == "P1"


def test_verify_then_act_aborts_when_source_changed():
    caller = Caller("pm", "roadmap-agent", "t")
    a = service.propose_action(caller, "update_epic_priority", SSO, "x")
    service.decide_action("head_product", a["action_id"], True)
    mutate.set_epic_priority("PROD-311", "P2")             # someone edits Jira after the proposal
    assert service.execute_action(caller, a["action_id"])["status"] == "aborted"
    assert JiraIssueConnector().get("PROD-311")["priority"] == "P2"


def test_scenario_1_pause_approve_reject_resume_and_remember():
    run = runner.start("pm")
    assert run["waiting"]["waiting_for"] == "approval"          # paused, state checkpointed
    sso, audit = run["waiting"]["action_ids"]
    service.decide_action("head_product", sso, True, "go")
    service.decide_action("head_product", audit, False, "bundle into compliance epic")
    run = runner.resume(run["run_id"])
    statuses = {a["action_id"]: a["status"] for a in run["values"]["actions"]}
    assert statuses == {sso: "executed", audit: "rejected"} and run["done"]
    again = runner.start("pm")                                   # memory: rejected proposal not repeated
    assert all(p["feature_request_id"] != "fr:audit-log-export" for p in again["values"]["proposals"])


def test_scenario_2_sales_rep_run_is_denied_even_after_scenario_1():
    test_scenario_1_pause_approve_reject_resume_and_remember()
    run = runner.start("sales_rep")
    assert run["done"] and run["values"]["actions"]
    assert all(a["status"] == "denied" for a in run["values"]["actions"])


def test_scenario_5_abort_and_memo_uses_live_state():
    run = runner.start("pm")
    sso = run["waiting"]["action_ids"][0]
    mutate.set_epic_priority("PROD-311", "P2")               # Jira changes; the KB copy still says P3
    for action_id in run["waiting"]["action_ids"]:
        service.decide_action("head_product", action_id, True)
    run = runner.resume(run["run_id"])
    assert {a["action_id"]: a["status"] for a in run["values"]["actions"]}[sso] == "aborted"
    assert "PROD-311 P2 (live)" in run["values"]["memo"]      # memo reports the source of truth, not the stale copy


# ── Regression tests from the code review (docs/ai-sdlc.md §5) ──────────────
def _audit(where: str) -> list:
    from kb.db import session
    with session() as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM audit WHERE {where}")]


def test_requester_cannot_approve_own_action():
    a = service.propose_action(Caller("pm", "roadmap-agent", "sod"), "update_epic_priority", SSO, "x")
    with pytest.raises(service.PolicyDenied, match="separation_of_duties"):
        service.decide_action("pm", a["action_id"], True)


def test_denials_are_committed_to_the_audit_trail():
    with pytest.raises(service.PolicyDenied):
        service.get_object(Caller("eng_ic", "unknown-agent", "deny-read"), "deal:006A1")
    a = service.propose_action(Caller("pm", "roadmap-agent", "deny-approve"), "update_epic_priority", SSO, "x")
    with pytest.raises(service.PolicyDenied):
        service.decide_action("eng_ic", a["action_id"], True)
    assert [r["decision"] for r in _audit("run_id='deny-read'")] == ["deny"]
    assert any(r["event"] == "approval" and r["decision"] == "deny" for r in _audit("run_id='deny-approve'"))


def test_only_the_proposing_run_can_execute():
    caller = Caller("pm", "roadmap-agent", "owner-run")
    a = service.propose_action(caller, "update_epic_priority", SSO, "x")
    service.decide_action("head_product", a["action_id"], True)
    for intruder in (Caller("eng_ic", "roadmap-agent", "owner-run"), Caller("pm", "roadmap-agent", "other-run")):
        with pytest.raises(service.PolicyDenied, match="execute_scope"):
            service.execute_action(intruder, a["action_id"])
    assert JiraIssueConnector().get("PROD-311")["priority"] == "P3"


def test_execute_claims_the_action_before_calling_the_target():
    caller = Caller("pm", "roadmap-agent", "claim")
    a = service.propose_action(caller, "create_epic", {"summary": "X", "description": "", "priority": "P2",
                                                       "feature_request_id": "fr:x"}, "x")
    service.decide_action("head_product", a["action_id"], True)
    from kb.db import session
    with session() as conn:  # simulate a concurrent executor that already claimed it
        conn.execute("UPDATE action SET status='executing' WHERE action_id=?", (a["action_id"],))
    assert service.execute_action(caller, a["action_id"])["status"] == "executing"   # no second write
    assert not any(i["summary"] == "X" for i in map(JiraIssueConnector().get, JiraIssueConnector().list_ids()))


def test_empty_agent_name_does_not_bypass_agent_scope():
    from kb.gateway.mcp_client import call_tool_sync
    out = call_tool_sync("kb", "propose_action", {"user": "pm", "agent": "", "run_id": "r", "action_type": "create_epic",
                                                  "params": {"summary": "x"}, "rationale": "x"})
    assert out["status"] == "denied" and "agent_scope" in out["decision_note"]
    out = call_tool_sync("kb", "get_object", {"user": "pm", "agent": "", "run_id": "r", "object_id": "deal:006A1"})
    assert out == {"denied": True, "rule": "unknown_agent:"}
