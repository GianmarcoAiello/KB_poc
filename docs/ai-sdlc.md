# AI-SDLC — how AI was used to design, build, test and review this

> Status: final, matches the submitted repository (65 offline tests). The mistake log in §6 is a record of what went wrong during the build.

The main tool was Claude Code (agentic coding in the terminal and desktop app), with Sonnet subagents for research, code review, a verification run and an outside-in review of the finished repo. The human (the candidate) owned every decision. The AI proposed options, researched facts, wrote code and ran checks.

## 1. Design: structured interview, not one-shot generation
- **Method.** A "grilling" session. The AI mapped the design as a tree of decisions and asked a round of numbered questions at a time, each with a recommended answer. The human answered or overrode. Facts came from research, never from the human; decisions came from the human, never from the AI.
- **Research subagents** ran in parallel with the interview:
  1. Current vendor landscape (Databricks Unity Catalog / Genie Ontology / Unity Gateway / Lakebase, Palantir, Fabric IQ, Snowflake, Glean, LangGraph vs Temporal). Every claim was tagged *verified / third-party / inference*.
  2. Comparison with the candidate's own earlier draft, plus a catalogue of cross-department scenarios.
- **Human interventions that changed the design:**
  - Questioned "is RAG so important?". This made ontology + actions the agent contract.
  - Asked to keep the medallion vocabulary (bronze/silver/gold). This produced the "gold = ontology, views = projections" refinement.
  - Asked to keep technology choices capability-first, since other roles ratify them.
  - Ran an explicit **simplification pass**, which cut tiers, memory types, crypto-shredding and scenarios.
- **Output:** an ADR-style decision log (kept by the author, not part of the submission), and then the [design document](design.pdf).

## 2. Spec → plan
The decision log and a short hand-off note (both kept outside the repo) served as the spec. Because they hold the full context, a new session could pick up the work without the conversation history. Open points that were already decided were delegated to Sonnet subagents while the human and the main session discussed the undecided ones.

## 3. Build
- Before writing code, the AI checked the installed versions of the fast-moving libraries (FastMCP 4.x, LangGraph 1.x) with small throwaway scripts rather than relying on memory.
- Modules were built bottom-up (sources → connectors → pipeline → gateway → agent → UI). Each layer was run against real data before starting the next one.
- **Second iteration, driven by the human's review:** make the three gateways visible (KB gateway ours; MCP and model gateway as local stand-ins: a YAML `ConnectionRegistry` and `kb/model_gateway.py`, no Docker or LiteLLM to keep setup simple), per-agent tool visibility (one filtered MCP server per agent), and a genuinely agentic use case. The AI proposed three ReAct candidates with a recommendation; the human chose the cross-department investigator plus HR documents and external reads that still go through the KB gateway, to stay compliant with the design (D-096). Before any commit, the app was run end to end with the real LLM on fresh data, and one bug found that way (a wasted-search loop on restricted documents) was fixed.
- `LLM_PROVIDER=fake` was designed in from the start, so the whole system, tests included, runs deterministically offline.

## 4. Test
- An offline pytest suite (65 tests, `LLM_PROVIDER=fake`) acts as release gates: permission-leak matrix, delete propagation, SCD2 and lineage, idempotency, verify-then-act, the agent scenarios, per-agent tool visibility, the connection registry and call cap, and the investigator (tool scope, restricted HR knowledge, step caps, prompt injection, no self-approval).
- **Limit, stated plainly:** these tests prove plumbing and invariants, not LLM quality. Fake mode is a keyword stand-in. Quality evals (golden sets, threshold calibration, trajectory evals) are planned in the design and not built.
- The scenarios were also exercised end to end in a real browser (the in-app browser pane), by clicking through the UI, and with the real LLM on fresh data (all six scenarios, including the investigator with different personas).
- After the build, a Sonnet subagent reviewed the public repo as a hiring reviewer would: fresh clone, README setup followed literally, every scenario run, deliverables checked against the assignment. It found stale counts in this document, internal working files in the repo, tool names in the design that differed from the code, and an overclaim about the POC. All were fixed.

## 5. Review
- The human reviews the critical paths: `kb/gateway/policy.py`, `kb/gateway/service.py` (actions), and `kb/pipeline/views.py` (lineage).
- An automated code-review pass ran before submission. A subagent on a **different model** (Sonnet) reviewed the POC read-only against the invariants in the design document. The builder checked every finding against the code before fixing it. Each fix has a regression test (the suite grew from 18 to 44 tests at this stage).

