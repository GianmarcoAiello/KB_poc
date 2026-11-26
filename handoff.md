# Handoff — read this first in a new session

Last updated: 2026-11-26

## What this project is
A take-home assignment for the AI Engineer role at REDACTED-COMPANY. The brief is [AI_Engineer_x_REDACTED-COMPANY_Take_home_assignment.pdf](AI_Engineer_x_REDACTED-COMPANY_Take_home_assignment.pdf). It asks for two deliverables:
1. **A design document** for a production-grade knowledge base that AI agents use to automate cross-department workflows. The design covers: architecture, data connection, knowledge representation, agent access, self-maintenance, tech choices, trade-offs, and quality evaluation.
2. **A lightweight POC** for one use case, delivered as a GitHub repo with clear setup, plus a write-up of the AI-SDLC (how AI was used across the software lifecycle).

Reviewers weigh most heavily: depth of reasoning, honesty about risks, critical thinking, and explicit assumptions.

## Sources of truth
| File | Role |
|---|---|
| [docs/decisions.md](docs/decisions.md) | **All agreed decisions (D-001…D-092).** Do not re-open them without the user. |
| [docs/design.md](docs/design.md) | Deliverable 1, draft v0.1. Complete except sections marked `TODO(poc)` |
| `first_idea.txt` | The user's earlier draft. Its conflicts with decisions.md are resolved in favor of decisions.md (see decisions.md §11) |
| `handoff.md` | This file |

## Status
- [x] Design review session; decisions captured in `docs/decisions.md`
- [x] `docs/design.md` draft v0.1, including Mermaid diagrams: overview, sequence, transformation example, action state machine
- [x] **POC built**: pipeline, gateway (MCP), LangGraph agent with approval, htmx UI, 18 offline tests (`uv run pytest -q`)
- [x] design.md §9 and §12 completed (v0.2)
- [x] `docs/ai-sdlc.md` draft with the AI mistake log (keep appending)
- [x] README with setup and scenario guide
- [x] Real-LLM path verified on scenario 1 (Nous endpoint, `openai/gpt-6-luna`): ingestion ~30 s, agent run ~4 s. All 5 scenarios pass with the real LLM (and in `fake` mode). The report step re-reads touched epics live, so the memo after a verify-then-act abort shows the current Jira priority
- [x] Automated code-review pass (Sonnet subagent); 12 findings fixed with regression tests, recorded in ai-sdlc.md §5
- [ ] First git commit and push to GitHub (no commit has been made yet)
- [x] Final styled doc: `docs/design.pdf` (16 pages, A4), built from design.md by `uv run python docs/build_doc.py` (cover + numbered sections + SVG figures in docs/figures/; needs Google Chrome for the PDF step)

Order of work (D-092): decisions → design skeleton → **POC** → doc sections that reference the POC → AI-SDLC write-up.

## POC brief (condensed from D-080…D-084)
- **Use case:** a roadmap signal agent.
  - Mock sources: CRM deals with free-text notes and lost reasons (Sales), Jira epics (Engineering), markdown PRDs (Product).
  - Pipeline: bronze → silver → gold ontology (Customer, Deal, FeatureRequest, Epic, Doc + links) → views `feature_demand`, `roadmap_gaps`.
  - The agent ranks demand and proposes `update_epic_priority` / `create_epic`. These actions require approval: a human approves or rejects, then a verify-then-act check runs, then a mocked Jira MCP response is returned, then the audit log is written.
- **Real:** the pipeline, LLM extraction and clustering in gold, the agent loop, HITL, policy, and the action gateway. **Mocked:** source systems and the outputs of actions.
- **Stack:**
  - Python 3.12 + `uv`
  - SQLite for everything: layers, views, FTS5/BM25 search, the LangGraph checkpointer, the audit log. No Docker.
  - FastMCP for the gateway, LangGraph for the agent, FastAPI + htmx + Jinja for a single-page UI.
- **LLM:** provider-agnostic. A `.env` file sets the provider, API key, and models, and reviewers use their own key. Any OpenAI-compatible endpoint via `LLM_API_KEY`, `LLM_BASE_URL` (default `https://inference-api.nousresearch.com/v1`), `LLM_MODEL` (default `openai/gpt-6-luna`); `LLM_PROVIDER=fake` for offline mode. The key is filled in by the user.
- **Change detection:** a single mechanism, snapshot + hash diff, which also detects deletes.
- **Personas:** PM, Sales rep, Eng IC, each with hardcoded groups.
- **Scenarios:**
  1. Happy path, with approve and reject
  2. Policy deny
  3. Same question from two personas (masking)
  4. Change and delete propagation
  5. Optional: verify-then-act abort
- **Demand score** (a placeholder whose formula is owned by Product): weighted open pipeline + lost revenue over 12 months + number of distinct customers.
- **No embeddings.** BM25 is presented as the no-embedding baseline.
- **Tests:** pipeline, persona permission-leak matrix, delete propagation, scenario smoke.

Repo layout (D-084):
```
README.md
docs/{design.md, ai-sdlc.md, decisions.md}
sources/               mock data + mutate scripts
kb/connectors/         SDK interface + 3 connectors + contracts/*.yaml
kb/pipeline/           bronze.py silver.py gold.py views.sql lineage.py
kb/gateway/            mcp_server.py policy.py actions.py audit.py
agent/                 roadmap_agent.py, memory
app/                   FastAPI + htmx
scenarios              UI buttons + tests/test_actions_and_agent.py
tests/
```

## Simplicity guardrails (the user asked for these explicitly)
- Keep the doc deep on five core ideas: ontology + actions over RAG; bronze/silver/gold/views with lineage; user ∩ agent permissions checked on read and write; an action gateway with approval + verify-then-act; AI in the pipeline producing facts while AI in the agent makes decisions. Everything else stays short.
- Two approval levels only (automatic vs approval required). Two memory tiers. GDPR erasure is listed as a risk, not designed.
- Tech choices are capability-first, and each has an ADR owner. Name vendors as proposals, not as the architecture.
- Before adding anything from `first_idea.txt` or new ideas, check it against these guardrails and ask the user.

## Working conventions
- The user prefers to be interviewed ("grilled") on decisions: numbered questions, each with a recommendation. Decisions belong to the user, and looking up facts is the agent's job.
- Research facts about vendors (Databricks, Snowflake, Palantir, Glean, LangGraph/Temporal) are summarized in decisions.md D-061. Re-verify them before quoting anything new.
- Not a git repo yet. Initialize one before the POC build if the user agrees; the deliverable is a GitHub repo.
