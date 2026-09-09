"""Stage B — the rubric is arithmetic. These tests pin every band boundary
with hand-built fact sheets so a constant change is a visible test change."""

import pytest

from app.ai import rubric
from app.ai.extract import (
    AddressedObjection, AgentBehaviours, AxisFact, CallFacts, Commitment, Objection, TurnFlag,
)


def _shape(n=10, agent_first=True, seconds=None, sentiment=None):
    roles = [("AGENT" if (i % 2 == 0) == agent_first else "USER") for i in range(n)]
    return rubric.CallShape(roles=roles, seconds=seconds or [], prospect_sentiment_mean=sentiment)


def _axis(strength="explicit", turn=2, value="2 lakh"):
    return AxisFact(discussed=strength != "none", value=value, evidence_turn=turn, strength=strength)


# ---------------------------------------------------------------------------
# BANT axes
# ---------------------------------------------------------------------------

def test_axis_not_discussed_is_zero():
    d = rubric.score_axis(CallFacts(), "budget", _shape())
    assert d.score == 0 and d.note == "not discussed" and d.evidence_turns == []


def test_axis_weak_hint_is_the_8_anchor():
    facts = CallFacts(budget=_axis("weak", turn=2))
    assert rubric.score_axis(facts, "budget", _shape()).score == rubric.BANT_STRENGTH_POINTS["weak"] == 8


def test_axis_explicit_from_agent_turn_is_stated_16():
    # turn 1 is an AGENT turn in _shape(): the agent said it, the prospect didn't confirm
    facts = CallFacts(budget=_axis("explicit", turn=1))
    d = rubric.score_axis(facts, "budget", _shape())
    assert d.score == 16 and d.note.startswith("stated")


def test_axis_explicit_from_prospect_turn_is_confirmed_25():
    facts = CallFacts(budget=_axis("explicit", turn=2))  # turn 2 = USER
    d = rubric.score_axis(facts, "budget", _shape())
    assert d.score == rubric.BANT_MAX == 25 and d.note.startswith("confirmed by prospect")
    assert d.evidence_turns == [2]


def test_timeline_explicit_plus_prospect_commitment_is_booked_25():
    facts = CallFacts(timeline=_axis("explicit", turn=1, value="Saturday"),
                      commitments=[Commitment(text="will come Saturday", by="prospect", turn=4)])
    d = rubric.score_axis(facts, "timeline", _shape())
    assert d.score == 25 and d.note.startswith("booked")


def test_timeline_explicit_with_only_agent_commitment_is_not_booked():
    facts = CallFacts(timeline=_axis("explicit", turn=1, value="next week"),
                      commitments=[Commitment(text="I will call back", by="agent", turn=3)])
    assert rubric.score_axis(facts, "timeline", _shape()).score == 16


def test_axis_out_of_range_evidence_turn_is_treated_as_unconfirmed():
    facts = CallFacts(budget=_axis("explicit", turn=99))
    assert rubric.score_axis(facts, "budget", _shape(n=4)).score == 16


# ---------------------------------------------------------------------------
# Telecaller dimensions — min, max, each band
# ---------------------------------------------------------------------------

def test_opening_bands():
    assert rubric.score_opening(CallFacts(), _shape()).score == 0
    generic = CallFacts(agent=AgentBehaviours(greeting="generic"))
    assert rubric.score_opening(generic, _shape()).score == 10
    personal = CallFacts(agent=AgentBehaviours(greeting="personalised"))
    assert rubric.score_opening(personal, _shape()).score == 15
    engaged = CallFacts(agent=AgentBehaviours(greeting="personalised", open_questions=[3]))
    d = rubric.score_opening(engaged, _shape())
    assert d.score == 20 and d.evidence_turns == [1, 3]
    late_question = CallFacts(agent=AgentBehaviours(greeting="personalised", open_questions=[9]))
    assert rubric.score_opening(late_question, _shape()).score == 15


