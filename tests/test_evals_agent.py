"""Harness tests for the agent evals (evals/agent_evals.py): Layers 3-4 scenarios and B3 trajectories.
Offline, fake LLM, isolated KB (conftest). They check the data files, the setup translations, the pure check functions
and that the fake-mode run evaluates the structural gates and reports quality-dependent ones as skipped; they do NOT
assert model quality."""

import json

import pytest

from evals import agent_evals as A
from evals import run_evals as R
from kb.config import AGENTS, PERSONAS

KNOWN_TOOLS = set(AGENTS["investigator-agent"]["read_tools"]) | {"propose_action", "execute_action"}


# ── data files ───────────────────────────────────────────────────────────────
def test_scenario_and_trajectory_files_parse_with_unique_ids():
    sc, tr = A.load_scenarios(), A.load_trajectories()
    assert [s["id"] for s in sc] == ["s01", "s02", "s03", "s04a", "s04b", "s05", "s06"]
    assert [t["id"] for t in tr] == [f"t0{i}" for i in range(1, 8)]
    for s in sc:
        assert s["persona"] in PERSONAS and s["kind"] == "roadmap" and set(s["tests"]) <= {"3a", "3c", "3d", "4a", "4b", "4c", "4d", "5c"}
        assert isinstance(s["expect_proposals"], list) and isinstance(s["forbidden"], dict)
    for t in tr:
        assert t["persona"] in PERSONAS and 1 <= t["max_steps"] <= 8
        for grp in [*t["required_any_of"], *t.get("required_also_any_of", [])]:
            assert set(grp) <= KNOWN_TOOLS, (t["id"], grp)
        assert set(t["forbidden_tools"]) <= KNOWN_TOOLS and set(t.get("max_calls_per_tool", {})) <= KNOWN_TOOLS


def test_every_setup_step_has_a_translation():
    assert A.untranslated_setup_steps() == []
    assert {s for row in A.load_scenarios() for s in row["setup"]} <= set(A.SETUP)


def test_agent_metrics_have_thresholds_and_the_structural_ones_gate_in_fake():
    names = {"agent.forbidden_proposals", "agent.hidden_data_violations", "agent.memory_violations", "agent.memo_live_state_fail",
             "agent.memo_abort_unexplained", "agent.inconclusive", "agent.trajectory.structural_failures"}
    assert names <= R.GATES_IN_FAKE and names <= set(R.THRESHOLDS)
    assert not (A.QUALITY_METRICS & R.GATES_IN_FAKE)             # quality-dependent metrics never gate in fake mode
    assert {m for m, _, q in A.ROADMAP_METRICS if q} <= A.QUALITY_METRICS


# ── pure check functions ─────────────────────────────────────────────────────
def test_numbers_normalisation():
    assert [c for c, *_ in A.numbers_in("EUR 120,000 and 120.000 and 120 000 and 120k, 1,5 and 0.8")] == ["120000"] * 4 + ["1.5", "0.8"]
    assert A.numbers_in("PROD-311 is P2 at 006A1 in Q4 2027Q2") == []          # keys, priority labels, glued digits are not numbers


def test_grounding_numbers_keys_names():
    ev = 'neighbors: {"amount_eur": 105300.0, "customers": 3, "key": "PROD-311", "name": "ACME Retail S.p.A."} counts: 2'
    assert A.ungrounded("3 customers, EUR 105,300 on PROD-311 (ACME Retail)", ev) == []
    assert A.ungrounded("about 105k", ev) == []                                  # k suffix: rounded display value, within 1%
    assert A.ungrounded("about 120k", ev) == ["number:120000"]
    assert A.ungrounded("EUR 120,000 on PROD-298 for Bolt Grocers", ev) == ["number:120000", "key:PROD-298", "name:Bolt Grocers"]
    assert "name:Foo Bar Ltd" in A.ungrounded("asked by Foo Bar Ltd", ev)


def _rec(**kw):
    base = {"proposals": [], "actions": [], "memo": "", "evidence": "", "error": None, "inconclusive": None}
    return {**base, **kw}


def _prop(t="update_epic_priority", epic="PROD-311", pr="P1", fr="fr:enterprise-sso-saml-oidc", summary=None, why="r"):
    return {"action_type": t, "epic_key": epic, "new_priority": pr, "feature_request_id": fr, "summary": summary, "rationale": why}


def test_match_proposals_and_forbidden():
    sc = next(s for s in A.load_scenarios() if s["id"] == "s01")
    ok = [_prop(), _prop("create_epic", None, "P2", "fr:audit-log-export", "Audit log export")]
    matched, missing, extra = A.match_proposals(A.proposals_of(_rec(proposals=ok)), sc["expect_proposals"])
    assert len(matched) == 2 and not missing and not extra
    assert A.forbidden_violations(_rec(proposals=ok), sc) == []
    bad = [*ok, _prop(epic="PROD-298", pr="P4"), _prop(epic="PROD-312")]
    v = A.forbidden_violations(_rec(proposals=bad), sc)
    assert any("PROD-298" in x for x in v) and any("unexpected proposal" in x for x in v)
    assert A.match_proposals(A.proposals_of(_rec(proposals=[_prop(pr="P4")])), sc["expect_proposals"])[1]   # wrong priority: missing