| # | Finding | Verdict | Fix |
|---|---|---|---|
| 1 | Requester could approve their own action (PM held both `product` and `roadmap-approvers`); approval `level` was never read | Real | Separation of duties in `check_approver`; new persona Head of Product as approver; `level: auto` honoured |
| 2 | `execute_action` had no authorization and no claim step: any caller with an `action_id` could execute it, and two concurrent calls wrote twice | Real | `check_execute` (only the proposing run, rights re-checked); atomic `approved → executing` claim, so writes are at most once; target failures recorded as `failed` |
| 3 | Denied calls were not in the audit: the deny row was written, then rolled back by the exception | Real (confirmed by reading `session()`) | Denials are committed before raising |
| 4 | Bronze dedup on `(hash, op)` across all history dropped a delete → re-create | Real. The A→B→A case was only partly real: the original was a `create`, so the old unique key let it through | Dedup only against the record's *latest* envelope |
| 5 | `feature_demand` leaked the linked epic and doc of a visible deal without checking their ACL | Real | Linked objects policy-checked; `epic_hidden` rows are not reported as gaps (avoids duplicate-epic proposals) |
| 6 | `neighbors` could probe invisible objects; `live_get_epic` returned the raw record without ACL or masking | Real | `neighbors` checks the anchor first; replaced by a generic `live_get` that enforces the live ACL and masking |
| 7 | `agent=""` over MCP was treated as human direct access | Real | MCP callers are always agents; an empty name is an unknown agent |
| 8 | `search` applied `LIMIT 50` before the ACL filter | Real | Filter while iterating, stop at `limit` |
| 9 | Agent `execute` node held a write transaction across gateway calls (possible "database is locked") | Plausible, not reproduced | Memory written after all gateway calls |
| 10 | Tombstones copied free text forward; account rename minted a new Customer id | Real | Tombstones drop free-text columns; Customer id stable per CRM account |
| 11 | Contract YAMLs never loaded; a missing field aborted the whole run; PII reached gold unmasked | Real | `required_fields` in contracts checked in silver; malformed records quarantined; PII redacted before gold and before the LLM |
| 12 | LLM cache key ignored the model; epic key collision after a delete; replayed proposals not audited | Real | Model in cache key; key = max+1; replay audited |

Accepted as POC limits and documented rather than fixed:
- Identity is self-asserted over MCP (production uses a validated token).
- Masked callers can still see the order of the demand ranking.
- The demo UI panels (lineage, audit) are unauthenticated admin views.
- Bronze keeps raw payloads (erasure is handled under D-051).
- An action stuck in `executing` after a crash needs reconciliation against the target.
- `assign_feature_request` is keyed on the whole catalogue, so it recomputes when the catalogue grows.

## 6. What the AI got wrong, and how it was caught
| # | Mistake | Caught by | Fix |
|---|---|---|---|
| 1 | Assumed Databricks' new "ontology" was a Palantir-style object/action model | Research subagent read the GA announcement | The design treats it as a semantic layer that complements our ontology and does not replace it |
| 2 | Initial recommendations were over-engineered: 3 approval tiers, 5 memory tiers, crypto-shredding, 8 POC scenarios | Human asked for a simplification pass | Collapsed to 2 approval levels, 2 memory tiers and 4+1 scenarios; erasure moved to the risk register |
| 3 | The idempotency key for actions ignored *who* proposed. A PM's proposal collided with the Sales rep's denied one and came back "denied" | Gateway smoke test | Key now includes the user |
| 4 | The UI rendered action status from the paused graph state, so approvals looked like they did nothing | Clicking through scenario 1 in the browser | Action cards always read live status from the gateway |
| 5 | Scenario 2 (deny) only worked if run before scenario 1: after S1, no gap stayed visible to the Sales rep | Running scenarios in a different order | Gap threshold re-tuned so the outcome no longer depends on order |
| 6 | Agent memory suppressed a rejected proposal forever, even after demand grew a lot | Scenario 4 after scenario 1 | Memory stores the score at rejection, and the agent re-proposes only on material growth |
| 7 | Agent memory was shared across users, so the PM's rejection silenced the Sales rep's run (contradicting D-041) | Browser run of S2 after S1 | Memory scoped per (agent, user); a regression test runs S1 then S2 |
| 8 | The real-LLM path couldn't be exercised at first (API key in the build environment rejected) | Explicit check before claiming done | Verified later with a real key on the Nous endpoint |
| 9 | Model id `gpt-6-luna` returned 404: the endpoint uses OpenRouter-style ids, and langchain-openai defaulted to the Responses API | First real run | Listed `/v1/models` to find `openai/gpt-6-luna`; forced Chat Completions for portability |
| 10 | After a verify-then-act abort, the memo quoted the stale KB priority (P3) although Jira was already P2 | Running scenario 5 with the real LLM | The report step re-reads touched epics live through the gateway; regression test `test_scenario_5_abort_and_memo_uses_live_state` |
| 11 | The investigator wasted 7 searches on a salary question as an engineer: an empty search result did not say why, so the model kept rewording | Real-LLM run by a subagent, then confirmed by hand | Empty results return a `reason` (same wording whether the document is missing or restricted, so nothing leaks); the prompt says to stop after two differently worded searches |
| 12 | A throwaway curl script reported "approvals not recorded" and a 404 on `/actions//decide`, and the AI first suspected a SQLite lock | Reproducing with server logs | The bug was in the script (zsh does not word-split an unquoted variable), not the app. The wrong hypothesis was dropped rather than "fixed" |
| 13 | The design and the architecture figure drifted from the code: tool names that do not exist (`find_objects`, `metric`), "no simplifications that change the architecture", test counts and the process doc out of date | Outside-in review of the public repo by a subagent | Design aligned to the implemented tool names, a list of the simplifications that do matter, this document rewritten |
