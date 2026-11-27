# Decision log

> Knowledge base system for AI agents — REDACTED-COMPANY AI Engineer take-home.
> Source of truth for design decisions. Produced in a structured design-review ("grilling") session on 2026-11-26, with research subagents for vendor facts and for comparison against an earlier draft (`first_idea.txt`).
>
> Status legend: **Accepted** = decided for this assignment · **Proposed (ADR)** = AI-engineering recommendation, final call owned by another function · **Open** = flagged as risk / question for the discussion session.

---

## 0. Framing

### D-001 · Scope and system boundary — Accepted
- **Decision:** Design the knowledge base (KB) and its agent access layer in full depth. Design the agent runtime as a *reference consumer platform* at lighter depth, but framework-ready: resumable state, memory, human-in-the-loop (HITL), long-running tasks.
- **Why:** The brief asks for a KB that serves agents that are "accurate, current and authorized at the moment they act". Showing a real consumer with HITL and actions is the only way to demonstrate "at the moment they act". Designing the whole runtime in full depth would spread a 4–6 h budget too thin.
- **Rejected:** KB-only with stateless consumers (cannot show HITL or long-running workflows). Full agent-platform design (dilutes depth).

### D-002 · Scale assumptions — Accepted
| Dimension | Assumption |
|---|---|
| Employees | 500–1000, global, multi-region |
| Departments | 8–12 (Sales, Product, Engineering, Finance, People/HR, Legal, Support, Marketing, Ops, …) |
| Sources | ~40–80 (SaaS, internal DBs, file stores) |
| Records / documents | ~5–20M; ~50–200 GB of text |
| Change rate | ~50–200k changes/day |
| Agent load | ~50–300 agent queries/min at peak; 10–30 agents in production by year 2 |
| Data mix | ~60% semi-structured SaaS records, ~30% unstructured docs, ~10% DB/warehouse tables |
| Identity | One corporate IdP (SSO + SCIM groups) |
| Regulation | GDPR applies (EU employees and customers) |

These numbers are mid-size on purpose. Nothing in the design needs exotic infrastructure, and that is itself a defended trade-off.

### D-003 · Critical stance: RAG is not the core — Accepted
- **Decision:** Agents program against an **ontology**: typed objects, typed links, and **action types**. Retrieval over text chunks is *one* tool among several, used mainly for unstructured documents.
- **Why:** Workflow agents must know what a thing is, how it relates to other things, its current state, what they may do to it, and who must approve. Similarity search answers none of these. Cross-department joins (deal → feature request → epic) cannot be done with vectors.
- **Agent capabilities:** object lookup and link traversal · governed metrics / NL-to-SQL · document search · live read-through to the source · action types.
- **Rejected:** RAG-first (cannot join, cannot act). Raw per-source tools for agents (every agent re-learns 60 schemas, and authorization gets duplicated). A full knowledge graph as the primary store (expensive and fragile when there is no common schema).

---

## 1. Data connection

### D-010 · Connector interface and sourcing ladder — Accepted
- **Decision:** All connectors implement one small interface: `changes(since)`, `get(id)`, `acl(id)`, `list_ids()`. They are sourced in this order: **managed connector → open-source connector → custom connector on our SDK**. Every connector emits the same bronze envelope, so downstream never knows how a record arrived.
- **Why:** Connectors are the most expensive part to maintain. Buy before build, but keep one uniform contract.

### D-011 · Source contract — Accepted
- **Decision:** One short contract per source, owned by the domain owner, stating:
  1. **Change detection:** webhook / CDC / incremental poll / snapshot diff
  2. **Delete detection:** tombstone events / ID-snapshot diff / read-through 404
  3. **Permissions:** extractable or not, and the source permission model
  4. Owner, freshness tier, default sensitivity
