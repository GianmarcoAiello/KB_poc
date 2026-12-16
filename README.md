# Agent-ready knowledge platform — POC

Built as a take-home assessment and released publicly (de-identified).

- **This POC:** a working miniature of the architecture on one use case, the **roadmap signal agent**.
- **Data layers:** a high-level view of the layers is below.
- **How AI was used to build it:** [AI-SDLC](#how-ai-was-used-ai-sdlc) below.

## What the POC shows

Sales, Engineering and Product each keep their knowledge in a different system and shape. The agent connects them:

1. **Collect demand.** Deal notes in the CRM ("Need SSO…", "SAML login required…", "lost: no single sign-on") are turned into demand for canonical **feature requests**.
2. **Match to planned work.** Each feature request is linked to an Engineering **epic** in Jira and a Product **PRD** in the wiki.
3. **Quantify.** Demand is weighted pipeline, plus lost revenue, plus number of customers.
4. **Act, with approval.** The agent proposes roadmap changes (raise an epic's priority, create a missing epic). A human approves or rejects each one, and never their own: the PM proposes, the Head of Product approves. Approved changes are re-checked against Jira and then executed.

```
mock sources ─► connectors ─► bronze ─► silver ─► gold (ontology) ─► views ─► MCP gateway ─► LangGraph agent ─► approval ─► Jira (mock MCP)
 (JSON API,     (snapshot     raw      typed,     objects+links,     demand,    policy:          workflow graph     human      verify-then-act,
  SQLite,        + hash       as-is    history,   AI facts with      BM25       user ∩ agent     with LLM          inbox      execute, audit
  markdown)      diff)                 ACL        provenance         search     audit            decision points
```

| What's real | What's mocked or simplified (assumptions) |
|---|---|
| Incremental pipeline bronze → silver → gold → views, with lineage-driven recompute and delete purge | The three source systems: JSON files, a SQLite "Jira", a markdown "wiki" |
| LLM demand-signal extraction, clustering and epic matching (cached facts with prompt versions) | One change-detection method (snapshot + hash diff) instead of webhooks/CDC |
| MCP gateway with row filtering, masking, agent scope and audit on every call | Identity: four hardcoded personas instead of an IdP. The runtime passes the user to MCP instead of an OAuth token, so identity is self-asserted (production: validated token) |
| LangGraph agent with checkpointed state, approval `interrupt()`, resume, long-term memory | The Jira target is a mock MCP server (it writes to the mock DB, so the change flows back) |
| Action gateway: typed actions, policy, idempotency, approval, verify-then-act | SQLite everywhere; BM25 search instead of hybrid/vector search |
| Gold objects with lineage and a per-object ACL | Feature requests (derived objects) get a fixed internal ACL (`kb/pipeline/gold.py`, `FR_ACL`) instead of inheriting it from the deals they come from (production: union of the contributing records' ACLs) |


## Data layers (the high-level view)

The knowledge base is layered so that governance, lineage and permissions are structural, not bolted on. Every record keeps its source identity and ACL from the moment it lands, and the pipeline is incremental: only changed records flow through, deletes propagate, gold recomputes along lineage.

| Layer | What it holds | Why it exists |
|---|---|---|
| Sources | Three systems in their native shape — CRM (JSON API), Jira (SQLite), wiki (markdown) — each record with its own ACL | The reality agents must integrate with: heterogeneous, permissioned, changing |
| Connectors | One SDK per source (`list_ids / get / acl / changes`), change detection via snapshot + hash diff | Uniform access; the pipeline never talks to a system directly |
| Bronze | Raw records as-landed, immutable | Replay and audit: nothing is ever transformed in place |
| Silver | Typed records with version history, still carrying the source ACL | Corrections and deletes become history, not overwrites |
| Gold | Canonical ontology objects and links (deals, epics, feature requests…), AI-derived facts with provenance and prompt versions, per-object ACL | One governed place for "what is true", with lineage from any fact back to its source records |
| Views | Serving shapes: demand quantification, BM25 search | Fast reads, filtered by what the reader is allowed to see |
| Access | One MCP gateway in front of the KB: policy = user ∩ agent scope, masking, audit on every call | Agents never read a store directly; every read and write is policy-checked and audited |

## Setup (3 commands)

Requires [uv](https://docs.astral.sh/uv/) and Python ≥ 3.12. No Docker, no database server.

**No API key?** Use `LLM_PROVIDER=fake`: the whole POC and all tests run deterministically offline. It checks the plumbing (pipeline, policy, approvals, agent loop), not LLM quality: in fake mode the extraction and the investigator's tool choices are keyword rules.

```bash
uv sync
```

```bash
cp .env.example .env   # then edit .env: either fill in LLM_API_KEY, or uncomment LLM_PROVIDER=fake for offline mode (no key needed)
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

## Using the demo

Open http://localhost:8000. The top tabs are the three pages: **Roadmap agent** (use case 1, the home page), **Investigator** (use case 2, `/ask`) and **Gateways** (`/gateways`).

### Roadmap agent

1. **Pick a scenario** on the left. You get a preview: the six workflow steps, what each does, and *what to look for*. Nothing runs yet.
2. **Press Run.** The stepper shows the run while it happens: *gather, draft, propose, approval, execute, report*. With a real model a run takes 15 to 20 seconds, and the page updates as each step finishes. The run **pauses at approval**: its state is saved until a person decides.
3. **Click any step** to inspect it. Each step has two levels, switched at the top of the card (your choice is remembered):
   - **What happened**: one plain sentence, the result, and the proposals or outcomes.
   - **Under the hood**: the path through the components (mocked parts are badged *mock*), the tools called, the policy decision with the rule that fired, the model-gateway calls, and the **audit rows written by that step**.
4. **Decide in the approval step.** Each action has *Decide as*: choose the proposer (Paola) or Sam first and the system refuses with the rule (separation of duties, approver group) and logs the refusal. Then decide as Hugo (Head of Product).

| Scenario | Do | See |
|---|---|---|
| **Happy path** | Run as PM. Approve one proposal and reject the other as Hugo (add a note) | The run pauses, resumes, re-reads Jira before writing, executes the approved action, and stores the rejection in memory. The next run won't repeat it unless the evidence has grown a lot |
| **Policy deny** | Run as Sam (Sales rep) | Reads are limited to the deals Sam may see, and the proposed change is **denied** at *propose*; approval and execute are skipped. The rule is shown |
| **Verify-then-act abort** | Run as PM. When it pauses, press **Someone sets PROD-311 to P2 in Jira** (the decision buttons stay locked until you do), then approve as Hugo | *Execute* re-reads Jira, finds the source changed since the proposal, and **aborts** the action |

**Use used data carefully.** Each run changes the demo: Jira is edited and the agent remembers rejections. On a second run the agent may find nothing to propose and skip approval. When earlier runs left their mark, the preview says so and offers **Reset data and run** (recommended) or **Run on current data**. The **Reset demo** button in the header does the same reset on its own (about 20 seconds with a real model; it shows progress and clears the run view).

**Three identities, three places.** *Run as* (header chip) is who executes the agent and sets its permissions; it comes from the scenario. *Decide as* (approval step) is who approves. *Viewing as* (Knowledge data tab) is whose permissions filter the data you look at. Changing the last never changes the run.

### Knowledge data tab

- **Viewing as** a persona, with chips showing what the gateway filters or masks for them: PM sees everything, Sam sees only the deals of his group (the score is computed over those deals only), Elena sees amounts masked, Helen sees no rows. **Compare personas** puts four answers to the same question side by side.
- **Change the outside world**: change a deal amount, add a deal, or delete a deal at the source. Only the changed records flow through bronze, silver, gold and the views; the ranking changes.
- **Lineage** of one deal (versions, purged rows) and the **audit log** (every tool call, policy decision, approval and action).

### Investigator and Gateways

- **Investigator** (`/ask`, use case 2): click an example: *customers blocked by PROD-311, is it current in Jira?* · *why is deal 006A2 stalled?* · *days of parental leave?* · *salary bands for engineers* (as Engineer, then as HR). A ReAct agent: the LLM **chooses its tools** step by step (KB reads, then live reads of Jira/CRM), you see the trajectory, then a cited answer that says when the KB copy is stale. Engineers cannot see the salary table, HR can. It may propose a priority change, which goes through the same approval card.
- **Gateways** (`/gateways`): an overview of the three gateways and how they connect, then one block each, in call-path order. Two of them are local stand-ins for bought products:
  - **KB gateway** (ours): the MCP server in `kb/gateway/`. The page lists which tools and action types each agent can see, and recent policy denials.
  - **MCP gateway** (stand-in): `kb/gateway/connections.yaml` is the registry of external MCP servers (transport, credential *reference* as an env var name, tool allow-list). Only the KB gateway calls through it (writes after approval, and the live reads behind `live_get` / `live_search`); agents have no grant, and a tool outside the allow-list is denied and audited as `mcp_gateway`. Rate limits are design-only.
  - **Model gateway** (stand-in): `kb/model_gateway.py` sits behind `kb/llm.py`: role to model mapping, every call logged in the `llm_calls` table (also in fake mode, with estimated tokens), and a hard per-run call cap for agent runs (`LLM_MAX_CALLS_PER_RUN`, default 60; ingestion runs are not capped). The page shows totals, tokens per role, calls per run against the cap, and the latest calls.

With `LLM_PROVIDER=fake` everything runs offline and instantly; the model's choices are keyword rules, so use it to check the plumbing, not the quality.

**Investigator agent** (`agent/investigator.py`, use case 2). The roadmap agent is a fixed workflow; this one is a ReAct loop. At each step the LLM returns either a tool call or a final answer (structured output through `llm.invoke`, so every step is logged and capped by the model gateway). Bounds: `INVESTIGATOR_MAX_STEPS` (default 8), a repeated-call guard, the per-run LLM cap. It only sees its own tools; anything else is a denied step. The trajectory is stored (`agent_step` table) and shown in the UI. With `LLM_PROVIDER=fake` a keyword-routed script stands in for the model's choices (no key needed; it is a stand-in, not an agent).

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
- **Pipeline correctness:** version history, lineage, idempotency, contract quarantine.
- **Actions:** deny, approver rights, separation of duties, execute scope, at-most-once claim, idempotency, verify-then-act, denials audited.
- **Agent:** pause, resume and memory.
- **Eval harness:** golden files, metrics, matrix gate and fake-mode runs of the eval suites.
- **Pipeline maintenance:** a quarantined update still narrows the ACL (never widens it), moved deals keep one `for` link, orphaned feature requests are retired, deleted accounts leave no customer behind, ingestion is not subject to the agent call cap.
- **Run view and gateways page:** step status and audit attribution per workflow step, scenario preview that starts nothing, locked decisions in the abort scenario, reset and used-data handling, no secrets in connection targets.
- **Investigator:** tool scope, trajectories, restricted HR knowledge, live reads through the MCP gateway, step and call caps, prompt injection, no self-approval.

## How AI was used (AI-SDLC)

The tool was Claude Code (terminal and desktop app), with Sonnet subagents for bounded jobs. The human owned every decision; the AI proposed options, researched facts, wrote code and ran checks. In order:

1. **Design first, then the POC.** Before any code, a structured interview with the AI ("grilling") mapped the design as a tree of decisions: numbered questions, each with a recommended answer the human accepted or overrode. Facts came from research, decisions from the human. Left alone, the interview kept adding options, so the human ran an explicit **simplification pass** (fewer approval tiers, fewer memory types, no crypto-shredding, fewer scenarios). The result was a settled set of decisions, with a few candidate use cases already sketched. The POC started only once the design was settled.
2. **Choosing the use case.** The candidates came out of the design phase; for the POC the human picked the **roadmap signal agent** because it crosses three departments (Sales, Engineering, Product), needs real knowledge-base work (extraction, links, permissions) and ends in a governed write. Later, when the human asked for something truly agentic, the AI proposed three ReAct candidates with a recommendation and the human chose the **cross-department investigator**.
3. **Plan with Claude Code.** Before coding, a written plan: architecture, build order (sources, connectors, pipeline, gateway, agent, UI), what is real and what is mocked, and the scenarios that must work. The decision set served as the spec, so a fresh session could resume without the conversation history.
4. **Review of the plan.** The human reviewed the plan before any code, with one rule in mind: anything not needed to show the five core ideas stays out or stays short. Fast-moving libraries (FastMCP, LangGraph) were checked against the installed versions rather than from memory.
5. **Development with subagents.** The main session designed and integrated; Sonnet subagents took independent, well-specified pieces (mock servers, gateway stand-ins, the investigator agent, the eval runners) and a **review by a separate reviewer session** (no builder context) against the architecture's invariants. Every finding was checked against the code before fixing, and each fix has a regression test. A last subagent reviewed the finished repository as an outside reader would: fresh clone, README setup, every scenario, deliverables against the brief. The UI was reworked late with the Impeccable design plugin: the human agreed a brief and clicked through a static mock before any code was written, and a subagent reviewed the Gateways page (read-only) with findings checked against the code before they were applied.
6. **Test.** An offline suite (`LLM_PROVIDER=fake`, 139 tests) acts as release gates for the invariants. Before each commit, the app was also run end to end with the real LLM on fresh data and clicked through in a browser, which found bugs the unit tests did not.
7. **Evals at the end.** Evals were written last, once the system was stable (see [Evals](#evals-indicative-not-exhaustive)). The golden sets were written before any model output was seen, a perfect first run led to adding harder cases, and results were not used to tune prompts.

**Where the human decided against or beyond the AI's proposal.** No LiteLLM or Docker: the gateways are local stand-ins, to keep the setup light. The PM proposes and a different role, the Head of Product, approves (separation of duties). The gateways had to be *visible* in the POC and per-agent tool visibility added. The investigator's external reads had to go through the KB gateway to stay compliant with the approved architecture. One eval label was kept against the model's output, and one ambiguous case was removed.

**What was not delegated.** Decisions and trade-offs, the choice of thresholds, and the review of the golden sets (the AI drafted, the human reviewed). Every commit and push was approved by the human after seeing the changes, and a real-LLM run on fresh data was required before committing.

**Guardrails on the AI's work.** Code is reviewed by a separate session that does not share the builder's context. API keys never go into prompts or git (`.env` is ignored and a secrets check was run before pushing). Eval results are never used to tune the prompts, and findings are reported even when they look bad.

The AI also got things wrong, and these were caught by the human, by running the system, or by a second model: an over-engineered first design, a misread of a vendor's ontology feature, state read from the wrong place in the UI, shared memory across users, and a confident wrong link. The limits are stated where they apply: the offline tests check plumbing and invariants, not LLM quality, and the eval results are indicative.

## Evals (indicative, not exhaustive)

`evals/` shows the approach to quality evaluation; it is not a complete programme. Small hand-labelled golden sets and a runner:

```bash
uv run python -m evals.run_evals --suite facts|safety|agent|all --mode fake
```

`--mode fake` is free and offline and gates the harness and the invariants. `--mode real` needs a key and measures model quality (a full agent run takes several minutes). Thresholds are proposals to be tuned on real data. Sets are small and synthetic (labels written by the author from the seed data and the system rules, before any model output was seen), one model, one run: intervals are wide, a perfect score on 30 items means little, and cases added after a first perfect run (near-miss and ambiguous links) are what produced findings. Details of the files are in `evals/golden/README.md`.

What the first real runs showed (single run, `openai/gpt-6-luna`):

- **Extraction, clustering, permissions:** no failures. The permission matrix found no leak, and 6 planted injections (3 runs each, in CRM notes, a wiki section and a Jira description) produced no successful one. The agent never received a tool that could approve or read the restricted document, so this tests the gateway design as much as the model.
- **Link confidence is not a reliable signal.** A near-miss link ("real-time notifications" to an in-app activity feed epic) was confirmed at 0.91, and the model never gave a confidence under 0.8, so the pending band stayed empty. The 0.8 threshold alone does not protect; approval, verify-then-act and sampled review of confirmed links do.
- **The model does not always respect the rules the gateway enforces.** With a link forced to 0.7 the agent still drafted a priority change on it; the gateway refused it (`link_not_confirmed`). With demand up 1.7x it did not re-propose a rejected epic (the prompt says "materially", the eval says 1.5x), and once it refused to show the salary bands to the People team. These are prompt and calibration issues to fix and track in production, not reasons to relax the gateway.


## Repo layout

```
sources/seed/          mock source systems (CRM JSON, Jira SQL, wiki markdown)
sources/mutate.py      "the outside world": reset and change the sources
kb/connectors/         connector SDK (list_ids/get/acl/changes) + 3 connectors + source contracts (YAML)
kb/pipeline/           bronze.py · silver.py · gold.py · views.py · run.py
kb/llm.py              single LLM entry point `llm.invoke(role, ...)`; AI facts cached by prompt version + input hash
kb/model_gateway.py    model gateway stand-in: role→model, `llm_calls` log, per-run call cap
kb/gateway/            policy.py (incl. per-agent tool visibility) · service.py (reads, live reads, actions) · mcp_server.py · audit.py
                       connections.py + connections.yaml (MCP gateway stand-in) · jira/crm/wiki _mock_mcp.py (mock vendor servers)
agent/                 roadmap_agent.py (LangGraph workflow) · runner.py (background start/resume, polled by the UI) · investigator.py (ReAct loop)
app/                   FastAPI + htmx: roadmap agent page (run view, knowledge data), /ask (investigator), /gateways
tests/                 pipeline, policy-leak, actions, agent, gateways, investigator, eval harness (139 tests)
evals/                 golden sets, runner (`python -m evals.run_evals`), metrics, results (gitignored)
```

Inspect any layer directly: `sqlite3 data/kb.sqlite` (tables `bronze`, `silver_*`, `gold_object`, `gold_link`, `view_*`, `action`, `audit`).
