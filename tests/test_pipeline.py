"""Self-maintenance: creates, updates and deletes propagate bronze -> silver -> gold -> views."""

import json

from kb.db import session
from kb.pipeline.run import run as run_pipeline
from sources import mutate


def q(sql, *args):
    with session() as conn:
        return [dict(r) for r in conn.execute(sql, args)]


def test_initial_build_creates_ontology():
    types = {r["type"]: r["n"] for r in q("SELECT type, count(*) n FROM gold_object WHERE is_deleted=0 GROUP BY type")}
    assert types == {"Customer": 4, "Deal": 7, "Epic": 3, "Doc": 5, "FeatureRequest": 3}  # 3 product/sales docs + 2 HR docs
    # cross-department links: Sales signal -> feature request <- Engineering epic, Product doc
    links = {(r["src"], r["rel"], r["dst"]) for r in q("SELECT * FROM gold_link")}
    assert ("deal:006A2", "signals", "fr:enterprise-sso-saml-oidc") in links      # "SAML login" == SSO
    assert ("epic:PROD-311", "implements", "fr:enterprise-sso-saml-oidc") in links
    assert ("doc:PRD-77", "describes", "fr:enterprise-sso-saml-oidc") in links


def test_rerun_is_idempotent():
    second = run_pipeline()
    assert (second["bronze"], second["silver"], second["gold"]) == (0, 0, 0)


def test_update_propagates_through_layers_with_lineage():
    mutate.set_deal_amount("006A1", 250_000)
    result = run_pipeline()
    assert (result["bronze"], result["silver"]) == (1, 1)
    silver = q("SELECT version, valid_to, amount_eur FROM silver_crm_opportunity WHERE source_id='006A1' ORDER BY version")
    assert [s["version"] for s in silver] == [1, 2] and silver[0]["valid_to"] is not None   # SCD2 history kept
    gold = q("SELECT version, props, lineage FROM gold_object WHERE object_id='deal:006A1'")[0]
    assert gold["version"] == 2 and json.loads(gold["props"])["amount_eur"] == 250_000
    assert json.loads(gold["lineage"]) == ["silver_crm_opportunity:006A1@v2"]
    view = q("SELECT deal_version, weighted_open_eur FROM view_demand_input WHERE deal_id='deal:006A1'")[0]
    assert view == {"deal_version": 2, "weighted_open_eur": 150_000.0}                       # 250k * 0.6


def test_delete_purges_gold_and_views():
    mutate.delete_deal("006A3")
    run_pipeline()
    assert q("SELECT is_deleted FROM gold_object WHERE object_id='deal:006A3'")[0]["is_deleted"] == 1
    assert q("SELECT * FROM gold_link WHERE src='deal:006A3'") == []
    assert q("SELECT * FROM view_demand_input WHERE deal_id='deal:006A3'") == []              # zero hits after delete
    assert q("SELECT op FROM bronze WHERE source_id='006A3' ORDER BY seq")[-1]["op"] == "delete"  # tombstone kept


def test_new_deal_creates_signal_and_changes_ranking():
    mutate.add_deal("006A9", "001K4", 200_000, "Regulator requires audit log export before go-live")
    run_pipeline()
    rows = q("SELECT feature_request_id, sum(weighted_open_eur) w FROM view_demand_input GROUP BY 1 ORDER BY w DESC")
    assert rows[0]["feature_request_id"] == "fr:audit-log-export"


def test_contract_violation_is_quarantined_not_loaded():
    path = mutate.LIVE_SOURCES / "crm" / "opportunities.json"
    opps = json.loads(path.read_text())
    opps[0]["Amount"] = "one hundred"
    path.write_text(json.dumps(opps))
    run_pipeline()
    assert q("SELECT action FROM pipeline_event WHERE key LIKE '%006A1' AND layer='silver' ORDER BY seq DESC")[0]["action"] == "quarantined"
    assert q("SELECT max(version) v FROM silver_crm_opportunity WHERE source_id='006A1'")[0]["v"] == 1


# ── Regression tests from the code review (docs/ai-sdlc.md §5) ──────────────
def test_revert_to_an_earlier_value_is_not_dropped():
    path = mutate.LIVE_SOURCES / "crm" / "opportunities.json"
    original = path.read_text()
    mutate.set_deal_amount("006A1", 90000); run_pipeline()
    path.write_text(original); run_pipeline()                       # back to the exact original content hash
    assert q("SELECT amount_eur FROM silver_crm_opportunity WHERE source_id='006A1' AND valid_to IS NULL")[0]["amount_eur"] == 120000


def test_delete_then_recreate_restores_the_record():
    path = mutate.LIVE_SOURCES / "crm" / "opportunities.json"
    original = path.read_text()
    mutate.delete_deal("006A1"); run_pipeline()
    path.write_text(original); run_pipeline()
    assert q("SELECT is_deleted FROM gold_object WHERE object_id='deal:006A1'")[0]["is_deleted"] == 0


def test_tombstone_drops_free_text():
    mutate.delete_deal("006A1"); run_pipeline()
    row = q("SELECT note_text, amount_eur FROM silver_crm_opportunity WHERE source_id='006A1' AND valid_to IS NULL")[0]
    assert row["note_text"] is None and row["amount_eur"] == 120000


def test_missing_required_field_is_quarantined_without_aborting_the_run():
    path = mutate.LIVE_SOURCES / "crm" / "opportunities.json"
    opps = json.loads(path.read_text())
    del opps[0]["StageName"]
    opps[1]["Amount"] = "99999"
    path.write_text(json.dumps(opps))
    run_pipeline()
    assert q(f"SELECT action FROM pipeline_event WHERE key LIKE '%{opps[0]['Id']}' AND layer='silver' ORDER BY seq DESC")[0]["action"] == "quarantined"
    assert q(f"SELECT max(version) v FROM silver_crm_opportunity WHERE source_id='{opps[1]['Id']}'")[0]["v"] == 2


def test_pii_is_redacted_before_gold():
    path = mutate.LIVE_SOURCES / "crm" / "opportunities.json"
    opps = json.loads(path.read_text())
    opps[0]["Notes__c"] = "Need SSO, call jane.doe@bolt.example or +44 20 7946 0958"
    path.write_text(json.dumps(opps))
    run_pipeline()
    note = json.loads(q("SELECT props FROM gold_object WHERE object_id='deal:006A1'")[0]["props"])["note_text"]
    assert "@" not in note and "7946" not in note and "[email]" in note