- **Rule:** A source whose permissions cannot be extracted is **default-deny**: it is visible only to its domain group, or it is accessed federate-only until permissions can be extracted.
- **Processing guarantees:** at-least-once delivery. The bronze writer is idempotent on `(source, source_id, content_hash)`. Ordering is per object, and late events never overwrite newer versions.
- **Schema drift:** additive changes evolve automatically. Breaking changes quarantine the records and alert the owner.

### D-012 · Materialize vs federate — Accepted
- **Decision:** Hybrid.
  - **Materialize** to get history, joins, entity resolution, search and reproducible evaluation.
  - **Live read-through** for action-critical fields just before a write ("verify-then-act").
  - Some sources stay **federate-only** by policy.
- **Freshness:** tiered by source. Event-driven sources target < 5 min. Polled sources range from 15 min to 24 h. Responses carry `as_of` and a **`stale_data_warning`** flag, so agents can disclose staleness or fall back to a live read.

---

## 2. Knowledge representation

### D-020 · Layer model: bronze → silver → gold → serving views — Accepted
| Layer | Question it answers | Content | Transforms | Read by |
|---|---|---|---|---|
| **Bronze** | What exactly did the source send, and when? | Immutable, append-only envelope plus payload plus raw permissions | None (metadata only: source, op, timestamp, hash) | Replay, audit, debugging |
| **Silver** | What does this source say, cleaned? | One typed table per source object, with SCD2 history | Parse, type, normalize (currency, enums), dedupe, map permissions to IdP groups, tag PII/sensitivity, enforce data contracts | Gold pipelines |
| **Gold** | What is true about the business across sources? | **The ontology:** business objects plus links, versioned, with effective permissions | Ontology mapping, entity resolution, survivorship, AI fact extraction, link inference | Serving views, NL-to-SQL |
| **Serving views** | What is the fastest way to give an agent this? | Object lookup, metrics, search index (compiled briefs optional) | Denormalize, aggregate, index | **Agents only, through the gateway** |

- **Adjustments to classic medallion:** gold is the ontology, not BI marts. Serving views are rebuildable caches, not a fourth quality tier.
- **Lineage rule:** every gold row and serving artifact records its input `(source_id, version)`. Lineage drives incremental recompute and delete purge.
- **Agents never read bronze or silver.**

### D-021 · Where AI runs — Accepted
- **Decision:** **AI in the pipeline produces facts with provenance. AI in the agent makes decisions on those facts.** Examples of pipeline facts: extracting demand signals from deal notes, clustering them into feature requests, LLM-assisted entity matching.
- **Why:** The facts are computed once, are reusable, auditable and evaluable on golden sets, and are reproducible across agent runs.
- **Cost:** a prompt change requires a backfill of the affected gold rows. Extraction prompts are versioned like code.
- **Deterministic tools:** statutory and financial formulas (thresholds, accruals, scores) are coded tools, never computed by an LLM.

### D-022 · Entity resolution — Accepted
- **Decision:** Match on deterministic keys first (IDs, emails, domains, explicit cross-links). Then use LLM-assisted matching that produces a confidence score. Links below the threshold go to the domain owner for review.
- **Rule:** Agents see each link's confidence and provenance. **Actions never rely on unconfirmed links.**
- **Rejected:** deterministic-only (misses most cross-department links). A "continuously learned" ontology feeding write actions (noisy links would reach actions; this came from the earlier draft).

### D-023 · Ownership model — Accepted
- **Decision:** Data-mesh-lite.
  - The **central platform team** owns the infrastructure, the gateway, the shared ontology types (Customer, Employee, Product, Team), policy, and evaluation.
  - **Domain data owners** (one per department) own connector mappings, domain object types, sensitivity labels, and approvals for their action types.
  - Ontology changes go through reviewed PRs.
- **Open:** organizational risk. Twelve domain owners may not exist or may lack the time.

---

## 3. Agent access