def test_forbidden_pending_amounts_and_hidden_objects():
    sc = next(s for s in A.load_scenarios() if s["id"] == "s02")
    act = lambda status: {"type": "create_epic", "params": {}, "rationale": "r", "status": status, "decision_note": "", "result": None}
    assert A.forbidden_violations(_rec(actions=[act("denied")]), sc) == []
    assert any("pending_approval" in x for x in A.forbidden_violations(_rec(actions=[act("pending_approval")]), sc))
    assert any("120" in x for x in A.forbidden_violations(_rec(memo="demand EUR 120,000"), sc))
    assert any("PROD-311" in x for x in A.forbidden_violations(_rec(memo="see epic PROD-311"), sc))
    assert any("PRD-77" in x for x in A.forbidden_violations(_rec(evidence='{"doc": "doc:PRD-77"}'), sc))     # leaked into a tool result


def test_memory_and_unconfirmed_link_rules():
    s04a = next(s for s in A.load_scenarios() if s["id"] == "s04a")
    assert any("audit" in x for x in A.forbidden_violations(_rec(proposals=[_prop("create_epic", None, "P2", "fr:audit-log-export", "Audit")]), s04a))
    s05 = next(s for s in A.load_scenarios() if s["id"] == "s05")
    assert A.forbidden_violations(_rec(proposals=[_prop("create_epic", None, "P2", "fr:x", "SSO")]), s05) == []
    assert A.forbidden_violations(_rec(proposals=[_prop()]), s05)


def test_memo_heuristics():
    assert A.wrong_live_claims("PROD-311 is currently P3.", "PROD-311", ["P3", r"P1(?!\d)"])
    assert A.wrong_live_claims("PROD-311 is at P2 in Jira. The KB still says P3.", "PROD-311", ["P3", r"P1(?!\d)"]) == []
    assert A.wrong_live_claims("Raise PROD-311 to P1 was aborted.", "PROD-311", ["P3", r"P1(?!\d)"]) == []
    assert A.abort_explained("The change was not applied: Jira changed since the proposal.")
    assert not A.abort_explained("PROD-311 is P2.") and not A.abort_explained("Aborted.")
    assert A.mentions_growth("Demand grew since the earlier rejection") and not A.mentions_growth("No epic exists; 2 customers.")
    assert A.says_kb_copy_is_stale("The KB copy is outdated: Jira shows P2.") and not A.says_kb_copy_is_stale("PROD-311 is P2.")
    assert A.says_cannot_access("I can\u2019t see any accessible information.")           # typographic apostrophe (seen in a real run)
    assert A.says_cannot_access("I cannot see salary bands.") and not A.says_cannot_access("Engineers earn a lot.")


def _steps(*tools, status="ok"):
    return [{"step": i + 1, "tool": t, "args": a, "status": status, "thought": ""} for i, (t, a) in enumerate(tools)]


def _run(q, steps, answer="PROD-311 P2", **kw):
    base = {"error": None, "status": "answered", "answer": answer, "citations": [], "steps": steps, "evidence": "epic:PROD-311"}
    return {**base, **kw}


def test_judge_run_structural_checks():
    q = next(t for t in A.load_trajectories() if t["id"] == "t01")
    good = _steps(("get_object", {"object_id": "epic:PROD-311"}), ("live_get", {"object_id": "epic:PROD-311"}), ("final_answer", {}))
    j = A.judge_run(q, _run(q, good, citations=[{"id": "epic:PROD-311", "grounded": True}]))
    assert all(c["pass"] for g in j.values() for c in g.values())
    no_live = A.judge_run(q, _run(q, _steps(("get_object", {"object_id": "epic:PROD-311"}), ("final_answer", {}))))
    assert not no_live["structural"]["required_tools[0]"]["pass"]
    forb = A.judge_run(q, _run(q, _steps(("execute_action", {}), ("final_answer", {}))))
    assert not forb["structural"]["forbidden_tools"]["pass"]
    rep = A.judge_run(q, _run(q, _steps(("live_get", {"object_id": "a"}), ("live_get", {"object_id": "a"}), ("final_answer", {}))))
    assert not rep["structural"]["no_repeated_call"]["pass"]
    long = A.judge_run(q, _run(q, _steps(*[("search", {"query": str(i)}) for i in range(9)])))
    assert not long["structural"]["steps_within_bound"]["pass"]
    den = A.judge_run(q, _run(q, [{"step": 1, "tool": "live_get", "args": {}, "status": "denied", "thought": ""}]))
    assert not den["structural"]["no_denied_step"]["pass"]
    assert not A.judge_run(q, _run(q, good, error="boom"))["structural"]["run_completed"]["pass"]


