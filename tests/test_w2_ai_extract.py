"""Stage A — extraction output is validated against the transcript before the
rubric ever sees it, and the hand-written provider schema stays in step with
the pydantic model."""

import logging

import pytest
from pydantic import ValidationError

from app.ai import extract
from app.ai.extract import CallFacts, FACTS_SCHEMA, parse_facts, validate_facts
from app.ai.prompts import load_prompt


def _payload(**over):
    base = {
        "budget": {"discussed": True, "value": "2 lakh", "evidence_turn": 4, "strength": "explicit"},
        "authority": {"discussed": False, "strength": "none"},
        "need": {"discussed": True, "value": "hair loss", "evidence_turn": 2, "strength": "weak"},
        "timeline": {"discussed": False, "strength": "none"},
        "agent": {
            "open_questions": [1, 3, 99],
            "pitched_service": {"present": True, "turn": 5},
            "addressed_objections": [{"objection": "price", "response_turn": 7, "resolved": True}],
            "close_attempt": {"present": True, "turn": 42},
            "next_step_set": {"present": False, "turn": 6},
            "greeting": "generic",
        },
        "commitments": [{"text": "will visit", "by": "prospect", "turn": 8},
                        {"text": "", "by": "agent", "turn": 1}],
        "objections": [{"text": "price", "turn": 6, "category": "price"}],
        "prospect_buy_signals": [8, 0, -1, 8],
        "narrative": {"headline": "Keen prospect", "key_points": ["a"], "overall_tone": "positive",
                      "next_steps": [{"text": "send brochure", "action_type": "send_whatsapp"}],
                      "is_relevant": True},
    }
    base.update(over)
    return base


def test_out_of_range_evidence_is_dropped_and_warned(caplog):
    with caplog.at_level(logging.WARNING, logger="app.ai.extract"):
        facts = parse_facts(_payload(), n_turns=8)
    assert facts.agent.open_questions == [1, 3]
    assert facts.agent.close_attempt.present is True and facts.agent.close_attempt.turn is None
    assert facts.prospect_buy_signals == [8]
    assert "dropped 4 out-of-range turn citation" in caplog.text
    assert "agent.close_attempt.turn=42" in caplog.text


def test_in_range_evidence_is_kept_verbatim():
    facts = parse_facts(_payload(), n_turns=100)
    assert facts.budget.evidence_turn == 4
    assert facts.agent.open_questions == [1, 3, 99]
    assert facts.agent.close_attempt.turn == 42


def test_flags_marked_absent_lose_their_turn():
    facts = parse_facts(_payload(), n_turns=10)
    assert facts.agent.next_step_set.present is False and facts.agent.next_step_set.turn is None


def test_axis_not_discussed_is_normalised():
    payload = _payload(authority={"discussed": False, "value": "wife decides", "evidence_turn": 3,
                                  "strength": "explicit"})
    facts = parse_facts(payload, n_turns=10)
    assert facts.authority.strength == "none" and facts.authority.value is None
    payload = _payload(budget={"discussed": True, "value": "x", "evidence_turn": 3, "strength": "none"})
    assert parse_facts(payload, n_turns=10).budget.discussed is False


def test_empty_text_entries_are_dropped():
    facts = parse_facts(_payload(), n_turns=10)
    assert [c.text for c in facts.commitments] == ["will visit"]
    assert facts.prospect_commitments()[0].turn == 8


def test_digest_mode_clears_single_citations_but_keeps_counts():
    facts = validate_facts(CallFacts.model_validate(_payload()), n_turns=200, from_digests=True)
    assert facts.budget.evidence_turn is None and facts.budget.strength == "explicit"
    assert facts.agent.pitched_service.present is True and facts.agent.pitched_service.turn is None
    assert facts.commitments[0].turn is None
    assert facts.agent.open_questions == [1, 3, 99]
    assert facts.prospect_buy_signals == [8]


def test_garbage_payload_raises_instead_of_scoring():
    with pytest.raises(ValidationError):
        parse_facts({"budget": "lots"}, n_turns=5)
    with pytest.raises(TypeError):
        parse_facts("not a dict", n_turns=5)


def test_missing_sections_default_to_empty_facts():
    facts = parse_facts({}, n_turns=5)
    assert facts == CallFacts()
    assert facts.narrative.is_relevant is True


def _schema_keys(node, prefix=""):
    """Every dotted property path in the hand-written schema."""
    out = set()
    if node.get("type") == "object":
        for name, sub in node.get("properties", {}).items():
            out.add(prefix + name)
            out |= _schema_keys(sub, prefix + name + ".")
    elif node.get("type") == "array":
        out |= _schema_keys(node.get("items", {}), prefix + "[].")
    return out


def _model_keys(model, prefix=""):
    from typing import get_args, get_origin
    out = set()
    for name, f in model.model_fields.items():
        out.add(prefix + name)
        ann = f.annotation
        origin = get_origin(ann)
        args = get_args(ann)
        inner = None
        if origin is list and args:
            inner = args[0]
            sub_prefix = prefix + name + ".[]."
        else:
            inner = ann
            sub_prefix = prefix + name + "."
        if isinstance(inner, type) and hasattr(inner, "model_fields"):
            out |= _model_keys(inner, sub_prefix)
    return out


def test_provider_schema_matches_the_pydantic_model():
    assert _schema_keys(FACTS_SCHEMA) == _model_keys(CallFacts)


def test_provider_schema_has_no_refs_and_uses_nullable():
    text = str(FACTS_SCHEMA)
    assert "$ref" not in text and "$defs" not in text
    assert FACTS_SCHEMA["properties"]["budget"]["properties"]["value"] == {"type": "string", "nullable": True}


def test_gemini_sanitiser_keeps_the_schema_usable():
    from app.utils.gemini import sanitize_response_schema
    clean = sanitize_response_schema(FACTS_SCHEMA)
    assert set(clean["properties"]) == set(FACTS_SCHEMA["properties"])
    assert clean["properties"]["budget"]["properties"]["value"]["nullable"] is True


def test_extract_prompt_is_versioned_and_asks_for_facts_not_scores():
    p = load_prompt("extract")
    assert p.name == "extract" and p.version == "v1"
    assert "You do NOT score anything" in p.text
    assert "evidence_turn" in p.text and "prospect_buy_signals" in p.text
    assert extract.EXTRACT_STAGE == "extract"
