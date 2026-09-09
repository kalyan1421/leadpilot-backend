"""Stage A — extraction output is validated against the transcript before the
rubric ever sees it, and the hand-written provider schema stays in step with
the pydantic model."""

import logging

import pytest
from pydantic import ValidationError

from app.ai import extract
from app.ai.extract import CallFacts, FACTS_SCHEMA, parse_facts, validate_facts
from app.ai.prompts import load_prompt
import app.utils.sarvam as sarvam
from app.utils.lead_analyzer import LeadAnalyzer, _SCORE_WINDOW_TURNS, analyze_call, empty_analysis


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


# ---------------------------------------------------------------------------
# LeadAnalyzer in facts mode — same output contract, scores from the rubric
# ---------------------------------------------------------------------------

_FACTS_PAYLOAD = {
    "budget": {"discussed": True, "value": "2 lakh", "evidence_turn": 4, "strength": "explicit"},
    "authority": {"discussed": True, "value": "decides himself", "evidence_turn": 6, "strength": "explicit"},
    "need": {"discussed": True, "value": "hair transplant", "evidence_turn": 2, "strength": "explicit"},
    "timeline": {"discussed": True, "value": "Saturday", "evidence_turn": 8, "strength": "explicit"},
    "agent": {
        "open_questions": [1, 3, 5],
        "pitched_service": {"present": True, "turn": 7},
        "addressed_objections": [],
        "close_attempt": {"present": True, "turn": 9},
        "next_step_set": {"present": True, "turn": 9},
        "greeting": "personalised",
    },
    "commitments": [{"text": "will come Saturday 11am", "by": "prospect", "turn": 10}],
    "objections": [],
    "prospect_buy_signals": [8, 10],
    "narrative": {"headline": "Booked for Saturday", "key_points": ["budget 2L", "visit Saturday"],
                  "key_moments": ["turn 10: agreed to visit"], "overall_tone": "positive",
                  "next_steps": [{"text": "WhatsApp the address", "action_type": "send_whatsapp"}],
                  "recommended_action": "confirm_visit", "channel": "whatsapp", "urgency": "immediate",
                  "location": "Hyderabad", "product_interest": "hair transplant",
                  "is_relevant": True, "relevance_reason": "matches services"},
}

_SENTIMENT_PAYLOAD = {"turns": [{"turn": t, "score": 1 if t % 2 == 0 else 0,
                                 "label": "interested" if t % 2 == 0 else "neutral",
                                 "intent": "buy_signal" if t == 10 else "neutral"} for t in range(1, 11)]}


def _transcript(n=10):
    return {"turns": [{"role": "AGENT" if t % 2 else "USER", "content": f"line {t}", "timestamp": f"0:{t * 5:02d}"}
                      for t in range(1, n + 1)]}


def _facts_stub(seen):
    def stub(_messages, *, schema, tool_name, model=None, max_tokens=None, temperature=None, **kw):
        seen.append((tool_name, temperature))
        if tool_name == "extract":
            return dict(_FACTS_PAYLOAD)
        if tool_name == "record_sentiment":
            return dict(_SENTIMENT_PAYLOAD)
        if tool_name == "record_digest":
            return {"summary": "segment", "key_turns": [1, 2]}
        raise AssertionError(f"unexpected tool {tool_name}")
    return stub


# Every top-level key the pre-Phase-5 analyzer produced, plus the nested
# ones calls.py / the mobile Score tab read. A key missing here is a
# contract break for the other agent wiring calls.py against analyze_call.
LEGACY_TOP_KEYS = {
    "sentiment_arc", "intent_tags", "entities", "bant_breakdown", "bant_score", "lead_verdict",
    "lead_verdict_reason", "call_summary", "key_points", "next_steps", "next_action", "agent_debrief",
    "is_relevant", "relevance_reason",
}
LEGACY_DEBRIEF_KEYS = set(empty_analysis()["agent_debrief"])
LEGACY_BANT_AXES = {"budget", "authority", "need", "timeline"}


def test_analyze_in_facts_mode_keeps_every_legacy_key(monkeypatch):
    monkeypatch.setenv("SCORING_MODE", "facts")
    seen = []
    monkeypatch.setattr(sarvam, "sarvam_extract", _facts_stub(seen))

    result = analyze_call(_transcript(), {"name": "Clinic", "services": ["hair transplant"]},
                          call_id="c1", org_id="o1")

    assert result is not None
    assert LEGACY_TOP_KEYS <= set(result)
    assert set(result["agent_debrief"]) == LEGACY_DEBRIEF_KEYS
    assert set(result["bant_breakdown"]) == LEGACY_BANT_AXES
    for axis in LEGACY_BANT_AXES:
        assert {"score", "reason"} <= set(result["bant_breakdown"][axis])
    assert set(result["entities"]) == set(empty_analysis()["entities"])
    assert set(result["call_summary"]) == set(empty_analysis()["call_summary"])
    assert set(result["next_action"]) == set(empty_analysis()["next_action"])
    # and the additions
    assert result["scoring_mode"] == "facts"
    assert result["rubric_version"] == "1"
    assert result["facts"]["budget"]["value"] == "2 lakh"
    assert result["extraction"]["input"] == "single_pass" and result["extraction"]["prompt"] == "extract@v1"


