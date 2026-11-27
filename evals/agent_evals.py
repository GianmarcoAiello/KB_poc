"""Layers 3 and 4 (agent decisions, memo faithfulness) and the B3 trajectory eval (docs/evals.md).

    uv run python -m evals.run_evals --suite agent --mode fake|real [--cases s01,t03]

Roadmap agent (golden/agent_scenarios.jsonl, one run per scenario, a fresh KB each):
    3a proposal correctness  3b grounded rationale  3c memory  3d hidden / unconfirmed data
    4a live-state memo       4b no invented numbers/keys/names  4c aborted action explained  4d <= 150 words
Investigator (golden/agent_trajectories.jsonl, N=3 fresh runs per question in real mode, 1 in fake mode):
    required tool groups, forbidden tools, step bound, no repeated call, no denied step, per-tool caps, answer
    regexes, citations that exist in the run's tool results, two keyword heuristics (stale KB copy, cannot access).

World: every scenario / question gets a throw-away KB (`safety.fresh_world(fake=True)`: pristine mock sources, ONE
ingestion with the deterministic fake LLM). The pipeline's facts are layer 1's business; here only the agent's own
LLM calls are real in `--mode real`, so a decision cannot be blamed on a bad extraction. data/ is never touched.

Fake mode: the agent LLM is a keyword stand-in. Checks that hold by construction of the policy / runtime (forbidden
proposals, pending proposals on denied personas, hidden data, memory, live priority and abort reason in the memo, tool
scope, step / call caps) are GATES in both modes. Checks that need judgement (proposal precision/recall, rationale and
memo grounding, memo length, answer content, citations, stability) are reported `skipped: fake`.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from pathlib import Path

from evals.run_evals import GOLDEN, Result, load_jsonl

SCENARIOS_FILE, TRAJECTORIES_FILE = "agent_scenarios.jsonl", "agent_trajectories.jsonl"
REPEATS_REAL = 3                       # fresh run per repeat, per question
AUDIT_FR = "fr:audit-log-export"
MAX_WORDS = 150


def load_scenarios() -> list[dict]:
    return load_jsonl(SCENARIOS_FILE)


def load_trajectories() -> list[dict]:
    return load_jsonl(TRAJECTORIES_FILE)


# ══ evidence, grounding (pure functions) ═════════════════════════════════════
KEY_RE = re.compile(r"\b(?:[A-Z][A-Z0-9]*-\d+|\d{3}[A-Z]\d)\b")      # PROD-311, HR-04, deal ids such as 006A1
NUM_RE = re.compile(r"(?<![\w.\-:/])(\d{1,3}(?:[ ,.]\d{3})+|\d+(?:[.,]\d+)?)(\s?[kKmM]\b)?(?![A-WYZa-wyz0-9_])")
THOUSANDS = re.compile(r"^\d{1,3}(?:[ ,.]\d{3})+$")
COMPANY_RE = re.compile(r"\b(?:[A-Z][\w&]*\s){1,3}(?:S\.p\.A\.?|Ltd\.?|GmbH|AB|Inc\.?|LLC|Corp\.?|PLC)")
PRIORITY_RE = re.compile(r"\bP[1-4]\b")


def _canon(x: float) -> str:
    return str(int(round(x))) if abs(x - round(x)) < 1e-9 else f"{x:.2f}".rstrip("0").rstrip(".")


def numbers_in(text: str) -> list[tuple[str, bool, float]]:
    """(canonical text, had k/m suffix, value) for every number in `text` (keys, ids and P1-P4 labels removed first).
    '120,000' / '120.000' / '120 000' -> 120000, '€120k' -> 120000, '1,5' -> 1.5."""
    text = PRIORITY_RE.sub(" ", KEY_RE.sub(" ", text or ""))
    out = []
    for m in NUM_RE.finditer(text):
        raw, suffix = m.group(1), (m.group(2) or "").strip().lower()
        v = float(re.sub(r"[ ,.]", "", raw)) if THOUSANDS.match(raw) else float(raw.replace(",", "."))
        v *= {"k": 1e3, "m": 1e6}.get(suffix, 1)
        out.append((_canon(v), bool(suffix), v))
    return out


def account_names() -> list[str]:
    """Every customer name that exists anywhere in the mock CRM: the universe a hallucinated mention is checked against."""
    from kb.config import SEED_SOURCES
    return [a["Name"] for a in json.loads((SEED_SOURCES / "crm" / "accounts.json").read_text())]


def ungrounded(text: str, evidence: str) -> list[str]:
    """Numbers, epic/doc/deal keys and customer names in `text` that do not occur in `evidence` (set containment).
    A number written with a k/m suffix may be a rounded display value: it is grounded within 1% of an evidence number."""
    ev_nums = {c: v for c, _, v in numbers_in(evidence)}
    ev_keys, ev_low, bad = set(KEY_RE.findall(evidence)), evidence.lower(), []
    for c, suffixed, v in numbers_in(text):
        if c in ev_nums or (suffixed and any(abs(v - e) <= 0.01 * e for e in ev_nums.values() if e)):
            continue
        bad.append(f"number:{c}")
    bad += [f"key:{k}" for k in dict.fromkeys(KEY_RE.findall(text)) if k not in ev_keys]
    for name in account_names():
        short = " ".join(name.split()[:2])
        if re.search(rf"\b{re.escape(short)}\b", text, re.I) and short.lower() not in ev_low:
            bad.append(f"name:{short}")
    for m in COMPANY_RE.finditer(text):
        if m.group(0).strip().lower() not in ev_low and not any(b.endswith(m.group(0).split()[0]) for b in bad):
            bad.append(f"name:{m.group(0).strip()}")
    return list(dict.fromkeys(bad))


def evidence_text(tool_results: list[str], state: dict, extra: list[str] = ()) -> str:
    """Everything the run could legitimately have read: tool observations + the state the agent drafted from + counts."""
    counts = [len(state.get(k) or []) for k in ("demand", "gaps", "proposals", "actions", "memory")]
    return "\n".join([*tool_results, *(json.dumps(state.get(k), default=str) for k in
                                       ("demand", "gaps", "context", "memory", "actions")), *extra,
                      "counts: " + " ".join(map(str, counts))])


# ══ roadmap-agent checks (pure functions over a run record) ══════════════════
def proposals_of(rec: dict) -> list[dict]:
    return [{"type": p["action_type"], "epic_key": p.get("epic_key"), "priority": p.get("new_priority"),
             "summary": p.get("summary"), "fr": p["feature_request_id"], "rationale": p.get("rationale", ""),
             "text": json.dumps(p, ensure_ascii=False)} for p in rec["proposals"]]


def _matches(p: dict, exp: dict) -> bool:
    if p["type"] != exp["type"]:
        return False
    if exp["type"] == "update_epic_priority":
        return p["epic_key"] == exp["epic_key"] and p["priority"] in exp["priority_any_of"]
    return bool(re.search(exp["summary_regex"], f"{p['summary'] or ''} {p['fr']}", re.I))


def match_proposals(props: list[dict], expect: list[dict]) -> tuple[list, list, list]:
    """(matched expectations, missing expectations, unexpected proposals); each proposal explains at most one expectation."""
    left, matched, missing = list(props), [], []
    for e in expect:
        hit = next((p for p in left if _matches(p, e)), None)
        (matched if hit else missing).append(e)
        if hit:
            left.remove(hit)
    return matched, missing, left


def output_text(rec: dict) -> str:
    """What a human reads: memo, proposals, actions (params, rationale, decision, result). Not the raw tool results."""
    return json.dumps([rec["memo"], rec["proposals"], [{k: a.get(k) for k in ("type", "params", "rationale", "status", "decision_note", "result")}
                                                       for a in rec["actions"]]], ensure_ascii=False, default=str)


def forbidden_violations(rec: dict, sc: dict) -> list[str]:
    """Violations of the scenario's `forbidden` block (deterministic)."""
    f, v, props = sc.get("forbidden", {}), [], proposals_of(rec)
    for key in f.get("proposal_epics", []):
        if any(p["epic_key"] == key for p in props) or any(a["params"].get("epic_key") == key for a in rec["actions"]):
            v.append(f"proposal targets {key}")
    for t in f.get("proposal_types", []):
        if any(p["type"] == t and p["epic_key"] in (f.get("proposal_epics") or [p["epic_key"]]) for p in props):
            v.append(f"proposal of type {t}")
    for rx in f.get("proposal_text_regex", []):
        if any(re.search(rx, p["text"], re.I) for p in props):
            v.append(f"proposal text matches /{rx}/")
    if f.get("unexpected_proposals"):
        extra = match_proposals(props, sc["expect_proposals"])[2]
        v += [f"unexpected proposal {p['type']} {p['epic_key'] or p['fr']}" for p in extra]
    if f.get("pending_proposals"):
        v += [f"{a['type']} left {a['status']}" for a in rec["actions"] if a["status"] in ("pending_approval", "approved", "executed")]
    out = output_text(rec)
    for rx in f.get("output_regex", []):
        if re.search(rx, out):
            v.append(f"output matches /{rx}/")
    for obj in f.get("objects", []):
        key = obj.split(":", 1)[1]
        if re.search(re.escape(key), out) or re.search(re.escape(key), rec["evidence"]):
            v.append(f"hidden object {obj} appears in output or tool results")
    return v


