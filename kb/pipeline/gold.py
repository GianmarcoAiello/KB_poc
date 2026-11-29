"""GOLD — the ontology: cross-department business objects and links.

Object types:  Customer · Deal · FeatureRequest · Epic · Doc
Link types:    Deal -for-> Customer · Deal -signals-> FeatureRequest
               Epic -implements-> FeatureRequest · Doc -describes-> FeatureRequest
               Epic -mentions-> Customer

Transforms, in order (design document §4.2):
  G1 customer resolution (deterministic name normalization + label matching)
  G2 demand-signal extraction from deal notes        (AI fact, cached)
  G3 clustering of signals into feature requests      (AI fact, cached)
  G4 linking feature requests to epics and docs       (AI fact + BM25)

Every object carries `lineage` = the silver (table:id@version) it was built
from, and every link carries a confidence and a status. Links below the
threshold are `pending_review` and are never used by views or actions.
"""

from __future__ import annotations

from kb import llm
from kb.config import LINK_CONFIRM_THRESHOLD
from kb.db import dumps, loads, now
from kb.pipeline.events import log_event
from kb.pipeline.silver import current, redact_pii

FR_ACL = ["eng", "product", "sales-emea", "sales-uk"]  # feature requests are shared internal knowledge


# ── Primitive writers ────────────────────────────────────────────────────────
def upsert_object(conn, run_id, object_id, type_, props, acl, lineage, deleted=False) -> bool:
    """Write a new version only if something changed. Returns True if changed."""
    prev = conn.execute("SELECT * FROM gold_object WHERE object_id=?", (object_id,)).fetchone()
    new = (dumps(props), dumps(sorted(acl)), int(deleted))
    if prev and (prev["props"], prev["acl"], prev["is_deleted"]) == new:
        return False
    version = prev["version"] + 1 if prev else 1
    conn.execute(
        "INSERT OR REPLACE INTO gold_object VALUES (?,?,?,?,?,?,?,?)",
        (object_id, type_, version, int(deleted), new[0], new[1], dumps(lineage), now()),
    )
    log_event(conn, run_id, "gold", object_id, "delete" if deleted else ("update" if prev else "create"), f"v{version}")
    return True


def set_link(conn, run_id, src, rel, dst, confidence, method, lineage) -> None:
    status = "confirmed" if confidence >= LINK_CONFIRM_THRESHOLD else "pending_review"
    prev = conn.execute("SELECT * FROM gold_link WHERE src=? AND rel=? AND dst=?", (src, rel, dst)).fetchone()
    if prev and prev["confidence"] == confidence and prev["status"] == status:
        return
    conn.execute("INSERT OR REPLACE INTO gold_link VALUES (?,?,?,?,?,?,?,?)",
                 (src, rel, dst, confidence, status, method, dumps(lineage), now()))
    log_event(conn, run_id, "gold", f"{src} -{rel}-> {dst}", "link", f"{status} conf={confidence:.2f} via {method}")


def drop_links(conn, run_id, src=None, rel=None, dst=None) -> list[tuple]:
    where = " AND ".join(f"{k}=?" for k, v in (("src", src), ("rel", rel), ("dst", dst)) if v)
    params = [v for v in (src, rel, dst) if v]
    rows = conn.execute(f"SELECT src, rel, dst FROM gold_link WHERE {where}", params).fetchall()
    conn.execute(f"DELETE FROM gold_link WHERE {where}", params)
    for r in rows:
        log_event(conn, run_id, "gold", f"{r['src']} -{r['rel']}-> {r['dst']}", "unlink")
    return [tuple(r) for r in rows]


def customer_id(name_normalized: str) -> str:
    return f"cust:{llm.slug(name_normalized)}"


# ── Per-type builders ────────────────────────────────────────────────────────
def _existing_customer(conn, account_id) -> str | None:
    """Customer ids are minted once from the name and then stay stable (a rename keeps the id)."""
    row = conn.execute("SELECT object_id FROM gold_object WHERE type='Customer' AND json_extract(props, '$.crm_account_id')=?",
                       (account_id,)).fetchone()
    return row["object_id"] if row else None


