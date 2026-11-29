"""Roadmap signal agent — a workflow agent built as a LangGraph graph.

Design choice: a *workflow graph with LLM decision points*, not a free-form
ReAct loop. Steps that must always happen (read demand, check gaps, propose via
the gateway, wait for a human, verify, execute, report) are graph edges; the LLM
decides only where judgment is needed (which changes to propose, the memo).

    gather ─► draft ─► propose ─► await_approval ──(interrupt: human decides)──► execute ─► report

* All knowledge access and all actions go through the KB gateway over MCP.
* Run state is checkpointed (SQLite) so the run survives restarts and resumes
  after approval (D-040). `await_approval` has no side effects before the
  interrupt, because LangGraph re-runs the interrupted node on resume.
* Long-term memory: outcomes and rejection reasons are stored per agent and
  read back before drafting (D-041).
"""

from __future__ import annotations

import operator
import re
import sqlite3
from typing import Annotated, Literal, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import BaseModel, Field

from kb import config, llm
from kb.db import now, session
from kb.gateway import service
from kb.gateway.mcp_client import call_tool_sync

AGENT = "roadmap-agent"


class State(TypedDict, total=False):
    user: str
    run_id: str
    demand: list
    gaps: list
    context: dict
    memory: list
    proposals: list
    actions: list
    memo: str
    trace: Annotated[list, operator.add]


def _kb(state: State, tool: str, **args):
    """Every read and action goes through the gateway MCP server, with identity injected by the runtime."""
    return call_tool_sync("kb", tool, {"user": state["user"], "agent": AGENT, "run_id": state["run_id"], **args})


def _t(step: str, summary: str, **detail) -> list:
    return [{"at": now(), "step": step, "summary": summary, "detail": detail}]


# ── 1. gather: governed metrics + object context + docs ─────────────────────
def gather(state: State) -> State:
    demand = _kb(state, "feature_demand", top=10)
    if demand.get("denied"):
        return {"demand": [], "gaps": [], "context": {}, "trace": _t("gather", f"denied: {demand['rule']}")}
    gaps = _kb(state, "roadmap_gaps")["gaps"]
    context = {}
    for g in gaps:
        links = _kb(state, "neighbors", object_id=g["feature_request_id"])["links"]
        docs = _kb(state, "search", query=g["title"], limit=2)["hits"]
        context[g["feature_request_id"]] = {"links": [f"{l['src']} -{l['rel']}-> {l['dst']} ({l['status']})" for l in links],
                                            "docs": docs}
    with session() as conn:
        memory = [dict(r) for r in conn.execute(
            "SELECT kind, content, at FROM agent_memory WHERE agent=? AND user=? ORDER BY seq DESC LIMIT 10",
            (AGENT, state["user"]))]  # memory is scoped per (agent, user), D-041
    stale = " ⚠ stale data" if demand.get("stale_data_warning") else ""
    return {
        "demand": demand["rows"], "gaps": gaps, "context": context, "memory": memory,
        "trace": _t("gather", f"read demand for {len(demand['rows'])} feature requests, {len(gaps)} roadmap gaps, "
                              f"{len(memory)} memory notes (as_of {demand.get('as_of')}){stale}",
                    tools=["feature_demand", "roadmap_gaps", "neighbors", "search"], gaps=[g["title"] for g in gaps]),
    }


# ── 2. draft: the LLM decides which actions to propose ──────────────────────
class Proposal(BaseModel):
    action_type: Literal["update_epic_priority", "create_epic"]
    feature_request_id: str
    epic_key: str | None = Field(None, description="for update_epic_priority: the epic to change")
    new_priority: Literal["P1", "P2", "P3", "P4"] | None = None
    summary: str | None = Field(None, description="for create_epic: epic title")
    description: str | None = None
    rationale: str = Field(description="one or two sentences citing the evidence (amounts, customers, docs)")


class Proposals(BaseModel):
    proposals: list[Proposal]


def _rejected_at(memory: list, fr_id: str) -> float | None:
    """Score at which a past proposal for this feature request was rejected (from long-term memory)."""
    for m in memory:
        hit = re.search(rf"{re.escape(fr_id)} rejected at score=(\d+)", m["content"]) if m["kind"] == "rejection" else None
        if hit:
            return float(hit.group(1))
    return None