def test_discovery_bands():
    assert rubric.score_discovery(CallFacts()).score == 0
    one_q = CallFacts(agent=AgentBehaviours(open_questions=[3]))
    assert rubric.score_discovery(one_q).score == 4
    three_q = CallFacts(agent=AgentBehaviours(open_questions=[3, 5, 7]))
    assert rubric.score_discovery(three_q).score == 12
    five_q = CallFacts(agent=AgentBehaviours(open_questions=[1, 3, 5, 7, 9]))
    assert rubric.score_discovery(five_q).score == 12, "questions cap at 3"
    full = CallFacts(agent=AgentBehaviours(open_questions=[3, 5, 7]),
                     budget=_axis(), authority=_axis(), need=_axis(), timeline=_axis())
    assert rubric.score_discovery(full).score == 20
    axes_only = CallFacts(budget=_axis(), need=_axis("weak"))
    assert rubric.score_discovery(axes_only).score == 4


def test_pitch_bands():
    assert rubric.score_pitch(CallFacts()).score == 0
    pitched = CallFacts(agent=AgentBehaviours(pitched_service=TurnFlag(present=True, turn=4)))
    assert rubric.score_pitch(pitched).score == 10
    aligned = CallFacts(agent=AgentBehaviours(pitched_service=TurnFlag(present=True, turn=4)), need=_axis())
    assert rubric.score_pitch(aligned).score == 15
    textbook = CallFacts(agent=AgentBehaviours(pitched_service=TurnFlag(present=True, turn=4),
                                               next_step_set=TurnFlag(present=True, turn=8)),
                         need=_axis(), budget=_axis())
    d = rubric.score_pitch(textbook)
    assert d.score == 20 and d.evidence_turns == [4]


def test_pitch_not_needed_rule_for_inbound_caller():
    inbound = CallFacts(need=_axis("explicit"),
                        agent=AgentBehaviours(next_step_set=TurnFlag(present=True, turn=6)))
    d = rubric.score_pitch(inbound)
    assert d.score == rubric.PITCH_NOT_NEEDED_POINTS == 12 and "no pitch needed" in d.note
    # a weak need + no close is just a missing pitch
    assert rubric.score_pitch(CallFacts(need=_axis("weak"))).score == 0


def test_objection_handling_bands():
    assert rubric.score_objection_handling(CallFacts()).score == 12
    ignored = CallFacts(objections=[Objection(text="too costly", turn=5, category="price")])
    assert rubric.score_objection_handling(ignored).score == 0
    open_ = CallFacts(objections=[Objection(text="too costly", turn=5, category="price")],
                      agent=AgentBehaviours(addressed_objections=[
                          AddressedObjection(objection="too costly", response_turn=6, resolved=False)]))
    assert rubric.score_objection_handling(open_).score == 10
    resolved = CallFacts(objections=[Objection(text="too costly", turn=5, category="price")],
                         agent=AgentBehaviours(addressed_objections=[
                             AddressedObjection(objection="too costly", response_turn=6, resolved=True)]))
    d = rubric.score_objection_handling(resolved)
    assert d.score == 20 and d.evidence_turns == [6]
    mixed = CallFacts(objections=[Objection(text="a", turn=5, category="price"),
                                  Objection(text="b", turn=7, category="trust")],
                      agent=AgentBehaviours(addressed_objections=[
                          AddressedObjection(objection="a", response_turn=6, resolved=True)]))
    assert rubric.score_objection_handling(mixed).score == 10  # (20 + 0) / 2


def test_closing_bands():
    assert rubric.score_closing(CallFacts()).score == 0
    asked = CallFacts(agent=AgentBehaviours(close_attempt=TurnFlag(present=True, turn=8)))
    assert rubric.score_closing(asked).score == 10
    next_only = CallFacts(agent=AgentBehaviours(next_step_set=TurnFlag(present=True, turn=8)))
    assert rubric.score_closing(next_only).score == 10
    both = CallFacts(agent=AgentBehaviours(close_attempt=TurnFlag(present=True, turn=8),
                                           next_step_set=TurnFlag(present=True, turn=9)))
    assert rubric.score_closing(both).score == 15
    committed = CallFacts(agent=AgentBehaviours(close_attempt=TurnFlag(present=True, turn=8),
                                                next_step_set=TurnFlag(present=True, turn=9)),
                          commitments=[Commitment(text="will visit", by="prospect", turn=10)])
    d = rubric.score_closing(committed)
    assert d.score == 20 and d.evidence_turns == [8, 9]


