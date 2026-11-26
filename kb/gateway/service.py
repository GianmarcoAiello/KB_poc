"""The access layer: every read tool and action the gateway exposes.

All functions take a `Caller` and enforce policy *before* returning data:
row filtering by ACL, masking by overlay, agent-scope checks, and audit.
`mcp_server.py` exposes these functions over MCP; nothing else reaches gold.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from kb.config import DEMAND_CUSTOMER_WEIGHT, DEMAND_LOST_WEIGHT, GAP_SCORE_THRESHOLD
from kb.connectors.sources import JiraIssueConnector
from kb.db import dumps, loads, now, session
from kb.gateway import audit
from kb.gateway.mcp_client import call_tool_sync
from kb.gateway.policy import Caller, can_see, check_action, check_approver, check_tool, sees_commercial
from kb.pipeline.gold import fts_query

STALE_AFTER_MINUTES = 15
COMMERCIAL_PROPS = {"amount_eur"}


class PolicyDenied(Exception):
    def __init__(self, rule: str):
        super().__init__(rule)
        self.rule = rule


# ── helpers ──────────────────────────────────────────────────────────────────
def _guard(conn, caller: Caller, tool: str, args: dict) -> None:
    ok, rule = check_tool(caller, tool)
    audit.log(conn, caller, "tool_call", tool, "allow" if ok else "deny", rule, args)
    if not ok:
        raise PolicyDenied(rule)


def _freshness(conn) -> dict:
    last = conn.execute("SELECT max(at) AS at FROM pipeline_event WHERE layer='run'").fetchone()["at"]
    stale = True
    if last:
        age = datetime.now(timezone.utc) - datetime.strptime(last, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
        stale = age.total_seconds() > STALE_AFTER_MINUTES * 60
    return {"as_of": last, "stale_data_warning": stale}


def _present(caller: Caller, row) -> dict | None:
    """Apply row filter + masking to one gold object."""
    if row is None or row["is_deleted"] or not can_see(caller, loads(row["acl"])):
        return None
    props = loads(row["props"])
    if not sees_commercial(caller):
        props = {k: ("***masked***" if k in COMMERCIAL_PROPS else v) for k, v in props.items()}
    return {"id": row["object_id"], "type": row["type"], "version": row["version"], "props": props}


# ── Read tools ───────────────────────────────────────────────────────────────
def get_object(caller: Caller, object_id: str) -> dict:
    with session() as conn:
        _guard(conn, caller, "get_object", {"object_id": object_id})
        obj = _present(caller, conn.execute("SELECT * FROM gold_object WHERE object_id=?", (object_id,)).fetchone())
        return {"object": obj, **_freshness(conn)} if obj else {"object": None, "reason": "not found or not visible"}


def neighbors(caller: Caller, object_id: str) -> dict:
    with session() as conn:
        _guard(conn, caller, "neighbors", {"object_id": object_id})
        out = []
        for link in conn.execute("SELECT * FROM gold_link WHERE src=? OR dst=?", (object_id, object_id)):
            other_id = link["dst"] if link["src"] == object_id else link["src"]
            other = _present(caller, conn.execute("SELECT * FROM gold_object WHERE object_id=?", (other_id,)).fetchone())
            if other:  # links to invisible objects are not revealed
                out.append({"src": link["src"], "rel": link["rel"], "dst": link["dst"],
                            "confidence": link["confidence"], "status": link["status"], "other": other})
        return {"object_id": object_id, "links": out, **_freshness(conn)}


def feature_demand(caller: Caller, top: int = 10) -> dict:
    """Governed metric: demand per feature request, computed only from rows the caller may see."""
    with session() as conn:
        _guard(conn, caller, "feature_demand", {"top": top})
        agg: dict[str, dict] = {}
        for r in conn.execute("SELECT * FROM view_demand_input"):
            if not can_see(caller, loads(r["acl"])):
                continue
            a = agg.setdefault(r["feature_request_id"], {"weighted_open_eur": 0.0, "lost_eur": 0.0,
                                                         "customers": set(), "deals": []})
            a["weighted_open_eur"] += r["weighted_open_eur"]
            a["lost_eur"] += r["lost_eur"]
            a["customers"].add(r["customer_id"])
            a["deals"].append(f"{r['deal_id']}@v{r['deal_version']}")
        rows = []
        for fr_id, a in agg.items():
            fr = loads(conn.execute("SELECT props FROM gold_object WHERE object_id=?", (fr_id,)).fetchone()["props"])
            epic = conn.execute(
                "SELECT o.props FROM gold_link l JOIN gold_object o ON o.object_id=l.src "
                "WHERE l.rel='implements' AND l.dst=? AND l.status='confirmed' AND o.is_deleted=0", (fr_id,)).fetchone()
            doc = conn.execute(
                "SELECT o.object_id, o.props FROM gold_link l JOIN gold_object o ON o.object_id=l.src "
                "WHERE l.rel='describes' AND l.dst=? AND o.is_deleted=0", (fr_id,)).fetchone()
            score = a["weighted_open_eur"] + DEMAND_LOST_WEIGHT * a["lost_eur"] + DEMAND_CUSTOMER_WEIGHT * len(a["customers"])
            e = loads(epic["props"]) if epic else None
            row = {
                "feature_request_id": fr_id, "title": fr["title"], "score": round(score),
                "weighted_open_eur": round(a["weighted_open_eur"]), "lost_eur": round(a["lost_eur"]),
                "customers": len(a["customers"]), "evidence": sorted(a["deals"]),
                "epic": {"key": e["key"], "priority": e["priority"], "status": e["status"]} if e else None,
                "doc": {"id": doc["object_id"], "status": loads(doc["props"])["status"]} if doc else None,
            }
            if not sees_commercial(caller):
                row.update(score="***masked***", weighted_open_eur="***masked***", lost_eur="***masked***")
                row["_rank"] = score  # ordering only; never returned
            rows.append(row)
        rows.sort(key=lambda r: -(r.get("_rank") or r["score"]))
        for r in rows:
            r.pop("_rank", None)
        return {"metric": "feature_demand", "definition": "weighted_open + 0.5*lost_12m + 10k*customers",
                "rows": rows[:top], **_freshness(conn)}


def roadmap_gaps(caller: Caller) -> dict:
    """Feature requests whose demand is above threshold but that are unplanned or low priority."""
    demand = feature_demand(caller, top=100)
    with session() as conn:
        _guard(conn, caller, "roadmap_gaps", {})
    gaps = []
    for r in demand["rows"]:
        score = r["score"] if isinstance(r["score"], (int, float)) else None
        if score is not None and score < GAP_SCORE_THRESHOLD:
            continue
        if r["epic"] is None:
            gaps.append({**r, "gap": "unplanned"})
        elif r["epic"]["priority"] >= 3 and r["epic"]["status"] != "DONE":
            gaps.append({**r, "gap": "under_prioritized"})
    return {"gaps": gaps, "threshold": GAP_SCORE_THRESHOLD, "as_of": demand["as_of"],
            "stale_data_warning": demand["stale_data_warning"]}


def search(caller: Caller, query: str, limit: int = 5) -> dict:
    """BM25 keyword search over document sections, filtered by ACL (no embeddings in the POC)."""
    with session() as conn:
        _guard(conn, caller, "search", {"query": query})
        q = fts_query(query)
        hits = []
        if q:
            for r in conn.execute(
                "SELECT doc_id, doc_version, section, title, snippet(view_search, 4, '[', ']', '…', 12) AS snip, "
                "bm25(view_search) AS score, acl FROM view_search WHERE view_search MATCH ? ORDER BY score LIMIT 50", (q,)
            ):
                if can_see(caller, loads(r["acl"])):
                    hits.append({"doc": f"{r['doc_id']}@v{r['doc_version']}", "title": r["title"],
                                 "section": r["section"], "snippet": r["snip"], "bm25": round(r["score"], 3)})
        return {"query": query, "hits": hits[:limit]}


def live_get_epic(caller: Caller, key: str) -> dict:
    """Live read-through to the source system (bypasses the copy; used before acting)."""
    with session() as conn:
        _guard(conn, caller, "live_get_epic", {"key": key})
    rec = JiraIssueConnector().get(key)
    return {"source": "jira", "live": True, "record": rec}


# ── Actions (D-032, D-033) ───────────────────────────────────────────────────
def propose_action(caller: Caller, action_type: str, params: dict, rationale: str) -> dict:
    key = hashlib.sha256(dumps({"t": action_type, "p": params, "run": caller.run_id, "u": caller.user}).encode()).hexdigest()[:16]
    with session() as conn:
        existing = conn.execute("SELECT * FROM action WHERE idempotency_key=?", (key,)).fetchone()
        if existing:  # idempotent: re-proposing returns the same action
            return _action_dict(existing)
        ok, rule = check_action(caller, action_type)
        precondition, status = {}, "pending_approval" if ok else "denied"
        if ok and action_type == "update_epic_priority":
            # actions never rely on unconfirmed links (D-022)
            link = conn.execute("SELECT status FROM gold_link WHERE src=? AND rel='implements' AND dst=?",
                                (f"epic:{params['epic_key']}", params.get("feature_request_id"))).fetchone()
            if not link or link["status"] != "confirmed":
                status, rule = "denied", "link_not_confirmed: epic↔feature request link missing or pending review"
            else:
                live = JiraIssueConnector().get(params["epic_key"]) or {}
                precondition = {"priority": live.get("priority"), "updated": live.get("updated")}
        action_id = "act-" + key[:8]
        conn.execute(
            "INSERT INTO action (action_id, run_id, type, params, rationale, requested_by, agent, status, precondition,"
            " idempotency_key, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (action_id, caller.run_id, action_type, dumps(params), rationale, caller.user, caller.agent, status,
             dumps(precondition), key, now(), now()),
        )
        if status == "denied":
            conn.execute("UPDATE action SET decision_note=? WHERE action_id=?", (rule, action_id))
        audit.log(conn, caller, "action_proposed", action_type, "allow" if status != "denied" else "deny", rule,
                  {"action_id": action_id, "params": params, "precondition": precondition})
        return _action_dict(conn.execute("SELECT * FROM action WHERE action_id=?", (action_id,)).fetchone())


def decide_action(approver: str, action_id: str, approve: bool, note: str = "") -> dict:
    """Human decision from the approval inbox (not callable by agents)."""
    with session() as conn:
        a = conn.execute("SELECT * FROM action WHERE action_id=?", (action_id,)).fetchone()
        caller = Caller(user=approver, run_id=a["run_id"])
        if a["status"] != "pending_approval":
            return _action_dict(a)
        ok, rule = check_approver(approver, a["type"])
        if not ok:
            audit.log(conn, caller, "approval", a["type"], "deny", rule, {"action_id": action_id})
            raise PolicyDenied(rule)
        status = "approved" if approve else "rejected"
        conn.execute("UPDATE action SET status=?, decided_by=?, decision_note=?, updated_at=? WHERE action_id=?",
                     (status, approver, note, now(), action_id))
        audit.log(conn, caller, "approval", a["type"], status, rule, {"action_id": action_id, "note": note})
        return _action_dict(conn.execute("SELECT * FROM action WHERE action_id=?", (action_id,)).fetchone())


def execute_action(caller: Caller, action_id: str) -> dict:
    """Verify-then-act, then execute via the target's MCP server, on behalf of the requesting user."""
    with session() as conn:
        a = conn.execute("SELECT * FROM action WHERE action_id=?", (action_id,)).fetchone()
        if a["status"] == "executed":
            return _action_dict(a)  # idempotent
        if a["status"] != "approved":
            return _action_dict(a)
        params, pre = loads(a["params"]), loads(a["precondition"])
        if a["type"] == "update_epic_priority":
            live = JiraIssueConnector().get(params["epic_key"]) or {}
            if (live.get("priority"), live.get("updated")) != (pre.get("priority"), pre.get("updated")):
                note = f"verify-then-act: source changed since proposal (was {pre}, now priority={live.get('priority')})"
                conn.execute("UPDATE action SET status='aborted', result=?, updated_at=? WHERE action_id=?",
                             (dumps({"reason": note}), now(), action_id))
                audit.log(conn, caller, "action_aborted", a["type"], "abort", "verify_then_act", {"action_id": action_id})
                return _action_dict(conn.execute("SELECT * FROM action WHERE action_id=?", (action_id,)).fetchone())
            result = call_tool_sync("jira", "update_issue_priority",
                                    {"key": params["epic_key"], "priority": params["new_priority"],
                                     "on_behalf_of": a["requested_by"]})
        else:  # create_epic
            result = call_tool_sync("jira", "create_epic",
                                    {"summary": params["summary"], "description": params.get("description", ""),
                                     "priority": params.get("priority", "P2"), "on_behalf_of": a["requested_by"]})
        conn.execute("UPDATE action SET status='executed', result=?, updated_at=? WHERE action_id=?",
                     (dumps(result), now(), action_id))
        audit.log(conn, caller, "action_executed", a["type"], "executed", "approved+verified",
                  {"action_id": action_id, "result": result})
        return _action_dict(conn.execute("SELECT * FROM action WHERE action_id=?", (action_id,)).fetchone())


def list_actions(run_id: str | None = None) -> list[dict]:
    with session() as conn:
        q = "SELECT * FROM action" + (" WHERE run_id=?" if run_id else "") + " ORDER BY created_at"
        return [_action_dict(r) for r in conn.execute(q, (run_id,) if run_id else ())]


def _action_dict(r) -> dict:
    d = dict(r)
    for k in ("params", "precondition", "result"):
        d[k] = loads(d[k])
    return d
