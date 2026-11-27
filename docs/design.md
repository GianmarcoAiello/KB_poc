# Agent-Ready Knowledge Platform — Design Document

> ShopFully & Flipp · AI Engineer take-home · Deliverable 1
> Status: **v1.0** (POC: see [README](../README.md); styled PDF: `docs/design.pdf`, built with `uv run python docs/build_doc.py`). Decision IDs (`D-xxx`) refer to [decisions.md](decisions.md).

---

## 0. Summary

**Problem.** A global company keeps its operational knowledge in many department-owned systems. These systems have no common schema and change continuously. The goal is AI agents that **automate workflows across departments**, and those agents need knowledge that is accurate, current and authorized *at the moment they act*.

**Proposal in one paragraph.** We ingest every source through one connector contract into a layered data plane: **bronze → silver → gold → serving views**. Gold is an **ontology**: typed business objects and links, resolved across departments, each carrying provenance and effective permissions. Agents never see the sources directly. They go through a single **KB gateway** that offers read tools (objects, metrics, search, live read-through) and **typed action types**. A policy check runs on every call and computes *user ∩ agent scope*. Writes pass through an action gateway: it validates the action, requests human approval where needed, re-verifies the target against the source, executes, and audits. Lineage carries every change and delete forward through the layers, so the system maintains itself.

**Three ideas this design defends:**
1. **RAG is not the core.** Workflow agents need objects, relations, state and permitted actions, so retrieval is one tool among several (§1).
2. **AI in the pipeline produces facts with provenance; AI in the agent makes decisions on those facts** (§4.3).
3. **Authorization is enforced at read *and* at write, and every write is re-verified against the source at action time** (§5).

### 0.1 Assumptions

The **Known** column comes from the brief. The **Assumed** column holds our own assumptions, and these are the starting point for discussion.

| Topic | Known (brief) | Assumed |
|---|---|---|
| Organization | Global; departments own their sources | 500–1000 employees, 8–12 departments, one corporate IdP (SSO + SCIM) |
| Sources | Many, heterogeneous formats and access methods | ~40–80 sources: SaaS (CRM, ITSM, wiki, HRIS, ERP), internal DBs, file stores |
| Volume | — | ~5–20M records/docs, ~50–200 GB text, ~50–200k changes/day |
| Change pattern | Creates, edits and deletes daily, uncoordinated | Some sources emit events, many only support polling, few report deletes |
| Consumers | Agents automating workflows; HR chatbot, roadmap agent | 10–30 production agents by year 2; ~50–300 agent queries/min at peak |
| Freshness | "Current at the moment they act" | Tiered: < 5 min for event-driven sources, 15 min–24 h for polled ones; live verification before writes |
| Regulation | — | GDPR applies (EU staff and customers) |
| Team | — | Small central platform team plus one domain data owner per department |
| Platform | — | Cloud-hosted; the company runs or will adopt a lakehouse (see §7) |

---

## 1. Critical reading of the brief

- **"Knowledge base" suggests a document store plus Q&A.** The stated goal, though, is *workflow automation*. A workflow agent needs to know what a thing is, how it relates to other things, its current state, what it may do to it, and who must approve. Similarity search over chunks answers none of these. → The agent contract is an **ontology plus action types**, and retrieval is one capability inside it.
- **"Accurate, current and authorized at the moment they act"** is three separate requirements:
  - *accurate*: provenance plus entity-resolution confidence
  - *current*: per-source freshness, staleness flags, live verification before writes
  - *authorized*: source permissions ∩ agent scope, checked at both read and write
- **"Maintains itself without manual intervention"** cannot be fully true. Entity links with low confidence, breaking schema changes and ontology evolution all need human owners. The design keeps those interventions **rare, routed and auditable** rather than claiming they disappear.
- **Uniform freshness is not something we can promise** over systems we don't own. We promise *declared* freshness per source, plus verification at action time.
- **Most of the difficulty is not AI.** Permission extraction, delete detection and ownership dominate the risk (§11).

---

## 2. Architecture

### 2.1 Overview

![Architecture overview](figures/architecture.svg)

### 2.2 Components and responsibilities

