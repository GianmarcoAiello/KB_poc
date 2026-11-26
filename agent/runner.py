"""Start and resume agent runs. Used by the UI, the scenario CLI and tests."""

from __future__ import annotations

import uuid

from langgraph.types import Command

from agent.roadmap_agent import build_graph

_graph = None


def graph():
    global _graph
    if _graph is None:
        _graph = build_graph()
    return _graph


def _cfg(run_id: str) -> dict:
    return {"configurable": {"thread_id": run_id}}


def status(run_id: str) -> dict:
    snap = graph().get_state(_cfg(run_id))
    waiting = [i.value for t in snap.tasks for i in t.interrupts]
    return {"run_id": run_id, "values": snap.values, "waiting": waiting[0] if waiting else None,
            "done": not snap.next}


def start(user: str) -> dict:
    run_id = "run-" + uuid.uuid4().hex[:8]
    graph().invoke({"user": user, "run_id": run_id, "trace": []}, _cfg(run_id))
    return status(run_id)


def resume(run_id: str) -> dict:
    """Continue a run paused at the approval step (decisions are already recorded in the gateway)."""
    graph().invoke(Command(resume=True), _cfg(run_id))
    return status(run_id)
