"""Single-page demo UI (FastAPI + htmx).

    uv run uvicorn app.main:app --reload    ->  http://localhost:8000

The UI is a *thin* client: it calls the pipeline, the agent runner and the
gateway exactly like any other consumer would. It holds no business logic.
"""

from __future__ import annotations

import html as _html
import re
import threading
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from agent import investigator, runner
from kb import config, model_gateway
from kb.db import loads, session
from kb.gateway import service
from kb.gateway.connections import PRINCIPALS, registry
from kb.gateway.policy import Caller, visible_tools
from kb.pipeline.run import run as run_pipeline
from sources import mutate

if config.LLM_PROVIDER != "fake" and not config.LLM_API_KEY:   # fail at startup, not with a 500 on the first page load
    raise SystemExit("LLM_API_KEY is not set: fill it in .env, or set LLM_PROVIDER=fake for offline mode (see README)")

app = FastAPI(title="Agent-ready knowledge platform — POC")
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


def render_md(text: str | None) -> Markup:
    """Small, safe markdown renderer for agent memos: headings, bullets, **bold**, `code`, paragraphs.

    The memo is LLM output, so everything is HTML-escaped first and only these constructs are re-introduced."""
    def inline(t: str) -> str:
        t = _html.escape(t)
        t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
        return re.sub(r"`(.+?)`", r"<code>\1</code>", t)

    out, items, para = [], [], []

    def flush():
        nonlocal items, para
        if items:
            out.append("<ul>" + "".join(f"<li>{inline(i)}</li>" for i in items) + "</ul>")
        if para:
            out.append("<p>" + inline(" ".join(para)) + "</p>")
        items, para = [], []

    for line in (text or "").splitlines():
        if m := re.match(r"^#{1,6}\s+(.*)", line):
            flush(); out.append(f"<h5>{inline(m.group(1))}</h5>")
        elif m := re.match(r"^\s*[-*]\s+(.*)", line):
            if para:
                flush()
            items.append(m.group(1))
        elif not line.strip():
            flush()
        else:
            if items:
                flush()
            para.append(line.strip())
    flush()
    return Markup("".join(out))


templates.env.filters["md"] = render_md
REFRESH = {"HX-Trigger": "refresh"}

MUTATIONS = {
    "amount": ("Deal 006A1 (ACME, SSO) amount → €250k", lambda: mutate.set_deal_amount("006A1", 250_000), True),
    "add": ("New €200k deal asking for audit log export",
            lambda: mutate.add_deal("006A9", "001K4", 200_000, "Regulator requires audit log export before go-live"), True),
    "delete": ("Delete lost deal 006A3 (Corner Pharma, SSO)", lambda: mutate.delete_deal("006A3"), True),
    "jira": ("Someone sets PROD-311 to P2 directly in Jira (KB not refreshed)",
             lambda: mutate.set_epic_priority("PROD-311", "P2"), False),
}


# Example questions for /ask: (persona, question). The last two show permission-dependent answers.
EXAMPLES = [
    ("pm", "Which customers are blocked by PROD-311, and is its status in Jira current?"),
    ("pm", "Why is deal 006A2 stalled, and what do we know about it?"),
    ("pm", "Should we raise the priority of PROD-311? Check Jira first."),
    ("sales_rep", "How many days of parental leave do we offer?"),
    ("eng_ic", "What are the salary bands for engineers?"),
    ("hr_bp", "What are the salary bands for engineers?"),
]