def test_facts_mode_scores_come_from_the_rubric_with_evidence_quotes(monkeypatch):
    monkeypatch.setenv("SCORING_MODE", "facts")
    seen = []
    monkeypatch.setattr(sarvam, "sarvam_extract", _facts_stub(seen))

    result = analyze_call(_transcript())

    # budget turn 4 is a USER turn -> confirmed by prospect -> 25; authority 6 USER -> 25;
    # need turn 2 USER -> 25; timeline explicit + prospect commitment -> booked 25
    assert result["bant_score"] == 100
    assert result["bant_breakdown"]["budget"]["reason"].startswith("confirmed by prospect — 2 lakh (turn 4)")
    assert result["lead_verdict"] == "Hot"
    assert result["lead_verdict_reason"].startswith("Hot: BANT 100/100; prospect committed")
    d = result["agent_debrief"]
    assert d["opening_score"] == 20 and d["discovery_score"] == 20 and d["closing_score"] == 20
    assert d["pitch_score"] == 20 and d["objection_handling_score"] == 12
    assert d["total_score"] == 92 and d["punctuality_score"] == 10
    assert d["closing_evidence"][0] == {"turn": 9, "t": "0:45", "speaker": "AGENT", "text": "line 9"}
    assert d["script_compliance"][0] == {"step": "opening", "status": "followed", "note": ""}
    assert result["entities"]["budget"] == "2 lakh" and result["entities"]["location"] == "Hyderabad"
    assert result["call_summary"]["commitments_made"] == ["prospect: will come Saturday 11am"]
    assert result["next_steps"][0]["action_label"] == "Send now"
    assert result["next_action"]["urgency"] == "immediate"
    assert len(result["sentiment_arc"]) == 10


def test_facts_mode_extraction_runs_at_temperature_zero(monkeypatch):
    monkeypatch.setenv("SCORING_MODE", "facts")
    seen = []
    monkeypatch.setattr(sarvam, "sarvam_extract", _facts_stub(seen))
    analyze_call(_transcript())
    tools = dict(seen)
    assert tools["extract"] == 0.0
    assert "record_analysis" not in tools, "facts mode must not ask the model for scores"


def test_facts_mode_is_repeatable_across_runs(monkeypatch):
    monkeypatch.setenv("SCORING_MODE", "facts")
    monkeypatch.setattr(sarvam, "sarvam_extract", _facts_stub([]))
    a, b = analyze_call(_transcript()), analyze_call(_transcript())
    assert (a["bant_score"], a["lead_verdict"], a["agent_debrief"]["total_score"]) == \
           (b["bant_score"], b["lead_verdict"], b["agent_debrief"]["total_score"])


def test_facts_mode_drops_out_of_range_evidence_via_analyze(monkeypatch):
    monkeypatch.setenv("SCORING_MODE", "facts")
    payload = dict(_FACTS_PAYLOAD)
    payload["budget"] = {"discussed": True, "value": "2 lakh", "evidence_turn": 400, "strength": "explicit"}

    def stub(_m, *, tool_name, **kw):
        return dict(payload) if tool_name == "extract" else dict(_SENTIMENT_PAYLOAD)
    monkeypatch.setattr(sarvam, "sarvam_extract", stub)

    result = analyze_call(_transcript())
    assert result["facts"]["budget"]["evidence_turn"] is None
    assert result["bant_breakdown"]["budget"]["score"] == 16  # stated, not prospect-confirmed


def test_facts_mode_long_call_goes_through_digests(monkeypatch):
    monkeypatch.setenv("SCORING_MODE", "facts")
    seen = []
    monkeypatch.setattr(sarvam, "sarvam_extract", _facts_stub(seen))

    result = analyze_call(_transcript(_SCORE_WINDOW_TURNS + 1))

    tools = [t for t, _ in seen]
    assert tools.count("record_digest") >= 2 and tools.count("extract") == 1
    assert result["extraction"]["input"] == "digest_map_reduce"
    assert result["facts"]["budget"]["evidence_turn"] is None, "digest facts carry no turn citation"
    assert result["facts"]["agent"]["open_questions"] == [1, 3, 5]


def test_garbage_extraction_payload_fails_the_analysis_loudly(monkeypatch):
    from app.ai.errors import AnalysisFailed
    monkeypatch.setenv("SCORING_MODE", "facts")

    def stub(_m, *, tool_name, **kw):
        return {"budget": "lots"} if tool_name == "extract" else dict(_SENTIMENT_PAYLOAD)
    monkeypatch.setattr(sarvam, "sarvam_extract", stub)

    with pytest.raises(AnalysisFailed):
        LeadAnalyzer().analyze_strict(_transcript())
    assert analyze_call(_transcript()) is None


def test_llm_mode_still_scores_directly(monkeypatch):
    monkeypatch.setenv("SCORING_MODE", "llm")
    seen = []

    def stub(_m, *, tool_name, temperature=None, **kw):
        seen.append(tool_name)
        if tool_name == "record_analysis":
            return {"lead_verdict": "Warm", "budget_score": 10, "authority_score": 10, "need_score": 10,
                    "timeline_score": 10, "opening_score": 10, "discovery_score": 10, "pitch_score": 10,
                    "objection_handling_score": 10, "closing_score": 10, "punctuality_score": 5,
                    "script_compliance": [], "key_points": [], "next_steps": [], "overall_tone": "neutral",
                    "is_relevant": True}
        return dict(_SENTIMENT_PAYLOAD)
    monkeypatch.setattr(sarvam, "sarvam_extract", stub)

    result = analyze_call(_transcript())
    assert "record_analysis" in seen and "extract" not in seen
    assert result["scoring_mode"] == "llm" and "facts" not in result and "rubric_version" not in result
    assert result["lead_verdict"] == "Warm" and result["bant_score"] == 40


def test_scoring_mode_defaults_to_facts_and_rejects_junk(monkeypatch):
    from app.ai.scoring_mode import scoring_mode
    monkeypatch.delenv("SCORING_MODE", raising=False)
    assert scoring_mode() == "facts"
    monkeypatch.setenv("SCORING_MODE", "bogus")
    assert scoring_mode() == "facts"
    monkeypatch.setenv("SCORING_MODE", "LLM")
    assert scoring_mode() == "llm"
