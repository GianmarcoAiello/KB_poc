"""SILVER — per-source, cleaned, typed truth with full history (SCD2).

Deterministic transforms only (no AI here):
* typing and normalization (currency -> EUR, stage -> enum + probability, "P3" -> 3)
* source-native permissions -> company groups (D-031)
* PII tagging of free text
* a minimal data contract (records that break it are quarantined, not loaded)
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from kb.config import FX_TO_EUR, SOURCE_ROLE_TO_GROUP, SPACE_EXTRA_GROUPS, STAGE_PROBABILITY
from kb.db import dumps, loads, now
from kb.pipeline.events import log_event

LEGAL_SUFFIXES = r"\b(s\.?p\.?a\.?|ltd|gmbh|ab|inc|llc|srl)\b\.?"
PII_PATTERNS = {"email": r"[\w.+-]+@[\w-]+\.[\w.]+", "phone": r"\+?\d[\d\s-]{8,}\d"}


CONTRACTS = {c["source"]: c for c in (yaml.safe_load(f.read_text())
             for f in (Path(__file__).parent.parent / "connectors" / "contracts").glob("*.yaml"))}
# Tombstones keep keys, ACL and structured fields (for history) but drop free text, which may hold PII.
FREE_TEXT_COLUMNS = {"note_text", "description", "sections", "pii"}


class ContractViolation(Exception):
    pass


def redact_pii(text: str) -> str:
    for kind, rx in PII_PATTERNS.items():
        text = re.sub(rx, f"[{kind}]", text or "")
    return text


def check_contract(source: str, obj: str, payload: dict) -> None:
    """Declarative part of the source contract: required fields per object (connectors/contracts/*.yaml)."""
    missing = [f for f in CONTRACTS.get(source, {}).get("required_fields", {}).get(obj, []) if payload.get(f) in (None, "")]
    if missing:
        raise ContractViolation(f"missing required fields {missing}")


def _groups(principals: list[str]) -> list[str]:
    return sorted({SOURCE_ROLE_TO_GROUP[p] for p in principals if p in SOURCE_ROLE_TO_GROUP})


def normalize_name(name: str) -> str:
    return re.sub(r"\s+", " ", re.sub(LEGAL_SUFFIXES, "", name.lower())).strip(" .")


# ── Per-object normalizers: raw payload + raw ACL -> typed silver columns ────
def _account(p: dict, acl: dict) -> dict:
    return {
        "name": p["Name"], "name_normalized": normalize_name(p["Name"]),
        "country": p.get("BillingCountry"), "segment": p.get("Segment__c"),
        "acl": dumps(_groups([acl["owner_role"], *acl.get("shared_with", [])])),
    }


def _opportunity(p: dict, acl: dict) -> dict:
    try:
        amount = float(p["Amount"])
    except (TypeError, ValueError) as exc:
        raise ContractViolation(f"Amount not numeric: {p.get('Amount')!r}") from exc
    if p.get("CurrencyIsoCode") not in FX_TO_EUR:
        raise ContractViolation(f"Unknown currency {p.get('CurrencyIsoCode')!r}")
    stage = p["StageName"].upper().replace(" ", "_")
    note = p.get("Notes__c") or p.get("LostReason__c") or ""
    pii = [k for k, rx in PII_PATTERNS.items() if re.search(rx, note)]
    return {
        "account_id": p["AccountId"], "amount_eur": round(amount * FX_TO_EUR[p["CurrencyIsoCode"]], 2),
        "currency_original": p["CurrencyIsoCode"], "stage": stage, "stage_prob": STAGE_PROBABILITY.get(stage, 0.0),
        "is_open": int(not stage.startswith("CLOSED")), "is_lost": int(stage == "CLOSED_LOST"),
        "note_text": note, "pii": dumps(pii),
        "acl": dumps(_groups([acl["owner_role"], *acl.get("shared_with", [])])),
    }


def _issue(p: dict, acl: dict) -> dict:
    return {
        "issue_type": p["issue_type"], "summary": p["summary"], "description": p["description"],
        "status": p["status"].upper().replace(" ", "_"), "priority": int(p["priority"].lstrip("P")),
        "labels": dumps([lbl for lbl in (p.get("labels") or "").split(",") if lbl]),
        "source_updated": p["updated"], "acl": dumps(_groups(acl["project_groups"])),
    }


def _doc(p: dict, acl: dict) -> dict:
    sections, current = [], None
    for line in p["body_markdown"].splitlines():
        if line.startswith("# "):
            current = {"section": line[2:].strip(), "text": ""}
            sections.append(current)
        elif current is not None:
            current["text"] = (current["text"] + " " + line.strip()).strip()
    groups = _groups(acl["space_permissions"]) + SPACE_EXTRA_GROUPS.get(acl.get("space"), [])
    return {
        "title": p["title"], "space": p.get("space"), "status": (p.get("status") or "").upper(),
        "target_quarter": p.get("target_quarter"), "sections": dumps(sections), "acl": dumps(sorted(set(groups))),
    }


TABLES = {
    ("crm", "Account"): ("silver_crm_account", _account),
    ("crm", "Opportunity"): ("silver_crm_opportunity", _opportunity),
    ("jira", "Issue"): ("silver_jira_issue", _issue),
    ("wiki", "Page"): ("silver_doc", _doc),
}


def current(conn, table: str, source_id: str):
    return conn.execute(f"SELECT * FROM {table} WHERE source_id=? AND valid_to IS NULL", (source_id,)).fetchone()


def _scd2_write(conn, table: str, source_id: str, cols: dict | None, bronze_seq: int) -> int:
    """Close the current version and open a new one. cols=None writes a tombstone version."""
    ts = now()
    prev = current(conn, table, source_id)
    version = (prev["version"] + 1) if prev else 1
    if prev:
        conn.execute(f"UPDATE {table} SET valid_to=? WHERE source_id=? AND version=?", (ts, source_id, prev["version"]))
    if cols is None:  # tombstone: last known structured values, free text dropped, flagged deleted
        cols = {k: (None if k in FREE_TEXT_COLUMNS else prev[k]) for k in prev.keys()
                if k not in ("source_id", "version", "valid_from", "valid_to", "is_deleted", "bronze_seq")} if prev else {}
        deleted = 1
    else:
        deleted = 0
    row = {"source_id": source_id, "version": version, "valid_from": ts, "valid_to": None,
           "is_deleted": deleted, **cols, "bronze_seq": bronze_seq}
    conn.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
    return version


def apply(conn, run_id: str, bronze_seqs: list[int]) -> list[tuple[str, str, str]]:
    """Transform new bronze envelopes into silver. Returns changed keys:
    (silver_table, source_id, op)."""
    changed = []
    for seq in bronze_seqs:
        b = conn.execute("SELECT * FROM bronze WHERE seq=?", (seq,)).fetchone()
        table, normalize = TABLES[(b["source"], b["object"])]
        try:
            if b["op"] == "delete":
                cols = None
            else:
                payload = loads(b["payload"])
                check_contract(b["source"], b["object"], payload)
                try:
                    cols = normalize(payload, loads(b["acl_raw"]))
                except (KeyError, TypeError, ValueError, AttributeError) as exc:  # malformed record: never abort the run
                    raise ContractViolation(f"malformed record: {type(exc).__name__} {exc}") from exc
        except ContractViolation as exc:
            # quarantine: keep bronze, skip silver, alert owner; the last good silver version stays current
            log_event(conn, run_id, "silver", f"{table}:{b['source_id']}", "quarantined", str(exc))
            continue
        version = _scd2_write(conn, table, b["source_id"], cols, seq)
        changed.append((table, b["source_id"], b["op"]))
        log_event(conn, run_id, "silver", f"{table}:{b['source_id']}", b["op"], f"v{version}")
    return changed