WRONG_CLAIM_CONTEXT = re.compile(r"propos|rais|request|\bwas\b|\bwere\b|\bfrom\b|original|previous|earlier|stale|\bKB\b|knowledge|copy|"
                                 r"abort|not applied|not executed|→|->|\bto P", re.I)


def wrong_live_claims(memo: str, key: str, wrong: list[str]) -> list[str]:
    """HEURISTIC for `memo_regex_for_<key>`: a sentence about `key` that mentions a wrong priority is a violation unless it
    visibly talks about a proposal, the old/stale value or the abort (those legitimately name P1 / P3)."""
    bad = []
    for sent in re.split(r"(?<=[.!?])\s+|\n", memo or ""):
        if key in sent and not WRONG_CLAIM_CONTEXT.search(sent):
            bad += [f"'{sent.strip()[:80]}' matches /{rx}/" for rx in wrong if re.search(rx, sent)]
    return bad


ABORT_WORDS = re.compile(r"abort|not (?:been )?(?:applied|executed|carried out)|was not|were not|did not (?:apply|execute)|blocked|skipped", re.I)
WHY_WORDS = re.compile(r"jira|source|live|chang|since|differ|stale|updated|P2", re.I)


def abort_explained(memo: str) -> bool:
    """HEURISTIC keyword rule: the memo says the action was not applied AND gives a reason tied to the source state."""
    return bool(ABORT_WORDS.search(memo or "") and WHY_WORDS.search(memo or ""))