def _fake_draft(state: State) -> list[dict]:
    out = []
    for g in state["gaps"]:
        score = g["score"] if isinstance(g["score"], (int, float)) else 0
        past = _rejected_at(state.get("memory", []), g["feature_request_id"])
        if past is not None and score < 1.5 * past:
            continue  # learned from a past rejection; re-propose only if evidence grew materially
        if g["gap"] == "under_prioritized":
            out.append({"action_type": "update_epic_priority", "feature_request_id": g["feature_request_id"],
                        "epic_key": g["epic"]["key"], "new_priority": "P1" if score > 100_000 else "P2",
                        "rationale": f"{g['customers']} customers, score {score:,}; epic at P{g['epic']['priority']}."})
        else:
            out.append({"action_type": "create_epic", "feature_request_id": g["feature_request_id"],
                        "summary": g["title"], "description": f"Requested by {g['customers']} customers.",
                        "new_priority": "P2", "rationale": f"No epic exists; {g['customers']} customers, score {score:,}."})
    return out


def draft(state: State) -> State:
    if not state.get("gaps"):
        return {"proposals": [], "trace": _t("draft", "no roadmap gaps visible to this user: nothing to propose")}
    prompt = (
        "You are a roadmap analyst agent. Given roadmap gaps (feature requests with demand that are unplanned or "
        "under-prioritized), propose at most one action per gap: raise an existing epic's priority "
        "(update_epic_priority, P1 for very high demand, else P2) or create a new epic (create_epic). "
        "Do not repeat proposals that past decisions rejected unless the evidence grew materially since; respect their "
        "reasons. Cite evidence in rationale.\n"
        f"GAPS: {state['gaps']}\nCONTEXT: {state['context']}\nPAST DECISIONS (memory): {state.get('memory', [])}"
    )
    out = llm.invoke("agent", prompt, Proposals, run_id=state["run_id"], fake=lambda: _fake_draft(state))
    proposals = out if isinstance(out, list) else [p.model_dump() for p in out.proposals]
    return {"proposals": proposals,
            "trace": _t("draft", f"LLM drafted {len(proposals)} proposal(s)", proposals=proposals)}


# ── 3. propose: submit typed actions to the gateway (policy decides) ────────
def propose(state: State) -> State:
    actions = []
    for p in state.get("proposals", []):
        if p["action_type"] == "update_epic_priority":
            params = {"epic_key": p["epic_key"], "new_priority": p["new_priority"], "feature_request_id": p["feature_request_id"]}
        else:
            params = {"summary": p["summary"], "description": p.get("description") or "",
                      "priority": p.get("new_priority") or "P2", "feature_request_id": p["feature_request_id"]}
        actions.append(_kb(state, "propose_action", action_type=p["action_type"], params=params, rationale=p["rationale"]))
    summary = ", ".join(f"{a['action_id']}={a['status']}" for a in actions) or "none"
    return {"actions": actions, "trace": _t("propose", f"gateway decisions: {summary}",
                                            denials=[a["decision_note"] for a in actions if a["status"] == "denied"])}


# ── 4. await_approval: pause the run until a human decides ──────────────────
def await_approval(state: State) -> State:
    pending = [a["action_id"] for a in state.get("actions", []) if a["status"] == "pending_approval"]
    if pending:
        interrupt({"waiting_for": "approval", "action_ids": pending})  # run is checkpointed here
    fresh = {a["action_id"]: a for a in service.list_actions(state["run_id"])}
    actions = [fresh.get(a["action_id"], a) for a in state.get("actions", [])]
    return {"actions": actions, "trace": _t("await_approval", "resumed after human decision" if pending else "no approval needed",
                                            statuses={a["action_id"]: a["status"] for a in actions})}