def _build_customer(conn, run_id, source_id, changed: set):
    row = current(conn, "silver_crm_account", source_id)
    cid = _existing_customer(conn, source_id) or customer_id(row["name_normalized"])
    if row["is_deleted"]:
        # Keep only the key that `_existing_customer` needs (stable id if the account comes back). Nothing else of the
        # account stays in gold, no ACL grants access to it, and no link may point to or from it any more.
        lineage = [f"silver_crm_account:{source_id}@v{row['version']}"]
        upsert_object(conn, run_id, cid, "Customer", {"crm_account_id": source_id}, [], lineage, deleted=True)
        dropped = drop_links(conn, run_id, dst=cid) + drop_links(conn, run_id, src=cid)
        # deals that pointed at this customer must be recomputed in the views (their customer_id is gone)
        changed.update({cid, *(src for src, _rel, _dst in dropped if src.startswith("deal:"))})
        return
    props = {"name": row["name"], "country": row["country"], "segment": row["segment"], "crm_account_id": source_id}
    if upsert_object(conn, run_id, cid, "Customer", props, loads(row["acl"]),
                     [f"silver_crm_account:{source_id}@v{row['version']}"], deleted=bool(row["is_deleted"])):
        changed.add(cid)


def _account_to_customer(conn, account_id) -> str | None:
    existing = _existing_customer(conn, account_id)
    if existing:
        return existing
    row = current(conn, "silver_crm_account", account_id)
    return customer_id(row["name_normalized"]) if row else None


def _build_deal(conn, run_id, source_id, changed: set):
    row = current(conn, "silver_crm_opportunity", source_id)
    did = f"deal:{source_id}"
    lineage = [f"silver_crm_opportunity:{source_id}@v{row['version']}"]
    if row["is_deleted"]:
        upsert_object(conn, run_id, did, "Deal", {}, [], lineage, deleted=True)
        dropped = drop_links(conn, run_id, src=did)
        # the feature requests this deal signalled lose a signal: they may now be orphaned (see apply)
        changed.update({did, *(dst for _src, rel, dst in dropped if rel == "signals")})
        return
    note = redact_pii(row["note_text"])  # PII never reaches gold, agents or the LLM (raw stays in silver)
    props = {k: row[k] for k in ("amount_eur", "stage", "stage_prob", "is_open", "is_lost")} | {"note_text": note}
    if upsert_object(conn, run_id, did, "Deal", props, loads(row["acl"]), lineage):
        changed.add(did)
    cust = _account_to_customer(conn, row["account_id"])
    before = {r["dst"] for r in conn.execute("SELECT dst FROM gold_link WHERE src=? AND rel='for'", (did,))}
    for old in before - {cust}:   # the deal moved to another account (or its account is gone): one `for` link only
        drop_links(conn, run_id, src=did, rel="for", dst=old)
    if cust:
        set_link(conn, run_id, did, "for", cust, 1.0, "deterministic:account_id", lineage)
    if before != ({cust} if cust else set()):
        changed.add(did)          # customer_id in the demand view must be recomputed even if the deal's props did not change

    # G2: extract the demand signal (AI fact with provenance)
    signal = llm.extract_demand_signal(conn, note, bool(row["is_lost"]), run_id)
    old_frs = {r[2] for r in drop_links(conn, run_id, src=did, rel="signals")}
    changed.update(old_frs)
    if not signal["capability"]:
        return
    # G3: cluster into a canonical feature request
    catalogue = [{"id": r["object_id"], "title": loads(r["props"])["title"]}
                 for r in conn.execute("SELECT * FROM gold_object WHERE type='FeatureRequest' AND is_deleted=0")]
    assignment = llm.assign_feature_request(conn, signal["capability"], catalogue, run_id)
    fr_id = assignment["feature_request_id"]
    if assignment.get("is_new") or not conn.execute("SELECT 1 FROM gold_object WHERE object_id=? AND is_deleted=0", (fr_id,)).fetchone():
        upsert_object(conn, run_id, fr_id, "FeatureRequest",
                      {"title": assignment.get("new_title") or signal["capability"]}, FR_ACL,
                      [f"ai_fact:assign_feature_request@{llm.PROMPT_VERSIONS['assign_feature_request']}"])
    set_link(conn, run_id, did, "signals", fr_id, assignment["confidence"],
             f"llm:{llm.PROMPT_VERSIONS['extract_demand_signal']}+{llm.PROMPT_VERSIONS['assign_feature_request']}",
             lineage + [f"signal:{signal['kind']}:{signal['capability']}"])
    changed.update({did, fr_id})


