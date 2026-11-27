# Agent-ready knowledge platform — POC

ShopFully & Flipp · AI Engineer take-home.

- **Deliverable 1, the design document:** [docs/design.pdf](docs/design.pdf) (styled, A4), generated from [docs/design.md](docs/design.md) with `uv run python docs/build_doc.py`. The decision log behind it is in [docs/decisions.md](docs/decisions.md).
- **Deliverable 2, this POC:** a working miniature of the architecture on one use case, the **roadmap signal agent**.
- **How AI was used to build it:** [docs/ai-sdlc.md](docs/ai-sdlc.md).

## What the POC shows

Sales, Engineering and Product each keep their knowledge in a different system and shape. The agent connects them:

1. **Collect demand.** Deal notes in the CRM ("Need SSO…", "SAML login required…", "lost: no single sign-on") are turned into demand for canonical **feature requests**.
2. **Match to planned work.** Each feature request is linked to an Engineering **epic** in Jira and a Product **PRD** in the wiki.
3. **Quantify.** Demand is weighted pipeline, plus lost revenue, plus number of customers.
4. **Act, with approval.** The agent proposes roadmap changes (raise an epic's priority, create a missing epic). A human approves or rejects each one, and never their own: the PM proposes, the Head of Product approves. Approved changes are re-checked against Jira and then executed.

```
mock sources ─► connectors ─► bronze ─► silver ─► gold (ontology) ─► views ─► MCP gateway ─► LangGraph agent ─► approval ─► Jira (mock MCP)
 (JSON API,     (snapshot     raw      typed,     objects+links,     demand,    policy:          workflow graph     human      verify-then-act,
  SQLite,        + hash       as-is    SCD2,      AI facts with      BM25       user ∩ agent     with LLM          inbox      execute, audit
  markdown)      diff)                 ACL        provenance         search     audit            decision points
```

| What's real | What's mocked or simplified (assumptions) |
|---|---|
| Incremental pipeline bronze → silver → gold → views, with lineage-driven recompute and delete purge | The three source systems: JSON files, a SQLite "Jira", a markdown "wiki" |
| LLM demand-signal extraction, clustering and epic matching (cached facts with prompt versions) | One change-detection method (snapshot + hash diff) instead of webhooks/CDC |
| MCP gateway with row filtering, masking, agent scope and audit on every call | Identity: four hardcoded personas instead of an IdP. The runtime passes the user to MCP instead of an OAuth token, so identity is self-asserted (production: validated token) |
| LangGraph agent with checkpointed state, approval `interrupt()`, resume, long-term memory | The Jira target is a mock MCP server (it writes to the mock DB, so the change flows back) |
| Action gateway: typed actions, policy, idempotency, approval, verify-then-act | SQLite everywhere; BM25 search instead of hybrid/vector search |

## Setup (3 commands)

Requires [uv](https://docs.astral.sh/uv/) and Python ≥ 3.12.

```bash
uv sync
```

```bash
cp .env.example .env   # fill in LLM_API_KEY (or set LLM_PROVIDER=fake for offline mode)
```

```bash
uv run uvicorn app.main:app --port 8000
```

Open http://localhost:8000. On first load, the app resets the mock sources and runs the first ingestion.

**LLM.** Any OpenAI-compatible endpoint, configured in `.env` (template: `.env.example`):

| Variable | Meaning | Default |
|---|---|---|
| `LLM_API_KEY` | Your API key | — (required) |
| `LLM_BASE_URL` | OpenAI-compatible endpoint | `https://inference-api.nousresearch.com/v1` |
| `LLM_MODEL` | Model for both the pipeline and the agent | `openai/gpt-6-luna` |
| `LLM_EXTRACTION_MODEL` / `LLM_AGENT_MODEL` | Optional per-role overrides | `LLM_MODEL` |
| `LLM_PROVIDER=fake` | Optional offline mode: deterministic keyword rules, no key (used by the tests) | off |

## Scenarios (buttons in the UI)

| # | Do | See |
|---|---|---|
| 1 | **Run agent as PM**, then approve one proposal and reject the other **as Head of Product** (approving as PM is refused: separation of duties) | The run pauses (state saved), resumes, re-reads Jira before writing, executes, and stores the rejection in memory. The next run won't repeat the rejected proposal unless the evidence has grown a lot |
| 2 | **Run agent as Sales rep** | Reads are limited to UK deals. The proposal is **denied**, and the policy rule that fired is shown |
| 3 | Switch **Acting as** in the header | Same metric, three different views: PM sees everything, Sales rep sees UK rows only, Engineer sees amounts masked |
| 4 | **Change / add / delete deals** at the source | Only the changed records flow through the layers. The ranking changes. The lineage panel shows SCD2 history and purged rows |
| 5 | Run as PM, then **change PROD-311 directly in Jira**, then approve | Verify-then-act finds the source changed since the proposal and **aborts** the action |
| 6 | Open **Ask the investigator** (`/ask`) and click an example: *customers blocked by PROD-311, is it current in Jira?* · *why is deal 006A2 stalled?* · *days of parental leave?* · *salary bands for engineers* (as Engineer, then as HR) | A ReAct agent: the LLM **chooses its tools** step by step (KB reads, then live reads of Jira/CRM), you see the trajectory, then a cited answer that says when the KB copy is stale. Engineers cannot see the salary table, HR can. It may propose a priority change, which goes through the same approval card |

The **audit log** panel shows every tool call, policy decision, approval and action.

**Gateways** (`/gateways`, link in the header). Three gateways, two of them local stand-ins for bought products (D-095):

- **KB gateway** (ours): the MCP server in `kb/gateway/`. The page lists which tools each agent can see.
- **MCP gateway** (stand-in): `kb/gateway/connections.yaml` is the registry of external MCP servers (transport, credential *reference* as an env var name, tool allow-list). Only the KB gateway calls through it (writes after approval, and the live reads behind `live_get` / `live_search`); agents have no grant, and a tool outside the allow-list is denied and audited as `mcp_gateway`. Rate limits are design-only.
- **Model gateway** (stand-in): `kb/model_gateway.py` sits behind `kb/llm.py`: role to model mapping, every call logged in the `llm_calls` table (also in fake mode, with estimated tokens), and a hard per-run call cap (`LLM_MAX_CALLS_PER_RUN`, default 60).

**Investigator agent** (`agent/investigator.py`, scenario 6). The roadmap agent is a fixed workflow; this one is a ReAct loop. At each step the LLM returns either a tool call or a final answer (structured output through `llm.invoke`, so every step is logged and capped by the model gateway). Bounds: `INVESTIGATOR_MAX_STEPS` (default 8), a repeated-call guard, the per-run LLM cap. It only sees its own tools; anything else is a denied step. The trajectory is stored (`agent_step` table) and shown in the UI. With `LLM_PROVIDER=fake` a keyword-routed script stands in for the model's choices (no key needed; it is a stand-in, not an agent).

## CLI

Run these from the repo root:

```bash
uv run python -m sources.mutate reset                 # pristine sources, empty KB
```

```bash
uv run python -m kb.pipeline.run                      # one incremental ingestion
```

```bash
uv run python -m sources.mutate amount 006A1 250000   # change the world; then re-run ingestion
```

```bash
uv run python -m kb.gateway.mcp_server                # expose the KB gateway to any MCP client (stdio)
```

```bash
uv run pytest -q                                      # offline test suite (fake LLM)
```

The tests act as release gates:
- **Permission leaks:** a persona matrix checks rows, masking and search ACLs.
- **Delete propagation:** a deleted record leaves zero hits behind.
- **Pipeline correctness:** SCD2 history, lineage, idempotency, contract quarantine.
- **Actions:** deny, approver rights, separation of duties, execute scope, at-most-once claim, idempotency, verify-then-act, denials audited.
- **Agent:** pause, resume and memory.
- **Investigator:** tool scope, trajectories, restricted HR knowledge, live reads through the MCP gateway, step and call caps, prompt injection, no self-approval.

## Repo layout

```
sources/seed/          mock source systems (CRM JSON, Jira SQL, wiki markdown)
sources/mutate.py      "the outside world": reset and change the sources
kb/connectors/         connector SDK (list_ids/get/acl/changes) + 3 connectors + source contracts (YAML)
kb/pipeline/           bronze.py · silver.py · gold.py · views.py · run.py
kb/llm.py              provider-agnostic LLM calls; AI facts cached by prompt version + input hash
kb/gateway/            policy.py · service.py (read tools + actions) · mcp_server.py · jira_mock_mcp.py · audit.py
agent/                 roadmap_agent.py (LangGraph workflow) · runner.py (start/resume) · investigator.py (ReAct loop)
app/                   FastAPI + htmx single page
tests/                 pipeline, policy-leak, actions, agent scenarios
docs/                  design.md · decisions.md · ai-sdlc.md
```

Inspect any layer directly: `sqlite3 data/kb.sqlite` (tables `bronze`, `silver_*`, `gold_object`, `gold_link`, `view_*`, `action`, `audit`).
