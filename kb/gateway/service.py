"""The access layer: every read tool and action the gateway exposes.

All functions take a `Caller` and enforce policy *before* returning data:
row filtering by ACL, masking by overlay, agent-scope checks, and audit.
`mcp_server.py` exposes these functions over MCP; nothing else reaches gold.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from kb.config import ACTION_TYPES, LIVE_READS, DEMAND_CUSTOMER_WEIGHT, DEMAND_LOST_WEIGHT, GAP_SCORE_THRESHOLD
from kb.db import dumps, loads, now, session
from kb.gateway import audit
from kb.gateway.connections import ConnectionDenied
from kb.gateway.mcp_client import call_external_sync
from kb.gateway.policy import (Caller, can_see, check_action, check_approver, check_execute, check_tool,
                               sees_commercial)
from kb.pipeline import silver
from kb.pipeline.gold import fts_query

STALE_AFTER_MINUTES = 15
COMMERCIAL_PROPS = {"amount_eur"}


class PolicyDenied(Exception):
    def __init__(self, rule: str):
        super().__init__(rule)
        self.rule = rule


# ── helpers ──────────────────────────────────────────────────────────────────
def _deny(conn, caller: Caller, event: str, tool: str, rule: str, detail: dict) -> None:
    """Record the denial and commit it *before* raising: session() rolls back on exceptions,
    and a denied attempt must never disappear from the audit trail."""
    audit.log(conn, caller, event, tool, "deny", rule, detail)
    conn.commit()
    raise PolicyDenied(rule)


def _guard(conn, caller: Caller, tool: str, args: dict) -> None:
    ok, rule = check_tool(caller, tool)
    if not ok:
        _deny(conn, caller, "tool_call", tool, rule, args)
    audit.log(conn, caller, "tool_call", tool, "allow", rule, args)


def _freshness(conn) -> dict:
    last = conn.execute("SELECT max(at) AS at FROM pipeline_event WHERE layer='run'").fetchone()["at"]
    stale = True
    if last:
        age = datetime.now(timezone.utc) - datetime.strptime(last, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
        stale = age.total_seconds() > STALE_AFTER_MINUTES * 60
    return {"as_of": last, "stale_data_warning": stale}


def _mask(caller: Caller, props: dict) -> dict:
    if sees_commercial(caller):
        return props
    return {k: ("***masked***" if k in COMMERCIAL_PROPS else v) for k, v in props.items()}


def _visible(caller: Caller, row) -> bool:
    return row is not None and not row["is_deleted"] and can_see(caller, loads(row["acl"]))


def _present(caller: Caller, row) -> dict | None:
    """Apply row filter + masking to one gold object."""
    if not _visible(caller, row):
        return None
    return {"id": row["object_id"], "type": row["type"], "version": row["version"], "props": _mask(caller, loads(row["props"]))}


def _gold(conn, object_id: str):
    return conn.execute("SELECT * FROM gold_object WHERE object_id=?", (object_id,)).fetchone()


# ── Read tools ───────────────────────────────────────────────────────────────
def get_object(caller: Caller, object_id: str) -> dict:
    with session() as conn:
        _guard(conn, caller, "get_object", {"object_id": object_id})
        obj = _present(caller, conn.execute("SELECT * FROM gold_object WHERE object_id=?", (object_id,)).fetchone())
        return {"object": obj, **_freshness(conn)} if obj else {"object": None, "reason": "not found or not visible"}


def neighbors(caller: Caller, object_id: str) -> dict:
    with session() as conn:
        _guard(conn, caller, "neighbors", {"object_id": object_id})
        if not _visible(caller, _gold(conn, object_id)):  # no probing of invisible objects
            return {"object_id": object_id, "links": [], "reason": "not found or not visible", **_freshness(conn)}
        out = []
        for link in conn.execute("SELECT * FROM gold_link WHERE src=? OR dst=?", (object_id, object_id)):
            other_id = link["dst"] if link["src"] == object_id else link["src"]
            other = _present(caller, conn.execute("SELECT * FROM gold_object WHERE object_id=?", (other_id,)).fetchone())
            if other:  # links to invisible objects are not revealed
                out.append({"src": link["src"], "rel": link["rel"], "dst": link["dst"],
                            "confidence": link["confidence"], "status": link["status"], "other": other})
        return {"object_id": object_id, "links": out, **_freshness(conn)}


MASKED = "***masked***"


def _demand_rows(conn, caller: Caller) -> list[dict]:
    """Demand per feature request from the rows the caller may see, with NUMERIC values, best first.

    No masking here: policy decisions (thresholds, gaps) must not depend on whether the caller may see amounts.
    The tools that return rows call `_mask_amounts` at the very end."""
    agg: dict[str, dict] = {}
    for r in conn.execute("SELECT * FROM view_demand_input"):
        if not can_see(caller, loads(r["acl"])):
            continue
        a = agg.setdefault(r["feature_request_id"], {"weighted_open_eur": 0.0, "lost_eur": 0.0,
                                                     "customers": set(), "deals": []})
        a["weighted_open_eur"] += r["weighted_open_eur"]
        a["lost_eur"] += r["lost_eur"]
        if r["customer_id"]:           # a deal whose account is gone has no customer: do not count None
            a["customers"].add(r["customer_id"])
        a["deals"].append(f"{r['deal_id']}@v{r['deal_version']}")
    rows = []
    for fr_id, a in agg.items():
        fr = loads(conn.execute("SELECT props FROM gold_object WHERE object_id=?", (fr_id,)).fetchone()["props"])
        epic = conn.execute(
            "SELECT o.* FROM gold_link l JOIN gold_object o ON o.object_id=l.src "
            "WHERE l.rel='implements' AND l.dst=? AND l.status='confirmed' AND o.is_deleted=0", (fr_id,)).fetchone()
        doc = conn.execute(
            "SELECT o.* FROM gold_link l JOIN gold_object o ON o.object_id=l.src "
            "WHERE l.rel='describes' AND l.dst=? AND o.is_deleted=0", (fr_id,)).fetchone()
        score = a["weighted_open_eur"] + DEMAND_LOST_WEIGHT * a["lost_eur"] + DEMAND_CUSTOMER_WEIGHT * len(a["customers"])
        # Linked objects are policy-checked too: a visible deal must not leak an invisible epic or doc.
        epic_hidden = epic is not None and not _visible(caller, epic)
        e = loads(epic["props"]) if epic and not epic_hidden else None
        doc = doc if doc and _visible(caller, doc) else None
        rows.append({
            "feature_request_id": fr_id, "title": fr["title"], "score": round(score),
            "weighted_open_eur": round(a["weighted_open_eur"]), "lost_eur": round(a["lost_eur"]),
            "customers": len(a["customers"]), "evidence": sorted(a["deals"]),
            "epic": {"key": e["key"], "priority": e["priority"], "status": e["status"]} if e else None,
            "epic_hidden": epic_hidden,
            "doc": {"id": doc["object_id"], "status": loads(doc["props"])["status"]} if doc else None,
        })
    rows.sort(key=lambda r: -r["score"])
    return rows


def _mask_amounts(caller: Caller, rows: list[dict]) -> list[dict]:
    """Hide commercial values from callers outside the commercial groups. Order and counts are kept."""
    if sees_commercial(caller):
        return rows
    return [{**r, "score": MASKED, "weighted_open_eur": MASKED, "lost_eur": MASKED} for r in rows]


def feature_demand(caller: Caller, top: int = 10) -> dict:
    """Governed metric: demand per feature request, computed only from rows the caller may see."""
    with session() as conn:
        _guard(conn, caller, "feature_demand", {"top": top})
        rows = _demand_rows(conn, caller)[:top]
        return {"metric": "feature_demand", "definition": "weighted_open + 0.5*lost_12m + 10k*customers",
                "rows": _mask_amounts(caller, rows), **_freshness(conn)}


def roadmap_gaps(caller: Caller) -> dict:
    """Feature requests whose demand is above threshold but that are unplanned or low priority.

    The threshold is applied to the real score, whoever asks: a caller who may not see amounts must get the
    same list of gaps as one who may (only the amounts in the output are masked)."""
    with session() as conn:
        _guard(conn, caller, "roadmap_gaps", {})     # first: a denied call must compute and audit nothing else
        rows = _demand_rows(conn, caller)
        fresh = _freshness(conn)
    gaps = []
    for r in rows:
        if r["score"] < GAP_SCORE_THRESHOLD:
            continue
        if r["epic_hidden"]:  # an epic exists but this caller can't see it: not a gap they can judge
            continue
        if r["epic"] is None:
            gaps.append({**r, "gap": "unplanned"})
        elif r["epic"]["priority"] >= 3 and r["epic"]["status"] != "DONE":
            gaps.append({**r, "gap": "under_prioritized"})
    return {"gaps": _mask_amounts(caller, gaps), "threshold": GAP_SCORE_THRESHOLD, "as_of": fresh["as_of"],
            "stale_data_warning": fresh["stale_data_warning"]}


def search(caller: Caller, query: str, limit: int = 5) -> dict:
    """BM25 keyword search over document sections, filtered by ACL (no embeddings in the POC)."""
    with session() as conn:
        _guard(conn, caller, "search", {"query": query})
        q = fts_query(query)
        hits = []
        if q:
            for r in conn.execute(
                "SELECT doc_id, doc_version, section, title, snippet(view_search, 4, '[', ']', '…', 12) AS snip, "
                "bm25(view_search) AS score, acl FROM view_search WHERE view_search MATCH ? ORDER BY score", (q,)
            ):  # filter while iterating: a fixed pre-filter LIMIT could drop every permitted hit
                if can_see(caller, loads(r["acl"])):
                    hits.append({"doc": f"{r['doc_id']}@v{r['doc_version']}", "title": r["title"],
                                 "section": r["section"], "snippet": r["snip"], "bm25": round(r["score"], 3)})
                    if len(hits) >= limit:
                        break
        out = {"query": query, "hits": hits}
        if not hits:  # same wording whether nothing exists or nothing is permitted: no existence leak
            out["reason"] = "no matching document is visible to you (documents you may not read are never listed)"
        return out


_SILVER_TO_SOURCE = {table: key for key, (table, _) in silver.TABLES.items()}
READ_PRINCIPAL = "kb-gateway-read"   # registry principal for agents' live reads (writes use "action-gateway")


def _external(caller: Caller, principal: str, server: str, tool: str, args: dict) -> dict:
    """The only way the KB gateway reaches a source system: through the MCP gateway registry, which
    checks the principal and the allow-list and audits the call. A denial surfaces as a policy denial."""
    try:
        return call_external_sync(caller, server, tool, args, principal)
    except ConnectionDenied as exc:  # already audited by the registry (event `mcp_gateway`)
        raise PolicyDenied(exc.rule) from exc


def _typed(source_key: tuple, source_id: str, payload: dict) -> dict:
    """Vendor answer (raw record + source-native permissions) -> the same typed columns silver holds."""
    cols = silver.TABLES[source_key][1](payload["record"], payload["permissions"])
    rec = {k: (loads(v) if k in ("acl", "labels", "pii", "sections") else v) for k, v in cols.items()}
    rec["source_id"] = source_id
    return rec


def _live_record(caller: Caller, principal: str, gold_row) -> dict | None:
    """Generic read-through for ANY ontology object: the gold lineage says which source record it
    came from, `config.LIVE_READS` says which registry server/tool reads it, and the same silver
    normalizer types it. One function for every object type: no per-object live tools."""
    if gold_row is None:
        return None
    table, source_id = loads(gold_row["lineage"])[0].split("@")[0].split(":", 1)
    source_key = _SILVER_TO_SOURCE.get(table)
    if source_key is None:
        return None  # derived objects (e.g. FeatureRequest) have no single source record
    read = LIVE_READS[source_key]
    payload = _external(caller, principal, read["server"], read["get"], {read["arg"]: source_id})
    if payload["record"] is None:
        return {"deleted_at_source": True, "acl": loads(gold_row["acl"])}
    return _typed(source_key, source_id, payload)


def _live_present(caller: Caller, rec: dict) -> dict | None:
    """Live ACL check, then the same masking as any other read (and PII redaction of free text, as in gold)."""
    if not can_see(caller, rec.get("acl", [])):
        return None
    rec = {k: v for k, v in rec.items() if k not in ("acl", "pii")}
    if rec.get("note_text"):
        rec["note_text"] = silver.redact_pii(rec["note_text"])
    return _mask(caller, rec)


def live_get(caller: Caller, object_id: str) -> dict:
    """Live read-through to the source system (bypasses the copy; used before acting).
    The live record is checked against its *live* ACL and masked like any other read."""
    with session() as conn:
        _guard(conn, caller, "live_get", {"object_id": object_id})
        gold_row = _gold(conn, object_id)
    # outside the session: the registry call writes its own audit row
    rec = _live_record(caller, READ_PRINCIPAL, gold_row)
    rec = _live_present(caller, rec) if rec else None
    if rec is None:
        return {"object_id": object_id, "live": True, "record": None, "reason": "not found or not visible"}
    return {"object_id": object_id, "live": True, "record": rec}


def live_search(caller: Caller, source: str, query: str, limit: int = 5) -> dict:
    """Live free-text search in a source system (`source` = a registry server such as "jira").
    Same path as live_get: registry call, live ACL, masking. Sources without a search tool, or
    unknown ones, are denied by the registry allow-list (and audited), not special-cased here."""
    with session() as conn:
        _guard(conn, caller, "live_search", {"source": source, "query": query})
    source_key, read = next(((k, r) for k, r in LIVE_READS.items() if r["server"] == source and "search" in r), (None, None))
    search_cfg = read["search"] if read else {"tool": "search", "id_prefix": ""}
    payload = _external(caller, READ_PRINCIPAL, source, search_cfg["tool"], {"query": query, "limit": limit})
    hits = []
    for hit in payload["hits"]:
        rec = _typed(source_key, hit["record"][read["arg"]], hit)
        rec = _live_present(caller, rec)
        if rec:
            hits.append({"object_id": f"{search_cfg['id_prefix']}:{rec['source_id']}", "record": rec})
    return {"source": source, "query": query, "live": True, "hits": hits}


# ── Actions (D-032, D-033) ───────────────────────────────────────────────────
# Generic: everything action-specific (target tool, argument mapping, what to verify,
# which link must be confirmed) is declared in config.ACTION_TYPES.
def _fmt(template: str, params: dict) -> str:
    return template.format(**{k: v for k, v in params.items() if v is not None})


def _snapshot(conn, caller: Caller, spec: dict, params: dict) -> dict:
    rec = _live_record(caller, "action-gateway", _gold(conn, _fmt(spec["verify"]["object_id"], params))) or {}
    return {f: rec.get(f) for f in spec["verify"]["fields"]}


def propose_action(caller: Caller, action_type: str, params: dict, rationale: str) -> dict:
    key = hashlib.sha256(dumps({"t": action_type, "p": params, "run": caller.run_id, "u": caller.user}).encode()).hexdigest()[:16]
    with session() as conn:
        existing = conn.execute("SELECT * FROM action WHERE idempotency_key=?", (key,)).fetchone()
        if existing:  # idempotent: re-proposing returns the same action (and is still audited)
            audit.log(conn, caller, "action_proposed", action_type, "replay", "idempotency_key",
                      {"action_id": existing["action_id"]})
            return _action_dict(existing)
        ok, rule = check_action(caller, action_type)
        spec = ACTION_TYPES.get(action_type, {})
        precondition, status = {}, "denied"
        if ok:
            status = "approved" if spec["level"] == "auto" else "pending_approval"
            try:
                link = spec.get("requires_link")
                if link:
                    row = conn.execute("SELECT status FROM gold_link WHERE src=? AND rel=? AND dst=?",
                                       (_fmt(link["src"], params), link["rel"], _fmt(link["dst"], params))).fetchone()
                    if not row or row["status"] != "confirmed":
                        status, rule = "denied", f"link_not_confirmed: {link['rel']} link missing or pending review"
                if status != "denied" and spec.get("verify"):
                    precondition = _snapshot(conn, caller, spec, params)
            except KeyError as exc:
                status, rule = "denied", f"invalid_params: missing {exc}"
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
        if a is None:
            _deny(conn, Caller(user=approver), "approval", "", "unknown_action_id", {"action_id": action_id})
        caller = Caller(user=approver, run_id=a["run_id"])
        if a["status"] != "pending_approval":
            return _action_dict(a)
        ok, rule = check_approver(approver, a["type"], a["requested_by"])
        if not ok:
            _deny(conn, caller, "approval", a["type"], rule, {"action_id": action_id})
        status = "approved" if approve else "rejected"
        conn.execute("UPDATE action SET status=?, decided_by=?, decision_note=?, updated_at=? WHERE action_id=?",
                     (status, approver, note, now(), action_id))
        audit.log(conn, caller, "approval", a["type"], status, rule, {"action_id": action_id, "note": note})
        return _action_dict(conn.execute("SELECT * FROM action WHERE action_id=?", (action_id,)).fetchone())


def _set_status(conn, action_id: str, status: str, result: dict) -> dict:
    conn.execute("UPDATE action SET status=?, result=?, updated_at=? WHERE action_id=?",
                 (status, dumps(result), now(), action_id))
    conn.commit()
    return _action_dict(conn.execute("SELECT * FROM action WHERE action_id=?", (action_id,)).fetchone())


def execute_action(caller: Caller, action_id: str) -> dict:
    """Verify-then-act, then execute via the target's MCP server, on behalf of the requesting user.

    At-most-once: the action is atomically claimed (approved -> executing) before the external
    call, so concurrent or repeated calls cannot write twice. If the process dies mid-call the
    action stays `executing` and needs reconciliation against the target, never a blind retry."""
    with session() as conn:
        a = conn.execute("SELECT * FROM action WHERE action_id=?", (action_id,)).fetchone()
        if a is None:
            _deny(conn, caller, "action_execute", "", "unknown_action_id", {"action_id": action_id})
        ok, rule = check_execute(caller, dict(a))
        if not ok:
            _deny(conn, caller, "action_execute", a["type"], rule, {"action_id": action_id})
        claimed = conn.execute("UPDATE action SET status='executing', updated_at=? WHERE action_id=? AND status='approved'",
                               (now(), action_id)).rowcount
        conn.commit()
        if not claimed:  # already executed / executing / not approved: idempotent no-op
            return _action_dict(conn.execute("SELECT * FROM action WHERE action_id=?", (action_id,)).fetchone())
        spec, params, pre = ACTION_TYPES[a["type"]], loads(a["params"]), loads(a["precondition"])
        if spec.get("verify"):
            live = _snapshot(conn, caller, spec, params)
            if live != pre:
                note = f"verify-then-act: source changed since proposal (was {pre}, now {live})"
                audit.log(conn, caller, "action_aborted", a["type"], "abort", "verify_then_act", {"action_id": action_id})
                return _set_status(conn, action_id, "aborted", {"reason": note})
        server, tool = spec["target"]
        args = {arg: params.get(param, "") for arg, param in spec["args"].items()}
        try:
            result = call_external_sync(caller, server, tool, {**args, "on_behalf_of": a["requested_by"]})
        except Exception as exc:  # noqa: BLE001 - any target failure is recorded, not retried blindly
            audit.log(conn, caller, "action_failed", a["type"], "error", type(exc).__name__, {"action_id": action_id})
            return _set_status(conn, action_id, "failed", {"error": str(exc)})
        audit.log(conn, caller, "action_executed", a["type"], "executed", "approved+verified",
                  {"action_id": action_id, "result": result})
        return _set_status(conn, action_id, "executed", result)


def list_actions(run_id: str | None = None) -> list[dict]:
    with session() as conn:
        q = "SELECT * FROM action" + (" WHERE run_id=?" if run_id else "") + " ORDER BY created_at"
        return [_action_dict(r) for r in conn.execute(q, (run_id,) if run_id else ())]


def _action_dict(r) -> dict:
    d = dict(r)
    for k in ("params", "precondition", "result"):
        d[k] = loads(d[k])
    return d