# Scenarios of the roadmap agent (use case 1): a preset persona plus what should happen.
SCENARIOS = {
    "happy": {"title": "Happy path", "persona": "pm", "short": "Propose, approve one, reject one",
              "blurb": "The PM runs the agent. It proposes changes and pauses. The Head of Product approves one and rejects "
                       "the other; the agent re-checks Jira, executes the approved one and remembers the rejection.",
              "watch": ["The run pauses at approval and waits for a person.",
                       "Try deciding as Paola first: the system refuses and logs it.",
                       "Approve one action and reject the other as Hugo, then watch execute and report."]},
    "deny": {"title": "Policy deny", "persona": "sales_rep", "short": "Same agent, narrower permissions",
             "blurb": "The Sales rep runs the same agent. Reads are filtered to the deals they may see, and any proposed "
                      "change is denied by policy, with the rule shown.",
             "watch": ["Gather returns only what Sam may read.",
                      "Propose fails with the rule that denied it, so nothing is approved or executed."]},
    "abort": {"title": "Verify-then-act abort", "persona": "pm", "short": "Jira changes while waiting",
              "blurb": "Run as the PM but do not decide yet. Change Jira under the agent\u2019s feet, then approve: the action "
                       "gateway re-reads Jira, sees the difference and aborts.",
              "watch": ["When the run pauses, first press \u201cSomeone sets PROD-311 to P2 in Jira\u201d. The decision buttons stay locked until you do.",
                       "Then approve as Hugo: execute re-reads Jira, sees P2 instead of P3, and aborts."]},
}

# Workflow nodes in graph order: (node name used in the trace, label, one-line role, path of components).
NODES = [
    ("gather", "gather", "Reads knowledge", [("agent", "roadmap-agent"), ("gw", "KB gateway"), ("src", "KB")]),
    ("draft", "draft", "LLM decides", [("agent", "roadmap-agent"), ("gw", "Model gateway"), ("src", "LLM")]),
    ("propose", "propose", "Typed actions", [("agent", "roadmap-agent"), ("gw", "KB gateway"), ("gw", "Action gateway")]),
    ("await_approval", "approval", "Human decides", [("agent", "paused (checkpoint)"), ("gw", "Action gateway"), ("agent", "approver")]),
    ("execute", "execute", "Verify, then act", [("agent", "roadmap-agent"), ("gw", "Action gateway"), ("src", "Jira", True)]),
    ("report", "report", "Memo and memory", [("agent", "roadmap-agent"), ("gw", "KB gateway"), ("src", "Jira", True)]),
]


NODE_DOC = {
    "gather": "Reads demand, roadmap gaps, linked objects and past decisions through the KB gateway, as the run\u2019s user.",
    "draft": "The LLM decides what to propose, using the evidence and what past rejections taught it.",
    "propose": "Each proposal becomes a typed action sent to the action gateway. Policy decides whether it may go on.",
    "await_approval": "The run pauses and its state is saved. A person in the approvers group, who is not the proposer, must decide.",
    "execute": "Approved actions are re-checked against the live source, then executed on Jira.",
    "report": "The agent writes a memo from the live state and stores the outcome in long-term memory.",
}
JIRA_TOUCHED: set[str] = set()   # runs of the abort scenario where the Jira change was made


