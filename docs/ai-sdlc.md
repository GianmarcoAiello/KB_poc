# AI-SDLC — how AI was used to design, build, test and review this

> Status: draft written during the build. The mistake log below is updated as work continues.

The main tool was Claude Code (agentic coding in the terminal and desktop app), with research subagents. The human (the candidate) owned every decision. The AI proposed options, researched facts, wrote code and ran checks.

## 1. Design: structured interview, not one-shot generation
- **Method.** A "grilling" session. The AI mapped the design as a tree of decisions and asked a round of numbered questions at a time, each with a recommended answer. The human answered or overrode. Facts came from research, never from the human; decisions came from the human, never from the AI.
- **Research subagents** ran in parallel with the interview:
  1. Current vendor landscape (Databricks Unity Catalog / Genie Ontology / Unity Gateway / Lakebase, Palantir, Fabric IQ, Snowflake, Glean, LangGraph vs Temporal). Every claim was tagged *verified / third-party / inference*.
  2. Comparison with the candidate's earlier draft (`first_idea.txt`), plus a catalogue of cross-department scenarios.
- **Human interventions that changed the design:**
  - Questioned "is RAG so important?". This made ontology + actions the agent contract.
  - Asked to keep the medallion vocabulary (bronze/silver/gold). This produced the "gold = ontology, views = projections" refinement.
  - Asked to keep technology choices capability-first, since other roles ratify them.
  - Ran an explicit **simplification pass**, which cut tiers, memory types, crypto-shredding and scenarios.
- **Output:** [decisions.md](decisions.md), an ADR-style log, and then the [design document](design.md).

## 2. Spec → plan
`decisions.md` and `handoff.md` served as the spec. Because they hold the full context, any new session can pick up the work without the conversation history.

## 3. Build
- Before writing code, the AI checked the installed versions of the fast-moving libraries (FastMCP 4.x, LangGraph 1.x) with small throwaway scripts rather than relying on memory.
- Modules were built bottom-up (sources → connectors → pipeline → gateway → agent → UI). Each layer was run against real data before starting the next one.
- `LLM_PROVIDER=fake` was designed in from the start, so the whole system, tests included, runs deterministically offline.

## 4. Test
- An offline pytest suite with 18 tests acts as release gates: permission-leak matrix, delete propagation, SCD2 and lineage, idempotency, verify-then-act, and the agent scenarios.
- The scenarios were also exercised end to end in a real browser (the in-app browser pane), by clicking through the UI.

## 5. Review
- The human reviews the critical paths: `kb/gateway/policy.py`, `kb/gateway/service.py` (actions), and `kb/pipeline/views.py` (lineage).
- An automated code-review pass runs before submission. `TODO`: record its findings here.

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
| 8 | The real-LLM path couldn't be exercised at first (API key in the build environment rejected) | Explicit check before claiming done | Verified later with the candidate's key on the Nous endpoint |
| 9 | Model id `gpt-6-luna` returned 404: the endpoint uses OpenRouter-style ids, and langchain-openai defaulted to the Responses API | First real run | Listed `/v1/models` to find `openai/gpt-6-luna`; forced Chat Completions for portability |
| 10 | After a verify-then-act abort, the memo quoted the stale KB priority (P3) although Jira was already P2 | Running scenario 5 with the real LLM | The report step re-reads touched epics live through the gateway; regression test `test_scenario_5_abort_and_memo_uses_live_state` |