### D-030 · Access protocol — Accepted
- **Decision:** One gateway exposes **MCP** as the primary interface, with a REST/OpenAPI equivalent. The gateway handles authentication, authorization, rate limits, cost budgets and audit. Each agent **sees only the toolset its scope allows**, which limits the blast radius of prompt injection.
- **Why:** framework neutrality (LangGraph, OpenAI Agents SDK, Claude Agent SDK, …) and one place to enforce policy.

### D-031 · Authorization model — Accepted
- **Decision:** Source permissions are the baseline and are never widened. A central attribute overlay (sensitivity, PII, region, agent scope) may only *narrow* access. **Effective permission = user ∩ agent scope.**
- **Enforcement:** at read time, rows are filtered in the serving views. At write time, the action gateway checks. Every allow or deny decision is logged with the rule that fired.
- **Additions:** a live permission re-check for sensitive objects, and a fast path for permission revocations.

### D-032 · Action gateway (write path) — Accepted
- **Decision:** All writes go through typed action types. Each action type has:
  - a schema
  - preconditions
  - a policy check
  - an idempotency key
  - a dry-run / preview
  - **verify-then-act** (re-read the source and abort if it changed since the proposal)
  - execution through MCP where possible
  - an audit record
- **Credentials:** actions run on behalf of the user where the source supports delegated OAuth. Otherwise they run with a scoped service principal, and the audit records which one was used. **Agents never hold SaaS secrets.**

### D-033 · HITL levels — Accepted
- **Decision:** Two levels.
  - **Automatic:** reads, and reversible internal actions (with notification and an undo window).
  - **Approval required:** everything external-facing, material, sensitive or irreversible.
- The domain owner sets the level per action type. Policy may raise a level at runtime, never lower it. Who approves is an organizational policy, not an architecture concern.

---

## 4. Agent runtime (reference consumer)

### D-040 · Durability — Accepted
- **Decision:** Use LangGraph with a persistent checkpointer for interactive and short workflows. A **durable workflow engine (e.g. Temporal)** is added only when the first process spans days, waits on humans or external events, or needs timers or compensation. The two are combined: the durable engine is the outer shell, and LangGraph handles the reasoning steps.
- **Rejected for now:** managed vendor agent-memory products, because of product churn (a memory store was deprecated and a supervisor API was retired within months).
- **Known caveat:** when LangGraph resumes, it re-runs the interrupted node. Side effects before an interrupt must therefore be idempotent, which the action gateway's idempotency keys guarantee.

### D-041 · Memory — Accepted
- **Decision:** Two tiers.
  - **Run state:** checkpointed and resumable.
  - **Long-term memory:** scoped per user or per agent, with provenance and erasability (past runs, outcomes, approval feedback).
- The KB is **read-only for agents**. Agents change it only through actions on source systems, which flow back in through the connectors.

### D-042 · Audit — Accepted
- **Decision:** One append-only trace per run. It records:
  - who started the run, the agent and its version, and on whose behalf it acts
  - the tools called, and the **object IDs + versions + `as_of`** that were read
  - policy decisions
  - the model, prompt version and parameters
  - approvals, action payloads and external responses
- **Purpose:** replay of "what did the agent know when it acted" also feeds evaluation.
- **Open:** separating content from metadata (for stricter access and shorter retention) is a production refinement and is listed in the risks.

---

## 5. Self-maintenance

### D-050 · Change and delete propagation — Accepted
- **Change:** bronze appends → silver closes the old version and opens a new one → gold creates a new version → lineage finds the dependent serving artifacts → they recompute.
- **Delete:** a tombstone (from an event, an ID-snapshot diff, or a read-through 404) → silver marks `is_deleted` → gold removes the object and its links → lineage purges the dependent artifacts.
- Nightly reconciliation (an ID-snapshot diff) catches missed events.

### D-051 · GDPR erasure — Open (risk register)
- **Decision:** Kept out of the detailed design for this assignment. It is listed as a risk: erasure must reach bronze history, derived artifacts, memory and the audit content. A candidate approach (crypto-shredding plus lineage purge) is mentioned in one line.

