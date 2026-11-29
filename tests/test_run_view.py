"""Run view: the UI joins a run's trace with its audit rows. Nothing is stored for the UI itself."""

from fastapi.testclient import TestClient

from agent import runner
from app.main import SCENARIOS, _run_view, app
from kb.gateway import service
from sources import mutate

STATUS = lambda view: [s["status"] for s in view["steps"]]  # noqa: E731


def _decide_all(run, approver="head_product", reject=()):
    for aid in run["waiting"]["action_ids"]:
        service.decide_action(approver, aid, aid not in reject, "")
    return runner.resume(run["run_id"])


def test_paused_run_shows_the_approval_step_as_paused_and_selected():
    run = runner.start("pm")
    view = _run_view(run)
    assert STATUS(view) == ["done", "done", "done", "pause", "todo", "todo"]
    assert view["selected"] == 3                       # the focal moment is the human decision
    assert view["steps"][3]["denied"] == []


def test_refused_decision_is_attributed_to_the_approval_step():
    run = runner.start("pm")
    try:
        service.decide_action("pm", run["waiting"]["action_ids"][0], True)   # proposer cannot approve
    except service.PolicyDenied:
        pass
    steps = _run_view(runner.status(run["run_id"]))["steps"]
    denied = steps[3]["denied"]
    assert denied and denied[0]["event"] == "approval" and "separation_of_duties" in denied[0]["rule"]


def test_finished_run_has_every_step_done_and_execute_rows_attributed():
    run = runner.start("pm")
    run = _decide_all(run)
    view = _run_view(run)
    assert STATUS(view)[-3:] == ["done", "done", "done"]
    assert any(r["event"] == "action_executed" for r in view["steps"][4]["audit"])
    assert not any(r["event"] == "action_executed" for r in view["steps"][0]["audit"])


def test_policy_deny_marks_propose_failed_and_skips_approval_and_execute():
    run = runner.start("sales_rep")
    view = _run_view(run)
    assert STATUS(view)[:2] == ["done", "done"]
    assert view["steps"][2]["status"] == "bad" and view["steps"][2]["denied"]
    assert view["steps"][3]["status"] == "skip" and view["steps"][4]["status"] == "skip"
    assert view["selected"] == 2


def test_verify_then_act_abort_marks_execute_failed():
    run = runner.start("pm")
    mutate.set_epic_priority("PROD-311", "P2")           # Jira changes while the run is paused
    run = _decide_all(run)
    view = _run_view(run)
    assert view["steps"][4]["status"] == "bad"
    assert any(r["decision"] == "abort" for r in view["steps"][4]["denied"])


def test_pages_render_with_nav_and_scenarios():
    client = TestClient(app)
    html = client.get("/").text
    for s in SCENARIOS.values():
        assert s["title"] in html
    assert 'aria-current="page"' in html and "Roadmap agent" in html
    for path in ("/gateways", "/ask"):
        assert 'href="/"' in client.get(path).text


def test_run_endpoint_starts_in_background_and_polling_shows_progress():
    import re
    import time

    client = TestClient(app)
    first = client.post("/agent/run", data={"persona": "sales_rep", "scenario": "deny"}).text
    assert 'class="stepper"' in first and 'id="idchip"' in first and "Sam" in first      # chip shows who runs
    run_id = re.search(r"run-[0-9a-f]{8}", first).group(0)
    out = first
    for _ in range(100):                                    # the graph runs in a thread; poll like the browser does
        if "hx-trigger=\"every 1s\"" not in out:
            break
        time.sleep(0.1)
        out = client.get(f"/agent/run/{run_id}?persona=sales_rep&scenario=deny").text
    assert "every 1s" not in out and "Denied" in out        # polling stops once the run has finished


def test_data_panel_explains_what_is_filtered_for_each_persona():
    client = TestClient(app)
    assert "deals visible" in client.get("/panel/data?persona=sales_rep").text
    assert "amounts masked" in client.get("/panel/data?persona=eng_ic").text
    assert "no rows visible" in client.get("/panel/data?persona=hr_bp").text
    assert "Same question, four people" in client.get("/panel/compare?persona=pm").text


def test_scenario_click_shows_a_preview_and_does_not_start_a_run():
    client = TestClient(app)
    before = runner._running.copy()
    html = client.get("/scenario/happy").text
    assert "What will happen" in html and "Run agent as Paola" in html and "run-" not in html
    assert runner._running == before                       # nothing was started by looking at a scenario
    assert "Do this first" not in html


def test_memo_markdown_is_rendered_and_escaped():
    from app.main import render_md

    out = str(render_md("## Review\n- **SSO** leads <script>alert(1)</script>\n- second\n\nPlain `code`."))
    assert "<h5>Review</h5>" in out and "<strong>SSO</strong>" in out and "<li>second</li>" in out and "<code>code</code>" in out
    assert "<script>" not in out and "&lt;script&gt;" in out


def test_abort_scenario_locks_decisions_until_jira_is_changed():
    client = TestClient(app)
    run = runner.start("pm")
    from app.main import JIRA_TOUCHED

    JIRA_TOUCHED.discard(run["run_id"])
    locked = client.get(f"/agent/run/{run['run_id']}?persona=pm&scenario=abort").text
    assert "Do this first" in locked and locked.count("disabled") >= 2 and "Locked until Jira is changed" in locked
    unlocked = client.post(f"/agent/run/{run['run_id']}/jira", data={"scenario": "abort"}).text
    assert "Jira changed." in unlocked and "Locked until Jira" not in unlocked
    happy = client.get(f"/agent/run/{run['run_id']}?persona=pm&scenario=happy").text
    assert "Do this first" not in happy                     # the banner belongs to the abort scenario only


def test_reset_answers_with_a_note_and_clears_the_run_view():
    out = TestClient(app).post("/reset").text
    assert "Demo reset" in out and 'hx-swap-oob="innerHTML:#run"' in out and "No run yet" in out


def test_preview_warns_when_earlier_runs_used_the_demo_data():
    client = TestClient(app)
    assert "The demo data has been used" not in client.get("/scenario/abort").text       # fresh world
    run = runner.start("pm")
    _decide_all(run, reject={a for a in run["waiting"]["action_ids"][1:]})                # leaves executed + rejected actions
    html = client.get("/scenario/abort").text
    assert "The demo data has been used" in html and "Reset data and run as Paola" in html and "Run on current data" in html


def test_fresh_run_resets_the_demo_data_before_starting():
    import re
    import time

    client = TestClient(app)
    run = runner.start("pm")
    _decide_all(run, reject={a for a in run["waiting"]["action_ids"][1:]})
    first = client.post("/agent/run", data={"persona": "pm", "scenario": "abort", "fresh": "1"}).text
    assert "Resetting the demo data first" in first
    run_id = re.search(r"run-[0-9a-f]{8}", first).group(0)
    for _ in range(300):                                    # reset + ingestion + the graph up to the pause
        out = client.get(f"/agent/run/{run_id}?persona=pm&scenario=abort").text
        if "Do this first" in out:
            break
        time.sleep(0.1)
    assert "Do this first" in out and "The demo data has been used" not in client.get("/scenario/abort").text