def test_punctuality_bands():
    brisk = _shape(n=4, seconds=[0, 5, 10, 15])
    assert rubric.score_punctuality(CallFacts(), brisk).score == 10
    no_stamps = _shape(n=4)
    assert rubric.score_punctuality(CallFacts(), no_stamps).score == 10
    one_gap = _shape(n=4, seconds=[0, 5, 30, 35])
    d = rubric.score_punctuality(CallFacts(), one_gap)
    assert d.score == 8 and d.evidence_turns == [3]
    many_gaps = _shape(n=6, seconds=[0, 25, 50, 75, 100, 125])
    assert rubric.score_punctuality(CallFacts(), many_gaps).score == 4, "dead-air penalty caps at 6"
    dragged = _shape(n=4, seconds=[0, 5, 10, 1000])
    assert rubric.score_punctuality(CallFacts(), dragged).score == 4  # 10 - 2 (gap) - 4 (drag)
    dragged_but_closed = CallFacts(agent=AgentBehaviours(close_attempt=TurnFlag(present=True, turn=4)))
    assert rubric.score_punctuality(dragged_but_closed, dragged).score == 8


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bant,commit,signal,expected", [
    (0, False, False, "Cold"),
    (24, False, True, "Cold"),
    (25, False, True, "Warm"),
    (39, False, False, "Cold"),
    (40, False, False, "Warm"),
    (69, False, False, "Warm"),
    (70, False, False, "Hot"),
    (100, False, False, "Hot"),
    (10, True, False, "Warm"),
    (10, True, True, "Hot"),
])
def test_verdict_bands(bant, commit, signal, expected):
    assert rubric.derive_verdict(bant, prospect_commitment=commit, buy_signal=signal) == expected


def test_verdict_is_deterministic():
    results = {rubric.derive_verdict(72, prospect_commitment=True, buy_signal=True) for _ in range(50)}
    assert results == {"Hot"}


def test_hostile_prospect_caps_hot_at_warm():
    assert rubric.derive_verdict(90, prospect_commitment=True, buy_signal=True,
                                 prospect_sentiment_mean=-0.5) == "Warm"
    assert rubric.derive_verdict(90, prospect_commitment=True, buy_signal=True,
                                 prospect_sentiment_mean=-0.25) == "Warm"
    assert rubric.derive_verdict(90, prospect_commitment=True, buy_signal=True,
                                 prospect_sentiment_mean=-0.2) == "Hot"


def test_rubric_never_emits_junk():
    empty = rubric.score_call(CallFacts(), _shape())
    assert empty.verdict == "Cold" and empty.bant_total == 0
    assert empty.agent_total == rubric.OBJECTION_NONE_RAISED_POINTS  # only the smooth-call band


# ---------------------------------------------------------------------------
# The whole sheet
# ---------------------------------------------------------------------------

def _textbook_facts():
    return CallFacts(
        budget=_axis("explicit", turn=6, value="2 lakh"), authority=_axis("explicit", turn=8, value="self"),
        need=_axis("explicit", turn=4, value="hair transplant"), timeline=_axis("explicit", turn=10, value="Saturday"),
        agent=AgentBehaviours(open_questions=[3, 5, 7], greeting="personalised",
                              pitched_service=TurnFlag(present=True, turn=9),
                              close_attempt=TurnFlag(present=True, turn=11),
                              next_step_set=TurnFlag(present=True, turn=13),
                              addressed_objections=[AddressedObjection(objection="price", response_turn=9, resolved=True)]),
        objections=[Objection(text="price", turn=8, category="price")],
        commitments=[Commitment(text="will visit Saturday", by="prospect", turn=12)],
        prospect_buy_signals=[12],
    )


def test_textbook_call_maxes_every_dimension():
    r = rubric.score_call(_textbook_facts(), _shape(n=14, seconds=list(range(0, 140, 10))))
    assert r.bant_total == 100
    assert {k: v.score for k, v in r.agent.items()} == {
        "opening": 20, "discovery": 20, "pitch": 20, "objection_handling": 20, "closing": 20}
    assert r.punctuality.score == 10
    assert r.verdict == "Hot"
    assert r.rubric_version == rubric.RUBRIC_VERSION