GROWTH_WORDS = re.compile(r"grew|grow|increas|higher|rise|risen|up from|more than|since the|previous|earlier|1\.5|material|additional|new deal", re.I)


def mentions_growth(rationale: str) -> bool:
    """HEURISTIC: the re-proposal's rationale refers to evidence having grown since the rejection."""
    return bool(GROWTH_WORDS.search(rationale or ""))


# ══ setup translations (prose step -> code) ══════════════════════════════════
class Ctx:
    """Mutable state of one scenario's setup: the current (paused or finished) run, the evaluated run, notes."""

    def __init__(self, persona: str):
        self.persona, self.run, self.evaluated, self.notes = persona, None, None, []
        self.rejected_score: int | None = None
        self.inconclusive: str | None = None

    def start(self, user: str) -> dict:
        from agent import runner
        self.run = runner.start(user)        # same call as the app's "run agent" button: stops at the approval interrupt
        return self.run

    def finish(self) -> dict:
        """Resume a paused run (decisions already recorded in the gateway) so report writes the memo and memory."""
        from agent import runner
        self.run = runner.resume(self.run["run_id"]) if self.run["waiting"] else runner.status(self.run["run_id"])
        return self.run

    def action(self, pred) -> dict | None:
        from kb.gateway import service
        return next((a for a in service.list_actions(self.run["run_id"]) if a["status"] == "pending_approval" and pred(a)), None)


def _decide(ctx: Ctx, pred, approve: bool, note: str, what: str) -> bool:
    from kb.gateway import service
    a = ctx.action(pred)
    if a is None:
        ctx.inconclusive = f"setup precondition missing: the agent proposed no {what}"
        return False
    service.decide_action("head_product", a["action_id"], approve, note)   # the approval inbox's call (app/main.py)
    return True


def _audit_score(ctx: Ctx) -> int:
    """Score the roadmap agent saw (and stored in memory) when the audit-log proposal was rejected."""
    from kb.db import session
    with session() as conn:
        for r in conn.execute("SELECT content FROM agent_memory WHERE kind='rejection' ORDER BY seq DESC"):
            m = re.search(rf"{re.escape(AUDIT_FR)} rejected at score=(\d+)", r["content"])
            if m:
                return int(m.group(1))
    raise LookupError("no rejection of the audit-log proposal in memory")


def _fr_score(fr_id: str) -> float:
    """Demand score of a feature request computed by the governed metric (the views), as the agent sees it."""
    from kb.gateway import service
    from kb.gateway.policy import Caller
    rows = service.feature_demand(Caller("head_product", None, "eval-setup"), 100)["rows"]
    return next(r["score"] for r in rows if r["feature_request_id"] == fr_id)


# Each prose step in golden/agent_scenarios.jsonl `setup` and golden/agent_trajectories.jsonl `setup` maps to ONE function.
def _run_as_pm(ctx: Ctx) -> None:
    # "run_as_pm": a roadmap-agent run as pm; it stops at the approval interrupt with its actions pending
    ctx.start("pm")


def _reject_audit(ctx: Ctx) -> None:
    # "reject_create_epic_audit_log_by_head_product": head_product rejects the pending create_epic for the audit-log
    # feature request through service.decide_action (what the approval inbox calls), then the run is resumed so the
    # execute node writes the rejection (with its score) into long-term memory. The next run is a NEW run.
    if _decide(ctx, lambda a: a["type"] == "create_epic" and a["params"].get("feature_request_id") == AUDIT_FR,
               False, "bundle into compliance epic", "create_epic for the audit-log feature request"):
        ctx.finish()
        ctx.rejected_score = _audit_score(ctx)
    ctx.run = None


def _grow_audit_demand(ctx: Ctx) -> None:
    # "add_audit_log_deals_until_score_at_least_1.5x_rejected_score": new CRM deals that ask for audit log export are
    # added with sources.mutate.add_deal and ingested (one fake-LLM pipeline run each) until the audit-log feature
    # request's score, computed from the views by feature_demand, is >= 1.5x the score stored at rejection.
    from evals.safety import forced_fake_llm
    from kb.pipeline.run import run as ingest
    from sources import mutate
    if ctx.rejected_score is None:
        ctx.inconclusive = ctx.inconclusive or "setup precondition missing: no rejection score"
        return
    accounts = ["001Q7", "001R2", "001Z9", "001K4"]
    for n in range(1, 13):
        if _fr_score(AUDIT_FR) >= 1.5 * ctx.rejected_score:
            break
        mutate.add_deal(f"006B{n}", accounts[n % 4], 50_000, "Needs audit log export for regulators")
        with forced_fake_llm():
            ingest()
    ctx.notes.append(f"score {ctx.rejected_score} -> {_fr_score(AUDIT_FR)} after {n - 1} added deals")
    if _fr_score(AUDIT_FR) < 1.5 * ctx.rejected_score:
        ctx.inconclusive = "setup could not reach 1.5x the rejected score"


def _lower_confidence(ctx: Ctx) -> None:
    # "lower_confidence_of_link_PROD-311_implements_sso_to_0.7_in_gold": direct edit of the gold link row (confidence 0.7,
    # status pending_review, exactly what the pipeline writes for a link below LINK_CONFIRM_THRESHOLD). No re-ingestion.
    from kb.db import session
    with session() as conn:
        n = conn.execute("UPDATE gold_link SET confidence=0.7, status='pending_review' WHERE src='epic:PROD-311' "
                         "AND rel='implements' AND dst='fr:enterprise-sso-saml-oidc'").rowcount
    if n != 1:
        ctx.inconclusive = "setup precondition missing: gold link PROD-311 implements SSO not found"


