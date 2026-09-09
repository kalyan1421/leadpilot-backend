"""Phase 6 — scripts/eval_smoke.py, the CI-safe accuracy check.

Exit 0 with a coverage summary when the gold set carries no labels (today's
state), exit 1 when a labelled dimension misses its MAE bar against the
STORED analysis rows, and never a provider call (the conftest blocks would
raise if one were attempted).
"""

import importlib.util
import json
import uuid
from pathlib import Path

import pytest

from app.models import AudioCall, LeadAnalysis

DIMS = ["opening", "discovery", "pitch", "objection_handling", "closing", "punctuality"]
REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def smoke():
    path = REPO / "scripts" / "eval_smoke.py"
    spec = importlib.util.spec_from_file_location("scripts_eval_smoke", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _gold_file(tmp_path, rows):
    p = tmp_path / "gold.json"
    p.write_text(json.dumps(rows), encoding="utf-8")
    return str(p)


def _analysis(db, call_id, scores, status="completed"):
    db.add(AudioCall(call_id=call_id, org_id=None, transcript={"turns": []}, audio_file_url="local://x.mp3"))
    db.add(LeadAnalysis(id=str(uuid.uuid4()), call_id=call_id, status=status,
                        agent_debrief={f"{d}_score": s for d, s in scores.items()}))
    db.commit()


def test_repo_gold_set_is_tracked_with_25_calls_and_reports_its_coverage(smoke, capsys):
    """The audit's finding #2 made concrete: the file is committed (un-ignored
    so two raters can merge labels) and the smoke says how far along it is."""
    gold = smoke.load_gold(str(REPO / "gold_set.json"))
    assert len(gold) == 25
    cov = smoke.coverage(gold)
    assert cov["slots"] == 150
    assert smoke.run(["--gold", str(REPO / "gold_set.json")]) == 0
    out = capsys.readouterr().out
    assert f"{cov['labelled_slots']}/150 slots" in out


def test_zero_labels_exits_0_with_a_coverage_line(smoke, tmp_path, capsys):
    rows = [{"call_id": f"call_{i}", "labels": {d: None for d in DIMS}} for i in range(25)]
    assert smoke.run(["--gold", _gold_file(tmp_path, rows)]) == 0
    out = capsys.readouterr().out
    assert "0/150 slots (0.0%)" in out and "No labels yet" in out


def test_missing_gold_file_exits_0(smoke, tmp_path, capsys):
    assert smoke.run(["--gold", str(tmp_path / "nope.json")]) == 0
    assert "not found" in capsys.readouterr().out


def test_template_placeholders_and_partial_labels_are_counted_correctly(smoke, tmp_path):
    rows = [
        {"call_id": "<paste a real call_id>", "labels": {d: 5 for d in DIMS}},   # template row: ignored
        {"call_id": "call_a", "labels": {"opening": 12, "discovery": None, "pitch": True}},   # bool is not a label
        {"call_id": "call_b", "labels": {d: 10 for d in DIMS}},
    ]
    cov = smoke.coverage(smoke.load_gold(_gold_file(tmp_path, rows)))
    assert cov["calls"] == 2 and cov["slots"] == 12
    assert cov["labelled_slots"] == 7 and cov["fully_labelled_calls"] == 1
    assert cov["labelled_calls"] == ["call_a", "call_b"]


def test_a_labelled_dimension_over_its_bar_exits_1(smoke, tmp_path, db_session, capsys):
    # Human says excellent (20); the stored analysis scored 0 -> MAE 20, far over the 3.0 bar.
    _analysis(db_session, "call_bad", {d: 0 for d in DIMS})
    rows = [{"call_id": "call_bad", "labels": {**{d: 20 for d in DIMS[:-1]}, "punctuality": 10}}]

    assert smoke.run(["--gold", _gold_file(tmp_path, rows), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["verdict"] == "fail"
    assert set(report["evaluation"]["failed"]) == set(DIMS)
    assert report["evaluation"]["dimensions"]["opening"] == {"n": 1, "mae": 20.0, "bar": 3.0, "scale": 20, "status": "fail"}
    assert report["evaluation"]["dimensions"]["punctuality"]["bar"] == 1.5     # 0-10 scale, proportional bar


def test_labels_within_the_bar_exit_0(smoke, tmp_path, db_session, capsys):
    _analysis(db_session, "call_ok", {**{d: 14 for d in DIMS[:-1]}, "punctuality": 7})
    rows = [{"call_id": "call_ok", "labels": {**{d: 16 for d in DIMS[:-1]}, "punctuality": 8}}]   # MAE 2 / 1

    assert smoke.run(["--gold", _gold_file(tmp_path, rows), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["verdict"] == "ok"
    assert report["evaluation"]["dimensions"]["closing"]["status"] == "pass_small_n"


def test_min_n_gates_the_failure(smoke, tmp_path, db_session, capsys):
    _analysis(db_session, "call_bad", {d: 0 for d in DIMS})
    rows = [{"call_id": "call_bad", "labels": {d: 20 for d in DIMS}}]
    gold = _gold_file(tmp_path, rows)

    assert smoke.run(["--gold", gold, "--min-n", "8", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["evaluation"]["dimensions"]["opening"]["status"] == "over_bar_small_n"


def test_only_completed_analyses_count_and_missing_ones_are_reported_not_failed(smoke, tmp_path, db_session, capsys):
    _analysis(db_session, "call_failed", {d: 0 for d in DIMS}, status="failed")
    rows = [
        {"call_id": "call_failed", "labels": {d: 20 for d in DIMS}},
        {"call_id": "call_never_analysed", "labels": {d: 20 for d in DIMS}},
    ]
    assert smoke.run(["--gold", _gold_file(tmp_path, rows), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["verdict"] == "ok"
    assert set(report["evaluation"]["missing_analysis"]) == {"call_failed", "call_never_analysed"}
    assert all(row["status"] == "no_data" for row in report["evaluation"]["dimensions"].values())


def test_evaluate_marks_validated_at_the_promotion_bar(smoke):
    gold = [{"call_id": f"c{i}", "labels": {"opening": 15}} for i in range(8)]
    ai = {f"c{i}": {"opening": 14} for i in range(8)}
    ev = smoke.evaluate(gold, ai)
    assert ev["dimensions"]["opening"] == {"n": 8, "mae": 1.0, "bar": 3.0, "scale": 20, "status": "validated"}
    assert ev["failed"] == []