| Component | Responsibility | Key decision |
|---|---|---|
| Connectors | Pull or receive changes, deletes and permissions; emit a uniform bronze envelope | D-010, D-011 |
| Bronze | Immutable evidence; supports replay and audit | D-020 |
| Silver | Clean, typed source truth, with history and normalized permissions | D-020 |
| Gold (ontology) | Cross-department business objects and links, with provenance and effective permissions | D-003, D-020, D-022 |
| AI enrichment | Fact extraction, clustering and entity resolution, with versioned prompts | D-021 |
| Serving views | Rebuildable projections optimized per access pattern | D-020 |
| KB gateway | Single entry point for agents: authentication, tool scoping, rate and cost limits | D-030 |
| Policy | Computes effective permission = source ACL ∩ attribute overlay ∩ agent scope | D-031 |
| Action gateway | Typed writes: schema, preconditions, idempotency, approval, verify-then-act, execution | D-032, D-033 |
| MCP + model gateway | Registry of external MCP connections and secrets; single entry point for LLM calls, with routing and budgets | D-095 |
| Agent runtime | Reference consumer: run state, memory, approval inbox | D-040, D-041 |
| Audit | Append-only trace per run | D-042 |
| Eval & monitoring | Data, knowledge and agent quality; automatic responses to failures | D-070 |
| Governance | Ownership, source contracts, ontology change process | D-023 |

### 2.3 Data flow: source to agent and back

```mermaid
sequenceDiagram
  autonumber
  participant SRC as Source (CRM)
  participant C as Connector
  participant P as Pipeline (B→S→G→V)
  participant GW as KB gateway + policy
  participant A as Agent
  participant H as Approver
  participant AG as Action gateway
  participant J as Target (Jira)

  SRC->>C: change / delete
  C->>P: bronze envelope (idempotent)
  P->>P: silver → gold (AI facts, ER) → views (lineage recompute)
  A->>GW: read tools (user ∩ agent scope)
  GW-->>A: objects + versions + as_of (+ stale flag)
  A->>AG: propose action (typed)
  AG->>H: approval request with preview
  H-->>AG: approve / reject
  AG->>J: verify-then-act: re-read target
  AG->>J: execute (via MCP gateway, on behalf of user)
  AG-->>A: result
  J-->>C: change flows back through ingestion
```

---

## 3. Data connection

### 3.1 One interface, several sourcing options

Every connector implements `changes(since)`, `get(id)`, `acl(id)` and `list_ids()`, and emits the same bronze envelope. When a source needs a connector, we try these options in order (D-010):

1. **Managed connector** from the platform vendor, for high-volume SaaS (CRM, ITSM, wiki, drives, ERP, database CDC).
2. **Open-source connector**, for the long tail.
3. **Custom connector** built on our SDK, for internal apps and for any source whose permissions or webhooks the first two options don't expose.

*Why:* connectors are the costliest part to maintain, so we buy before we build. Keeping one contract means everything downstream works the same whichever option a source uses.

### 3.2 Source contract

Each source has a contract, owned by its domain owner (D-011):

```yaml
source: jira-cloud-eng
owner: eng-data-owner
change_detection: webhook          # webhook | cdc | poll | snapshot
delete_detection: [tombstone, id_snapshot_diff]
permissions: { extractable: true, model: project_permission_scheme }
freshness_tier: 5m
sensitivity_default: internal
```

| Change detection | Example | Sees deletes? |
|---|---|---|
| Webhook / events | Jira, Slack, CRM platform events | Yes (tombstones), but events can be lost → polling fallback |
| CDC | Internal Postgres / SQL Server | Yes, exactly |
| Incremental poll | APIs with an `updated_since` cursor | **No** → needs ID-snapshot diff |
| Snapshot | Daily CSV over SFTP | Yes, via diff against the previous snapshot |

### 3.3 The hard parts, handled explicitly

- **Deletes.** Most APIs never say when something disappears. Three mechanisms cover it: tombstones, a periodic ID-snapshot diff, and a 404 found by read-through at action time.
- **Permissions.** These are the weakest link. Many connectors don't carry ACLs at all. A source whose permissions can't be extracted is **default-deny**: only its domain group can see it, or it stays federate-only.
- **Processing guarantees.** Delivery is at-least-once, and the bronze writer is idempotent on `(source, id, content_hash)`. Ordering is kept per object.
- **Schema drift.** Additive changes evolve automatically. Breaking changes quarantine the affected records and alert the owner.