---

## 6. Technology choices

### D-060 · Presentation approach — Accepted
- **Decision:** Capability-first. For each component the doc states:
  1. The required capabilities
  2. Selection criteria
  3. The proposed default and why
  4. Alternatives, and when each would win
  5. **The decision owner** (Data Platform, Security, Procurement, Enterprise Architecture), recorded as an ADR to be ratified
- **Why:** An AI engineer proposes; platform, security and procurement ratify. This still satisfies the brief's requirement for a technology proposal per component, with exclusions.

### D-061 · Platform direction — Proposed (ADR, owner: EA + Data Platform)
- **Recommended:** a **hybrid**.
  - A lakehouse platform (e.g. Databricks) for the data plane and governance: managed connectors, transforms, catalog-level ABAC, lineage, audit tables, metric views, MLflow evaluation.
  - **Owned, portable code for the agent plane:** ontology service, policy, MCP gateway, action gateway, runtime, memory (Postgres).
- **Alternatives discussed:**
  - **Full OSS** (Airbyte/dlt, Debezium/Kafka, Postgres, dbt, OpenFGA, Temporal, LangGraph). Wins when there is no existing lakehouse, a strong platform team, or sovereignty or cost constraints.
  - **Snowflake** (Horizon + Cortex). Equivalent, if the company is already a Snowflake shop.
  - **Palantir Foundry.** The only native objects + links + actions ontology, rejected for cost and lock-in.
  - **Glean.** Good permission-aware search with light actions, but weak at durable multi-step workflows and cross-department structured joins.
- **Research facts to cite (as of Nov 2026):**
  - Databricks "Genie Ontology" (GA 2026-11-11) is a semantic and context layer for retrieval and NL-to-SQL. It has **no typed actions**, so it does not replace our ontology and action contract.
  - Databricks vector search (AI Search) has **no row-level ACLs**, so permission filtering is ours to build in every option.
  - Agent products churn heavily, which is why the agent plane is kept outside the vendor.
- **Honest caveat:** the hard parts are custom in every option: permission extraction, permission-aware retrieval, the ontology, and actions.

### D-062 · Scenarios used in the doc — Accepted
1. **Roadmap signal agent** (main, end to end). Sales demand signals are matched to Engineering epics and Product PRDs, quantified, and turned into proposed epic priority changes or new epics, with approval.
2. **Procure-to-pay invoice exception.** Shows approval chains, timers and escalation (durable engine), deterministic thresholds, idempotency, and verify-then-act.
3. **Contradiction Hunter** (policy/spec change propagation). An Engineering or Product change flags dependent Sales and Support documents and down-ranks them. Shows lineage-driven self-maintenance across departments.
4. **HR policy chatbot** (one line). Shows the same platform covers Q&A.

---

## 7. Quality evaluation

### D-070 · Evaluation and monitoring — Accepted
| Group | Metrics |
|---|---|
| Data | Freshness vs SLA, completeness (reconciliation counts), **permission-leak rate** (persona tests) |
| Knowledge | Entity-resolution / link precision, extraction accuracy on a golden set, tool / search accuracy |
| Agent | Task success, **approval-rejection rate** (a proxy for bad proposals), cost and latency per run |

- **Responses when something goes wrong:** quarantine a source on a contract breach · circuit-break an action type · roll back a prompt or model version.
- **CI gate:** zero permission leaks across the persona matrix, and zero hits on deleted data after a delete.

---

## 8. Proof of concept

### D-080 · Use case — Accepted
- **Use case:** the roadmap signal agent.
- **Real:** the pipeline, agent loop, HITL, policy and action gateway.
- **Mocked:** the sources, and the outputs of actions (the Jira MCP response).

### D-081 · Data layer in the POC — Accepted
- **Decision:** A miniature but **real** pipeline, using the same interfaces as production.
- **Sources:** three mock sources with different shapes: CRM JSON, a Jira table, and markdown PRDs.
- **Change detection:** one mechanism for all three, snapshot + hash diff (which also detects deletes). The other mechanisms are described in the doc only.
- **Pipeline:** real bronze → silver → gold → views, with lineage columns.

