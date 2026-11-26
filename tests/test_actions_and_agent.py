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
    service.decide_action("pm", a["action_id"], True)
    assert service.execute_action(caller, a["action_id"])["status"] == "executed"
    assert service.execute_action(caller, a["action_id"])["status"] == "executed"   # no double write
    assert JiraIssueConnector().get("PROD-311")["priority"] == "P1"


def test_verify_then_act_aborts_when_source_changed():
    caller = Caller("pm", "roadmap-agent", "t")
    a = service.propose_action(caller, "update_epic_priority", SSO, "x")
    service.decide_action("pm", a["action_id"], True)
    mutate.set_epic_priority("PROD-311", "P2")             # someone edits Jira after the proposal
    assert service.execute_action(caller, a["action_id"])["status"] == "aborted"
    assert JiraIssueConnector().get("PROD-311")["priority"] == "P2"


def test_scenario_1_pause_approve_reject_resume_and_remember():
    run = runner.start("pm")
    assert run["waiting"]["waiting_for"] == "approval"          # paused, state checkpointed
    sso, audit = run["waiting"]["action_ids"]
    service.decide_action("pm", sso, True, "go")
    service.decide_action("pm", audit, False, "bundle into compliance epic")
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
        service.decide_action("pm", action_id, True)
    run = runner.resume(run["run_id"])
    assert {a["action_id"]: a["status"] for a in run["values"]["actions"]}[sso] == "aborted"
    assert "PROD-311 P2 (live)" in run["values"]["memo"]      # memo reports the source of truth, not the stale copy
