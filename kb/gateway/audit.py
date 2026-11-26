"""Append-only audit trail (D-042): one row per tool call, policy decision,
approval and action, with the object versions that were read."""

from __future__ import annotations

from kb.db import dumps, now


def log(conn, caller, event: str, tool: str = "", decision: str = "", rule: str = "", detail=None) -> None:
    conn.execute(
        "INSERT INTO audit (at, run_id, user, agent, event, tool, decision, rule, detail) VALUES (?,?,?,?,?,?,?,?,?)",
        (now(), caller.run_id, caller.user, caller.agent, event, tool, decision, rule, dumps(detail or {})),
    )