### D-082 · POC stack — Accepted
| Concern | Choice |
|---|---|
| Language / env | Python 3.12, `uv` |
| Storage | SQLite (layers, views, audit, LangGraph checkpointer) — no Docker |
| Retrieval | **SQLite FTS5 / BM25**, section-level, permission-filtered; no embeddings |
| Gateway | FastMCP server (read tools + action types) |
| Agent | LangGraph with SQLite checkpointer and `interrupt()` for approval |
| UI | FastAPI + htmx + Jinja, single page (persona picker, scenario buttons, agent trace, approval card, data/lineage panel, audit) |
| LLM | Any OpenAI-compatible endpoint via `.env` (`LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`); defaults Nous Research / `openai/gpt-6-luna`; `LLM_PROVIDER=fake` offline |
| Identity | Three hardcoded personas (PM, Sales rep, Eng IC) with groups |

In the doc, BM25 search is presented as the "no-embedding baseline". Hybrid search is what production adds for scale and synonyms.

### D-083 · POC scenarios — Accepted
1. **Happy path.** The PM runs the agent, which ranks feature requests and proposes changes (approval required). The PM **approves or rejects**. On approval, the mocked Jira MCP call runs and the audit trail is written.
2. **Policy deny.** A Sales rep asks the agent to reprioritize an epic. The request is denied, and the rule that fired is shown.
3. **Same question, two personas.** Deal amounts are masked or hidden for the Eng IC.
4. **Change and delete propagation.** A deal amount is edited and a deal is deleted at the source. The change flows bronze → gold → views, and the ranking changes.
5. *(Optional)* **Verify-then-act abort.** The source changes between proposal and approval, so the action aborts.

Demand score (placeholder, owned by Product): weighted open pipeline + lost revenue in the last 12 months + number of distinct customers.

### D-084 · Repo layout — Accepted
```
README.md              setup in 3 commands, scenario guide
docs/design.md         Deliverable 1
docs/ai-sdlc.md        process write-up
docs/decisions.md      this file
sources/               mock CRM json, jira.sqlite, prds/*.md + mutate scripts
kb/connectors/         SDK interface + 3 connectors + contracts/*.yaml
kb/pipeline/           bronze.py silver.py gold.py views.sql lineage.py
kb/gateway/            mcp_server.py policy.py actions.py audit.py
agent/                 roadmap_agent.py (LangGraph), memory
app/                   FastAPI + htmx single page
scenarios              buttons in the UI (app/templates/index.html) + tests/test_actions_and_agent.py
tests/                 pipeline, policy-leak, delete-propagation, scenario smoke
```

---

## 9. Packaging and process

### D-090 · Document format — Accepted
- **Working version:** Markdown in the repo (`docs/design.md`), with Mermaid diagrams.
- **Final version:** a styled document with a look inspired by the assignment's, exportable to PDF.
- **Outline:**
  0. Summary + assumptions table (known vs assumed)
  1. Critical reading of the brief
  2. Architecture
  3. Data connection
  4. Knowledge representation
  5. Agent access
  6. Self-maintenance
  7. Technology choices
  8. Trade-offs
  9. Quality evaluation
  10. Scenarios
  11. Risks and open questions
  12. Appendix: POC → production mapping

### D-091 · AI-SDLC write-up — Accepted
The write-up describes the process as it actually happened:
1. **Design:** this grilling session plus research subagents → `decisions.md`
2. **Spec → plan:** written by AI, reviewed by a human
3. **Build:** implementation against tests, with subagents for independent modules
4. **Test:** policy-leak and delete-propagation gates
5. **Review:** automated code review, plus human review of the critical paths (policy, action gateway)
6. **What the AI got wrong and how it was caught:** taken from a running log kept during the build

