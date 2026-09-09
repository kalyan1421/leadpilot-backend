"""The measurement loop (Phase 5, task 6): the pure `evaluate` used by the
gold-set gate, and `--from-ledger` scoring — Stage B re-run over the STORED
Stage A output, with no model call."""

import importlib.util
import json
import uuid
from pathlib import Path

import pytest

from app.ai.extract import EXTRACT_STAGE
from app.models import AudioCall, LeadAnalysis, Organization
from app.models_llm import LlmGeneration

ROOT = Path(__file__).resolve().parent.parent


def _load(script: str):
    """scripts/ is not a package; load the module from its path."""
    spec = importlib.util.spec_from_file_location(script, ROOT / "scripts" / f"{script}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gold_set_eval = _load("gold_set_eval")


# ---------------------------------------------------------------------------
# evaluate() — pure
# ---------------------------------------------------------------------------

def test_evaluate_reports_mae_and_promotes_only_dimensions_that_clear_the_bar():
    # opening is off by exactly 2 on every call (under the 3.0 bar);
    # closing is off by 6 (over it). Both have n=10, over the MIN_N of 8.
    labels = [{"opening": 10, "closing": 10} for _ in range(10)]
    predictions = [{"opening": 12, "closing": 16} for _ in range(10)]

    report = gold_set_eval.evaluate(labels, predictions)

    assert report["calls"] == 10
    assert report["dimensions"]["opening"]["mae"] == 2.0
    assert report["dimensions"]["closing"]["mae"] == 6.0
    assert report["status"]["opening"] == "validated"
    assert report["status"]["closing"] == "beta"


def test_a_dimension_below_the_minimum_sample_size_stays_beta_however_good_it_is():
    labels = [{"discovery": 12}] * (gold_set_eval.MIN_N - 1)
    report = gold_set_eval.evaluate(labels, list(labels))
    assert report["dimensions"]["discovery"]["mae"] == 0.0
    assert report["status"]["discovery"] == "beta"


def test_punctuality_is_judged_on_its_own_0_10_scale():
    """The same relative tolerance, not a free pass for being on a smaller
    scale: 3.0/20 becomes 1.5/10."""
    assert gold_set_eval.bar_for("punctuality") == 1.5
    assert gold_set_eval.bar_for("opening") == 3.0

    labels = [{"punctuality": 5}] * 10
    assert gold_set_eval.evaluate(labels, [{"punctuality": 7}] * 10)["status"]["punctuality"] == "beta"
    assert gold_set_eval.evaluate(labels, [{"punctuality": 6}] * 10)["status"]["punctuality"] == "validated"


def test_a_dimension_missing_on_either_side_is_skipped_for_that_call_only():
    labels = [{"opening": 10, "pitch": 10}, {"opening": 10}, {"opening": 10, "pitch": 10}]
    predictions = [{"opening": 10, "pitch": 10}, {"opening": 10, "pitch": 10}, {"opening": 10}]

    report = gold_set_eval.evaluate(labels, predictions)

    assert report["dimensions"]["opening"]["n"] == 3
    assert report["dimensions"]["pitch"]["n"] == 1
    assert report["dimensions"]["closing"]["n"] == 0
    assert report["dimensions"]["closing"]["mae"] is None
    assert report["status"]["closing"] == "beta"


def test_non_numbers_are_not_scores():
    """`isinstance(True, int)` is True in Python, and a `null` label from a
    half-filled worksheet must not count as a zero."""
    report = gold_set_eval.evaluate(
        [{"opening": True}, {"opening": None}, {"opening": "16"}, {"opening": float("nan")}],
        [{"opening": 16}] * 4)
    assert report["dimensions"]["opening"]["n"] == 0


def test_correlation_is_none_rather_than_nan_when_there_is_no_variance():
    report = gold_set_eval.evaluate([{"opening": 10}] * 10, [{"opening": 10}] * 10)
    assert report["dimensions"]["opening"]["corr"] is None
    assert report["status"]["opening"] == "validated"


def test_evaluate_refuses_misaligned_inputs():
    with pytest.raises(ValueError, match="index-aligned"):
        gold_set_eval.evaluate([{"opening": 1}], [])


# ---------------------------------------------------------------------------
# --from-ledger: Stage B over the stored Stage A output
# ---------------------------------------------------------------------------

TURNS = [
    {"role": "AGENT", "content": "Hello sir, Personiks here — is now a good time?", "timestamp": "00:00"},
    {"role": "USER", "content": "Yes, tell me.", "timestamp": "00:05"},
    {"role": "AGENT", "content": "What are you looking to get done?", "timestamp": "00:10"},
    {"role": "USER", "content": "Hair transplant. My budget is 2 lakh.", "timestamp": "00:20"},
    {"role": "AGENT", "content": "Can you come in on Saturday?", "timestamp": "00:30"},
    {"role": "USER", "content": "Yes, I will visit Saturday.", "timestamp": "00:40"},
]

RAW_FACTS = {
    "budget": {"discussed": True, "value": "2 lakh", "evidence_turn": 4, "strength": "explicit"},
    "authority": {"discussed": False, "strength": "none"},
    "need": {"discussed": True, "value": "hair transplant", "evidence_turn": 4, "strength": "explicit"},
    "timeline": {"discussed": True, "value": "Saturday", "evidence_turn": 6, "strength": "explicit"},
    "agent": {"open_questions": [3, 5], "pitched_service": {"present": True, "turn": 3},
              "close_attempt": {"present": True, "turn": 5},
              "next_step_set": {"present": True, "turn": 5}, "greeting": "personalised"},
    "commitments": [{"text": "will visit Saturday", "by": "prospect", "turn": 6}],
    "prospect_buy_signals": [6],
}


def _seed(db, call_id="call_eval_1", *, raw=None, stage=EXTRACT_STAGE, finish_reason="stop"):
    org = Organization(id=str(uuid.uuid4()), name="Clinic", slug=f"clinic-{uuid.uuid4().hex[:8]}")
    db.add(org)
    db.flush()
    db.add(AudioCall(call_id=call_id, org_id=org.id, audio_file_url="local://x",
                     transcript={"language": "te-IN", "turns": TURNS}))
    db.add(LeadAnalysis(id=str(uuid.uuid4()), call_id=call_id, org_id=org.id, status="completed",
                        sentiment_arc=[{"turn": 2, "score": 0.4}, {"turn": 4, "score": 0.6}]))
    db.add(LlmGeneration(
        org_id=org.id, call_id=call_id, stage=stage, provider="gemini", model="flash-lite",
        prompt_name="extract", prompt_version="v1", prompt_sha256="a" * 64,
        temperature=0.0, max_output_tokens=32768, finish_reason=finish_reason,
        raw_response=json.dumps(raw if raw is not None else RAW_FACTS)))
    db.commit()
    return org


def test_from_ledger_rescores_the_stored_extraction_without_a_model_call(db_session, monkeypatch):
    monkeypatch.setattr("app.ai.gateway.get_provider",
                        lambda *a, **k: pytest.fail("--from-ledger must not call a model"))
    _seed(db_session)

    scores = gold_set_eval._ledger_scores("call_eval_1")

    # Straight off the rubric constants: personalised greeting (15) + an open
    # question inside the first 4 turns (5); 2 questions x 4 + 3 axes x 2.
    assert scores == {"opening": 20, "discovery": 14, "pitch": 20,
                      "objection_handling": 12, "closing": 20, "punctuality": 10}


def test_from_ledger_is_deterministic(db_session):
    _seed(db_session)
    assert gold_set_eval._ledger_scores("call_eval_1") == gold_set_eval._ledger_scores("call_eval_1")


def test_from_ledger_skips_a_call_with_no_usable_extraction(db_session):
    _seed(db_session, "call_no_extract", stage="score")
    _seed(db_session, "call_truncated", finish_reason="length")

    assert gold_set_eval._ledger_scores("call_no_extract") is None
    assert gold_set_eval._ledger_scores("call_truncated") is None
    assert gold_set_eval._ledger_scores("call_missing") is None


def test_from_ledger_drops_turn_citations_outside_the_transcript(db_session):
    """A stored extraction that cites turn 99 of a 6-turn call must not carry
    that turn into the score's evidence — `validate_facts` runs on the way
    back out of the ledger exactly as it does on the way in."""
    raw = {**RAW_FACTS, "budget": {"discussed": True, "value": "2 lakh",
                                   "evidence_turn": 99, "strength": "explicit"}}
    _seed(db_session, "call_bad_turn", raw=raw)

    from app.ai import rubric
    from app.ai.extract import parse_facts

    facts = parse_facts(raw, len(TURNS))
    assert facts.budget.evidence_turn is None
    # ...so budget cannot claim the "confirmed by the prospect" bonus.
    shape = rubric.call_shape(TURNS)
    assert rubric.score_axis(facts, "budget", shape).score == rubric.BANT_STRENGTH_POINTS["explicit"]
    assert gold_set_eval._ledger_scores("call_bad_turn") is not None
