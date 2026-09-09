"""Stage A — fact extraction (the only model call in the scoring path).

The model is asked yes/no-with-a-turn-number questions, never "how much on a
scale". Measured on the previous design (2026-09-07 audit §3b): the same
transcript scored BANT 36/75/58 across three runs at temperature 0.1 because
"budget_score 0-25" is an ambiguous question for a stochastic decoder. "Was
budget discussed, what was said, which turn" is not — and the arithmetic that
turns those answers into scores lives in app.ai.rubric, where it is
deterministic, versioned and unit-tested.

Everything here is validated twice: the provider constrains the output to
`FACTS_SCHEMA` (forced tool call / responseSchema), then `CallFacts` re-parses
it and `validate_facts` drops any turn citation that is outside the transcript
(logged, never silent) so a fabricated turn can never become "evidence".

The schema is hand-written rather than `CallFacts.model_json_schema()`:
pydantic emits `$defs`/`$ref`, which Gemini's responseSchema rejects, and
`anyOf: [..., {type: null}]` for Optional fields where Gemini wants
`nullable`. Keeping the two in step is what `test_w2_ai_extract` checks.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Literal, Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

Strength = Literal["none", "weak", "explicit"]
Greeting = Literal["none", "generic", "personalised"]
Party = Literal["agent", "prospect"]
ObjectionCategory = Literal["price", "trust", "need", "timing", "competitor", "authority", "other"]
Tone = Literal["positive", "neutral", "negative", "mixed"]
ActionType = Literal["send_whatsapp", "send_sms", "send_email", "schedule_callback", "schedule_visit", "note"]

BANT_AXES: tuple[str, ...] = ("budget", "authority", "need", "timeline")

# The ledger stage (and the tool name the transports advertise for it).
EXTRACT_STAGE = "extract"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="ignore")


class AxisFact(_Strict):
    """One BANT axis. `strength` follows the anchors in scoring.md:
    none = not discussed / clearly absent · weak = vague or indirect hint ·
    explicit = stated in so many words."""
    discussed: bool = False
    value: Optional[str] = None
    evidence_turn: Optional[int] = None
    strength: Strength = "none"


class TurnFlag(_Strict):
    present: bool = False
    turn: Optional[int] = None


class AddressedObjection(_Strict):
    objection: str = ""
    response_turn: Optional[int] = None
    resolved: bool = False


class AgentBehaviours(_Strict):
    open_questions: List[int] = Field(default_factory=list)
    pitched_service: TurnFlag = Field(default_factory=TurnFlag)
    addressed_objections: List[AddressedObjection] = Field(default_factory=list)
    close_attempt: TurnFlag = Field(default_factory=TurnFlag)
    next_step_set: TurnFlag = Field(default_factory=TurnFlag)
    greeting: Greeting = "none"


class Commitment(_Strict):
    text: str = ""
    by: Party = "prospect"
    turn: Optional[int] = None


class Objection(_Strict):
    text: str = ""
    turn: Optional[int] = None
    category: ObjectionCategory = "other"


class NextStep(_Strict):
    text: str = ""
    action_type: ActionType = "note"


class Narrative(_Strict):
    """Prose the product shows (summary card, next steps, relevance). None of
    it feeds a score — it is extracted in the same call because the model has
    the transcript in front of it, and it costs nothing extra."""
    headline: str = ""
    key_points: List[str] = Field(default_factory=list)
    key_moments: List[str] = Field(default_factory=list)
    overall_tone: Tone = "neutral"
    next_steps: List[NextStep] = Field(default_factory=list)
    recommended_action: Optional[str] = None
    channel: Optional[str] = None
    urgency: Optional[str] = None
    location: Optional[str] = None
    product_interest: Optional[str] = None
    is_relevant: bool = True
    relevance_reason: str = ""


class CallFacts(_Strict):
    budget: AxisFact = Field(default_factory=AxisFact)
    authority: AxisFact = Field(default_factory=AxisFact)
    need: AxisFact = Field(default_factory=AxisFact)
    timeline: AxisFact = Field(default_factory=AxisFact)
    agent: AgentBehaviours = Field(default_factory=AgentBehaviours)
    commitments: List[Commitment] = Field(default_factory=list)
    objections: List[Objection] = Field(default_factory=list)
    prospect_buy_signals: List[int] = Field(default_factory=list)
    narrative: Narrative = Field(default_factory=Narrative)

    def axis(self, name: str) -> AxisFact:
        return getattr(self, name)

    def prospect_commitments(self) -> List[Commitment]:
        return [c for c in self.commitments if c.by == "prospect" and c.text.strip()]


# ---------------------------------------------------------------------------
# Provider-facing schema (hand-written: no $ref, `nullable` for Optional)
# ---------------------------------------------------------------------------

def _nullable(t: str) -> Dict[str, Any]:
    return {"type": t, "nullable": True}


def _turn_list() -> Dict[str, Any]:
    return {"type": "array", "items": {"type": "integer", "minimum": 1}}


def _axis_schema(axis: str) -> Dict[str, Any]:
    return {
        "type": "object",
        "description": f"Was {axis} discussed, what exactly was said, and on which turn.",
        "properties": {
            "discussed": {"type": "boolean"},
            "value": _nullable("string"),
            "evidence_turn": _nullable("integer"),
            "strength": {"type": "string", "enum": ["none", "weak", "explicit"]},
        },
        "required": ["discussed", "strength"],
    }


def _flag_schema() -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {"present": {"type": "boolean"}, "turn": _nullable("integer")},
        "required": ["present"],
    }


FACTS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        **{axis: _axis_schema(axis) for axis in BANT_AXES},
        "agent": {
            "type": "object",
            "properties": {
                "open_questions": _turn_list(),
                "pitched_service": _flag_schema(),
                "addressed_objections": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "objection": {"type": "string"},
                        "response_turn": _nullable("integer"),
                        "resolved": {"type": "boolean"},
                    },
                    "required": ["objection", "resolved"],
                }},
                "close_attempt": _flag_schema(),
                "next_step_set": _flag_schema(),
                "greeting": {"type": "string", "enum": ["none", "generic", "personalised"]},
            },
            "required": ["open_questions", "pitched_service", "addressed_objections",
                         "close_attempt", "next_step_set", "greeting"],
        },
        "commitments": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "by": {"type": "string", "enum": ["agent", "prospect"]},
                "turn": _nullable("integer"),
            },
            "required": ["text", "by"],
        }},
        "objections": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "turn": _nullable("integer"),
                "category": {"type": "string",
                             "enum": ["price", "trust", "need", "timing", "competitor", "authority", "other"]},
            },
            "required": ["text", "category"],
        }},
        "prospect_buy_signals": _turn_list(),
        "narrative": {
            "type": "object",
            "properties": {
                "headline": {"type": "string"},
                "key_points": {"type": "array", "items": {"type": "string"}},
                "key_moments": {"type": "array", "items": {"type": "string"}},
                "overall_tone": {"type": "string", "enum": ["positive", "neutral", "negative", "mixed"]},
                "next_steps": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "action_type": {"type": "string", "enum": [
                            "send_whatsapp", "send_sms", "send_email",
                            "schedule_callback", "schedule_visit", "note"]},
                    },
                    "required": ["text", "action_type"],
                }},
                "recommended_action": _nullable("string"),
                "channel": _nullable("string"),
                "urgency": _nullable("string"),
                "location": _nullable("string"),
                "product_interest": _nullable("string"),
                "is_relevant": {"type": "boolean"},
                "relevance_reason": {"type": "string"},
            },
            "required": ["headline", "key_points", "overall_tone", "next_steps", "is_relevant"],
        },
    },
    "required": [*BANT_AXES, "agent", "commitments", "objections", "prospect_buy_signals", "narrative"],
}


# ---------------------------------------------------------------------------
# Validation against the transcript
# ---------------------------------------------------------------------------

def _valid_turn(turn: Any, n_turns: int, *, field: str, dropped: List[str]) -> Optional[int]:
    """A turn citation is an int in 1..n_turns; anything else is dropped and
    named in `dropped` so the caller can log one line per call."""
    if turn is None:
        return None
    if type(turn) is int and 1 <= turn <= n_turns:
        return turn
    dropped.append(f"{field}={turn!r}")
    return None


def _valid_turns(turns: Sequence[Any], n_turns: int, *, field: str, dropped: List[str]) -> List[int]:
    out: List[int] = []
    for t in turns:
        v = _valid_turn(t, n_turns, field=field, dropped=dropped)
        if v is not None and v not in out:
            out.append(v)
    return sorted(out)


def validate_facts(facts: CallFacts, n_turns: int, *, from_digests: bool = False) -> CallFacts:
    """Return a copy with every turn citation checked against 1..n_turns.

    `from_digests`: the model read segment summaries, not the transcript, so a
    turn it cites was copied from a digest's `key_turns` at best. Single
    citations (evidence_turn / turn) are cleared — they would resolve to a
    quote the model never saw. Turn LISTS (open_questions, buy signals) are
    kept after range-checking: the rubric only counts them.
    """
    dropped: List[str] = []
    f = facts.model_copy(deep=True)

    def one(turn: Any, field: str) -> Optional[int]:
        if from_digests:
            return None
        return _valid_turn(turn, n_turns, field=field, dropped=dropped)

    for axis in BANT_AXES:
        a = f.axis(axis)
        a.evidence_turn = one(a.evidence_turn, f"{axis}.evidence_turn")
        if not a.discussed:
            # An axis the model says was not discussed carries no strength or
            # value, whatever else it filled in.
            a.strength, a.value, a.evidence_turn = "none", None, None
        elif a.strength == "none":
            a.discussed = False
            a.value, a.evidence_turn = None, None
    ag = f.agent
    ag.open_questions = _valid_turns(ag.open_questions, n_turns, field="agent.open_questions", dropped=dropped)
    for flag, name in ((ag.pitched_service, "pitched_service"), (ag.close_attempt, "close_attempt"),
                       (ag.next_step_set, "next_step_set")):
        flag.turn = one(flag.turn, f"agent.{name}.turn")
        if not flag.present:
            flag.turn = None
    for i, ao in enumerate(ag.addressed_objections):
        ao.response_turn = one(ao.response_turn, f"agent.addressed_objections[{i}].response_turn")
    for i, c in enumerate(f.commitments):
        c.turn = one(c.turn, f"commitments[{i}].turn")
    for i, o in enumerate(f.objections):
        o.turn = one(o.turn, f"objections[{i}].turn")
    f.prospect_buy_signals = _valid_turns(f.prospect_buy_signals, n_turns,
                                          field="prospect_buy_signals", dropped=dropped)
    f.commitments = [c for c in f.commitments if c.text.strip()]
    f.objections = [o for o in f.objections if o.text.strip()]
    f.agent.addressed_objections = [a for a in f.agent.addressed_objections if a.objection.strip()]
    if dropped:
        logger.warning(f"extract: dropped {len(dropped)} out-of-range turn citation(s) "
                       f"(transcript has {n_turns} turns): {', '.join(dropped[:8])}")
    return f


def parse_facts(payload: Any, n_turns: int, *, from_digests: bool = False) -> CallFacts:
    """Provider payload (dict) -> validated CallFacts. Raises pydantic's
    ValidationError on a payload that is not a fact sheet at all — the
    analyzer turns that into AnalysisFailed rather than scoring garbage."""
    if not isinstance(payload, dict):
        raise TypeError(f"extract payload must be an object, got {type(payload).__name__}")
    return validate_facts(CallFacts.model_validate(payload), n_turns, from_digests=from_digests)


__all__ = [
    "BANT_AXES", "EXTRACT_STAGE", "FACTS_SCHEMA",
    "AxisFact", "TurnFlag", "AddressedObjection", "AgentBehaviours", "Commitment", "Objection",
    "NextStep", "Narrative", "CallFacts", "validate_facts", "parse_facts",
]