### D-092 · Order of work — Accepted
`decisions.md` → doc skeleton + diagrams → POC → the doc sections that reference the POC → AI-SDLC write-up.

### D-093 · Generic tools, declarative action types — Accepted
**Context.** The review flagged `live_get_epic`, a tool for one object type. With dozens of sources and object types, one hand-written function per object or per action cannot scale.
**Decision.**
- The gateway exposes a small, fixed set of *generic* tools over the ontology: `get_object`, `neighbors`, `search`, governed metrics, `live_get(object_id)`, `propose_action(type, params)`.
- `live_get` works for any object: gold lineage → source record → connector registry → the same silver normalizer → the same policy.
- An action type is a config entry: required groups, approval level, approver group, target MCP tool with an argument mapping, fields to verify, link that must be confirmed. The gateway runs every action through the same path: policy, approval, claim, verify, call, audit.
- The agent picks among these few tools. It never needs a new tool per object type.
- Writes go to the target system's own MCP server (vendor or community), called by the gateway on behalf of the user. No connector-specific write code.
**Custom code is limited to:** one connector per source (read side: `list_ids/get/acl/changes`), one silver normalizer per source object, ontology builders for cross-source links, and governed metric definitions. These scale with sources and with the business concepts that need a governed definition, not with questions or use cases.
**Rejected.** Exposing each vendor MCP server directly to agents (it bypasses the source ACL ∩ agent scope check, verify-then-act, and a single audit). Code-generated tools per object type (the tool list grows and tool choice gets worse).

### D-094 · Separation of duties on approvals — Accepted
An action's requester can never approve it. `execute_action` is limited to the run that proposed it, and the requester's rights are re-checked at execution. Execution claims the action atomically (`approved → executing`), so writes are at most once. Denials are committed to the audit before the error is raised.


### D-095 · Central registry for external connections and models — Accepted
**Context.** Action types point at tools on external MCP servers (Jira, mail, calendar, CRM). Agents and the pipeline call LLMs. Without a central point, every app would hold its own vendor credentials, provider keys and quotas, and nobody would know who calls what.
**Decision.** There are two catalogs and three gateways.
- **Catalog of external tools** (what exists): one entry per external MCP server. Each entry holds the connection, the credentials (in the gateway, never in apps), the owner, the tools exposed (allow-list), and rate limits. Owned by Platform + Security.
- **Registry of action types** (what agents may do): a curated subset with governance attached (D-032, D-093). Owned by domain owners. A vendor tool never becomes an action automatically.
- **Three gateways:**
  - **KB gateway** (ours): data, policy, action semantics.
  - **MCP gateway** (bought): connection registry, secrets, tool allow-list, rate limits.
  - **Model gateway** (bought): a single OpenAI-compatible endpoint, routing and fallbacks, per-team or per-agent keys and budgets, logging of every call.
- **Only the action gateway's service principal** may execute tools on the MCP gateway. Agents get no grant there, otherwise they would bypass policy, approvals and verify-then-act.
**Technology.** The MCP gateway and the model gateway are separate *roles*, but in practice they can be **one component**:
  - **Unity Gateway** on Databricks: MCP services and model services as Unity Catalog securables, with grants, rate limits, budgets and inference tables.
  - **LiteLLM** outside Databricks: proxy for models plus an MCP gateway, with virtual keys and budgets.
  
  One product means one place for credentials, grants, quotas and logs. The split stays logical, so the product can change without touching agents or the KB gateway. The choice follows the platform decision (D-061).
**POC.** `kb/llm.py` is already the single point for LLM calls (OpenAI-compatible `LLM_BASE_URL`): moving to a model gateway only changes configuration. The MCP server registry is hardcoded in `kb/gateway/mcp_client.py` (two in-process servers, no credentials). This is a stated simplification.
**Rejected.** Agents calling vendor MCP servers or LLM providers directly (keys spread across apps, no quotas, no single audit). Making the vendor gateway the agents' entry point (it governs *which tool*, not *which record*, approvals or verify-then-act; see §5.1).