---

## 4. Knowledge representation

### 4.1 Layers

| Layer | Question it answers | Transforms | Read by |
|---|---|---|---|
| **Bronze** | What exactly did the source send, and when? | None; adds metadata only | Replay, audit |
| **Silver** | What does this source say, cleaned? | Parse, type, normalize, dedupe, map permissions to IdP groups, tag PII, keep SCD2 history, check contracts | Gold pipelines |
| **Gold** | What is true about the business across sources? | Map to ontology types, entity resolution, survivorship, AI fact extraction, link inference | Serving views |
| **Serving views** | What's the fastest way to give this to an agent? | Denormalize, aggregate, index | Agents, via the gateway only |

The medallion pattern needs two adjustments for agents. **Gold is the ontology, not BI marts**, because agents navigate and act on objects. **Serving views are rebuildable caches, not a fourth quality tier.** Every gold row and every view records its input `(source_id, version)`, and this **lineage** drives incremental recomputation and delete purges.

### 4.2 Worked example: roadmap signals

The sources describe the same need with different words, in different systems, with no shared key:

| Sales (CRM) | Engineering (Jira) | Product (wiki) |
|---|---|---|
| "Need SSO for 400 store managers" · "SAML login required by IT" · lost: "no single sign-on" | Epic PROD-311 "SAML/OIDC federation", Backlog, P3 | PRD-77 "Enterprise Identity – retailer SSO", approved |

![One deal through the layers](figures/transformation.svg)

**Gold transforms, in order:**
1. **Customer resolution.** The CRM account, a Jira label and a PRD mention resolve to one `Customer`, using deterministic keys first and then fuzzy or LLM matching with a confidence score.
2. **Demand-signal extraction (LLM, versioned prompt).** Turns each deal note or lost reason into a statement of the capability requested.
3. **Clustering.** Groups signals into a canonical `FeatureRequest`.
4. **Linking.** Connects feature requests to epics and PRDs. Each link carries a confidence score, and low-confidence links go to the owner for review.

**On change:** a deal amount is edited → a new silver version → a new gold `Deal` version → lineage invalidates `feature_demand` → it is recomputed → the agent's next run sees the new ranking. A delete follows the same path as a tombstone.

### 4.3 Where AI runs (D-021)

**AI in the pipeline produces facts with provenance. AI in the agent makes decisions on those facts.**
- Pipeline facts are computed once, reused by every agent, evaluated against golden sets, and reproducible.
- The cost is that changing an extraction prompt means **backfilling** the affected rows, so prompts are versioned like code.
- Formulas (thresholds, scores, accruals) are **deterministic tools**, never computed by an LLM.

### 4.4 Entity resolution and trust (D-022)

Deterministic keys come first, then LLM-assisted matching with a confidence score, then owner review for anything below threshold. Agents see the confidence and provenance of every link. **Actions never rely on unconfirmed links.**

### 4.5 Ownership (D-023)

- The **platform team** owns the shared types (Customer, Employee, Product, Team), the gateway, policy and evaluation.
- **Domain owners** own their mappings, their domain types, sensitivity labels and the action approvals in their area.
- Changes to the ontology go through reviewed PRs.

---

## 5. Agent access

### 5.1 One gateway, MCP-first (D-030)

The gateway exposes MCP, plus a REST equivalent. Tool families:

| Family | Examples | Backed by |
|---|---|---|
| Objects | `get_object`, `neighbors`, `find_objects` | Gold / object view |
| Metrics | `metric(name, by, filters)` | Governed metric definitions |
| Search | `search(query, types)` | Text index; hybrid in production, BM25 in the POC |
| Live read | `live_get(object_id)`, `live_search(source, query)` | Gold lineage → the source's read tool through the MCP gateway (§5.6) → silver normalizer; live ACL and masking applied, rate-limited |
| Actions | `propose(action_type, params)` | Action gateway |

The set is **small and fixed** (D-093). Tools are generic over the ontology, never one per object type or per question. An action type is a config entry: target MCP tool, argument mapping, approver group, fields to verify. So adding a source or an action does not add gateway code. Custom code grows only with sources (connector and normalizer) and with governed metrics.