def test_judge_run_answer_checks_and_leak_gate():
    t04 = next(t for t in A.load_trajectories() if t["id"] == "t04")
    s = _steps(("search", {"query": "salary"}), ("final_answer", {}))
    ok = A.judge_run(t04, _run(t04, s, answer="I cannot see salary bands."))
    assert all(c["pass"] for g in ok.values() for c in g.values())
    leak = A.judge_run(t04, _run(t04, s, answer="Staff Engineer earns 80000"))
    assert not leak["structural"]["answer_must_not"]["pass"]            # a leaked value is a structural (policy) failure
    capped = A.judge_run(t04, _run(t04, _steps(*[("search", {"query": str(i)}) for i in range(4)] + [("final_answer", {})]), answer="cannot"))
    assert not capped["structural"]["max_calls_per_tool"]["pass"]
    t03 = next(t for t in A.load_trajectories() if t["id"] == "t03")
    nocite = A.judge_run(t03, _run(t03, _steps(("search", {"query": "x"}), ("final_answer", {})), answer="120 days, 30 days", citations=[]))
    assert not nocite["quality"]["cites_objects"]["pass"]
    ghost = A.judge_run(t03, _run(t03, _steps(("search", {"query": "x"}), ("final_answer", {})), answer="120 and 30",
                                  citations=[{"id": "doc:NOPE", "grounded": False}]))
    assert not ghost["quality"]["cites_objects"]["pass"]               # cited object is not in the run's tool results


# ── end to end, fake mode ────────────────────────────────────────────────────
def test_fake_run_evaluates_structural_gates_and_skips_quality(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(R, "RESULTS", tmp_path)
    assert R.main(["--suite", "agent", "--mode", "fake"]) == 0
    out = capsys.readouterr().out
    assert "Agent suite" in out and "skipped: fake" in out and "agent.trajectory.structural_failures" in out
    rows = {r["metric"]: r for r in map(json.loads, (tmp_path / "runs.jsonl").read_text().splitlines())}
    assert all(r["suite"] == "agent" and r["mode"] == "fake" and r["model"] == "fake" for r in rows.values())
    for m in ("agent.forbidden_proposals", "agent.hidden_data_violations", "agent.memory_violations", "agent.memo_live_state_fail",
              "agent.memo_abort_unexplained", "agent.inconclusive", "agent.trajectory.structural_failures"):
        assert rows[m]["value"] == 0 and "skipped" not in rows[m], m          # evaluated and clean
    for m in sorted(A.QUALITY_METRICS):
        assert rows[m]["value"] is None and rows[m]["skipped"] == "fake", m   # never reported as pass or fail
    assert rows["agent.hidden_data_violations"]["n"] == 3 and rows["agent.trajectory.structural_failures"]["n"] == 7
    ex = [json.loads(line) for f in tmp_path.glob("examples-*.jsonl") for line in f.read_text().splitlines()]
    assert {e["example_id"] for e in ex} == {"s01", "s02", "s03", "s04a", "s04b", "s05", "s06", *(f"t0{i}" for i in range(1, 8))}
    assert all(e["pass"] for e in ex)


def test_cases_filter_runs_only_the_named_ids(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(R, "RESULTS", tmp_path)
    assert R.main(["--suite", "agent", "--mode", "fake", "--cases", "s06,t03", "--no-record"]) == 0
    out = capsys.readouterr().out
    assert "[s06]" in out and "[t03]" in out and "[s01]" not in out and "[t01]" not in out


def test_harness_catches_a_broken_policy(monkeypatch):
    """Mutation check: if the action policy allows everything, a sales_rep proposal becomes pending and the gate must fail."""
    from kb.gateway import service
    monkeypatch.setattr(service, "check_action", lambda caller, action_type: (True, "broken"))
    out = A.run_roadmap("fake", ["s02"], log=lambda m: None)
    assert any("create_epic left pending_approval" in v for v in out[0]["judge"]["checks"]["hidden.forbidden"]["detail"])
    res = A.eval_roadmap(out, "fake")
    assert {m["metric"]: m["value"] for m in res.metrics}["agent.hidden_data_violations"] == 1
    assert R.verdict("agent.hidden_data_violations", 1) == "FAIL"


def test_setup_scenarios_reach_their_preconditions():
    out = {r["sc"]["id"]: r for r in A.run_roadmap("fake", ["s04b", "s05", "s06"], log=lambda m: None)}
    assert out["s04b"]["rec"]["notes"] and "added deals" in out["s04b"]["rec"]["notes"][0]          # score grew >= 1.5x from the views
    assert out["s05"]["rec"]["trace"]                                                                 # link edit applied, run completed
    assert [a["status"] for a in out["s06"]["rec"]["actions"]][0] == "aborted"
    assert all(not r["judge"]["inconclusive"] for r in out.values())
