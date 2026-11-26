"""LLM access (D-082).

Two families of calls, matching the principle "AI in the pipeline produces facts
with provenance; AI in the agent makes decisions on facts" (D-021):

* Pipeline facts (small/cheap model, cached by prompt version + input hash):
    extract_demand_signal · assign_feature_request · match_epic
* Agent decisions (stronger model): draft_proposals · write_memo  (see agent/)

Calls go to any OpenAI-compatible endpoint (LLM_BASE_URL, default Nous Research).
`LLM_PROVIDER=fake` swaps every call for a deterministic keyword implementation,
so tests and reviewers without an API key can still run the whole flow.
"""

from __future__ import annotations

import hashlib
import re
from typing import Literal

from pydantic import BaseModel, Field

from kb import config
from kb.db import dumps, loads, now

PROMPT_VERSIONS = {"extract_demand_signal": "v1", "assign_feature_request": "v1", "match_epic": "v1"}


def provider() -> str:
    return config.LLM_PROVIDER


def chat(model: str):
    """LangChain chat model for the configured OpenAI-compatible endpoint (default: Nous Research)."""
    from langchain.chat_models import init_chat_model

    if not config.LLM_API_KEY:
        raise RuntimeError("LLM_API_KEY is not set in .env (or run with LLM_PROVIDER=fake)")
    return init_chat_model(model, model_provider="openai", base_url=config.LLM_BASE_URL,
                           api_key=config.LLM_API_KEY, temperature=0,
                           use_responses_api=False)  # Chat Completions: the most widely supported API


def structured(model: str, schema):
    """Structured output via tool calling: the most portable method across OpenAI-compatible endpoints."""
    return chat(model).with_structured_output(schema, method="function_calling")


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40]


def _cached(conn, task: str, payload: dict, compute):
    """AI facts are stored with provenance: task, prompt version, model, input hash."""
    version = PROMPT_VERSIONS[task]
    model = "fake" if provider() == "fake" else config.LLM_EXTRACTION_MODEL
    key = hashlib.sha256(dumps({"model": model, **payload}).encode()).hexdigest()[:16]  # new model -> new facts
    row = conn.execute(
        "SELECT output FROM ai_fact WHERE task=? AND prompt_version=? AND input_hash=?", (task, version, key)
    ).fetchone()
    if row:
        return loads(row["output"])
    out = compute()
    conn.execute(
        "INSERT OR REPLACE INTO ai_fact VALUES (?,?,?,?,?,?)", (task, version, key, model, dumps(out), now())
    )
    return out


# ── Deterministic fallback used when LLM_PROVIDER=fake ───────────────────────
_FAKE_CAPABILITIES = [
    ("Enterprise SSO (SAML/OIDC)", ["sso", "single sign-on", "saml", "oidc"]),
    ("Audit log export", ["audit log"]),
    ("Bulk catalogue import (CSV)", ["csv", "bulk", "catalogue import"]),
]
_FAKE_EPIC_HINTS = {"enterprise-sso": "saml", "bulk-catalogue": "csv", "audit-log": "audit"}


def _fake_capability(text: str) -> str | None:
    t = (text or "").lower()
    for title, words in _FAKE_CAPABILITIES:
        if any(w in t for w in words):
            return title
    return None


# ── 1. Demand-signal extraction ──────────────────────────────────────────────
class DemandSignal(BaseModel):
    capability: str | None = Field(description="The product capability the customer asks for, short noun phrase; null if none")
    kind: Literal["blocker", "requirement", "loss_reason", "none"]


def extract_demand_signal(conn, note: str, is_lost: bool) -> dict:
    def compute():
        if provider() == "fake":
            cap = _fake_capability(note)
            kind = "none" if not cap else ("loss_reason" if is_lost else "requirement")
            return {"capability": cap, "kind": kind}
        prompt = (
            "You read a CRM deal note or lost reason written by a sales rep. Extract the single product "
            "capability the customer requests (short noun phrase, e.g. 'single sign-on'). If the text does "
            "not request a capability, return capability=null and kind='none'.\n"
            f"Deal is lost: {is_lost}\nText: {note!r}"
        )
        return structured(config.LLM_EXTRACTION_MODEL, DemandSignal).invoke(prompt).model_dump()

    return _cached(conn, "extract_demand_signal", {"note": note, "is_lost": is_lost}, compute)


# ── 2. Clustering signals into canonical feature requests ───────────────────
class FRAssignment(BaseModel):
    feature_request_id: str | None = Field(description="id of the matching existing feature request, or null if none matches")
    new_title: str | None = Field(description="if no match: canonical title for a new feature request")
    confidence: float = Field(ge=0, le=1)


def assign_feature_request(conn, capability: str, catalogue: list[dict]) -> dict:
    def compute():
        if provider() == "fake":
            title = _fake_capability(capability) or capability
            fr_id = f"fr:{slug(title)}"
            hit = next((c for c in catalogue if c["id"] == fr_id), None)
            return {"feature_request_id": fr_id if hit else None, "new_title": None if hit else title, "confidence": 0.95}
        prompt = (
            "Map a requested capability to a catalogue of canonical feature requests. Synonyms count as the "
            "same feature (e.g. 'SAML login' == 'single sign-on'). If none matches, propose a short canonical "
            f"title.\nCapability: {capability!r}\nCatalogue: {dumps(catalogue)}"
        )
        return structured(config.LLM_EXTRACTION_MODEL, FRAssignment).invoke(prompt).model_dump()

    out = _cached(conn, "assign_feature_request", {"capability": capability, "catalogue": catalogue}, compute)
    if not out.get("feature_request_id"):
        out["feature_request_id"] = f"fr:{slug(out.get('new_title') or capability)}"
        out["is_new"] = True
    return out


# ── 3. Linking feature requests to engineering epics ─────────────────────────
class EpicMatch(BaseModel):
    epic_key: str | None = Field(description="key of the epic that implements the feature request, or null")
    confidence: float = Field(ge=0, le=1)


def match_epic(conn, fr_title: str, epics: list[dict]) -> dict:
    def compute():
        if provider() == "fake":
            hint = next((h for k, h in _FAKE_EPIC_HINTS.items() if k in slug(fr_title)), None)
            hit = next((e for e in epics if hint and hint in (e["summary"] + e["description"]).lower()), None)
            return {"epic_key": hit["key"] if hit else None, "confidence": 0.9 if hit else 0.0}
        prompt = (
            "Which engineering epic, if any, implements this feature request? Only answer with an epic if it "
            "clearly covers the same capability.\n"
            f"Feature request: {fr_title!r}\nEpics: {dumps(epics)}"
        )
        return structured(config.LLM_EXTRACTION_MODEL, EpicMatch).invoke(prompt).model_dump()

    return _cached(conn, "match_epic", {"fr": fr_title, "epics": epics}, compute)