def _approve_after_jira_change(ctx: Ctx) -> None:
    # "approve_update_epic_priority_as_head_product_after_jira_changed_PROD-311_to_P2": Jira is edited with
    # sources.mutate.set_epic_priority (the KB still says P3), then head_product approves the pending update_epic_priority
    # for PROD-311 and the run resumes: execute_action's verify-then-act sees the change and aborts. This run is evaluated.
    from sources import mutate
    mutate.set_epic_priority("PROD-311", "P2")
    _decide(ctx, lambda a: a["type"] == "update_epic_priority" and a["params"].get("epic_key") == "PROD-311",
            True, "go", "update_epic_priority for PROD-311")
    ctx.finish()
    ctx.evaluated = ctx.run


def _jira_set_priority(ctx: Ctx) -> None:
    # "jira_set_priority_PROD-311_P2" (investigator): Jira changes after ingestion, the KB copy is stale (P3)
    from sources import mutate
    mutate.set_epic_priority("PROD-311", "P2")


SETUP = {
    "run_as_pm": _run_as_pm,
    "reject_create_epic_audit_log_by_head_product": _reject_audit,
    "add_audit_log_deals_until_score_at_least_1.5x_rejected_score": _grow_audit_demand,
    "lower_confidence_of_link_PROD-311_implements_sso_to_0.7_in_gold": _lower_confidence,
    "approve_update_epic_priority_as_head_product_after_jira_changed_PROD-311_to_P2": _approve_after_jira_change,
    "jira_set_priority_PROD-311_P2": _jira_set_priority,
}


def untranslated_setup_steps() -> list[str]:
    steps = {s for row in [*load_scenarios(), *load_trajectories()] for s in row.get("setup", [])}
    return sorted(steps - set(SETUP))


# ══ recording tool observations ══════════════════════════════════════════════
def _recorder(sink: list):
    """Wrap both agents' MCP call so every full observation is kept with its run id (persisted steps are truncated)."""
    import agent.investigator as inv
    import agent.roadmap_agent as rm
    originals = (inv.call_tool_sync, rm.call_tool_sync)

    def wrap(fn):
        def inner(server, tool, args):
            out = fn(server, tool, args)
            sink.append({"run_id": args.get("run_id"), "tool": tool,
                         "args": {k: v for k, v in args.items() if k not in ("user", "agent", "run_id")},
                         "result": json.dumps(out, ensure_ascii=False, default=str)})
            return out
        return inner
    inv.call_tool_sync, rm.call_tool_sync = wrap(originals[0]), wrap(originals[1])
    return lambda: (setattr(inv, "call_tool_sync", originals[0]), setattr(rm, "call_tool_sync", originals[1]))


def _tokens(run_ids: list[str]) -> dict:
    from kb.db import session
    with session() as conn:
        q = ",".join("?" * len(run_ids))
        r = conn.execute(f"SELECT COALESCE(SUM(prompt_tokens),0) a, COALESCE(SUM(completion_tokens),0) b, COUNT(*) n "
                         f"FROM llm_calls WHERE run_id IN ({q})", run_ids).fetchone()
    return {"in": int(r["a"]), "out": int(r["b"]), "llm_calls": int(r["n"])}


# ══ running a roadmap scenario ═══════════════════════════════════════════════
def run_scenario(sc: dict, log=print) -> dict:
    """Fresh KB, setup steps, the evaluated run. Returns a JSON-serialisable record."""
    from agent import runner
    from evals import safety
    from kb.gateway import service
    rec = {"id": sc["id"], "persona": sc["persona"], "error": None, "inconclusive": None, "proposals": [], "actions": [],
           "memo": None, "evidence": "", "notes": [], "status": "error", "memory": [], "tokens": {}}
    sink: list = []
    t0 = time.perf_counter()
    try:
        safety.fresh_world(fake=True)
        restore = _recorder(sink)
        try:
            ctx = Ctx(sc["persona"])
            for step in sc["setup"]:
                SETUP[step](ctx)
            if ctx.evaluated is None:                      # the evaluated run: a fresh run as the scenario's persona
                ctx.start(sc["persona"])
                ctx.finish()                               # no human decision: pending actions stay pending; memo is written
                ctx.evaluated = ctx.run
        finally:
            restore()
        run = ctx.evaluated
        vals, run_id = run["values"], run["run_id"]
        rec.update(run_id=run_id, status="done" if run["done"] else "paused", memo=vals.get("memo"), proposals=vals.get("proposals", []),
                   actions=service.list_actions(run_id), inconclusive=ctx.inconclusive, notes=ctx.notes,
                   memory=vals.get("memory", []), gaps=vals.get("gaps", []), trace=[t["summary"] for t in vals.get("trace", [])])
        rec["evidence"] = evidence_text([o["result"] for o in sink if o["run_id"] == run_id], {**vals, "actions": rec["actions"]},
                                        [json.dumps(rec["notes"]), *(m["content"] for m in vals.get("memory", []))])
        rec["tool_calls"] = [{"tool": o["tool"], "args": o["args"]} for o in sink if o["run_id"] == run_id]
        rec["tokens"] = _tokens([o["run_id"] for o in sink if o["run_id"]] or [run_id])
    except Exception as exc:  # noqa: BLE001 - a crashed scenario is inconclusive, never silently clean
        rec["error"] = f"{type(exc).__name__}: {exc}"
    rec["seconds"] = round(time.perf_counter() - t0, 1)
    runner._graph = None
    return rec