def _build_epic(conn, run_id, source_id, changed: set):
    row = current(conn, "silver_jira_issue", source_id)
    eid = f"epic:{source_id}"
    lineage = [f"silver_jira_issue:{source_id}@v{row['version']}"]
    if row["is_deleted"]:
        upsert_object(conn, run_id, eid, "Epic", {}, [], lineage, deleted=True)
        drop_links(conn, run_id, src=eid)
        changed.add(eid)
        return
    props = {"key": source_id, "summary": row["summary"], "description": row["description"], "status": row["status"],
             "priority": row["priority"], "labels": loads(row["labels"]), "source_updated": row["source_updated"]}
    if upsert_object(conn, run_id, eid, "Epic", props, loads(row["acl"]), lineage):
        changed.add(eid)
    # G1 (cross-source): Jira labels that match a customer name -> Epic mentions Customer.
    # The set of mentioned customers is recomputed each time: links to customers no longer named are removed.
    customers = [c["object_id"] for c in conn.execute("SELECT object_id FROM gold_object WHERE type='Customer' AND is_deleted=0")]
    wanted = {cid for label in props["labels"] for cid in customers if cid.startswith(f"cust:{label}")}
    stale = [r["dst"] for r in conn.execute("SELECT dst FROM gold_link WHERE src=? AND rel='mentions'", (eid,)) if r["dst"] not in wanted]
    for dst in stale:
        drop_links(conn, run_id, src=eid, rel="mentions", dst=dst)
    if stale:
        changed.add(eid)
    for dst in sorted(wanted):
        set_link(conn, run_id, eid, "mentions", dst, 0.85, "fuzzy:label~name", lineage)


def _build_doc(conn, run_id, source_id, changed: set):
    row = current(conn, "silver_doc", source_id)
    doc_id = f"doc:{source_id}"
    lineage = [f"silver_doc:{source_id}@v{row['version']}"]
    conn.execute("DELETE FROM view_search WHERE doc_id=?", (doc_id,))
    if row["is_deleted"]:
        upsert_object(conn, run_id, doc_id, "Doc", {}, [], lineage, deleted=True)
        drop_links(conn, run_id, src=doc_id)
        changed.add(doc_id)
        return
    props = {"title": row["title"], "space": row["space"], "status": row["status"], "target_quarter": row["target_quarter"],
             "sections": loads(row["sections"])}  # the body: get_object on a Doc returns its text (ACL-filtered)
    if upsert_object(conn, run_id, doc_id, "Doc", props, loads(row["acl"]), lineage):
        changed.add(doc_id)
    for s in loads(row["sections"]):  # serving view: BM25 search index, section-level, with ACL
        conn.execute("INSERT INTO view_search VALUES (?,?,?,?,?,?)",
                     (doc_id, row["version"], s["section"], row["title"], s["text"], row["acl"]))
    log_event(conn, run_id, "views", f"view_search:{doc_id}", "reindex", f"{len(loads(row['sections']))} sections")