def _run_view(run: dict) -> dict:
    """Turn a checkpointed run into steps: status, plain text and the audit/LLM rows each step produced.

    The graph already records one trace entry per node, with a timestamp taken when the node ended.
    Audit rows and model-gateway calls carry the run id and a timestamp, so each belongs to the step
    whose time window contains it. Nothing here is stored or invented: it is a join over what exists."""
    v = run["values"]
    trace = {t["step"]: t for t in v.get("trace", [])}
    run_id = run["run_id"]
    with session() as conn:
        audit_rows = [dict(r) for r in conn.execute("SELECT * FROM audit WHERE run_id=? ORDER BY seq", (run_id,))]
        llm_rows = [dict(r) for r in conn.execute("SELECT * FROM llm_calls WHERE run_id=? ORDER BY seq", (run_id,))]
    ends = [trace[n]["at"] if n in trace else None for n, *_ in NODES]

    def step_of(ts: str) -> int:
        for i, end in enumerate(ends):
            if end is None or ts <= end:
                return i
        return len(NODES) - 1

    actions = v.get("actions", [])
    steps = []
    for i, (node, label, role, path) in enumerate(NODES):
        t = trace.get(node)
        status = "done" if t else "todo"
        summary = t["summary"] if t else ""
        detail = t["detail"] if t else {}
        if t is None and node == "await_approval" and run["waiting"] and "propose" in trace:
            status = "pause"
        elif t is None and run.get("running") and not run.get("preparing") and all(trace.get(n) for n, *_ in NODES[:i]) and not run["waiting"]:
            status = "run"  # first step without a trace entry while the graph is executing
        if t:
            if summary.startswith("denied") or (node == "propose" and detail.get("denials")):
                status = "bad"
            if node == "await_approval" and summary == "no approval needed":
                status = "skip"
            if node == "execute" and not any(a["status"] in ("executed", "aborted", "approved", "executing") for a in actions):
                status = "skip"  # nothing was approved: the step ran but had nothing to do
            if node == "execute" and any(a["status"] == "aborted" for a in actions):
                status = "bad"
        rows = [r for r in audit_rows if step_of(r["at"]) == i] if status != "todo" else []
        # before the pause the approval step has no trace entry: its window is "everything after propose"
        calls = [r for r in llm_rows if step_of(r["ts"]) == i]
        steps.append({"node": node, "label": label, "role": role, "doc": NODE_DOC[node], "path": path, "status": status,
                      "summary": summary,
                      "detail": detail, "audit": rows, "llm": calls,
                      "tokens": sum((c["prompt_tokens"] or 0) + (c["completion_tokens"] or 0) for c in calls),
                      "latency": sum(c["latency_ms"] or 0 for c in calls),
                      "denied": [r for r in rows if r["decision"] in ("deny", "abort")]})
    order = [s["status"] for s in steps]
    if "run" in order and "bad" not in order:
        selected = order.index("run")
    elif "bad" in order:
        selected = order.index("bad")
    elif "pause" in order:
        selected = order.index("pause")
    else:
        selected = max((i for i, s in enumerate(order) if s == "done"), default=0)
    return {"steps": steps, "selected": selected}


def _ctx(request: Request, **kw) -> dict:
    if "run" in kw:  # action cards always show live gateway status, not the paused graph state
        kw["actions"] = service.list_actions(kw["run"]["run_id"])
        kw["view"] = _run_view(kw["run"])
        kw["jira_changed"] = kw["run"]["run_id"] in JIRA_TOUCHED
    return {"request": request, "personas": config.PERSONAS, "mutations": MUTATIONS, "scenarios": SCENARIOS, **kw}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if not config.DB_PATH.exists():
        mutate.reset()
        run_pipeline()
    return templates.TemplateResponse(request, "index.html", _ctx(request))


# ── Outside world + pipeline ─────────────────────────────────────────────────
def _reset_demo() -> dict:
    mutate.reset()
    runner._graph = None  # agent state store was wiped
    JIRA_TOUCHED.clear()
    return run_pipeline()


def _demo_dirty() -> dict | None:
    """Earlier runs leave their mark: executed or rejected actions change Jira and the agent's memory.
    The scenarios assume the seeded data, so a run on used data may find nothing to propose."""
    with session() as conn:
        acted = conn.execute("SELECT count(*) FROM action WHERE status IN ('executed','aborted','rejected')").fetchone()[0]
        notes = conn.execute("SELECT count(*) FROM agent_memory").fetchone()[0]
    return {"actions": acted, "notes": notes} if acted or notes else None


@app.post("/reset", response_class=HTMLResponse)
def reset(request: Request):
    result = _reset_demo()
    # the note says it worked; the out-of-band blocks put the run view and the identity chip back to their first state
    return HTMLResponse(
        f"<div class='note'>Demo reset: sources restored and fully re-ingested ({result['bronze']} raw records, "
        f"{result['gold']} gold objects).</div>"
        "<div hx-swap-oob=\"innerHTML:#run\"><div class=\"empty\">Pick a scenario to preview its workflow, then run it.</div></div>"
        "<span id=\"idchip\" class=\"idchip\" hx-swap-oob=\"true\">No run yet</span>", headers=REFRESH)