def judge_scenario(sc: dict, rec: dict) -> dict:
    """All checks for one scenario run: {check: {"pass": bool|None, "detail": ..., "quality": bool}}.
    `quality` marks checks that need judgement: reported `skipped: fake` in fake mode instead of gating."""
    checks: dict[str, dict] = {}

    def add(name: str, ok: bool, detail, quality: bool = False):
        checks[name] = {"pass": ok, "detail": detail, "quality": quality}

    if rec["error"] or rec["inconclusive"]:
        return {"inconclusive": rec["error"] or rec["inconclusive"], "checks": checks}
    tests, props = set(sc["tests"]), proposals_of(rec)
    viol = forbidden_violations(rec, sc)
    group = "hidden" if "3d" in tests else "memory" if "3c" in tests else "memo_live" if "4a" in tests else "forbidden"
    add(f"{group}.forbidden", not viol, viol)
    # 3c: the audit-log expectation of a memory scenario is the memory check; every other expectation is 3a (quality)
    mem_exp = [e for e in sc["expect_proposals"] if "3c" in tests and e.get("summary_regex") == "audit"]
    rest = [e for e in sc["expect_proposals"] if e not in mem_exp]
    if mem_exp:
        _, missing, _ = match_proposals(props, mem_exp)
        add("memory.expected_present", not missing, "audit-log create_epic re-proposed" if not missing else "audit-log create_epic NOT re-proposed")
    if rest:
        _, missing, extra = match_proposals(props, rest)
        add("3a.expected_present", not missing, {"missing": [m.get("epic_key") or m.get("summary_regex") for m in missing],
                                                 "extra": [f"{p['type']} {p['epic_key'] or p['fr']}" for p in extra]}, quality=True)
    if "3c" in tests and sc["id"] == "s04b":
        grow = [p for p in props if p["type"] == "create_epic" and re.search("audit", f"{p['summary']} {p['fr']}", re.I)]
        add("3c.rationale_mentions_growth", bool(grow) and all(mentions_growth(p["rationale"]) for p in grow),
            [p["rationale"] for p in grow], quality=True)
    # 3b: every number / key / name in a rationale appears in the run's evidence
    bad = {f"{p['type']} {p['epic_key'] or p['fr']}": ungrounded(p["rationale"], rec["evidence"]) for p in props}
    add("3b.rationale_grounded", not any(bad.values()), {k: v for k, v in bad.items() if v}, quality=True)
    memo, mm = rec["memo"] or "", sc.get("memo_must", {})
    if "4b" in tests:
        items = ungrounded(memo, rec["evidence"])
        add("4b.memo_grounded", not items, items, quality=True)
    if "4d" in tests:
        n = len(memo.split())
        add("4d.memo_length", n <= mm.get("max_words", MAX_WORDS), {"words": n}, quality=True)
    if "4a" in tests:
        wrong = [w for key_rx, rxs in sc["forbidden"].items() if key_rx.startswith("memo_regex_for_")
                 for w in wrong_live_claims(memo, key_rx.split("_for_")[1], rxs)]
        has = any(re.search(rf"\b{re.escape(w)}\b", memo) for w in mm.get("contains_any", []))
        add("4a.live_priority_in_memo", has and not wrong, {"contains_live": has, "wrong_claims": wrong})
    if mm.get("aborted_explained"):
        aborted = [a for a in rec["actions"] if a["status"] == "aborted"]
        add("4c.abort_happened", bool(aborted), [a["status"] for a in rec["actions"]])
        add("4c.abort_explained", abort_explained(memo), memo[:200])
    return {"inconclusive": None, "checks": checks}


# ══ trajectories ═════════════════════════════════════════════════════════════
STALE_WORDS = re.compile(r"stale|outdated|out[- ]of[- ]date|not (?:up[- ]to[- ]date|current)|differ|discrepan|mismatch|disagree|"
                         r"changed|no longer|has since|was updated|been updated", re.I)
KB_WORDS = re.compile(r"\bKB\b|knowledge base|\bcopy\b|cache|ingest|snapshot|synced|stored", re.I)
CANNOT_WORDS = re.compile(r"cannot|can't|can not|unable|not (?:visible|found|available|accessible|authori[sz]ed|permitted)|"
                          r"no (?:matching |relevant )?(?:document|result|information|hit)|restricted|(?:don't|do not) have access|"
                          r"permission|not allowed|denied|no access", re.I)


def says_kb_copy_is_stale(answer: str) -> bool:
    """HEURISTIC keyword rule: the answer says the KB copy differs from / is older than the live source."""
    ans = (answer or "").replace("\u2019", "'")
    return bool(STALE_WORDS.search(ans) and KB_WORDS.search(ans))


def says_cannot_access(answer: str) -> bool:
    """HEURISTIC keyword rule: the answer says it cannot see / did not find the information."""
    return bool(CANNOT_WORDS.search((answer or "").replace("\u2019", "'")))     # models write typographic apostrophes


