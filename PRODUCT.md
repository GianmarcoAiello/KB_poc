# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

Primary: reviewers of an AI Engineer take-home (ShopFully & Flipp: Head of AI, Staff engineer, CTO profiles). They meet the POC in two situations: alone and offline, exploring after reading the design document, and together with the author in a dedicated review session where the author narrates. The UI must work in both: self-explanatory when alone, a good support for narration when presented.

Secondary: the author, who drives the demo live and must be able to answer "what is happening right now?" at every step.

## Product Purpose

A working miniature of an agent-ready knowledge platform on one use case, the roadmap signal agent. Sales, Engineering and Product keep knowledge in different systems; the agent turns CRM deal notes into demand for feature requests, links them to Jira epics and wiki PRDs, proposes roadmap changes, and executes them only after human approval.

Success after 5-10 minutes, as confirmed by the author: the reviewer understands that (1) the agent is governed, not autonomous: policy is user ∩ agent scope, a human approves, actions are re-verified against the source, and every step is audited; (2) data flows from sources through bronze, silver, gold and views to an action on Jira, with lineage; (3) what is real and what is mocked, stated without oversell; (4) the same question gets different answers per persona because of permissions.

## Positioning

The knowledge base is an ontology plus a governed gateway, not chunk similarity: agents read typed objects and links through one MCP gateway, and every write is a typed action with policy, approval, verify-then-act and audit. The POC makes that contract visible rather than just claimed.

## Operating Context

- Use case 1: roadmap signal agent, a LangGraph workflow with LLM decision points. Nodes: gather, draft, propose, await_approval (checkpointed pause), execute, report.
- Use case 2: investigator agent (ReAct loop) on /ask, with live reads through the MCP gateway.
- A third view lists the gateways (MCP connection registry, per-agent tool visibility, model gateway usage).
- Scenarios are preconfigured: happy path (approve/reject), policy deny, persona comparison, change and delete propagation, verify-then-act abort, investigator.
- Five hardcoded personas (PM, Head of Product, Sales rep, Engineer, HR BP) stand in for an identity provider.
- Runs locally with `uv run uvicorn app.main:app`; `LLM_PROVIDER=fake` runs everything deterministically without an API key.

## Capabilities and Constraints

- The UI is a thin client over the pipeline, agent runner and gateway: it holds no business logic.
- Stack stays FastAPI + htmx + Jinja templates, no build step.
- UI language is English, consistent with the design document and README.
- Real: incremental pipeline, LLM extraction, MCP gateway with filtering/masking/audit, checkpointed agent with approval interrupt, action gateway. Mocked: the three sources, identity (self-asserted user), change detection (one method), Jira target, SQLite everywhere.
- Each step already records structured detail (tools called, denials, action statuses); the audit log records gateway events but is not linked to the step that produced them.

## Evidence on Hand

- Design document: `docs/design.pdf` (the deliverable). README with the architecture pipeline and the real/mocked table.
- Agent graph: `agent/roadmap_agent.py`; investigator: `agent/investigator.py`; UI: `app/main.py`, `app/templates/`.
- No usage analytics or user research exist. Do not invent any.

## Product Principles

1. Make the governance visible: show who decided what, under which rule, at each step.
2. Two levels of detail: plain-language "what happens" first, technical "under the hood" on demand.
3. Never oversell: label mocked parts as mocked wherever they appear.
4. Self-explanatory alone, supportive when narrated: no step should require the author to decode it.
5. The UI reflects the system; it does not fake or simplify behavior the backend does not have.