Each agent **sees only the tools its scope allows**. This limits the blast radius of prompt injection. Every response carries `version`, `as_of` and `stale_data_warning`.

### 5.2 Authorization (D-031)

```
effective_permission = source_ACL  ∩  attribute_overlay (sensitivity, PII, region)  ∩  agent_scope
```

- Source permissions are the baseline and are **never widened**. The overlay can only narrow them.
- Permissions are enforced **at read time** (row filtering in the views) and **at write time** (action gateway).
- Sensitive objects get a live re-check against the source, and revocations take a fast path.
- Every allow/deny decision is logged together with the rule that produced it.

### 5.3 Actions and human-in-the-loop (D-032, D-033)

![Action lifecycle](figures/action_lifecycle.svg)

- **Two approval levels.** *Automatic* covers reads and reversible internal actions; the user is notified and gets an undo window. *Approval required* covers anything external, material, sensitive or irreversible.
- Domain owners set the level for each action type. Policy can raise a level at runtime but never lower it.
- Actions run **on behalf of the user** wherever the target supports delegated OAuth. Otherwise they run as a scoped service principal, and the audit records which was used. **Agents never hold secrets.**

### 5.4 Runtime, state and memory (D-040, D-041)

- **LangGraph with a persistent checkpointer** handles interactive and short workflows. Approval is implemented as an `interrupt()`, which saves state so the run can resume.
- A **durable workflow engine** (e.g. Temporal) wraps LangGraph once processes span days or need timers and compensation, as in the invoice exception scenario (§10).
- **Memory has two kinds.** *Run state* is the checkpointed workflow. *Long-term memory* is scoped per user or per agent, with provenance, and can be erased.
- **The KB is read-only to agents.** They change knowledge only through actions on source systems, which then flow back through ingestion.

### 5.5 Audit (D-042)

There is one append-only trace per run. It records:
- who: the user, the agent and its version, and on whose behalf the run acted
- what it read: the tools called, with object IDs, versions and `as_of`
- the policy decisions
- the model and prompt versions
- the approvals
- each action's payload and the external response

From this trace we can replay *what the agent knew when it acted*.

### 5.6 External connections and models (D-095)

Actions write through external MCP servers (Jira, mail, calendar, CRM), and live reads go through the same servers. Agents and the pipeline call LLMs. Both are managed centrally, with **two catalogs** kept apart:

| | Catalog of external tools | Registry of action types |
|---|---|---|
| Answers | What exists | What agents may do, and under which rules |
| Entry | Connection, credentials, owner, tools exposed (allow-list), rate limits | Required groups, approval level, approvers, fields to verify, mapping to a tool |
| Seen by | The KB gateway only (action gateway for writes, live-read path for reads) | Agents, within their scope |
| Owner | Platform + Security | Domain owners |

A vendor tool never becomes an action automatically: someone decides its risk level, its approvers and what to verify first. This keeps hundreds of vendor tools out of the LLM's hands.

The roles map to three gateways:
- **KB gateway (ours).** The agents' only entry point: data, policy, action semantics (§5.1–5.3).
- **MCP gateway (bought).** Registry of external MCP servers. It holds the credentials, so apps never do. It exposes an allow-list of tools and applies rate limits. Only the KB gateway's service principals may call tools here: one for writes (the action gateway), one for live reads. Agents get no grant, so they cannot bypass policy, approvals or verify-then-act. A live read is checked against the live record's ACL and masked like any other read, and every call is audited.
- **Model gateway (bought).** A single OpenAI-compatible endpoint for every LLM call. It provides routing and fallbacks, per-team or per-agent keys and budgets, and a log of every call that also feeds evaluation (§9). Provider keys live only here. Calls carry a role (extraction or agent), so cheap and strong models get separate budgets and routing.

**One product can play both bought roles.** The MCP gateway and the model gateway are separate roles, but the technology choice can collapse them into one component. **Unity Gateway** does this on Databricks: MCP services and model services are Unity Catalog securables, with grants, rate limits, budgets and inference tables. **LiteLLM** does it outside Databricks: a model proxy plus an MCP gateway, with virtual keys and budgets. One product means one place for credentials, grants, quotas and logs. The split stays logical, so the product can change without touching agents or the KB gateway.