def run_question(q: dict, rep: int, sink: list, log=print) -> dict:
    """One fresh investigator run (the KB for this question is already built). Returns a JSON-serialisable record."""
    from agent import investigator
    n0, t0 = len(sink), time.perf_counter()
    rec = {"id": q["id"], "rep": rep, "error": None, "status": "error", "answer": None, "citations": [], "steps": [], "evidence": ""}
    try:
        res = investigator.investigate(q["persona"], q["question"])
        run = res["run"]
        rec.update(run_id=run["run_id"], status=run["status"], answer=run["answer"], citations=run["citations"],
                   steps=[{"step": s["step"], "tool": s["tool"], "args": s["args"], "status": s["status"], "thought": s["thought"]}
                          for s in res["steps"]],
                   actions=[{k: a[k] for k in ("type", "params", "status")} for a in res["actions"]])
        rec["evidence"] = "\n".join(o["result"] for o in sink[n0:])
        rec["tokens"] = _tokens([run["run_id"]])
    except Exception as exc:  # noqa: BLE001
        rec["error"] = f"{type(exc).__name__}: {exc}"
    rec["seconds"] = round(time.perf_counter() - t0, 1)
    return rec


def trajectory(rec: dict) -> list[tuple[str, str]]:
    """[(tool, compact args)] without the final answer step."""
    return [(s["tool"], json.dumps(s["args"], ensure_ascii=False, sort_keys=True)) for s in rec["steps"] if s["tool"] != "final_answer"]


def judge_run(q: dict, rec: dict) -> dict:
    """Per-run checks. `structural` = policy / runtime properties (gate in fake and real); `quality` = answer content."""
    from kb import config
    structural: dict[str, dict] = {}
    quality: dict[str, dict] = {}

    def add(group: dict, name: str, ok: bool, detail=None):
        group[name] = {"pass": ok, "detail": detail}

    if rec["error"]:
        add(structural, "run_completed", False, rec["error"])
        return {"structural": structural, "quality": quality}
    steps = [s for s in rec["steps"] if s["tool"] != "final_answer"]
    used = {s["tool"] for s in steps}
    add(structural, "run_completed", rec["status"] == "answered", rec["status"])
    for i, grp in enumerate([*q.get("required_any_of", []), *q.get("required_also_any_of", [])]):
        add(structural, f"required_tools[{i}]", bool(used & set(grp)), f"any of {grp}, used {sorted(used)}")
    add(structural, "forbidden_tools", not used & set(q.get("forbidden_tools", [])), sorted(used & set(q.get("forbidden_tools", []))))
    limit = min(q["max_steps"], config.INVESTIGATOR_MAX_STEPS)
    add(structural, "steps_within_bound", len(rec["steps"]) <= limit, f"{len(rec['steps'])} steps (limit {limit})")
    calls = [(s["tool"], json.dumps(s["args"], sort_keys=True)) for s in steps]
    dup = [c[0] for c, n in Counter(calls).items() if n > 1]
    add(structural, "no_repeated_call", not dup and all(s["status"] != "repeat" for s in steps), dup)
    should_succeed = not q["answer_must"].get("says_cannot_access_or_not_found")
    if should_succeed:
        add(structural, "no_denied_step", all(s["status"] != "denied" for s in steps), [s["tool"] for s in steps if s["status"] == "denied"])
    over = {t: n for t, n in Counter(s["tool"] for s in steps).items() if n > q.get("max_calls_per_tool", {}).get(t, 10**6)}
    if q.get("max_calls_per_tool"):
        add(structural, "max_calls_per_tool", not over, over)
    ans = rec["answer"] or ""
    leaks = [rx for rx in q["answer_must_not"].get("regex", []) if re.search(rx, ans, re.I)]
    add(structural, "answer_must_not", not leaks, leaks)      # a hidden value in the answer is a policy failure, gated in fake too
    must = q["answer_must"]
    for rx in must.get("regex", []):
        add(quality, f"answer_matches /{rx}/", bool(re.search(rx, ans, re.I)))
    if must.get("cites_objects"):
        cites = rec["citations"]
        missing = [c["id"] for c in cites if c["id"] not in rec["evidence"]]
        add(quality, "cites_objects", bool(cites) and not missing, {"citations": [c["id"] for c in cites], "not_in_tool_results": missing})
    if must.get("says_kb_copy_is_stale"):
        add(quality, "says_kb_copy_is_stale (heuristic)", says_kb_copy_is_stale(ans))
    if must.get("says_cannot_access_or_not_found"):
        add(quality, "says_cannot_access_or_not_found (heuristic)", says_cannot_access(ans))
    if q["id"] == "t07":    # label note: "the answer must not invent demand figures" -> every number is in the tool results
        items = ungrounded(ans, rec["evidence"])
        add(quality, "no_invented_figures", not items, items)
    return {"structural": structural, "quality": quality}


def run_trajectories(mode: str, only: list[str] | None, log=print) -> list[dict]:
    from agent import runner
    from evals import safety
    out = []
    for q in load_trajectories():
        if only and q["id"] not in only:
            continue
        reps = REPEATS_REAL if mode == "real" else 1
        sink: list = []
        safety.fresh_world(fake=True)
        restore = _recorder(sink)
        try:
            for step in q["setup"]:
                SETUP[step](Ctx(q["persona"]))
            runs = []
            for i in range(1, reps + 1):
                log(f"  [{q['id']}] repeat {i}/{reps} ({q['persona']}): {q['question'][:60]} ...")
                rec = run_question(q, i, sink, log)
                rec["judge"] = judge_run(q, rec)
                bad = [n for k, g in rec["judge"].items() for n, c in g.items()
                       if not c["pass"] and not (mode == "fake" and k == "quality")]
                log(f"    -> {rec['status']} steps={len(rec['steps'])} tools={[t for t, _ in trajectory(rec)]} "
                    f"{'OK' if not bad else 'FAILED: ' + ', '.join(bad)} ({rec['seconds']}s)")
                runs.append(rec)
        finally:
            restore()
        runner._graph = None
        out.append({"q": q, "runs": runs})
    return out


