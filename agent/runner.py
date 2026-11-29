"""Start and resume agent runs. Used by the UI, the scenario CLI and tests."""

from __future__ import annotations

import threading
import uuid

from langgraph.types import Command

from agent.roadmap_agent import build_graph

_graph = None
_graph_lock = threading.Lock()   # request threads and run threads may all ask for the graph at once


def graph():
    global _graph
    with _graph_lock:
        if _graph is None:
            _graph = build_graph()
        return _graph


def _cfg(run_id: str) -> dict:
    return {"configurable": {"thread_id": run_id}}


_running: dict[str, threading.Thread] = {}   # runs executing in a background thread (UI polls their checkpoints)
_preparing: set[str] = set()                 # runs whose thread is still preparing (e.g. resetting the demo data)


def status(run_id: str) -> dict:
    if run_id in _preparing:  # the data stores may be wiped right now: do not touch the checkpointer
        return {"run_id": run_id, "values": {}, "waiting": None, "running": True, "preparing": True, "done": False}
    snap = graph().get_state(_cfg(run_id))
    waiting = [i.value for t in snap.tasks for i in t.interrupts]
    t = _running.get(run_id)
    running = bool(t and t.is_alive())
    if t and not running:
        _running.pop(run_id, None)
    return {"run_id": run_id, "values": snap.values, "waiting": waiting[0] if waiting else None,
            "running": running, "done": not snap.next and not running and bool(snap.values)}


def _spawn(run_id: str, fn) -> None:
    t = threading.Thread(target=fn, daemon=True)
    _running[run_id] = t
    t.start()


def start_async(user: str, prepare=None) -> str:
    """Start a run in the background and return its id at once. The graph checkpoints after every node,
    so `status()` shows the steps finished so far while the run is still going.
    `prepare` runs first in the same thread (the UI uses it to reset the demo data)."""
    run_id = "run-" + uuid.uuid4().hex[:8]
    if prepare:
        _preparing.add(run_id)

    def work():
        if prepare:
            try:
                prepare()
            finally:
                _preparing.discard(run_id)
        graph().invoke({"user": user, "run_id": run_id, "trace": []}, _cfg(run_id))

    _spawn(run_id, work)
    return run_id


def resume_async(run_id: str, after=None) -> None:
    """Continue a paused run in the background; `after` runs once the graph has finished (e.g. re-ingestion)."""
    def work():
        graph().invoke(Command(resume=True), _cfg(run_id))
        if after:
            after()
    _spawn(run_id, work)


def start(user: str) -> dict:
    run_id = "run-" + uuid.uuid4().hex[:8]
    graph().invoke({"user": user, "run_id": run_id, "trace": []}, _cfg(run_id))
    return status(run_id)


def resume(run_id: str) -> dict:
    """Continue a run paused at the approval step (decisions are already recorded in the gateway)."""
    graph().invoke(Command(resume=True), _cfg(run_id))
    return status(run_id)