@app.post("/ingest", response_class=HTMLResponse)
def ingest(request: Request):
    result = run_pipeline()
    return HTMLResponse(f"<div class='note'>Incremental ingestion: {result}</div>", headers=REFRESH)


@app.post("/mutate/{kind}", response_class=HTMLResponse)
def apply_mutation(kind: str):
    label, fn, then_ingest = MUTATIONS[kind]
    fn()
    msg = f"Source changed: {label}."
    if then_ingest:
        msg += f" Ingestion: {run_pipeline()}"
    else:
        msg += " The KB copy is now stale on purpose (no ingestion)."
    return HTMLResponse(f"<div class='note'>{msg}</div>", headers=REFRESH)


# ── Agent runs ───────────────────────────────────────────────────────────────
@app.post("/agent/run", response_class=HTMLResponse)
def agent_run(request: Request, persona: str = Form(...), scenario: str = Form("happy"), fresh: str = Form("")):
    # returns at once; the run view polls while it executes. `fresh` resets the demo data first, in the same thread.
    run_id = runner.start_async(persona, prepare=_reset_demo if fresh else None)
    return templates.TemplateResponse(request, "run.html", _ctx(request, run=runner.status(run_id), persona=persona,
                                                                scenario=scenario), headers=REFRESH)


@app.get("/agent/run/{run_id}", response_class=HTMLResponse)
def agent_poll(request: Request, run_id: str, persona: str = "pm", scenario: str = "happy"):
    state = runner.status(run_id)
    headers = REFRESH if not state["running"] else {}
    return templates.TemplateResponse(request, "run.html", _ctx(request, run=state, persona=persona, scenario=scenario),
                                      headers=headers)


@app.get("/scenario/{key}", response_class=HTMLResponse)
def scenario_preview(request: Request, key: str):
    """Preview of a scenario: the workflow as it will run, and what to look for. The run starts on its own button."""
    sc = SCENARIOS[key]
    steps = [{"label": label, "role": role, "doc": NODE_DOC[node], "path": path} for node, label, role, path in NODES]
    return templates.TemplateResponse(request, "preview.html", _ctx(request, key=key, sc=sc, steps=steps, persona=sc["persona"],
                                                                 dirty=_demo_dirty()))


@app.post("/agent/run/{run_id}/jira", response_class=HTMLResponse)
def agent_jira(request: Request, run_id: str, scenario: str = Form("abort")):
    """Scenario step of verify-then-act: someone edits Jira directly while the run waits (the KB copy stays stale)."""
    fn = MUTATIONS["jira"][1]
    fn()
    JIRA_TOUCHED.add(run_id)
    state = runner.status(run_id)
    return templates.TemplateResponse(request, "run.html", _ctx(request, run=state, scenario=scenario,
                                                                persona=state["values"].get("user")), headers=REFRESH)


@app.post("/actions/{action_id}/decide", response_class=HTMLResponse)
def decide(request: Request, action_id: str, run_id: str = Form(...), decision: str = Form(...),
           approver: str = Form(...), note: str = Form(""), scenario: str = Form("happy")):
    error = None
    try:
        service.decide_action(approver, action_id, decision == "approve", note)
    except service.PolicyDenied as exc:
        error = f"{approver} cannot approve: {exc.rule}"
    if investigator.is_run(run_id):  # investigator run: no paused graph; the runtime executes what was approved
        if investigator.execute_approved(run_id):
            run_pipeline()  # the executed change flows back into the KB
        return templates.TemplateResponse(request, "ask_run.html", _ctx(request, res=investigator.result(run_id), error=error),
                                          headers=REFRESH)
    state = runner.status(run_id)
    pending = [a for a in service.list_actions(run_id) if a["status"] == "pending_approval"]
    if state["waiting"] and not pending and not state["running"]:
        runner.resume_async(run_id, after=run_pipeline)  # executed actions changed Jira: pull the change back in
        state = runner.status(run_id)
    return templates.TemplateResponse(request, "run.html", _ctx(request, run=state, error=error, scenario=scenario,
                                                                persona=state["values"].get("user")), headers=REFRESH)


