"""Central configuration: paths, identity model and business constants.

Everything that would come from an IdP, a policy store or a metric registry in
production is a plain constant here, so the POC stays readable.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DATA_DIR = Path(os.getenv("KB_DATA_DIR", ROOT / "data"))
DB_PATH = DATA_DIR / "kb.sqlite"            # bronze / silver / gold / views / audit / actions
CHECKPOINT_PATH = DATA_DIR / "agent_state.sqlite"  # LangGraph run state
SEED_SOURCES = ROOT / "sources" / "seed"     # pristine mock sources (committed)
LIVE_SOURCES = DATA_DIR / "sources"          # mutable copy the "source systems" serve

# --- Identity (stand-in for IdP + SCIM groups) ------------------------------
PERSONAS: dict[str, dict] = {
    "pm": {"name": "Paola (Product Manager)", "groups": ["product"]},
    "head_product": {"name": "Hugo (Head of Product)", "groups": ["product", "roadmap-approvers"]},
    "sales_rep": {"name": "Sam (Sales rep, UK)", "groups": ["sales-uk"]},
    "eng_ic": {"name": "Elena (Engineer)", "groups": ["eng"]},
    "hr_bp": {"name": "Helen (HR business partner)", "groups": ["people"]},
}

# Source-native principals -> company groups (done in silver, D-031).
SOURCE_ROLE_TO_GROUP = {
    "EMEA_Sales": "sales-emea",
    "UK_Sales": "sales-uk",
    "Product_Viewers": "product",
    "Eng_Viewers": "eng",
    "jira-engineering": "eng",
    "jira-product": "product",
    "Product": "product",
    "Engineering": "eng",
    "People": "people",      # HR wiki space (salary bands are People-only)
    "Sales": "sales-emea",  # wiki "Sales" space: both sales groups
}
SPACE_EXTRA_GROUPS = {"Sales": ["sales-uk"]}

# Narrow-only overlay: commercial amounts are masked unless the caller is in one
# of these groups, even if the row itself is visible (D-031).
COMMERCIAL_GROUPS = {"sales-emea", "sales-uk", "product", "leadership"}

# --- Agents and their scopes (user ∩ agent) ---------------------------------
AGENTS = {
    "roadmap-agent": {
        "read_tools": ["get_object", "neighbors", "feature_demand", "roadmap_gaps", "search", "live_get"],
        "action_types": ["update_epic_priority", "create_epic"],
    },
    # ReAct investigator (D-096): the LLM chooses among these tools in a loop. It may only *propose*
    # a priority change; a human approves and the runtime (never the LLM) executes it.
    "investigator-agent": {
        "read_tools": ["get_object", "neighbors", "feature_demand", "roadmap_gaps", "search", "live_get", "live_search"],
        "action_types": ["update_epic_priority"],
    },
    # read-only agent: no action types, so it never sees propose_action / execute_action
    "briefing-agent": {
        "read_tools": ["get_object", "search"],
        "action_types": [],
    },
}

# --- Action types (D-032/D-033) ----------------------------------------------
# Declarative: adding an action type is a config entry + the target MCP tool it maps to,
# not new gateway code. `level`: "auto" executes without a human, "approval" needs one
# approver from `approver_group` who is not the requester (separation of duties).
# `verify`: fields re-read from the live source and compared before acting.
ACTION_TYPES = {
    "update_epic_priority": {
        "level": "approval", "required_groups": ["product"], "approver_group": "roadmap-approvers",
        "target": ("jira", "update_issue_priority"), "args": {"key": "epic_key", "priority": "new_priority"},
        "verify": {"object_id": "epic:{epic_key}", "fields": ["priority", "source_updated"]},
        # actions never rely on unconfirmed links (D-022)
        "requires_link": {"src": "epic:{epic_key}", "rel": "implements", "dst": "{feature_request_id}"},
    },
    "create_epic": {
        "level": "approval", "required_groups": ["product"], "approver_group": "roadmap-approvers",
        "target": ("jira", "create_epic"), "args": {"summary": "summary", "description": "description", "priority": "priority"},
        "verify": None,  # nothing to re-read: creation has no prior source state
        "requires_link": None,
    },
}

# --- Live reads (D-095/D-096) ---------------------------------------------------
# How the KB gateway reads a source system live: always through the MCP gateway registry
# (connections.yaml), never by agents. (source, object) as in silver.TABLES -> registry server and read tools.
# `search` (optional) powers live_search; `id_prefix` turns a search hit back into an ontology object id.
LIVE_READS = {
    ("jira", "Issue"): {"server": "jira", "get": "get_issue", "arg": "key",
                        "search": {"tool": "search_issues", "id_prefix": "epic"}},
    ("crm", "Opportunity"): {"server": "crm", "get": "get_opportunity", "arg": "id"},
    ("crm", "Account"): {"server": "crm", "get": "get_account", "arg": "id"},
    ("wiki", "Page"): {"server": "wiki", "get": "get_page", "arg": "id"},
}
INVESTIGATOR_MAX_STEPS = int(os.getenv("INVESTIGATOR_MAX_STEPS", "8"))  # hard bound on the ReAct loop

# --- Business constants (owned by Product/Finance in production) -------------
FX_TO_EUR = {"EUR": 1.0, "GBP": 1.17, "USD": 0.92}
STAGE_PROBABILITY = {
    "QUALIFICATION": 0.1, "PROPOSAL": 0.3, "NEGOTIATION": 0.6, "CLOSED_WON": 1.0, "CLOSED_LOST": 0.0,
}
# Placeholder demand score (D-083): weighted open pipeline + λ·lost revenue + μ·#customers
DEMAND_LOST_WEIGHT = 0.5
DEMAND_CUSTOMER_WEIGHT = 10_000
GAP_SCORE_THRESHOLD = 20_000   # feature requests above this deserve roadmap attention
LINK_CONFIRM_THRESHOLD = 0.8   # links below this are "pending review" and never used for actions

# --- LLM (D-082) --------------------------------------------------------------
# Any OpenAI-compatible endpoint. Defaults point at Nous Research's inference API.
# LLM_PROVIDER=fake switches to deterministic keyword rules (no key; used by the tests).
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "openai-compatible")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_BASE_URL = os.getenv("LLM_BASE_URL") or "https://inference-api.nousresearch.com/v1"
LLM_MODEL = os.getenv("LLM_MODEL") or "openai/gpt-6-luna"
# Optional per-role overrides (cheap model for pipeline extraction, stronger one for the agent)
LLM_EXTRACTION_MODEL = os.getenv("LLM_EXTRACTION_MODEL") or LLM_MODEL
LLM_AGENT_MODEL = os.getenv("LLM_AGENT_MODEL") or LLM_MODEL

# Model gateway stand-in (D-095): role -> model, and a hard cap on LLM calls per run
# (a run is an agent run or an ingestion run). A looping agent fails loudly instead of burning budget.
LLM_ROLES = {"extraction": LLM_EXTRACTION_MODEL, "agent": LLM_AGENT_MODEL}
LLM_MAX_CALLS_PER_RUN = int(os.getenv("LLM_MAX_CALLS_PER_RUN", "60"))
