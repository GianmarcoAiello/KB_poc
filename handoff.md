# Handoff — read this first in a new session

Last updated: 2026-11-27

## What this project is
A take-home assignment for the AI Engineer role at REDACTED-COMPANY. The brief is `AI_Engineer_x_REDACTED-COMPANY_Take_home_assignment.pdf` (kept out of git). It asks for two deliverables:
1. **A design document** for a production-grade knowledge base that AI agents use to automate cross-department workflows. The design covers: architecture, data connection, knowledge representation, agent access, self-maintenance, tech choices, trade-offs, and quality evaluation.
2. **A lightweight POC** for one use case, delivered as a GitHub repo with clear setup, plus a write-up of the AI-SDLC (how AI was used across the software lifecycle).

Reviewers weigh most heavily: depth of reasoning, honesty about risks, critical thinking, and explicit assumptions.

## Sources of truth
| File | Role |
|---|---|
| [docs/decisions.md](docs/decisions.md) | **All agreed decisions (D-001…D-095)** + risk register. Do not re-open them without the user. |
| [docs/design.md](docs/design.md) | Deliverable 1, v1.0. Single source for the styled PDF |
| [docs/design.pdf](docs/design.pdf) | Styled final doc (18 pages, A4), built by `uv run python docs/build_doc.py` (needs Google Chrome). Rebuild and check the pages after every design.md change |
| [docs/ai-sdlc.md](docs/ai-sdlc.md) | AI-SDLC write-up: process, review findings (§5), AI mistake log (§6, keep appending) |
| [docs/evals.md](docs/evals.md) | Eval plan: Part A for the POC, Part B for production (written by a Sonnet subagent, spot-checked) |
| `docs/interview_prep.md` | Review-call prep: pitch, 54 Q&A, hard challenges, weak spots (written by a Sonnet subagent, spot-checked). **Local only, gitignored** |
| `first_idea.txt` | The user's earlier draft (kept out of git). Conflicts resolved in favor of decisions.md |
| `handoff.md` | This file |

