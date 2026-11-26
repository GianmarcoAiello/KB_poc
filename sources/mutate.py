"""Simulate the outside world: reset the mock source systems and change them.

These functions edit the *source systems*, never the knowledge base. The KB only
learns about a change on the next ingestion run, exactly as in production.

CLI:  uv run python -m sources.mutate reset
      uv run python -m sources.mutate amount 006A1 200000
      uv run python -m sources.mutate delete 006A3
      uv run python -m sources.mutate add-deal 006A9 001K4 200000 "Needs audit log export for regulators"
      uv run python -m sources.mutate epic-priority PROD-311 P2
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from datetime import datetime, timezone

from kb.config import CHECKPOINT_PATH, DB_PATH, LIVE_SOURCES, SEED_SOURCES


def _ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def reset() -> None:
    """Restore pristine sources and wipe the knowledge base and agent state."""
    if LIVE_SOURCES.exists():
        shutil.rmtree(LIVE_SOURCES)
    shutil.copytree(SEED_SOURCES, LIVE_SOURCES, ignore=shutil.ignore_patterns("seed.sql"))
    jira_db = LIVE_SOURCES / "jira" / "jira.sqlite"
    with sqlite3.connect(jira_db) as conn:
        conn.executescript((SEED_SOURCES / "jira" / "seed.sql").read_text())
    for path in (DB_PATH, CHECKPOINT_PATH):
        for suffix in ("", "-wal", "-shm"):
            p = path.with_name(path.name + suffix)
            if p.exists():
                p.unlink()


# ── CRM ──────────────────────────────────────────────────────────────────────
def _opps_path():
    return LIVE_SOURCES / "crm" / "opportunities.json"


def _edit_opps(fn) -> None:
    opps = json.loads(_opps_path().read_text())
    opps = fn(opps)
    _opps_path().write_text(json.dumps(opps, indent=2))


def set_deal_amount(deal_id: str, amount: float) -> None:
    def fn(opps):
        for o in opps:
            if o["Id"] == deal_id:
                o["Amount"], o["LastModifiedDate"] = str(int(amount)), _ts()
        return opps
    _edit_opps(fn)


def delete_deal(deal_id: str) -> None:
    _edit_opps(lambda opps: [o for o in opps if o["Id"] != deal_id])


def add_deal(deal_id: str, account_id: str, amount: float, note: str, stage: str = "Negotiation") -> None:
    def fn(opps):
        opps.append({
            "Id": deal_id, "AccountId": account_id, "Amount": str(int(amount)), "CurrencyIsoCode": "EUR",
            "StageName": stage, "Notes__c": note, "LostReason__c": None,
            "OwnerRole": "EMEA_Sales", "SharedWith": ["Product_Viewers", "Eng_Viewers"], "LastModifiedDate": _ts(),
        })
        return opps
    _edit_opps(fn)


# ── Jira ─────────────────────────────────────────────────────────────────────
def jira_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(LIVE_SOURCES / "jira" / "jira.sqlite")
    conn.row_factory = sqlite3.Row
    return conn


def set_epic_priority(key: str, priority: str) -> None:
    with jira_conn() as c:
        c.execute("UPDATE issue SET priority = ?, updated = ? WHERE key = ?", (priority, _ts(), key))


def create_epic(summary: str, description: str, priority: str, labels: str = "") -> str:
    with jira_conn() as c:
        nums = [int(r[0].split("-")[1]) for r in c.execute("SELECT key FROM issue WHERE key LIKE 'PROD-%'")]
        key = f"PROD-{max([399, *nums]) + 1}"  # max+1, not count: no collision after a delete
        c.execute(
            "INSERT INTO issue VALUES (?, 'PROD', 'Epic', ?, ?, 'Backlog', ?, ?, ?)",
            (key, summary, description, priority, labels, _ts()),
        )
    return key


if __name__ == "__main__":
    cmd, *args = sys.argv[1:] or ["reset"]
    {
        "reset": lambda: reset(),
        "amount": lambda: set_deal_amount(args[0], float(args[1])),
        "delete": lambda: delete_deal(args[0]),
        "add-deal": lambda: add_deal(args[0], args[1], float(args[2]), args[3]),
        "epic-priority": lambda: set_epic_priority(args[0], args[1]),
    }[cmd]()
    print(f"source mutation applied: {cmd} {' '.join(args)}")
