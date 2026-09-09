"""Stage B — the rubric. Facts in, scores out, no model.

Every number the Score tab shows is arithmetic over the booleans, counts and
turn numbers in a `CallFacts` sheet (app.ai.extract), plus two things the
transcript itself provides — who spoke each turn and when. The constants
below ARE the rubric: they are named after the anchor text they came from in
app/ai/prompts/scoring.md (0/8/16/25 for BANT, 0/5/10/15/20 for the five
telecaller dimensions), so the new scale lands where the old one aimed while
being reproducible. Change a constant, bump RUBRIC_VERSION, and the stored
`rubric_version` on each analysis says which rules produced it.

Rendered into docs/SCORING_SPEC.md by scripts/gen_scoring_spec.py.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional, Sequence

from app.ai.extract import BANT_AXES, CallFacts
from app.utils.lead_intelligence import mmss_to_seconds

RUBRIC_VERSION = "1"

Verdict = Literal["Hot", "Warm", "Cold", "Junk"]
AGENT_DIMS: tuple[str, ...] = ("opening", "discovery", "pitch", "objection_handling", "closing")

# ---------------------------------------------------------------------------
# BANT — each axis 0..25 (scoring.md: 0 not discussed · 8 vague hint ·
# 16 stated but not confirmed · 25 explicitly confirmed by the prospect)
# ---------------------------------------------------------------------------
BANT_MAX = 25
BANT_STRENGTH_POINTS: Dict[str, int] = {"none": 0, "weak": 8, "explicit": 16}
# "explicitly confirmed BY THE PROSPECT": the explicit statement's evidence
# turn is one the prospect spoke, not the agent restating it. 16 + 9 = 25.
BANT_PROSPECT_CONFIRMED_BONUS = 9
# scoring.md: "a booked appointment or visit = 25" — an explicit timeline
# plus a commitment made by the prospect is the booked case.
TIMELINE_BOOKED_POINTS = 25

# ---------------------------------------------------------------------------
# Telecaller dimensions — each 0..20 (scoring.md: 0 did not happen · 5 weak ·
# 10 adequate · 15 good · 20 textbook)
# ---------------------------------------------------------------------------
AGENT_DIM_MAX = 20

# opening: greets / names self and company / states purpose / checks the
# prospect can talk. Greeting quality is the model's one judgement; the
# "checked they can talk" half is an open question within the first turns.
OPENING_GREETING_POINTS: Dict[str, int] = {"none": 0, "generic": 10, "personalised": 15}
OPENING_ENGAGED_BONUS = 5
OPENING_WINDOW_TURNS = 4

# discovery: how much the agent asked, and how much of BANT that surfaced.
DISCOVERY_POINTS_PER_QUESTION = 4
DISCOVERY_QUESTIONS_CAP = 3          # 3+ open questions = the full 12
DISCOVERY_POINTS_PER_AXIS = 2        # x4 axes discussed = 8

# pitch: present = adequate; framed on the STATED need = good; with a price
# or a concrete next step = textbook. scoring.md's not-applicable rule: an
# inbound caller who stated an explicit need and was taken straight to a
# close/next step needed no pitch — score the smooth handling (10-14 band).
PITCH_PRESENT_POINTS = 10
PITCH_NEED_ALIGNED_BONUS = 5
PITCH_SPECIFICS_BONUS = 5
PITCH_NOT_NEEDED_POINTS = 12

# objection_handling: per raised objection — answered and confirmed resolved
# = 20, answered but left open = 10, ignored = 0; averaged. No objection
# raised at all = scoring.md's "kept the call smooth" band (10-14).
OBJECTION_RESOLVED_POINTS = 20
OBJECTION_ADDRESSED_POINTS = 10
OBJECTION_NONE_RAISED_POINTS = 12

# closing: asked for a commitment OR set a next step = adequate; did both =
# good; the prospect actually committed = textbook. Nothing = 0 ("merely
# saying goodbye scores at most 5" — a goodbye is not a fact we extract).
CLOSING_ASKED_POINTS = 10
CLOSING_BOTH_BONUS = 5
CLOSING_PROSPECT_COMMITTED_BONUS = 5

# ---------------------------------------------------------------------------
# Punctuality 0..10 — pacing from the transcript's own @MM:SS stamps
# (scoring.md: 10 brisk, no dead air · 5 some drift · 0 long gaps / dragged)
# ---------------------------------------------------------------------------
PUNCTUALITY_MAX = 10
PUNCTUALITY_DEAD_AIR_SECONDS = 20        # a silence at least this long between turns
PUNCTUALITY_DEAD_AIR_PENALTY = 2         # per dead-air gap ...
PUNCTUALITY_DEAD_AIR_PENALTY_CAP = 6     # ... up to this much
PUNCTUALITY_DRAG_SECONDS = 900           # a call past 15 minutes ...
PUNCTUALITY_DRAG_PENALTY = 4             # ... that never reached a close or next step

# ---------------------------------------------------------------------------
# Verdict — derived, never sampled (scoring.md: Hot = buy intent AND a
# concrete commitment, BANT usually >= 70 · Warm 40-69 · Cold below 40).
# Junk is decided upstream by lead_analyzer._empty_result (no transcript /
# the prospect never spoke); the rubric never emits it.
# ---------------------------------------------------------------------------
HOT_BANT_MIN = 70
WARM_BANT_MIN = 40
# lead_intelligence.intent_bucket already treats a buy signal above its 25
# floor as actionable; the verdict agrees so the inbox chip and the Score
# tab never contradict each other.
WARM_WITH_BUY_SIGNAL_MIN = 25
# A hostile prospect (mean per-turn sentiment at or below this, on the -1..1
# stored scale) cannot be Hot whatever the numbers say; Hot degrades to Warm.
HOT_MIN_PROSPECT_SENTIMENT = -0.25


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CallShape:
    """What the transcript itself tells the rubric: turn count, who spoke each
    turn (index 0 = Turn 1, values "AGENT"/"USER") and when (seconds from the
    @MM:SS stamp, None when a turn has no stamp)."""
    roles: Sequence[str]
    seconds: Sequence[Optional[int]] = ()
    prospect_sentiment_mean: Optional[float] = None

    @property
    def n_turns(self) -> int:
        return len(self.roles)

    def role(self, turn: Optional[int]) -> Optional[str]:
        if turn is None or not 1 <= turn <= self.n_turns:
            return None
        return (self.roles[turn - 1] or "").upper()

    def first_agent_turn(self) -> Optional[int]:
        return next((i + 1 for i, r in enumerate(self.roles) if (r or "").upper() == "AGENT"), None)

    def duration_seconds(self) -> Optional[int]:
        known = [s for s in self.seconds if isinstance(s, int)]
        return max(known) if known else None

    def dead_air_gaps(self, threshold: int = PUNCTUALITY_DEAD_AIR_SECONDS) -> List[int]:
        """Turn numbers that START after a silence of at least `threshold` s."""
        gaps: List[int] = []
        prev: Optional[int] = None
        for i, s in enumerate(self.seconds):
            if isinstance(s, int):
                if prev is not None and s - prev >= threshold:
                    gaps.append(i + 1)
                prev = s
        return gaps


def call_shape(turns: Sequence[Dict[str, Any]], *, prospect_sentiment_mean: Optional[float] = None) -> CallShape:
    """Build a CallShape from transcript turns ({role, content, timestamp})."""
    return CallShape(
        roles=[(t.get("role") or "USER").upper() for t in turns],
        seconds=[mmss_to_seconds(t.get("timestamp")) for t in turns],
        prospect_sentiment_mean=prospect_sentiment_mean,
    )


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------

@dataclass
class DimensionScore:
    score: int
    note: str
    evidence_turns: List[int] = field(default_factory=list)


@dataclass
class RubricResult:
    bant: Dict[str, DimensionScore]
    agent: Dict[str, DimensionScore]
    punctuality: DimensionScore
    verdict: Verdict
    verdict_reason: str
    rubric_version: str = RUBRIC_VERSION

    @property
    def bant_total(self) -> int:
        return sum(d.score for d in self.bant.values())

    @property
    def agent_total(self) -> int:
        return sum(d.score for d in self.agent.values())


def _clamp(value: int, hi: int) -> int:
    return max(0, min(hi, int(value)))


# ---------------------------------------------------------------------------
# BANT
# ---------------------------------------------------------------------------

def score_axis(facts: CallFacts, axis: str, shape: CallShape) -> DimensionScore:
    a = facts.axis(axis)
    if not a.discussed or a.strength == "none":
        return DimensionScore(0, "not discussed")
    points = BANT_STRENGTH_POINTS[a.strength]
    quoted = f"{a.value.strip()}" if a.value and a.value.strip() else "no value stated"
    where = f" (turn {a.evidence_turn})" if a.evidence_turn else ""
    if a.strength == "explicit":
        if axis == "timeline" and facts.prospect_commitments():
            return DimensionScore(TIMELINE_BOOKED_POINTS, f"booked — {quoted}{where}",
                                  [t for t in [a.evidence_turn] if t])
        if shape.role(a.evidence_turn) == "USER":
            points += BANT_PROSPECT_CONFIRMED_BONUS
            return DimensionScore(_clamp(points, BANT_MAX), f"confirmed by prospect — {quoted}{where}",
                                  [a.evidence_turn] if a.evidence_turn else [])
        return DimensionScore(_clamp(points, BANT_MAX), f"stated — {quoted}{where}",
                              [t for t in [a.evidence_turn] if t])
    return DimensionScore(_clamp(points, BANT_MAX), f"hinted — {quoted}{where}",
                          [t for t in [a.evidence_turn] if t])


# ---------------------------------------------------------------------------
# Telecaller dimensions
# ---------------------------------------------------------------------------

def score_opening(facts: CallFacts, shape: CallShape) -> DimensionScore:
    g = facts.agent.greeting
    points = OPENING_GREETING_POINTS[g]
    if g == "none":
        return DimensionScore(0, "no greeting or introduction")
    early_question = next((q for q in facts.agent.open_questions if q <= OPENING_WINDOW_TURNS), None)
    note = f"{g} greeting"
    evidence = [t for t in [shape.first_agent_turn()] if t]
    if early_question:
        points += OPENING_ENGAGED_BONUS
        note += f"; checked in with an open question by turn {early_question}"
        evidence.append(early_question)
    return DimensionScore(_clamp(points, AGENT_DIM_MAX), note, evidence[:2])


def score_discovery(facts: CallFacts) -> DimensionScore:
    questions = facts.agent.open_questions
    axes = [axis for axis in BANT_AXES if facts.axis(axis).discussed]
    points = (min(len(questions), DISCOVERY_QUESTIONS_CAP) * DISCOVERY_POINTS_PER_QUESTION
              + len(axes) * DISCOVERY_POINTS_PER_AXIS)
    if points == 0:
        return DimensionScore(0, "no discovery questions; no BANT axis surfaced")
    note = f"{len(questions)} open question(s); surfaced {', '.join(axes) if axes else 'no BANT axis'}"
    return DimensionScore(_clamp(points, AGENT_DIM_MAX), note, questions[:2])


def score_pitch(facts: CallFacts) -> DimensionScore:
    p = facts.agent.pitched_service
    if not p.present:
        reached_close = facts.agent.close_attempt.present or facts.agent.next_step_set.present
        if facts.need.strength == "explicit" and reached_close:
            return DimensionScore(PITCH_NOT_NEEDED_POINTS,
                                  "no pitch needed — prospect stated the need and was taken to a next step")
        return DimensionScore(0, "the offering was never pitched")
    points = PITCH_PRESENT_POINTS
    parts = ["pitched the offering"]
    if facts.need.discussed:
        points += PITCH_NEED_ALIGNED_BONUS
        parts.append("against the stated need")
    if facts.budget.discussed or facts.agent.next_step_set.present:
        points += PITCH_SPECIFICS_BONUS
        parts.append("with a price or concrete next step")
    return DimensionScore(_clamp(points, AGENT_DIM_MAX), " ".join(parts), [t for t in [p.turn] if t])


def score_objection_handling(facts: CallFacts) -> DimensionScore:
    raised = len(facts.objections)
    addressed = facts.agent.addressed_objections
    n = max(raised, len(addressed))
    if n == 0:
        return DimensionScore(OBJECTION_NONE_RAISED_POINTS, "no objection raised; call kept smooth")
    points = sum(OBJECTION_RESOLVED_POINTS if a.resolved else OBJECTION_ADDRESSED_POINTS for a in addressed)
    resolved = sum(1 for a in addressed if a.resolved)
    ignored = max(0, raised - len(addressed))
    note = f"{n} objection(s): {resolved} resolved, {len(addressed) - resolved} answered but open, {ignored} ignored"
    evidence = [a.response_turn for a in addressed if a.response_turn][:2]
    return DimensionScore(_clamp(round(points / n), AGENT_DIM_MAX), note, evidence)


def score_closing(facts: CallFacts) -> DimensionScore:
    asked = facts.agent.close_attempt.present
    next_step = facts.agent.next_step_set.present
    committed = bool(facts.prospect_commitments())
    if not asked and not next_step:
        return DimensionScore(0, "no commitment asked for and no next step set")
    points = CLOSING_ASKED_POINTS
    parts = ["asked for a commitment"] if asked else ["set a next step"]
    if asked and next_step:
        points += CLOSING_BOTH_BONUS
        parts.append("and confirmed the next step")
    if committed:
        points += CLOSING_PROSPECT_COMMITTED_BONUS
        parts.append("— prospect committed")
    evidence = [t for t in (facts.agent.close_attempt.turn, facts.agent.next_step_set.turn) if t][:2]
    return DimensionScore(_clamp(points, AGENT_DIM_MAX), " ".join(parts), evidence)


def score_punctuality(facts: CallFacts, shape: CallShape) -> DimensionScore:
    points = PUNCTUALITY_MAX
    notes: List[str] = []
    gaps = shape.dead_air_gaps()
    if gaps:
        penalty = min(len(gaps) * PUNCTUALITY_DEAD_AIR_PENALTY, PUNCTUALITY_DEAD_AIR_PENALTY_CAP)
        points -= penalty
        notes.append(f"{len(gaps)} dead-air gap(s) of {PUNCTUALITY_DEAD_AIR_SECONDS}s+")
    duration = shape.duration_seconds()
    progressed = facts.agent.close_attempt.present or facts.agent.next_step_set.present
    if duration is not None and duration > PUNCTUALITY_DRAG_SECONDS and not progressed:
        points -= PUNCTUALITY_DRAG_PENALTY
        notes.append(f"ran {duration // 60} min without reaching a close or next step")
    if not notes:
        notes.append("brisk pacing, no dead air" if shape.duration_seconds() is not None
                     else "no timestamps to judge pacing; no drag detected")
    return DimensionScore(_clamp(points, PUNCTUALITY_MAX), "; ".join(notes), gaps[:2])


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------

def derive_verdict(bant_total: int, *, prospect_commitment: bool, buy_signal: bool,
                   prospect_sentiment_mean: Optional[float] = None) -> Verdict:
    """Deterministic: the same four inputs always give the same verdict."""
    hot = bant_total >= HOT_BANT_MIN or (prospect_commitment and buy_signal)
    if hot and (prospect_sentiment_mean is None or prospect_sentiment_mean > HOT_MIN_PROSPECT_SENTIMENT):
        return "Hot"
    if hot or bant_total >= WARM_BANT_MIN or prospect_commitment \
            or (buy_signal and bant_total >= WARM_WITH_BUY_SIGNAL_MIN):
        return "Warm"
    return "Cold"


def _verdict_reason(verdict: Verdict, bant_total: int, facts: CallFacts, shape: CallShape) -> str:
    commitments = facts.prospect_commitments()
    parts = [f"BANT {bant_total}/100"]
    if commitments:
        c = commitments[0]
        parts.append(f"prospect committed: {c.text.strip()}" + (f" (turn {c.turn})" if c.turn else ""))
    else:
        parts.append("no prospect commitment")
    if facts.prospect_buy_signals:
        parts.append(f"buy signal on turn {facts.prospect_buy_signals[0]}")
    if verdict == "Warm" and bant_total >= HOT_BANT_MIN and shape.prospect_sentiment_mean is not None:
        parts.append("prospect tone hostile, so not Hot")
    return f"{verdict}: " + "; ".join(parts) + "."


# ---------------------------------------------------------------------------
# The whole rubric
# ---------------------------------------------------------------------------

def score_call(facts: CallFacts, shape: CallShape) -> RubricResult:
    bant = {axis: score_axis(facts, axis, shape) for axis in BANT_AXES}
    agent = {
        "opening": score_opening(facts, shape),
        "discovery": score_discovery(facts),
        "pitch": score_pitch(facts),
        "objection_handling": score_objection_handling(facts),
        "closing": score_closing(facts),
    }
    bant_total = sum(d.score for d in bant.values())
    verdict = derive_verdict(
        bant_total,
        prospect_commitment=bool(facts.prospect_commitments()),
        buy_signal=bool(facts.prospect_buy_signals),
        prospect_sentiment_mean=shape.prospect_sentiment_mean,
    )
    return RubricResult(
        bant=bant, agent=agent, punctuality=score_punctuality(facts, shape),
        verdict=verdict, verdict_reason=_verdict_reason(verdict, bant_total, facts, shape),
    )


# ---------------------------------------------------------------------------
# Script compliance, strengths, improvements — derived, for the same card
# ---------------------------------------------------------------------------

def script_compliance(facts: CallFacts) -> List[Dict[str, str]]:
    ag = facts.agent
    first_question = min(ag.open_questions) if ag.open_questions else None
    pitch_turn = ag.pitched_service.turn if ag.pitched_service.present else None
    rows: List[Dict[str, str]] = []
    rows.append({"step": "opening", "status": "followed" if ag.greeting != "none" else "skipped",
                 "note": "" if ag.greeting != "none" else "no greeting"})
    if first_question is None:
        rows.append({"step": "discovery", "status": "skipped", "note": "no open question asked"})
    elif pitch_turn is not None and first_question > pitch_turn:
        rows.append({"step": "discovery", "status": "too_late", "note": "first question came after the pitch"})
    else:
        rows.append({"step": "discovery", "status": "followed", "note": ""})
    if not ag.pitched_service.present:
        rows.append({"step": "pitch", "status": "skipped", "note": "offering not pitched"})
    elif first_question is not None and pitch_turn is not None and pitch_turn < first_question:
        rows.append({"step": "pitch", "status": "too_early", "note": "pitched before any discovery"})
    else:
        rows.append({"step": "pitch", "status": "followed", "note": ""})
    if facts.objections and not ag.addressed_objections:
        rows.append({"step": "objection_handling", "status": "skipped", "note": "objection raised and ignored"})
    else:
        rows.append({"step": "objection_handling", "status": "followed", "note": ""})
    closed = ag.close_attempt.present or ag.next_step_set.present
    rows.append({"step": "closing", "status": "followed" if closed else "skipped",
                 "note": "" if closed else "no commitment asked, no next step"})
    return rows


STRENGTH_MIN = 15      # a dimension at "good" or better is a strength
IMPROVEMENT_MAX = 5    # a dimension at "weak" or worse is an improvement


def strengths_and_improvements(result: RubricResult) -> tuple[List[str], List[str]]:
    strengths = [f"{dim.replace('_', ' ').capitalize()}: {d.note}"
                 for dim, d in result.agent.items() if d.score >= STRENGTH_MIN]
    improvements = [f"{dim.replace('_', ' ').capitalize()}: {d.note}"
                    for dim, d in result.agent.items() if d.score <= IMPROVEMENT_MAX]
    return strengths, improvements


# ---------------------------------------------------------------------------
# Rendering into the legacy scoring payload (what lead_analyzer._assemble eats)
# ---------------------------------------------------------------------------

def scoring_payload(facts: CallFacts, result: RubricResult) -> Dict[str, Any]:
    """The same field set the direct-scoring prompt used to return, built
    from facts + rubric so `LeadAnalyzer._assemble` produces the identical
    output contract for both modes."""
    n = facts.narrative
    strengths, improvements = strengths_and_improvements(result)
    payload: Dict[str, Any] = {
        "lead_verdict": result.verdict,
        "lead_verdict_reason": result.verdict_reason,
        "punctuality_score": result.punctuality.score,
        "punctuality_note": result.punctuality.note,
        "punctuality_evidence_turns": list(result.punctuality.evidence_turns),
        "script_compliance": script_compliance(facts),
        "strengths": strengths,
        "improvements": improvements,
        "headline": n.headline,
        "key_moments": list(n.key_moments),
        "objections_raised": [o.text for o in facts.objections],
        "commitments_made": [f"{c.by}: {c.text}" for c in facts.commitments],
        "overall_tone": n.overall_tone,
        "key_points": list(n.key_points),
        "next_steps": [{"text": s.text, "action_type": s.action_type} for s in n.next_steps if s.text.strip()],
        "recommended_action": n.recommended_action,
        "channel": n.channel,
        "urgency": n.urgency,
        "entity_location": n.location,
        "entity_product_interest": n.product_interest,
        "objections": [o.text for o in facts.objections],
        "is_relevant": n.is_relevant,
        "relevance_reason": n.relevance_reason,
    }
    for axis, d in result.bant.items():
        payload[f"{axis}_score"] = d.score
        payload[f"{axis}_reason"] = d.note
        payload[f"entity_{axis}"] = facts.axis(axis).value
    for dim, d in result.agent.items():
        payload[f"{dim}_score"] = d.score
        payload[f"{dim}_note"] = d.note
        payload[f"{dim}_evidence_turns"] = list(d.evidence_turns)
    return payload


def constants_table() -> List[tuple[str, Any]]:
    """Every rubric constant with its value, for the generated spec."""
    names = [
        "BANT_MAX", "BANT_STRENGTH_POINTS", "BANT_PROSPECT_CONFIRMED_BONUS", "TIMELINE_BOOKED_POINTS",
        "AGENT_DIM_MAX", "OPENING_GREETING_POINTS", "OPENING_ENGAGED_BONUS", "OPENING_WINDOW_TURNS",
        "DISCOVERY_POINTS_PER_QUESTION", "DISCOVERY_QUESTIONS_CAP", "DISCOVERY_POINTS_PER_AXIS",
        "PITCH_PRESENT_POINTS", "PITCH_NEED_ALIGNED_BONUS", "PITCH_SPECIFICS_BONUS", "PITCH_NOT_NEEDED_POINTS",
        "OBJECTION_RESOLVED_POINTS", "OBJECTION_ADDRESSED_POINTS", "OBJECTION_NONE_RAISED_POINTS",
        "CLOSING_ASKED_POINTS", "CLOSING_BOTH_BONUS", "CLOSING_PROSPECT_COMMITTED_BONUS",
        "PUNCTUALITY_MAX", "PUNCTUALITY_DEAD_AIR_SECONDS", "PUNCTUALITY_DEAD_AIR_PENALTY",
        "PUNCTUALITY_DEAD_AIR_PENALTY_CAP", "PUNCTUALITY_DRAG_SECONDS", "PUNCTUALITY_DRAG_PENALTY",
        "HOT_BANT_MIN", "WARM_BANT_MIN", "WARM_WITH_BUY_SIGNAL_MIN", "HOT_MIN_PROSPECT_SENTIMENT",
        "STRENGTH_MIN", "IMPROVEMENT_MAX",
    ]
    return [(name, globals()[name]) for name in names]


__all__ = [
    "RUBRIC_VERSION", "AGENT_DIMS", "CallShape", "call_shape", "DimensionScore", "RubricResult",
    "score_axis", "score_opening", "score_discovery", "score_pitch", "score_objection_handling",
    "score_closing", "score_punctuality", "derive_verdict", "score_call", "script_compliance",
    "strengths_and_improvements", "scoring_payload", "constants_table",
]