# ── Investigator agent (ReAct): runs in a thread, the page polls its trajectory ──
@app.get("/ask", response_class=HTMLResponse)
def ask_page(request: Request):
    if not config.DB_PATH.exists():
        mutate.reset()
        run_pipeline()
    return templates.TemplateResponse(request, "ask.html", _ctx(request, examples=EXAMPLES))


@app.post("/ask", response_class=HTMLResponse)
def ask_start(request: Request, persona: str = Form(...), question: str = Form(...)):
    run_id = investigator.begin(persona, question.strip())
    threading.Thread(target=investigator.investigate, args=(persona, question.strip(), run_id), daemon=True).start()
    return templates.TemplateResponse(request, "ask_run.html", _ctx(request, res=investigator.result(run_id)))


@app.get("/ask/{run_id}", response_class=HTMLResponse)
def ask_poll(request: Request, run_id: str):
    return templates.TemplateResponse(request, "ask_run.html", _ctx(request, res=investigator.result(run_id)))


# ── Panels ───────────────────────────────────────────────────────────────────
@app.get("/panel/data", response_class=HTMLResponse)
def panel_data(request: Request, persona: str = "pm"):
    caller = Caller(user=persona)  # human looking at the gateway directly (no agent scope)
    demand = service.feature_demand(caller, top=10)
    gaps = {g["feature_request_id"]: g["gap"] for g in service.roadmap_gaps(caller)["gaps"]}
    with session() as conn:
        events = [dict(r) for r in conn.execute("SELECT * FROM pipeline_event ORDER BY seq DESC LIMIT 40")]
        counts = {r["layer"]: r["n"] for r in conn.execute(
            "SELECT 'bronze' AS layer, count(*) AS n FROM bronze UNION ALL "
            "SELECT 'silver (opps, all versions)', count(*) FROM silver_crm_opportunity UNION ALL "
            "SELECT 'gold objects', count(*) FROM gold_object WHERE is_deleted=0 UNION ALL "
            "SELECT 'gold links', count(*) FROM gold_link UNION ALL "
            "SELECT 'view rows', count(*) FROM view_demand_input")}
        deals = [r["object_id"] for r in conn.execute("SELECT object_id FROM gold_object WHERE type='Deal' ORDER BY object_id")]
        totals = {r["feature_request_id"]: r["n"] for r in conn.execute(
            "SELECT feature_request_id, count(*) AS n FROM view_demand_input GROUP BY feature_request_id")}
    rows = demand.get("rows", [])
    vis = {"rows_visible": len(rows), "rows_total": len(totals),
           "deals_visible": sum(len(r["evidence"]) for r in rows),
           "deals_total": sum(totals.get(r["feature_request_id"], 0) for r in rows),
           "epics_hidden": sum(1 for r in rows if r.get("epic_hidden")),
           "masked": any(r["score"] == "***masked***" for r in rows)}
    return templates.TemplateResponse(request, "data.html", _ctx(
        request, demand=demand, gaps=gaps, events=events, counts=counts, deals=deals, persona=persona, vis=vis,
        groups=config.PERSONAS[persona]["groups"]))


