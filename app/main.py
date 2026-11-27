"""Single-page demo UI (FastAPI + htmx).

    uv run uvicorn app.main:app --reload    ->  http://localhost:8000

The UI is a *thin* client: it calls the pipeline, the agent runner and the
gateway exactly like any other consumer would. It holds no business logic.
"""

from __future__ import annotations

import threading
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from agent import investigator, runner
from kb import config, model_gateway
from kb.db import loads, session
from kb.gateway import service
from kb.gateway.connections import registry
from kb.gateway.policy import Caller, visible_tools
from kb.pipeline.run import run as run_pipeline
from sources import mutate

app = FastAPI(title="Agent-ready knowledge platform — POC")
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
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


def _ctx(request: Request, **kw) -> dict:
    if "run" in kw:  # action cards always show live gateway status, not the paused graph state
        kw["actions"] = service.list_actions(kw["run"]["run_id"])
    return {"request": request, "personas": config.PERSONAS, "mutations": MUTATIONS, **kw}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if not config.DB_PATH.exists():
        mutate.reset()
        run_pipeline()
    return templates.TemplateResponse(request, "index.html", _ctx(request))


# ── Outside world + pipeline ─────────────────────────────────────────────────
@app.post("/reset", response_class=HTMLResponse)
def reset(request: Request):
    mutate.reset()
    runner._graph = None  # agent state store was wiped
    result = run_pipeline()
    return HTMLResponse(f"<div class='note'>Sources reset, full ingestion: {result}</div>", headers=REFRESH)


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
def agent_run(request: Request, persona: str = Form(...)):
    state = runner.start(persona)
    return templates.TemplateResponse(request, "run.html", _ctx(request, run=state, persona=persona), headers=REFRESH)


@app.post("/actions/{action_id}/decide", response_class=HTMLResponse)
def decide(request: Request, action_id: str, run_id: str = Form(...), decision: str = Form(...),
           approver: str = Form(...), note: str = Form("")):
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
    if state["waiting"] and not pending:
        state = runner.resume(run_id)
        run_pipeline()  # executed actions changed Jira: pull the change back in (closing the loop)
    return templates.TemplateResponse(request, "run.html", _ctx(request, run=state, error=error,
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
    return templates.TemplateResponse(request, "data.html", _ctx(
        request, demand=demand, gaps=gaps, events=events, counts=counts, deals=deals, persona=persona))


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
@app.get("/gateways", response_class=HTMLResponse)
def gateways(request: Request):
    with session() as conn:
        denied = [dict(r) for r in conn.execute(
            "SELECT * FROM audit WHERE event='mcp_gateway' AND decision='deny' ORDER BY seq DESC LIMIT 10")]
    agents = [{"name": n, "tools": visible_tools(n), "action_types": a["action_types"]} for n, a in config.AGENTS.items()]
    return templates.TemplateResponse(request, "gateways.html", {
        "request": request, "connections": [c.public() for c in registry().connections.values()],
        "denied": denied, "agents": agents, "llm": model_gateway.summary(), "provider": config.LLM_PROVIDER})
