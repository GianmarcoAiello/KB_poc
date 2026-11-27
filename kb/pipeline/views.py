"""SERVING VIEWS — rebuildable projections of gold, recomputed via lineage.

`view_demand_input` holds one row per (feature request, deal) with the deal's
contribution to demand and the deal's ACL. Metrics are aggregated from it at
query time *after* row filtering, so every persona gets numbers computed only
from what they are allowed to see (design document §5.2).

Lineage-driven maintenance: each row records the deal version it was computed
from. When gold reports a changed/deleted deal or feature request, only the
affected rows are recomputed (no full rebuild).
"""

from __future__ import annotations

from kb.db import dumps, loads, now
from kb.pipeline.events import log_event


def _affected_deals(conn, changed: set[str]) -> set[str]:
    deals = {o for o in changed if o.startswith("deal:")}
    frs = [o for o in changed if o.startswith("fr:")]
    for fr in frs:  # deals currently or previously contributing to a changed feature request
        deals |= {r["src"] for r in conn.execute("SELECT src FROM gold_link WHERE rel='signals' AND dst=?", (fr,))}
        deals |= {r["deal_id"] for r in conn.execute("SELECT deal_id FROM view_demand_input WHERE feature_request_id=?", (fr,))}
    return deals


def recompute(conn, run_id: str, changed: set[str]) -> None:
    for deal_id in sorted(_affected_deals(conn, changed)):
        old = conn.execute("SELECT feature_request_id, deal_version FROM view_demand_input WHERE deal_id=?", (deal_id,)).fetchall()
        conn.execute("DELETE FROM view_demand_input WHERE deal_id=?", (deal_id,))
        deal = conn.execute("SELECT * FROM gold_object WHERE object_id=? AND is_deleted=0", (deal_id,)).fetchone()
        if deal is None:
            for o in old:
                log_event(conn, run_id, "views", f"view_demand_input:{o['feature_request_id']}|{deal_id}", "purge",
                          f"was computed from {deal_id}@v{o['deal_version']}")
            continue
        p = loads(deal["props"])
        customer = conn.execute("SELECT dst FROM gold_link WHERE src=? AND rel='for'", (deal_id,)).fetchone()
        for link in conn.execute(
            "SELECT dst FROM gold_link WHERE src=? AND rel='signals' AND status='confirmed'", (deal_id,)
        ):
            weighted = p["amount_eur"] * p["stage_prob"] if p["is_open"] else 0.0
            lost = p["amount_eur"] if p["is_lost"] else 0.0
            conn.execute(
                "INSERT INTO view_demand_input VALUES (?,?,?,?,?,?,?,?)",
                (link["dst"], deal_id, deal["version"], customer["dst"] if customer else None,
                 round(weighted, 2), round(lost, 2), deal["acl"], now()),
            )
            log_event(conn, run_id, "views", f"view_demand_input:{link['dst']}|{deal_id}", "recompute",
                      f"from {deal_id}@v{deal['version']} weighted={weighted:,.0f} lost={lost:,.0f}")


def snapshot(conn) -> list[dict]:
    """Debug helper: full content of the demand view."""
    return [dict(r) | {"acl": loads(r["acl"])} for r in conn.execute("SELECT * FROM view_demand_input")]


__all__ = ["recompute", "snapshot", "dumps"]