def test_score_call_is_repeatable_on_identical_input():
    facts = _textbook_facts()
    shape = _shape(n=14)
    a, b = rubric.score_call(facts, shape), rubric.score_call(facts, shape)
    assert a == b


def test_scoring_payload_carries_every_legacy_field():
    from app.utils.lead_analyzer import _SCORING_SCHEMA
    facts = _textbook_facts()
    payload = rubric.scoring_payload(facts, rubric.score_call(facts, _shape(n=14)))
    missing = [f for f in _SCORING_SCHEMA["required"] if f not in payload]
    assert not missing, missing
    assert payload["budget_reason"].startswith("confirmed by prospect")
    assert payload["commitments_made"] == ["prospect: will visit Saturday"]
    assert payload["entity_budget"] == "2 lakh"


def test_script_compliance_orders_and_skips():
    rows = {r["step"]: r["status"] for r in rubric.script_compliance(CallFacts())}
    assert rows == {"opening": "skipped", "discovery": "skipped", "pitch": "skipped",
                    "objection_handling": "followed", "closing": "skipped"}
    early_pitch = CallFacts(agent=AgentBehaviours(greeting="generic", open_questions=[6],
                                                  pitched_service=TurnFlag(present=True, turn=2)))
    rows = {r["step"]: r["status"] for r in rubric.script_compliance(early_pitch)}
    assert rows["pitch"] == "too_early" and rows["discovery"] == "too_late"
    ignored = CallFacts(objections=[Objection(text="x", turn=3, category="price")])
    assert {r["step"]: r["status"] for r in rubric.script_compliance(ignored)}["objection_handling"] == "skipped"


def test_constants_table_lists_every_named_constant():
    table = dict(rubric.constants_table())
    assert table["HOT_BANT_MIN"] == 70 and table["BANT_STRENGTH_POINTS"] == {"none": 0, "weak": 8, "explicit": 16}
    for name in table:
        assert name.isupper()


# ---------------------------------------------------------------------------
# Exact boundaries — the off-by-one a band test can't see
# ---------------------------------------------------------------------------

def test_opening_engagement_window_is_inclusive():
    """OPENING_WINDOW_TURNS is `<=`, so a question ON turn 4 still counts."""
    at_the_edge = CallFacts(agent=AgentBehaviours(greeting="personalised",
                                                  open_questions=[rubric.OPENING_WINDOW_TURNS]))
    just_past = CallFacts(agent=AgentBehaviours(greeting="personalised",
                                                open_questions=[rubric.OPENING_WINDOW_TURNS + 1]))
    assert rubric.score_opening(at_the_edge, _shape()).score == 20
    assert rubric.score_opening(just_past, _shape()).score == 15


def test_dead_air_threshold_is_inclusive():
    """A silence of exactly PUNCTUALITY_DEAD_AIR_SECONDS is dead air; one
    second less is not."""
    gap = rubric.PUNCTUALITY_DEAD_AIR_SECONDS
    assert rubric.score_punctuality(CallFacts(), _shape(n=2, seconds=[0, gap - 1])).score == 10
    assert rubric.score_punctuality(CallFacts(), _shape(n=2, seconds=[0, gap])).score == \
        10 - rubric.PUNCTUALITY_DEAD_AIR_PENALTY


def test_drag_penalty_starts_strictly_past_the_limit():
    """`duration > PUNCTUALITY_DRAG_SECONDS`: a call of exactly 15:00 has not
    dragged. Both cases also carry one dead-air gap, so the drag penalty is
    the only difference between them."""
    limit = rubric.PUNCTUALITY_DRAG_SECONDS
    one_gap = 10 - rubric.PUNCTUALITY_DEAD_AIR_PENALTY
    assert rubric.score_punctuality(CallFacts(), _shape(n=2, seconds=[0, limit])).score == one_gap
    assert rubric.score_punctuality(CallFacts(), _shape(n=2, seconds=[0, limit + 1])).score == \
        one_gap - rubric.PUNCTUALITY_DRAG_PENALTY
