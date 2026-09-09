"""scripts/sweep_zero_analyses.py — retiring the zero-score failure rows the
old semantics left behind (Phase 4, audit finding 9).

The sweep is destructive (it discards blobs), so what it must NOT touch is
tested at least as hard as what it must.
"""

import uuid

import pytest

from app.models import LeadAnalysis
from scripts.sweep_zero_analyses import DEFAULT_REASON, classify, sweep

ZERO_BREAKDOWN = {axis: {"score": 0, "reason": "no transcript"}
                  for axis in ("budget", "authority", "need", "timeline")}
ZERO_DEBRIEF = {"total_score": 0, "opening_score": 0, "discovery_score": 0, "pitch_score": 0,
                "objection_handling_score": 0, "closing_score": 0, "punctuality_score": 0,
                "strengths": [], "improvements": []}
REAL_DEBRIEF = {**ZERO_DEBRIEF, "total_score": 44, "discovery_score": 12}


def _analysis(db_session, call_id, **fields):
    record = LeadAnalysis(id=str(uuid.uuid4()), call_id=call_id, org_id="org-1", **fields)
    db_session.add(record)
    db_session.commit()
    return record


@pytest.fixture()
def rows(db_session):
    """One of each row the sweep has to tell apart."""
    return {
        # The target: a failure stored as a fully-shaped zero-score analysis.
        "old_failure": _analysis(db_session, "call_old_failure", status="failed",
                                 error="Sarvam 402: no credits", bant_score=0,
                                 bant_breakdown=ZERO_BREAKDOWN, agent_debrief=ZERO_DEBRIEF,
                                 lead_verdict="Junk", sentiment_arc=[]),
        # Same, but the failure was recorded with status left at completed.
        "completed_with_error": _analysis(db_session, "call_completed_with_error", status="completed",
                                          error="analyzer returned None", bant_score=0,
                                          bant_breakdown=ZERO_BREAKDOWN, agent_debrief=ZERO_DEBRIEF),
        # An honest all-zero result: nothing went wrong, the lead never spoke.
        "never_spoke": _analysis(db_session, "call_never_spoke", status="completed",
                                 bant_score=0, bant_breakdown=ZERO_BREAKDOWN,
                                 agent_debrief=ZERO_DEBRIEF, lead_verdict="Junk",
                                 lead_verdict_reason="The lead never spoke on this call."),
        # A real, scored call.
        "scored": _analysis(db_session, "call_scored", status="completed", bant_score=61,
                            bant_breakdown={"budget": {"score": 70}}, agent_debrief=REAL_DEBRIEF,
                            lead_verdict="Warm"),
        # A failure that somehow kept real numbers — reported, never overwritten.
        "failed_but_scored": _analysis(db_session, "call_failed_but_scored", status="failed",
                                       error="partial", bant_score=55, agent_debrief=REAL_DEBRIEF),
        # Already at the new semantics.
        "new_failure": _analysis(db_session, "call_new_failure", status="failed",
                                 error="provider timeout"),
    }


def test_classify_separates_failures_from_honest_zeroes(rows):
    assert classify(rows["old_failure"]) == "sweep"
    assert classify(rows["completed_with_error"]) == "sweep"
    assert classify(rows["never_spoke"]) == "kept_no_failure"
    assert classify(rows["scored"]) == "kept_no_failure"
    assert classify(rows["failed_but_scored"]) == "kept_scored"
    assert classify(rows["new_failure"]) == "skip"


def test_dry_run_is_the_default_and_writes_nothing(db_session, rows):
    stats = sweep(db_session)
    assert (stats.swept, stats.kept_scored) == (2, 1)

    db_session.expire_all()
    untouched = db_session.query(LeadAnalysis).filter(
        LeadAnalysis.call_id == "call_old_failure").one()
    assert untouched.status == "failed"
    assert untouched.agent_debrief == ZERO_DEBRIEF     # still there — nothing was written


def test_apply_clears_the_scores_and_keeps_the_error(db_session, rows):
    stats = sweep(db_session, apply=True)
    assert stats.swept == 2

    swept = db_session.query(LeadAnalysis).filter(LeadAnalysis.call_id == "call_old_failure").one()
    assert swept.status == "failed"
    assert swept.error == "Sarvam 402: no credits"      # the real reason survives
    assert swept.agent_debrief is None and swept.bant_breakdown is None
    assert swept.bant_score is None and swept.lead_verdict is None
    assert swept.agent_total is None and swept.bant_total is None

    promoted = db_session.query(LeadAnalysis).filter(
        LeadAnalysis.call_id == "call_completed_with_error").one()
    assert promoted.status == "failed"


def test_apply_leaves_honest_and_scored_rows_alone(db_session, rows):
    sweep(db_session, apply=True)

    never_spoke = db_session.query(LeadAnalysis).filter(
        LeadAnalysis.call_id == "call_never_spoke").one()
    assert never_spoke.status == "completed"
    assert never_spoke.agent_debrief == ZERO_DEBRIEF

    scored = db_session.query(LeadAnalysis).filter(LeadAnalysis.call_id == "call_scored").one()
    assert scored.bant_score == 61

    failed_but_scored = db_session.query(LeadAnalysis).filter(
        LeadAnalysis.call_id == "call_failed_but_scored").one()
    assert failed_but_scored.agent_debrief == REAL_DEBRIEF


def test_a_second_run_is_a_no_op(db_session, rows):
    sweep(db_session, apply=True)
    assert sweep(db_session, apply=True).swept == 0


def test_a_failure_with_no_message_gets_a_stamped_reason(db_session):
    _analysis(db_session, "call_silent_failure", status="failed", bant_score=0,
              bant_breakdown=ZERO_BREAKDOWN, agent_debrief=ZERO_DEBRIEF)
    sweep(db_session, apply=True)
    record = db_session.query(LeadAnalysis).filter(
        LeadAnalysis.call_id == "call_silent_failure").one()
    assert record.error == DEFAULT_REASON


def test_it_pages_through_rows_smaller_than_one_batch(db_session):
    for i in range(7):
        _analysis(db_session, f"call_batch_{i}", status="failed", error="boom",
                  bant_score=0, bant_breakdown=ZERO_BREAKDOWN, agent_debrief=ZERO_DEBRIEF)
    assert sweep(db_session, apply=True, batch_size=2).swept == 7