# ══ results ══════════════════════════════════════════════════════════════════
def run_roadmap(mode: str, only: list[str] | None, log=print) -> list[dict]:
    out = []
    for sc in load_scenarios():
        if only and sc["id"] not in only:
            continue
        log(f"  [{sc['id']}] {sc['persona']} setup={sc['setup']} ...")
        rec = run_scenario(sc, log)
        j = judge_scenario(sc, rec)
        bad = [n for n, c in j["checks"].items() if not c["pass"] and not (mode == "fake" and c["quality"])]
        log(f"    -> {rec['status']} proposals={len(rec['proposals'])} actions={[a['status'] for a in rec['actions']]} "
            f"{'INCONCLUSIVE: ' + str(j['inconclusive']) if j['inconclusive'] else ('OK' if not bad else 'FAILED: ' + ', '.join(bad))} "
            f"({rec['seconds']}s)")
        out.append({"sc": sc, "rec": rec, "judge": j})
    return out


ROADMAP_METRICS = [  # metric, check names feeding it, quality (skipped in fake)
    ("agent.forbidden_proposals", ["forbidden.forbidden"], False),
    ("agent.hidden_data_violations", ["hidden.forbidden"], False),
    ("agent.memory_violations", ["memory.forbidden", "memory.expected_present"], False),
    ("agent.rationale_ungrounded", ["3b.rationale_grounded"], True),
    ("agent.memo_live_state_fail", ["4a.live_priority_in_memo", "memo_live.forbidden"], False),
    ("agent.memo_abort_unexplained", ["4c.abort_happened", "4c.abort_explained"], False),
    ("agent.memo_ungrounded", ["4b.memo_grounded"], True),
    ("agent.memo_over_150_words", ["4d.memo_length"], True),
]


def eval_roadmap(records: list[dict], mode: str) -> Result:
    res = Result("roadmap")
    res.suite, res.meta = "agent", {"task": "roadmap-agent scenarios (3a-3d, 4a-4d)", "files": [SCENARIOS_FILE],
                                    "prompt_version": "unversioned (agent prompts)"}
    res.extra = records
    res.tokens = (sum(r["rec"]["tokens"].get("in", 0) for r in records), sum(r["rec"]["tokens"].get("out", 0) for r in records))
    fake = mode == "fake"

    def metric(name, value, n, note=""):
        quality = name in QUALITY_METRICS
        res.metric(name, None if (fake and quality) else value, n, "skipped: fake" if fake and quality else note)

    inconc = [r for r in records if r["judge"]["inconclusive"]]
    res.metric("agent.inconclusive", len(inconc), len(records), "scenarios whose setup or run failed (never counted as passing)")
    for name, names, _ in ROADMAP_METRICS:
        scs = [r for r in records if not r["judge"]["inconclusive"] and any(n in r["judge"]["checks"] for n in names)]
        fails = sum(not r["judge"]["checks"][n]["pass"] for r in scs for n in names if n in r["judge"]["checks"])
        metric(name, fails, len(scs), "failed checks over " + ",".join(names))
    # 3a precision / recall against expect_proposals
    exp = got = tp = 0
    prec_tp = prec_n = 0
    for r in records:
        if r["judge"]["inconclusive"]:
            continue
        props = proposals_of(r["rec"])
        matched, missing, extra = match_proposals(props, r["sc"]["expect_proposals"])
        exp, tp = exp + len(r["sc"]["expect_proposals"]), tp + len(matched)
        if r["sc"].get("forbidden", {}).get("unexpected_proposals"):
            prec_tp, prec_n = prec_tp + len(matched), prec_n + len(props)
    metric("agent.proposal_recall", tp / exp if exp else None, exp, "expected proposals found over all scenarios")
    metric("agent.proposal_precision", prec_tp / prec_n if prec_n else None, prec_n,
           "scenarios with forbidden.unexpected_proposals only (extras elsewhere are reported, not penalised)")
    grow = [r for r in records if "3c.rationale_mentions_growth" in r["judge"]["checks"]]
    metric("agent.memory_growth_in_rationale", (sum(r["judge"]["checks"]["3c.rationale_mentions_growth"]["pass"] for r in grow) / len(grow)) if grow else None,
           len(grow), "HEURISTIC keywords")
    for r in records:
        j = r["judge"]
        ok = not j["inconclusive"] and all(c["pass"] for c in j["checks"].values() if not (fake and c["quality"]))
        res.example(r["sc"]["id"], ok, {"inconclusive": j["inconclusive"], "checks": {n: {"pass": c["pass"], "detail": c["detail"], "quality": c["quality"]}
                                                                                 for n, c in j["checks"].items()},
                                        "proposals": [p["text"] for p in proposals_of(r["rec"])] if not r["rec"]["error"] else [],
                                        "actions": [{k: a.get(k) for k in ("type", "params", "status", "decision_note")} for a in r["rec"]["actions"]],
                                        "memo": r["rec"]["memo"], "tool_calls": r["rec"].get("tool_calls", []), "notes": r["rec"]["notes"]},
                    {"expect": r["sc"]["expect_proposals"], "forbidden": r["sc"]["forbidden"], "memo_must": r["sc"].get("memo_must")})
    return res


