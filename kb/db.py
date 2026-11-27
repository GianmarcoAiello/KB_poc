"""SQLite schema for every layer of the knowledge base.

One file keeps the POC easy to inspect (`sqlite3 data/kb.sqlite`). In production
each block maps to a different store (see design document §12).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from kb.config import DATA_DIR, DB_PATH

SCHEMA = """
-- ── Connector state: last seen content hash per source record (snapshot diff) ──
CREATE TABLE IF NOT EXISTS connector_state (
  source TEXT, object TEXT, source_id TEXT, content_hash TEXT,
  PRIMARY KEY (source, object, source_id)
);

-- ── BRONZE: immutable, append-only envelopes ────────────────────────────────
CREATE TABLE IF NOT EXISTS bronze (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT, object TEXT, source_id TEXT, op TEXT,          -- create | update | delete
  extracted_at TEXT, content_hash TEXT, acl_raw TEXT, payload TEXT
);  -- idempotency: the writer skips an event equal to the record's LATEST envelope (bronze.py)
CREATE INDEX IF NOT EXISTS bronze_by_record ON bronze (source, object, source_id, seq);

-- ── SILVER: one typed table per source object, SCD2 history ─────────────────
CREATE TABLE IF NOT EXISTS silver_crm_account (
  source_id TEXT, version INTEGER, valid_from TEXT, valid_to TEXT, is_deleted INTEGER,
  name TEXT, name_normalized TEXT, country TEXT, segment TEXT, acl TEXT, bronze_seq INTEGER,
  PRIMARY KEY (source_id, version)
);
CREATE TABLE IF NOT EXISTS silver_crm_opportunity (
  source_id TEXT, version INTEGER, valid_from TEXT, valid_to TEXT, is_deleted INTEGER,
  account_id TEXT, amount_eur REAL, currency_original TEXT, stage TEXT, stage_prob REAL,
  is_open INTEGER, is_lost INTEGER, note_text TEXT, acl TEXT, pii TEXT, bronze_seq INTEGER,
  PRIMARY KEY (source_id, version)
);
CREATE TABLE IF NOT EXISTS silver_jira_issue (
  source_id TEXT, version INTEGER, valid_from TEXT, valid_to TEXT, is_deleted INTEGER,
  issue_type TEXT, summary TEXT, description TEXT, status TEXT, priority INTEGER,
  labels TEXT, source_updated TEXT, acl TEXT, bronze_seq INTEGER,
  PRIMARY KEY (source_id, version)
);
CREATE TABLE IF NOT EXISTS silver_doc (
  source_id TEXT, version INTEGER, valid_from TEXT, valid_to TEXT, is_deleted INTEGER,
  title TEXT, space TEXT, status TEXT, target_quarter TEXT, sections TEXT, acl TEXT, bronze_seq INTEGER,
  PRIMARY KEY (source_id, version)
);

-- ── GOLD: the ontology (objects + links), versioned, with effective ACL and lineage ──
CREATE TABLE IF NOT EXISTS gold_object (
  object_id TEXT PRIMARY KEY, type TEXT, version INTEGER, is_deleted INTEGER,
  props TEXT, acl TEXT, lineage TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS gold_link (
  src TEXT, rel TEXT, dst TEXT, confidence REAL, status TEXT,  -- confirmed | pending_review
  method TEXT, lineage TEXT, updated_at TEXT,
  PRIMARY KEY (src, rel, dst)
);

-- ── AI facts cache: (prompt_version, input_hash) -> output (facts with provenance) ──
CREATE TABLE IF NOT EXISTS ai_fact (
  task TEXT, prompt_version TEXT, input_hash TEXT, model TEXT, output TEXT, created_at TEXT,
  PRIMARY KEY (task, prompt_version, input_hash)
);

-- ── SERVING VIEWS (rebuildable): per-deal demand contributions + doc search ──
CREATE TABLE IF NOT EXISTS view_demand_input (
  feature_request_id TEXT, deal_id TEXT, deal_version INTEGER, customer_id TEXT,
  weighted_open_eur REAL, lost_eur REAL, acl TEXT, computed_at TEXT,
  PRIMARY KEY (feature_request_id, deal_id)
);
CREATE VIRTUAL TABLE IF NOT EXISTS view_search USING fts5(
  doc_id UNINDEXED, doc_version UNINDEXED, section, title, body, acl UNINDEXED
);

-- ── Pipeline events: what each run changed, layer by layer (shown in the UI) ──
CREATE TABLE IF NOT EXISTS pipeline_event (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, at TEXT,
  layer TEXT, key TEXT, action TEXT, detail TEXT
);

-- ── Access layer: actions, audit, agent memory ──────────────────────────────
CREATE TABLE IF NOT EXISTS action (
  action_id TEXT PRIMARY KEY, run_id TEXT, type TEXT, params TEXT, rationale TEXT,
  requested_by TEXT, agent TEXT, status TEXT,   -- denied | pending_approval | approved | rejected | executed | aborted
  precondition TEXT, idempotency_key TEXT UNIQUE, decided_by TEXT, decision_note TEXT,
  result TEXT, created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS audit (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, run_id TEXT, user TEXT, agent TEXT,
  event TEXT, tool TEXT, decision TEXT, rule TEXT, detail TEXT
);
-- Model gateway stand-in: one row per LLM call (D-095). Tokens are provider-reported when available.
CREATE TABLE IF NOT EXISTS llm_calls (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, role TEXT, model TEXT, run_id TEXT,
  prompt_tokens INTEGER, completion_tokens INTEGER, tokens_estimated INTEGER,
  latency_ms INTEGER, status TEXT   -- ok | error | blocked (per-run call cap)
);
CREATE INDEX IF NOT EXISTS llm_calls_by_run ON llm_calls (run_id);
-- Investigator (ReAct) agent: one row per question, one row per step of its trajectory (D-096).
CREATE TABLE IF NOT EXISTS agent_run (
  run_id TEXT PRIMARY KEY, agent TEXT, user TEXT, question TEXT,
  status TEXT,   -- running | answered | step_limit | llm_cap | error
  answer TEXT, citations TEXT, started_at TEXT, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS agent_step (
  run_id TEXT, step INTEGER, thought TEXT, tool TEXT, args TEXT,   -- tool 'final_answer' ends a run
  status TEXT,   -- ok | denied | error | repeat
  result TEXT, latency_ms INTEGER, at TEXT, PRIMARY KEY (run_id, step)
);
CREATE TABLE IF NOT EXISTS agent_memory (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, user TEXT, kind TEXT, content TEXT, at TEXT
);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def session():
    """Open a connection, commit on success, always close."""
    conn = connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def dumps(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def loads(value):
    return json.loads(value) if value else None