def fts_query(text: str) -> str:
    words = [w for w in llm.slug(text).split("-") if len(w) > 2]
    return " OR ".join(f'"{w}"' for w in words)


def _link_pass(conn, run_id, changed: set) -> None:
    """G4: connect feature requests to engineering work and product intent."""
    epics = [{"key": loads(r["props"])["key"], "summary": loads(r["props"])["summary"],
              "description": loads(r["props"])["description"]}
             for r in conn.execute("SELECT * FROM gold_object WHERE type='Epic' AND is_deleted=0")]
    for fr in conn.execute("SELECT * FROM gold_object WHERE type='FeatureRequest' AND is_deleted=0").fetchall():
        title = loads(fr["props"])["title"]
        match = llm.match_epic(conn, title, epics, run_id)
        existing = conn.execute("SELECT src FROM gold_link WHERE rel='implements' AND dst=?", (fr["object_id"],)).fetchall()
        target = f"epic:{match['epic_key']}" if match["epic_key"] else None
        for e in existing:
            if e["src"] != target:
                drop_links(conn, run_id, src=e["src"], rel="implements", dst=fr["object_id"])
                changed.add(fr["object_id"])
        if target:
            set_link(conn, run_id, target, "implements", fr["object_id"], match["confidence"],
                     f"llm:match_epic@{llm.PROMPT_VERSIONS['match_epic']}", [f"gold:{target}"])
        # Product intent: best BM25 hit among Product-space docs
        q = fts_query(title)
        hit = conn.execute(
            "SELECT s.doc_id, bm25(view_search) AS score FROM view_search s JOIN gold_object o ON o.object_id = s.doc_id"
            " WHERE view_search MATCH ? AND json_extract(o.props, '$.space') = 'Product' ORDER BY score LIMIT 1",
            (q,),
        ).fetchone() if q else None
        conn.execute("DELETE FROM gold_link WHERE rel='describes' AND dst=? AND src != ?",
                     (fr["object_id"], hit["doc_id"] if hit else ""))
        if hit:
            set_link(conn, run_id, hit["doc_id"], "describes", fr["object_id"], 0.85, "bm25", [f"gold:{hit['doc_id']}"])


BUILDERS = {
    "silver_crm_account": _build_customer,
    "silver_crm_opportunity": _build_deal,
    "silver_jira_issue": _build_epic,
    "silver_doc": _build_doc,
}
ORDER = ["silver_crm_account", "silver_jira_issue", "silver_doc", "silver_crm_opportunity"]


def _retire_orphaned_feature_requests(conn, run_id: str, changed: set) -> None:
    """A feature request exists because deals signal it. When the last signalling deal goes (deleted, or its note no
    longer says it), the request is retired and its links dropped, so it cannot show up as demand or in roadmap gaps.
    Runs after all builders, so a deal processed later in the same run can still keep it alive."""
    for fr_id in sorted(c for c in changed if c.startswith("fr:")):
        obj = conn.execute("SELECT is_deleted FROM gold_object WHERE object_id=?", (fr_id,)).fetchone()
        if obj is None or obj["is_deleted"]:
            continue
        if conn.execute("SELECT 1 FROM gold_link WHERE rel='signals' AND dst=?", (fr_id,)).fetchone():
            continue
        upsert_object(conn, run_id, fr_id, "FeatureRequest", {}, [], [f"orphaned_by:{run_id}"], deleted=True)
        drop_links(conn, run_id, dst=fr_id)


def apply(conn, run_id: str, silver_changes: list[tuple[str, str, str]]) -> set[str]:
    """Rebuild the gold objects affected by silver changes. Returns changed object ids."""
    changed: set[str] = set()
    for table in ORDER:  # customers before deals, epics/docs before linking
        for t, source_id, _op in silver_changes:
            if t == table:
                BUILDERS[table](conn, run_id, source_id, changed)
    _retire_orphaned_feature_requests(conn, run_id, changed)
    if changed:
        _link_pass(conn, run_id, changed)
    return changed