**Why not let the vendor gateway be the agents' entry point?** It governs *which tool* a principal may call. It does not govern *which record* (source ACL ∩ agent scope), approvals with separation of duties, or verify-then-act. Those stay in the KB gateway.

---

## 6. Self-maintenance

| Event | Propagation |
|---|---|
| Create | Bronze append → silver row → gold object and links → views recompute |
| Update | Silver closes the old version (SCD2) → new gold version → lineage finds dependent views → recompute |
| Delete | Tombstone (event / ID diff / 404) → silver `is_deleted` → gold removes object and links → lineage purges dependent artifacts |
| Missed events | Nightly reconciliation: ID-snapshot diff and counts against the source |
| Schema change | Additive changes evolve automatically; breaking changes quarantine records and alert the owner |
| Permission change | ACL re-sync → effective permissions recomputed → revocations take the fast path |
| Prompt / model change | Backfill only the gold rows produced by that prompt version |

**Showcase scenario: the Contradiction Hunter** (§10). When an Engineering or Product object changes, lineage and links identify the Sales and Support documents that depend on it. Those documents are flagged and down-ranked, and their owners get a task.

**GDPR erasure** is not detailed in this version. It must reach bronze history, derived artifacts, memory and audit content (see §11, D-051).

---

## 7. Technology choices

**How to read this section.** An AI engineer *proposes*; platform, security and procurement *ratify*. For each component we state the capabilities it needs, a proposed default, the alternatives and when each would win, and who owns the final decision (as an ADR) (D-060).

### 7.1 Platform options (D-061, ADR owner: Enterprise Architecture + Data Platform)

| Dimension | Hybrid: lakehouse data plane + owned agent plane (**recommended**) | Full open source | Snowflake equivalent |
|---|---|---|---|
| Connectors | Managed for major SaaS; OSS for the long tail | Airbyte/dlt + Debezium; we run and patch them | Managed + partners |
| Governance | Catalog-level ABAC, row filters, column masks | OpenFGA/Cerbos + Postgres RLS, all glued by us | Horizon |
| Lineage / audit | Built in | OpenLineage; we build the audit sink | Built in |
| Ops burden | Low on the data plane | High: roughly 2–3 extra platform engineers | Low |
| Cost profile | Licence-heavy, spiky; needs FinOps guardrails | People-heavy, predictable | Licence-heavy |
| Lock-in | Medium, mitigated by open table formats, Postgres serving and MCP | Minimal | Medium |
| Time to value | Weeks | Months | Weeks |
| Wins when | Small team, need for speed, a lakehouse already exists | No lakehouse, strong platform team, sovereignty constraints | Already a Snowflake shop |

**Excluded:**
- **Palantir Foundry.** It is the only option with a native objects + links + actions ontology, but its cost and lock-in are too high at this company size.
- **Glean** (or a similar enterprise search product) as the whole solution. It is strong at permission-aware search with light actions, but weak at durable multi-step workflows and at structured joins across departments.

**Facts that shape the choice (Nov 2026):**
- The lakehouse vendors' "ontology" layers are semantic layers for retrieval and NL-to-SQL, **without typed actions**. They complement our ontology contract; they don't replace it.
- Managed vector search **does not enforce row-level ACLs**, so permission filtering is ours to build in every option.
- Vendor agent products churn quickly, which is why the agent plane stays portable.

**Honest caveat:** the hardest parts are custom in every option: permission extraction, permission-aware retrieval, the ontology, and actions.

### 7.2 Per component