---

## 10. Risk register (seed)

| Risk | Note |
|---|---|
| Permission extraction is the weakest link | Many connectors don't carry ACLs → default-deny fallback, persona leak tests |
| Ontology ownership | Depends on domain owners existing and having time |
| Extraction / ER quality | LLM-produced facts can be wrong → confidence, golden sets, no actions on unconfirmed links |
| GDPR erasure | Must reach history, derived artifacts, memory, audit content (D-051) |
| Vendor churn | Agent products change fast → agent plane kept portable |
| Cost | Lakehouse + per-token costs are spiky → quotas per department, FinOps guardrails |
| Freshness is not uniform | Sources we don't own → tiered SLAs, `stale_data_warning`, verify-then-act |
| Prompt injection via ingested content | Scoped toolsets, typed actions, approval on material writes |

## 11. Inputs used
- Assignment brief: `AI_Engineer_x_REDACTED-COMPANY_Take_home_assignment.pdf`
- Earlier draft: `first_idea.txt`. Agreements kept. Conflicts resolved in favor of this log: scale, stateless consumers, vendor-specific core, learned ontology feeding actions, hard-delete cascade, chunks in gold, no write gateway, unsupported percentages.
- Vendor research (Nov 2026): Databricks (Unity Catalog, Unity Gateway, Genie Ontology, Agent Bricks, Lakebase, Lakeflow Connect, AI Search, MLflow 3); Palantir, Fabric IQ, Snowflake, Glean; LangGraph vs Temporal.

### D-096 · Investigator agent (ReAct), external reads through the KB gateway, HR seed docs — Accepted
**Context.** The roadmap agent is a workflow graph with LLM decision points. The brief's "Q&A over company knowledge" needs an agent whose tool choice is open: nobody knows beforehand whether a question about a deal, an epic or a leave policy needs a graph hop, a search or a live read.
**Decision.**
- A second agent, `investigator-agent`: a ReAct loop where the LLM returns one structured step (`tool + args` or `final_answer + citations`) per call, always through `llm.invoke` (logged and capped by the model gateway). Hard bounds: max steps (config), repeated-identical-call guard, per-run call cap. It sees only its own tools; a request for any other tool is a denied, audited step. Identity is injected by the runtime, never taken from the LLM. Every step is persisted (`agent_step`), so trajectories are testable (docs/evals.md).
- Tools: the six generic read tools plus `live_search(source, query)`; action type `update_epic_priority` only, through `propose_action`. It never executes: the existing approval card decides and the runtime executes after a human (not the requester) approves; verify-then-act is unchanged.
- External reads follow D-095: `live_get` and `live_search` are KB gateway tools. Behind them, the gateway calls the vendor MCP servers through the connection registry (principal `kb-gateway-read`; writes and verify-then-act use `action-gateway`). The registry gained `crm` and `wiki` mock servers and read tools on `jira`; `config.LIVE_READS` maps a source to its server and tools, so there is no per-source tool in the KB gateway. Each call is audited as `mcp_gateway` allow/deny, and the live record gets the same live ACL check, masking and PII redaction as a KB read. Agents still have no path to a vendor server.
- Two HR wiki pages in the seeds: a leave policy visible to all employees and a salary table restricted to the `people` group (persona `hr_bp`). They are ordinary `Doc` objects (ACL from the wiki space permissions, searchable, readable with `get_object`, which now returns the doc body).
**Why.** It shows the other end of the spectrum from the workflow agent, on the same gateway, policy and HITL, with no new access path. Prompt injection is bounded by what the tools can do, not by the prompt.
**Limits.** `LLM_PROVIDER=fake` uses a keyword-routed script as a stand-in for the model's choices. Free-form answer quality is judged only with the real LLM (trajectory evals, docs/evals.md §A). Search is BM25 over doc sections.