@app.get("/panel/compare", response_class=HTMLResponse)
def panel_compare(request: Request, persona: str = "pm"):
    """The same gateway question asked as four people: what each is allowed to see."""
    cols = []
    for pid in ("pm", "sales_rep", "eng_ic", "hr_bp"):
        d = service.feature_demand(Caller(user=pid), top=4)
        cols.append({"id": pid, "name": config.PERSONAS[pid]["name"], "rows": d.get("rows", []),
                     "masked": any(r["score"] == "***masked***" for r in d.get("rows", []))})
    return templates.TemplateResponse(request, "compare.html", _ctx(request, cols=cols, persona=persona))


@app.get("/panel/lineage", response_class=HTMLResponse)
def panel_lineage(request: Request, deal: str = "006A1"):
    with session() as conn:
        bronze = [dict(r) for r in conn.execute(
            "SELECT seq, op, extracted_at, content_hash, payload FROM bronze WHERE source='crm' AND object='Opportunity' "
            "AND source_id=? ORDER BY seq", (deal,))]
        silver = [dict(r) for r in conn.execute(
            "SELECT version, valid_from, valid_to, is_deleted, amount_eur, stage, note_text, acl FROM silver_crm_opportunity "
            "WHERE source_id=? ORDER BY version", (deal,))]
        gold = conn.execute("SELECT * FROM gold_object WHERE object_id=?", (f"deal:{deal}",)).fetchone()
        links = [dict(r) for r in conn.execute("SELECT * FROM gold_link WHERE src=?", (f"deal:{deal}",))]
        view = [dict(r) for r in conn.execute("SELECT * FROM view_demand_input WHERE deal_id=?", (f"deal:{deal}",))]
        deals = [r[0] for r in conn.execute("SELECT DISTINCT source_id FROM silver_crm_opportunity ORDER BY source_id")]
    gold = dict(gold) | {"props": loads(gold["props"]), "lineage": loads(gold["lineage"])} if gold else None
    for link in links:
        link["lineage"] = loads(link["lineage"])
    return templates.TemplateResponse(request, "lineage.html", _ctx(
        request, deal=deal, deals=deals, bronze=bronze, silver=silver, gold=gold, links=links, view=view))


@app.get("/panel/audit", response_class=HTMLResponse)
def panel_audit(request: Request):
    with session() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM audit ORDER BY seq DESC LIMIT 40")]
    return templates.TemplateResponse(request, "audit.html", _ctx(request, rows=rows))


# ── Gateways: MCP gateway registry, per-agent tool visibility, model gateway usage ──
def _safe_target(target: str) -> str:
    """Show where a connection points without ever showing a secret that a URL might carry."""
    return re.sub(r"^(\w+://)[^/@]*@", r"\1", target).split("?")[0].split("#")[0]


@app.get("/gateways", response_class=HTMLResponse)
def gateways(request: Request):
    with session() as conn:
        denied = [dict(r) for r in conn.execute(
            "SELECT * FROM audit WHERE event='mcp_gateway' AND decision='deny' ORDER BY seq DESC LIMIT 10")]
        kb_denied = [dict(r) for r in conn.execute(
            "SELECT * FROM audit WHERE decision='deny' AND event NOT IN ('mcp_gateway','llm_call') ORDER BY seq DESC LIMIT 10")]
        cap_denied = [dict(r) for r in conn.execute(
            "SELECT * FROM audit WHERE event='llm_call' AND decision='deny' ORDER BY seq DESC LIMIT 5")]
    agents = [{"name": n, "tools": visible_tools(n), "action_types": a["action_types"]} for n, a in config.AGENTS.items()]
    connections = [{**c.public(), "target": _safe_target(c.target), "mock": c.transport == "in-memory"}
                   for c in registry().connections.values()]
    return templates.TemplateResponse(request, "gateways.html", {
        "request": request, "connections": connections, "principals": list(PRINCIPALS), "denied": denied,
        "kb_denied": kb_denied, "cap_denied": cap_denied, "agents": agents, "llm": model_gateway.summary(),
        "provider": config.LLM_PROVIDER})