## Status
- [x] Design review session; decisions in `docs/decisions.md`
- [x] `docs/design.md` v1.0, with custom SVG figures (`docs/figures/`) and a styled PDF
- [x] POC built and verified with the real LLM on all 5 scenarios (Nous endpoint, `openai/gpt-6-luna`) and in `fake` mode
- [x] Automated code review (Sonnet subagent): 12 findings fixed, each with a regression test → now **65 tests** (44 + 21 investigator) with the gateway work below (`uv run pytest -q`)
- [x] D-093 generic tools + declarative action types; generic `live_get(object_id)` replaced `live_get_epic`
- [x] D-094 separation of duties: the PM proposes, **Head of Product** (`head_product`) approves
- [x] D-095 two catalogs + three gateways (KB gateway ours; MCP gateway + model gateway bought, possibly one product: Unity Gateway or LiteLLM); design §5.6, §7.2, §12
- [x] Git repo pushed to `origin/main` (https://github.com/GianmarcoAiello/KB_poc)
- [x] Architecture figure shows the three gateways (ours vs bought); design text says "KB gateway"; PDF rebuilt, 18 pages checked
- [x] Per-agent tool visibility: `policy.visible_tools(agent)`, one filtered FastMCP server per agent (`build_server(agent)`); call-time checks kept as defense in depth; read-only `briefing-agent` added as a second agent
- [x] Gateways visible in the POC (stand-ins for bought products, no Docker, no LiteLLM): `ConnectionRegistry` (`kb/gateway/connections.yaml`, allow-list, credential ref by env var NAME, only `action-gateway` may use it, audited); model gateway (`kb/model_gateway.py`, `llm.invoke(role, ...)` is the only LLM entry point, `llm_calls` table, per-run call cap `LLM_MAX_CALLS_PER_RUN`, default 60); UI page `/gateways`
- [x] Full manual run on the UI with the real LLM on fresh data: all 5 scenarios pass (2026-11-27)
- [x] Gateway work committed and pushed (`4f9bf85`)
- [x] D-096 investigator agent (ReAct loop, `/ask`, trajectory in `agent_step`), live reads through the MCP gateway registry, HR seed docs, persona `hr_bp`. Verified with the real LLM twice: by the subagent on a temp data dir, and by hand on the UI at :8000 on fresh data (PM epic question with a proposed action, leave question as sales_rep, salary bands denied to eng_ic and answered for hr_bp; roadmap scenario still passes). Design updated to match (§5.1 live_search, §5.6 principals for live reads, §10 scenario 4 = investigator, appendix; figure labels), PDF rebuilt, 18 pages checked. **Not committed yet** (together with the investigator code).

## Next tasks (agreed with the user, 2026-11-27)
Tasks 1–3 of the previous list (figure with gateways, per-agent tool visibility, visible gateways in the POC) are done: see Status.

Small open items from that work:
- Resolved: the "approvals not recorded" anomaly from the manual run was a bug in the throwaway curl script (zsh does not word-split an unquoted variable, so the request went to `/actions//decide` and got a 404), not an app bug. Reproduced and confirmed with logs.
- Dev-server caveat: after deleting `data/` and starting the server, load `/` first (it triggers the first ingestion); loading `/gateways` or `/ask` first creates an empty DB and a later `/reset` then fails with "disk I/O error". Stop the server before deleting `data/`.
- The "denied connection attempts" panel was empty in the manual run; the allow-list denial is covered by tests only.
- The real-provider branch of token accounting (`include_raw=True` usage metadata) ran in the manual run; rate limits and real http/stdio transports are design-only.

4. ~~**Find a truly agentic use case (ReAct loop).**~~ Done: see D-096 (original brief kept below). The current roadmap agent is a deterministic workflow graph with a few LLM decision points. Find a second use case where the LLM chooses tools in a loop (ReAct / tool-calling agent over the generic KB tools), still bounded by scope, approvals and the action gateway. Propose 2–3 candidates to the user with a recommendation before building (e.g. an investigation agent that answers "why did deal X stall / which customers are blocked by epic Y" by navigating objects, links, search and live reads, then optionally proposes an action). It should reuse the existing gateway, policy and HITL, and be evaluated with the trajectory evals in `docs/evals.md`.
5. **Evals (after 1–4, or when the user asks):** implement the top-3 POC evals from `docs/evals.md` §A4 (fact quality + calibration of the 0.8 threshold; data-driven leak matrix + planted prompt injection; agent scenario evals).

## POC brief
- **Use case:** a roadmap signal agent.
  - Mock sources: CRM deals with free-text notes and lost reasons (Sales), Jira epics (Engineering), markdown PRDs (Product).
  - Pipeline: bronze → silver → gold ontology (Customer, Deal, FeatureRequest, Epic, Doc + links) → views `feature_demand`, `roadmap_gaps`.
  - The agent (LangGraph workflow: gather → draft → propose → await_approval → execute → report) ranks demand and proposes `update_epic_priority` / `create_epic`. A human approves or rejects, then verify-then-act runs, then the mocked Jira MCP is called, then the audit log is written.
- **Real:** pipeline, LLM extraction and clustering, agent loop, HITL, policy, action gateway. **Mocked:** source systems and action targets.
- **Gateway tools (D-093):** `get_object`, `neighbors`, `feature_demand`, `roadmap_gaps`, `search`, `live_get`, `propose_action`, `execute_action`. Action types are config entries in `kb/config.py` (`ACTION_TYPES`: target MCP tool, arg mapping, approver group, verify fields, required link).
- **Gateways in the POC:** KB gateway = FastMCP server, each agent sees only `policy.visible_tools(agent)`; MCP gateway stand-in = `ConnectionRegistry` (only the action gateway calls vendor servers, via `call_external_sync`); model gateway stand-in = `llm.invoke(role, ...)` with `llm_calls` log and per-run cap. Agents: `roadmap-agent` (all 8 tools) and `briefing-agent` (read-only: `get_object`, `search`). The `/gateways` page shows all of it.
- **Personas:** `pm` (product), `head_product` (product + roadmap-approvers), `sales_rep` (sales-uk), `eng_ic` (eng).
- **Stack:** Python 3.12+ with `uv`; SQLite for everything (layers, views, FTS5/BM25, LangGraph checkpointer, audit); FastMCP (in-memory), LangGraph, FastAPI + htmx. No Docker.
- **LLM:** any OpenAI-compatible endpoint via `.env`: `LLM_API_KEY`, `LLM_BASE_URL` (default `https://inference-api.nousresearch.com/v1`), `LLM_MODEL` (default `openai/gpt-6-luna`), optional `LLM_EXTRACTION_MODEL` / `LLM_AGENT_MODEL`; `LLM_PROVIDER=fake` for offline mode. All LLM calls go through `kb/llm.py`.
- **Scenarios:** 1 happy path (approve/reject as Head of Product), 2 policy deny, 3 same question / different personas, 4 change and delete propagation, 5 verify-then-act abort.
- **Run the UI:** `.claude/launch.json` config `poc-ui` (uvicorn, port 8000). Note: anything that runs `mutate.reset()` on the default `data/` dir while the server is up breaks it ("readonly database"); stop the server, delete `data/`, restart.

Repo layout:
```
README.md  handoff.md  pyproject.toml  .env.example
docs/      design.md design.pdf design.html build_doc.py figures/ decisions.md ai-sdlc.md evals.md  (interview_prep.md: local, gitignored)
sources/   seed/ (mock CRM, Jira, wiki) + mutate.py
kb/        config.py llm.py model_gateway.py db.py
  connectors/  base.py sources.py contracts/*.yaml
  pipeline/    bronze.py silver.py gold.py views.py events.py run.py
  gateway/     mcp_server.py service.py policy.py audit.py mcp_client.py connections.py connections.yaml jira_mock_mcp.py
agent/     roadmap_agent.py runner.py
app/       main.py templates/ (index, run, data, gateways, _style)
tests/     test_pipeline.py test_policy.py test_actions_and_agent.py test_gateways.py
```

## Simplicity guardrails (the user asked for these explicitly)
- Keep the doc deep on five core ideas: ontology + actions over RAG; bronze/silver/gold/views with lineage; user ∩ agent permissions checked on read and write; an action gateway with approval + verify-then-act; AI in the pipeline producing facts while AI in the agent makes decisions. Everything else stays short.
- Two approval levels only (automatic vs approval required). Two memory tiers. GDPR erasure is listed as a risk, not designed.
- Tech choices are capability-first, and each has an ADR owner. Name vendors as proposals, not as the architecture.
- Before adding anything new, check it against these guardrails and ask the user.

## Working conventions
- The user prefers to be interviewed ("grilled") on decisions: numbered questions, each with a recommendation. Decisions belong to the user; looking up facts is the agent's job.
- The user writes in Italian; docs and code are in English.
- Vendor facts are summarized in decisions.md D-061. Re-verify before quoting anything new.
- **Git:** remote `origin` = `https://GianmarcoAiello@github.com/GianmarcoAiello/KB_poc.git`, with a **repo-local** credential helper `!gh auth git-credential` (personal account). **Never change the global git config**: it uses `osxkeychain` for the user's work GitHub account and must stay that way.
- Never commit `.env` (contains the user's API key), the assignment PDF, `first_idea.txt` or `docs/interview_prep.md` (all in `.gitignore`; `docs/design.pdf` is an explicit exception). A secrets check on 2026-11-27 found nothing in tracked files or history.
- Code review / research tasks go to subagents (Sonnet was used for review, evals and interview prep) to keep the main context clean.
