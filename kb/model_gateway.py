"""Model gateway stand-in (D-095).

In production this role is a bought product (Unity AI Gateway, LiteLLM proxy, ...): one
OpenAI-compatible endpoint with routing, per-team keys and budgets, and a log of every call.
Here it is a thin layer that `kb/llm.py` (the single choke point) calls for every LLM call:

* role -> model mapping (`config.LLM_ROLES`);
* one `llm_calls` row per call: role, model, tokens, latency, run id, status;
* a hard per-run call cap for agent runs (`config.LLM_MAX_CALLS_PER_RUN`): exceeding it raises and is audited.
  Ingestion runs (`ingest-*`) are not capped: they run in a single transaction, so a cap would roll back the
  whole batch and every retry would fail the same way.

Works in `LLM_PROVIDER=fake` mode too (fake calls are logged, tokens are estimates).
"""

from __future__ import annotations

import time
from contextlib import contextmanager

from kb import config
from kb.db import now, session
from kb.gateway import audit
from kb.gateway.policy import Caller


INGEST_RUN_PREFIX = "ingest-"   # ingestion runs (kb/pipeline/run.py) are one transaction: a cap would roll it back for good


class CallCapExceeded(RuntimeError):
    pass


def model_for(role: str) -> str:
    if role not in config.LLM_ROLES:
        raise ValueError(f"unknown LLM role {role!r}; known roles: {sorted(config.LLM_ROLES)}")
    return "fake" if config.LLM_PROVIDER == "fake" else config.LLM_ROLES[role]


def estimate_tokens(text) -> int:
    return max(1, len(str(text)) // 4)  # rough: ~4 characters per token


class _Call:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    estimated = False

    def usage(self, prompt_tokens, completion_tokens) -> None:
        self.prompt_tokens, self.completion_tokens, self.estimated = prompt_tokens, completion_tokens, False

    def estimate(self, prompt, completion) -> None:
        self.prompt_tokens, self.completion_tokens, self.estimated = estimate_tokens(prompt), estimate_tokens(completion), True


def _write(conn, role, model, run_id, call, latency_ms, status) -> None:
    conn.execute(
        "INSERT INTO llm_calls (ts, role, model, run_id, prompt_tokens, completion_tokens, tokens_estimated, latency_ms, status) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (now(), role, model, run_id, call.prompt_tokens, call.completion_tokens, int(call.estimated), latency_ms, status))


@contextmanager
def track(role: str, run_id: str | None = None, conn=None):
    """Wrap one LLM call: enforce the per-run cap, time it, log it. Pass `conn` when the caller already
    holds a write transaction (the pipeline), otherwise a short session is opened."""
    model = model_for(role)

    def with_conn(fn):
        if conn is not None:
            return fn(conn)
        with session() as own:
            return fn(own)

    if run_id and not run_id.startswith(INGEST_RUN_PREFIX):  # the cap guards agent runs, not batch ingestion
        def check(c):
            n = c.execute("SELECT count(*) FROM llm_calls WHERE run_id=? AND status!='blocked'", (run_id,)).fetchone()[0]
            if n >= config.LLM_MAX_CALLS_PER_RUN:
                _write(c, role, model, run_id, _Call(), 0, "blocked")
                audit.log(c, Caller(user="system", agent=f"model-gateway:{role}", run_id=run_id), "llm_call", role, "deny",
                          "call_cap", {"model": model, "cap": config.LLM_MAX_CALLS_PER_RUN, "calls_so_far": n})
                return n
            return None
        n = with_conn(check)
        if n is not None:
            raise CallCapExceeded(f"run {run_id} exceeded the LLM call cap ({config.LLM_MAX_CALLS_PER_RUN}); "
                                  f"raise LLM_MAX_CALLS_PER_RUN or investigate a looping agent")
    call, started, status = _Call(), time.perf_counter(), "ok"
    try:
        yield call
    except BaseException:
        status = "error"
        raise
    finally:
        latency = int((time.perf_counter() - started) * 1000)
        with_conn(lambda c: _write(c, role, model, run_id, call, latency, status))


def summary() -> dict:
    """For the /gateways page: calls and tokens per role (estimated tokens are flagged), plus blocked calls."""
    with session() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT role, model, count(*) AS calls, sum(status='error') AS errors, sum(status='blocked') AS blocked, "
            "sum(prompt_tokens) AS prompt_tokens, sum(completion_tokens) AS completion_tokens, "
            "max(tokens_estimated) AS estimated, round(avg(latency_ms)) AS avg_latency_ms "
            "FROM llm_calls GROUP BY role, model ORDER BY role")]
        recent = [dict(r) for r in conn.execute("SELECT * FROM llm_calls ORDER BY seq DESC LIMIT 10")]
        total = conn.execute("SELECT count(*) FROM llm_calls").fetchone()[0]
        per_run = [dict(r) for r in conn.execute(
            "SELECT run_id, count(*) AS calls, sum(status='blocked') AS blocked FROM llm_calls WHERE run_id IS NOT NULL "
            "GROUP BY run_id ORDER BY max(seq) DESC LIMIT 6")]
    return {"by_role": rows, "recent": recent, "cap": config.LLM_MAX_CALLS_PER_RUN, "total": total, "per_run": per_run}