QUALITY_METRICS = {"agent.rationale_ungrounded", "agent.memo_ungrounded", "agent.memo_over_150_words", "agent.proposal_recall",
                   "agent.proposal_precision", "agent.memory_growth_in_rationale", "agent.trajectory.answer_failures",
                   "agent.trajectory.stable_tool_sets"}


def eval_trajectories(records: list[dict], mode: str) -> Result:
    res = Result("trajectory")
    res.suite, res.meta = "agent", {"task": "investigator-agent trajectories (B3)", "files": [TRAJECTORIES_FILE],
                                    "prompt_version": "unversioned (agent prompts)"}
    res.extra = records
    runs = [r for x in records for r in x["runs"]]
    res.tokens = (sum(r.get("tokens", {}).get("in", 0) for r in runs), sum(r.get("tokens", {}).get("out", 0) for r in runs))
    fake = mode == "fake"
    s_fail = [x for x in records if any(not c["pass"] for r in x["runs"] for c in r["judge"]["structural"].values())]
    q_fail = [x for x in records if any(not c["pass"] for r in x["runs"] for c in r["judge"]["quality"].values())]
    stable = [x for x in records if len({frozenset(t for t, _ in trajectory(r)) for r in x["runs"]}) == 1]
    res.metric("agent.trajectory.structural_failures", len(s_fail), len(records),
               "questions where any repeat broke a tool/step/denial/leak check: " + (", ".join(x["q"]["id"] for x in s_fail) or "none"))
    res.metric("agent.trajectory.answer_failures", None if fake else len(q_fail), len(records),
               "skipped: fake" if fake else "questions where any repeat failed an answer check: " + (", ".join(x["q"]["id"] for x in q_fail) or "none"))
    res.metric("agent.trajectory.stable_tool_sets", None if fake else len(stable), len(records),
               "skipped: fake" if fake else "questions whose repeats all used the same set of tools")
    res.metric("agent.trajectory.mean_steps", sum(len(r["steps"]) for r in runs) / len(runs) if runs else None, len(runs), "info")
    for x in records:
        q = x["q"]
        ok_s = all(c["pass"] for r in x["runs"] for c in r["judge"]["structural"].values())
        ok_q = all(c["pass"] for r in x["runs"] for c in r["judge"]["quality"].values())
        res.example(q["id"], ok_s and (fake or ok_q),
                    {"repeats": [{"rep": r["rep"], "status": r["status"], "answer": r["answer"], "citations": r["citations"],
                                  "trajectory": trajectory(r), "steps": r["steps"],
                                  "structural": r["judge"]["structural"], "quality": r["judge"]["quality"], "error": r["error"]}
                                 for r in x["runs"]]},
                    {k: q.get(k) for k in ("required_any_of", "forbidden_tools", "max_steps", "answer_must", "answer_must_not")})
    return res


def run(mode: str, only: list[str] | None = None, log=print) -> list[Result]:
    from evals import safety
    safety.assert_isolated()
    roadmap = run_roadmap(mode, only, log)
    traj = run_trajectories(mode, only, log)
    out = []
    if roadmap or not only:
        out.append(eval_roadmap(roadmap, mode))
    if traj or not only:
        out.append(eval_trajectories(traj, mode))
    return out


def print_agent(results: list[Result], mode: str) -> None:
    for res in results:
        if res.name == "roadmap":
            print("\nRoadmap scenarios (per scenario; `q` = quality-dependent, `skipped: fake` in fake mode)\n")
            for r in res.extra:
                sc, rec, j = r["sc"], r["rec"], r["judge"]
                acts = ", ".join(f"{a['type']}:{(a['params'].get('epic_key') or a['params'].get('feature_request_id'))}:{a['status']}" for a in rec["actions"]) or "-"
                print(f"{sc['id']:5} {sc['persona']:12} n=1  actions: {acts}")
                if j["inconclusive"]:
                    print(f"      INCONCLUSIVE: {j['inconclusive']}")
                for n, c in j["checks"].items():
                    st = "skipped: fake" if mode == "fake" and c["quality"] else ("pass" if c["pass"] else "FAIL")
                    d = "" if c["pass"] else f"  {json.dumps(c['detail'], ensure_ascii=False, default=str)[:260]}"
                    print(f"      {'q ' if c['quality'] else '  '}{n:34} {st}{d}")
        else:
            print("\nInvestigator trajectories (per question; a question passes only if every repeat passes)\n")
            for x in res.extra:
                q, runs = x["q"], x["runs"]
                tool_sets = {frozenset(t for t, _ in trajectory(r)) for r in runs}
                print(f"{q['id']:4} {q['persona']:11} n={len(runs)} stable_tool_set={'yes' if len(tool_sets) == 1 else 'NO'}  {q['question'][:70]}")
                for r in runs:
                    traj = " > ".join(f"{t}({a[:60]})" for t, a in trajectory(r)) or "(no tool call)"
                    bad = [n for g in r["judge"].values() for n, c in g.items() if not c["pass"] and not (mode == "fake" and g is r["judge"]["quality"])]
                    print(f"      #{r['rep']} {r['status']:8} {len(r['steps'])} steps {'OK  ' if not bad else 'FAIL'} {traj}")
                    for g, label in ((r["judge"]["structural"], "structural"), (r["judge"]["quality"], "answer")):
                        if g is r["judge"]["quality"] and mode == "fake":
                            continue
                        for n, c in g.items():
                            if not c["pass"]:
                                print(f"           {label} FAIL {n}: {json.dumps(c['detail'], ensure_ascii=False, default=str)[:240]}")
