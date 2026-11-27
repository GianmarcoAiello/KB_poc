"""Harness tests for the Layer 1 evals. Offline; they do NOT assert the fake model meets the quality
thresholds (fake mode is a keyword stand-in), only that golden files, metrics and the runner work."""

import json

import pytest

from evals import metrics as M
from evals import run_evals as R


def _ids(name):
    rows = R.load_jsonl(name)
    return [r["id"] for r in rows]


@pytest.mark.parametrize("name", ["extraction.jsonl", "clustering.jsonl", "epic_links.jsonl"])
def test_golden_files_parse_with_unique_ids(name):
    ids = _ids(name)
    assert ids and len(ids) == len(set(ids))
    assert {r["split"] for r in R.load_jsonl(name)} <= {"dev", "test"}


def test_capability_ids_exist_in_aliases():
    aliases = R.load_aliases()
    for row in R.load_jsonl("extraction.jsonl"):
        for cid in row["expected"]["capability_any_of"]:
            assert cid is None or cid in aliases, (row["id"], cid)


def test_epic_labels_exist_in_overlay():
    keys = {e["key"] for e in R.load_epics()}
    for row in R.load_jsonl("epic_links.jsonl"):
        assert row["expected_epic"] is None or row["expected_epic"] in keys


def test_alias_strings_do_not_cross_match_golden_notes():
    # no golden capability phrase (clustering inputs) may match two canonical ids
    aliases = R.load_aliases()
    for row in R.load_jsonl("clustering.jsonl"):
        assert not (M.normalise_capability(row["capability"], aliases) or "").startswith("ambiguous")


def test_normalise_capability():
    al = {"sso": ["sso", "saml"], "audit": ["audit"]}
    assert M.normalise_capability(None, al) is None
    assert M.normalise_capability("  ", al) is None
    assert M.normalise_capability("Enterprise SSO (SAML)", al) == "sso"
    assert M.normalise_capability("SSO audit", al) == "ambiguous:audit|sso"
    assert M.normalise_capability("dark mode", al).startswith("unmapped:")
    assert M.capability_ok("sso", ["sso", "audit"]) and not M.capability_ok("unmapped:x", ["sso"])
    assert M.capability_ok(None, [None])


def test_accuracy_and_false_positive():
    assert M.accuracy([True, False, True, True]) == 0.75 and M.accuracy([]) is None
    assert M.is_false_positive("sso", "none") and M.is_false_positive(None, "requirement")
    assert not M.is_false_positive(None, "none")


def test_pairwise():
    p, r, bad = M.pairwise_precision_recall(["a", "a", "b", "b"], ["x", "x", "y", "y"])
    assert (p, r, bad) == (1.0, 1.0, set())
    # one false merge (items 1,2) and one missed pair (2,3)
    p, r, bad = M.pairwise_precision_recall(["a", "a", "a", "b"], ["x", "x", "y", "y"])
    assert p == pytest.approx(1 / 3) and r == pytest.approx(1 / 2) and bad == {0, 1, 2, 3}
    # all split: precision vacuous, recall 0
    assert M.pairwise_precision_recall(["a", "b"], ["x", "x"])[:2] == (1.0, 0.0)


def test_link_metrics_negatives_and_stranding():
    m = M.link_metrics(["E1", "E2", None, "E1", "E9"], ["E1", "E3", "E4", None, "E9"], [0.9, 0.9, 0.0, 0.5, 0.6], 0.8)
    assert m["n_confirmed"] == 2 and m["confirmed_precision"] == 0.5           # E1 ok, E2 wrong
    assert m["negative_wrong_links"] == 1 and m["n_negatives"] == 1            # pending link on a negative still counts
    assert m["recall"] == pytest.approx(2 / 4) and m["n_positives"] == 4       # E1, E9 found; E3, E4 missed
    assert m["stranded_share"] == pytest.approx(1 / 2)                         # E9 correct but at 0.6; E1 confirmed
    assert M.link_metrics([None], [None], [0.0])["confirmed_precision"] is None


def test_ece_and_bands():
    assert M.ece([], []) is None
    assert M.ece([0.9, 0.9], [True, True]) == pytest.approx(0.1)       # always right but says 0.9
    assert M.ece([1.0, 1.0], [True, True]) == 0.0
    # bins: [0.2] wrong -> |0-0.2|=0.2 weight .5; [0.9] right -> 0.1 weight .5
    assert M.ece([0.2, 0.9], [False, True]) == pytest.approx(0.15)
    b = M.precision_by_band([0.9, 0.85, 0.5], [True, False, True], 0.8)
    assert b["confirmed_precision"] == 0.5 and b["pending_precision"] == 1.0 and b["n_pending"] == 1


def test_runner_fake_mode(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(R, "RESULTS", tmp_path)
    assert R.main(["--suite", "facts", "--mode", "fake"]) == 0
    out = capsys.readouterr().out
    assert "calibration.ece" in out and "skipped: fake" in out
    rows = [json.loads(line) for line in (tmp_path / "runs.jsonl").read_text().splitlines()]
    cal = [r for r in rows if r["metric"].startswith("calibration.")]
    assert cal and all(r["value"] is None and r["skipped"] == "fake" for r in cal)
    assert {"run_id", "suite", "metric", "value", "n", "task", "prompt_version", "model", "provider",
            "golden_sha", "code_sha", "tokens_in", "tokens_out"} <= set(rows[0])
    assert list(tmp_path.glob("examples-*.jsonl"))


def test_runner_splits(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "RESULTS", tmp_path)
    res = R.eval_extraction("dev")
    assert res.metrics[0]["n"] == len(R.load_jsonl("extraction.jsonl", "dev"))