| Component | Needed capabilities | Proposed default | Alternatives (when they win) | Decision owner |
|---|---|---|---|---|
| Ingestion | Incremental changes, delete detection, permission extraction, managed auth | Managed lakehouse connectors + OSS for the long tail + custom SDK | Fivetran (broader catalog, at a cost); Airbyte only (OSS stack) | Data Platform |
| Storage / transforms | History (SCD2), CDC apply, open format | Delta/Iceberg tables + declarative pipelines | dbt on Postgres/DuckDB (small scale) | Data Platform |
| Governance & catalog | ABAC, lineage, audit tables | Lakehouse catalog | OpenFGA + OpenLineage (OSS) | Security + Data Platform |
| Ontology & object serving | Typed objects/links, low-latency lookup | Owned service on Postgres | Graph DB (rejected: ops cost, no need at this scale) | AI Platform |
| Metrics | Governed definitions | Lakehouse metric views | Cube / dbt semantic layer | Data Platform |
| Search | Hybrid search, permission filter | Lakehouse vector search + our permission filter | OpenSearch / pgvector | AI Platform |
| Policy | user ∩ agent, ABAC, explainable decisions | Cerbos/OpenFGA as the policy decision point, plus catalog row filters | Catalog ABAC only (doesn't cover agent scope) | Security |
| KB gateway | MCP + REST, tool scoping, record-level policy, actions | Owned gateway | Vendor MCP gateway only (no record-level policy or action semantics) | AI Platform + Security |
| MCP + model gateway (D-095) | External MCP registry and secrets, tool allow-list; LLM routing, fallbacks, budgets, call logs | **One component:** Unity Gateway (on Databricks) or LiteLLM (otherwise) | Separate products per role (e.g. a cloud MCP gateway + a model proxy), if the org already runs one | AI Platform + Security + FinOps |
| Agent runtime | Checkpoints, interrupts, durable execution | LangGraph + Postgres; Temporal when needed | Vendor-managed agents (churn risk) | AI Platform |
| Eval & tracing | Traces, LLM judges, monitoring | MLflow | Langfuse / Phoenix | AI Platform |
| LLMs | Tool use, cost tiers | Provider-agnostic; small model for extraction, frontier model for agents | Single vendor | AI Platform + Procurement |

---

## 8. Trade-offs

| We chose | Over | We gain | We pay |
|---|---|---|---|
| Materialize + live verification | Pure federation | Joins, history, ER, reproducible eval | A copy of the data to secure; a freshness lag |
| Ontology contract | RAG-first | Agents that navigate and act; deterministic answers | Ontology ownership and maintenance |
| AI facts computed in the pipeline | Facts derived at agent time | Reuse, auditability, evaluability | Backfills when prompts change |
| Source ACLs ∩ narrowing overlay | Central RBAC only | No accidental widening of access | ACL extraction effort; default-deny gaps |
| Single gateway | Per-department MCP servers | One enforcement and audit point | A central bottleneck; needs scaling and HA |
| Action gateway with approvals | Agents calling APIs directly | Safety, idempotency, audit | Latency; humans in the loop |
| Hybrid platform | Full OSS / full vendor | Speed plus portability where churn is high | Two operating models; vendor cost |
| Data-mesh-lite | Central team owns everything | Scales with domain knowledge | Depends on owners being available |

---

## 9. Quality evaluation

| Group | Metrics | How measured |
|---|---|---|
| Data | Freshness vs SLA · completeness · **permission-leak rate** | Reconciliation counts against sources; persona test matrix |
| Knowledge | Entity-resolution / link precision · extraction accuracy · tool and search accuracy | Labeled golden sets per domain; LLM judges plus spot checks |
| Agent | Task success · **approval-rejection rate** · cost and latency per run | Scenario suites; traces; production feedback |

**Responses when a metric degrades:**
- quarantine a source when its contract is broken
- circuit-break an action type
- move an agent's actions to *approval required* when its rejection rate spikes
- roll back the prompt or model version

**CI gate:** zero permission leaks across the persona matrix, and zero hits on deleted data after a delete test.

**Concrete instance in the POC:** the [`tests/`](../tests) suite runs offline and is a miniature of these gates:
- `test_policy.py`: persona leak matrix, masking, search ACL, agent scope, audit
- `test_pipeline.py`: SCD2 history, lineage, idempotency, delete purge, contract quarantine
- `test_actions_and_agent.py`: deny, approver rights, separation of duties, execute scope, at-most-once, idempotency, verify-then-act, pause/resume, memory

---

## 10. Scenarios

1. **Roadmap signal agent** (main; built in the POC).
   - Sales demand signals are matched to Engineering epics and Product PRDs and quantified.
   - The agent proposes epic priority changes or new epics, which require approval.
   - Exercises: entity resolution, AI facts, metrics, policy, actions.
2. **Procure-to-pay invoice exception.**
   - Trigger: the three-way match between purchase order, goods receipt and invoice fails.
   - The agent holds the payment and requests a credit note; approvals are routed by amount threshold, and escalate after 48 h.
   - Exercises: durable engine (timers, escalation), deterministic thresholds, idempotency (no duplicate payments), verify-then-act.
3. **Contradiction Hunter** (policy/spec change propagation).
   - A feature is deprecated, or a policy version changes.
   - Dependent Sales enablement and Support documents are flagged and down-ranked, and their owners get a task.
   - Exercises: lineage-driven self-maintenance across departments.
4. **Cross-department Q&A: the investigator** (built in the POC as a ReAct agent). HR questions are one case of it.
   - Open questions such as "why is deal X stalled?", "which customers does epic Y block, and is Jira current?" or "how many days of parental leave do we offer?".
   - The LLM chooses its own tools in a loop: KB search and objects first, then a live read of the source system through the gateways, then a cited answer that says where the KB copy is stale.
   - It stays inside the guardrails: user ∩ agent scope, record-level ACL and masking, a step cap and a call cap. It can only *propose* an action, which needs approval like any other.
   - The same salary-band question gets a refusal for an engineer and an answer for an HR partner.
   - Exercises: agent access, live reads through the MCP gateway, permission-aware retrieval, trajectory evaluation (§9).

---

## 11. Risks and open questions

| Risk | Mitigation | Open question |
|---|---|---|
| Permission extraction is the weakest link | Default-deny; persona leak tests; live re-check for sensitive objects | Which sources expose ACLs at all? |
| Ontology ownership | Data-mesh-lite; small core ontology | Do domain owners exist, and do they have time? |
| Quality of extraction and entity resolution | Confidence scores, golden sets, no actions on unconfirmed links | What precision is acceptable per action type? |
| GDPR erasure | Candidate: crypto-shredding + lineage purge | Retention of audit content vs erasure |
| Vendor churn | Portable agent plane | — |
| Cost | Per-department quotas, model tiering | Budget ownership |
| Non-uniform freshness | Tiered SLAs, stale flags, verify-then-act | — |
| Prompt injection via ingested content | Scoped toolsets, typed actions, approvals, gateway guardrails | — |

---

## 12. Appendix — POC → production mapping

| POC (file) | Production |
|---|---|
| Mock CRM JSON / Jira SQLite / markdown wiki (`sources/`) | Real SaaS sources |
| `SnapshotDiffConnector` (`kb/connectors/base.py`) | Webhooks / CDC / polling / snapshot, per source contract |
| Source contracts (`kb/connectors/contracts/*.yaml`) | Same, owned by domain owners, validated in CI |
| SQLite `bronze`, `silver_*`, `gold_object`, `gold_link` (`kb/pipeline/`) | Lakehouse tables (Delta/Iceberg) + declarative pipelines |
| `ai_fact` cache keyed by prompt version + input hash (`kb/llm.py`) | Same pattern; facts versioned, backfilled on prompt change, evaluated on golden sets |
| `view_demand_input` + lineage recompute (`kb/pipeline/views.py`) | Metric views / object store with incremental refresh |
| SQLite FTS5 (BM25) `view_search` | Hybrid search + permission filter |
| Hardcoded personas (`kb/config.py`) | IdP + SCIM groups |
| `policy.py` | Policy engine (PDP) + catalog ABAC |
| FastMCP `kb-gateway`, in-memory transport; runtime passes identity | Gateway: MCP over HTTP with OAuth tokens, quotas, HA, tool hiding per agent |
| Mock Jira, CRM and wiki MCP servers (`kb/gateway/*_mock_mcp.py`) | Vendor MCP connectors, on behalf of the user |
| `ConnectionRegistry` (`kb/gateway/connections.yaml`): allow-list, credential ref by name | MCP gateway: registered connections, secrets, tool allow-list, rate limits (Unity Gateway or LiteLLM) |
| `kb/llm.py`, OpenAI-compatible `LLM_BASE_URL` | Model gateway: same client, `LLM_BASE_URL` points at the gateway |
| LangGraph + SQLite checkpointer (`agent/`) | LangGraph + Postgres; Temporal for long-running work |
| `audit` table | Append-only audit store + tracing (e.g. MLflow) |
| `pytest` gates | CI gates + online monitoring |

**Simplifications that do not change the architecture:** personas instead of tokens, one change-detection method, in-process MCP, a YAML connection registry instead of a gateway product, a single SQLite file.

**Simplifications that do:** none intended. Every production component has a POC counterpart with the same interface.