# ── 5. execute: verify-then-act + execute approved actions ──────────────────
def execute(state: State) -> State:
    out, notes = [], []
    for a in state.get("actions", []):
        if a["status"] == "approved":  # gateway call: no DB transaction of ours is open meanwhile
            a = _kb(state, "execute_action", action_id=a["action_id"])
        if a["status"] == "rejected":
            fr_id = a["params"].get("feature_request_id")
            score = next((g["score"] for g in state.get("gaps", []) if g["feature_request_id"] == fr_id), 0)
            notes.append(f"{a['type']} for {fr_id} rejected at score={score if isinstance(score, (int, float)) else 0}: "
                         f"{a.get('decision_note')}")
        out.append(a)
    with session() as conn:  # memory writes after all gateway calls (avoids holding a write lock across them)
        for note in notes:
            conn.execute("INSERT INTO agent_memory (agent, user, kind, content, at) VALUES (?,?,?,?,?)",
                         (AGENT, state["user"], "rejection", note, now()))
    return {"actions": out, "trace": _t("execute", ", ".join(f"{a['action_id']}={a['status']}" for a in out) or "nothing to execute",
                                        results={a["action_id"]: a.get("result") for a in out})}


# ── 6. report: memo for the human ───────────────────────────────────────────
def _live_demand(state: State) -> tuple[list, dict]:
    """Refresh the epics this run tried to change with a live read from Jira.

    The demand rows come from the KB copy, which is stale right after an action
    (executed, or aborted because Jira changed). The memo must describe the
    source of truth, so those epics are re-read through the gateway's
    read-through tool before writing it.
    """
    keys = {a["params"]["epic_key"] for a in state.get("actions", []) if a["type"] == "update_epic_priority"}
    live = {}
    for key in sorted(keys):
        rec = (_kb(state, "live_get", object_id=f"epic:{key}") or {}).get("record") or {}
        if rec and "priority" in rec:  # same typing as the KB copy (the gateway reuses the silver normalizer)
            live[key] = {"priority": rec["priority"], "status": rec["status"]}
    demand = []
    for r in state.get("demand", []):
        if r.get("epic") and r["epic"]["key"] in live:
            r = {**r, "epic": {**r["epic"], **live[r["epic"]["key"]], "source": "live"}}
        demand.append(r)
    return demand, live


def report(state: State) -> State:
    lines = [f"- {a['type']} {a['params']}: **{a['status']}**"
             + (f" ({a.get('decision_note')})" if a.get("decision_note") else "")
             + (f" ({a['result']['reason']})" if a["status"] == "aborted" and a.get("result") else "")
             for a in state.get("actions", [])]
    demand, live = _live_demand(state)
    fallback = "Roadmap review\n\nTop demand:\n" + "\n".join(
        f"- {r['title']}: score {r['score']}, {r['customers']} customers, epic "
        + (f"{r['epic']['key']} P{r['epic']['priority']}" + (" (live)" if r["epic"].get("source") == "live" else "")
           if r["epic"] else "none")
        for r in demand[:5]) + "\n\nActions:\n" + ("\n".join(lines) or "- none")
    if not state.get("actions"):
        memo = fallback
    else:
        prompt = ("Write a short roadmap review memo (max 150 words, markdown) for the product team. "
                  "Epics marked source='live' were just re-read from Jira: their priority/status is the current "
                  "truth and overrides anything else. If an action was aborted, say why using the live state.\n"
                  f"Demand: {demand[:5]}\nActions and outcomes: {lines}")
        memo = llm.invoke("agent", prompt, run_id=state["run_id"], fake=lambda: fallback)
    with session() as conn:
        conn.execute("INSERT INTO agent_memory (agent, user, kind, content, at) VALUES (?,?,?,?,?)",
                     (AGENT, state["user"], "run_outcome", "; ".join(lines) or "no actions", now()))
    return {"memo": memo, "trace": _t("report", f"memo written (live re-read of {sorted(live) or 'no epics'}), "
                                                "outcome stored in long-term memory")}


def build_graph(checkpoint_path=None):
    g = StateGraph(State)
    for name, fn in [("gather", gather), ("draft", draft), ("propose", propose),
                     ("await_approval", await_approval), ("execute", execute), ("report", report)]:
        g.add_node(name, fn)
    g.add_edge(START, "gather")
    g.add_edge("gather", "draft")
    g.add_edge("draft", "propose")
    g.add_edge("propose", "await_approval")
    g.add_edge("await_approval", "execute")
    g.add_edge("execute", "report")
    g.add_edge("report", END)
    path = checkpoint_path or config.CHECKPOINT_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    # Runs execute in background threads while the UI polls their checkpoints: wait for locks instead of failing.
    saver = SqliteSaver(sqlite3.connect(path, check_same_thread=False, timeout=30))
    return g.compile(checkpointer=saver)
