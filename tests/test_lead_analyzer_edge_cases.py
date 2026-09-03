"""Direct unit coverage for LeadAnalyzer.analyze() edge cases found in the
2026-09-03 recording-pipeline audit — no org context silently skipping the
relevance check, and a transcript where the lead never speaks being scored
as if it were a normal two-sided conversation.
"""

import app.utils.lead_analyzer as lead_analyzer
from app.utils.lead_analyzer import _CHUNK_OVERLAP, _CHUNK_TURNS, _MAX_CHUNKS, LeadAnalyzer, _chunk

_MINIMAL_ANALYSIS = {
    "lead_verdict": "Warm",
    "budget_score": 10, "authority_score": 10, "need_score": 10, "timeline_score": 10,
    "opening_score": 10, "discovery_score": 10, "pitch_score": 10,
    "objection_handling_score": 10, "closing_score": 10, "punctuality_score": 5,
    "script_compliance": [
        {"step": s, "status": "followed", "note": ""}
        for s in ("opening", "discovery", "pitch", "objection_handling", "closing")
    ],
    "key_points": [], "next_steps": [], "overall_tone": "neutral",
    "is_relevant": True, "relevance_reason": "",
}
_MINIMAL_SENTIMENT = {"arc": [], "intent": []}

_TWO_SIDED_TRANSCRIPT = {
    "turns": [
        {"role": "AGENT", "content": "Hi, calling from Acme."},
        {"role": "USER", "content": "Sure, tell me more."},
    ]
}


def _canned_extract(_messages, *, schema, tool_name, model=None, max_tokens=None, **kw):
    if tool_name == "record_analysis":
        return dict(_MINIMAL_ANALYSIS)
    if tool_name == "record_sentiment":
        return dict(_MINIMAL_SENTIMENT)
    raise AssertionError(f"unexpected tool_name: {tool_name}")


def test_no_org_context_gets_an_honest_relevance_reason(monkeypatch):
    """_SCORING_SYS tells the model to always set is_relevant=true with no org
    context — reasonable (it has no basis to judge otherwise), but that used to
    be indistinguishable from a real, checked "yes this is relevant". A genuine
    wrong-number call for an org with no knowledge base configured must not
    silently look identical to a properly relevance-checked lead."""
    monkeypatch.setattr(lead_analyzer, "sarvam_extract", _canned_extract)

    result = LeadAnalyzer().analyze(_TWO_SIDED_TRANSCRIPT, org_context=None)

    assert result is not None
    assert result["relevance_reason"] == (
        "No organisation knowledge base configured — every call is scored "
        "without a relevance check."
    )


def test_org_context_present_leaves_the_models_own_reason_alone(monkeypatch):
    """The fallback note must only fill in when org context is genuinely
    absent — it must never override a real relevance judgement."""
    monkeypatch.setattr(lead_analyzer, "sarvam_extract", _canned_extract)

    result = LeadAnalyzer().analyze(
        _TWO_SIDED_TRANSCRIPT, org_context={"name": "Acme", "services": "widgets"}
    )

    assert result is not None
    assert result["relevance_reason"] == ""  # the model's own (empty) answer, untouched


def test_a_models_own_relevance_reason_is_never_overwritten(monkeypatch):
    """Even with no org context, if the model DID return a reason for some
    other reason, the fallback must not clobber it."""

    def extract_with_reason(_messages, *, schema, tool_name, **kw):
        if tool_name == "record_analysis":
            answer = dict(_MINIMAL_ANALYSIS)
            answer["relevance_reason"] = "model's own reason"
            return answer
        return dict(_MINIMAL_SENTIMENT)

    monkeypatch.setattr(lead_analyzer, "sarvam_extract", extract_with_reason)

    result = LeadAnalyzer().analyze(_TWO_SIDED_TRANSCRIPT, org_context=None)

    assert result["relevance_reason"] == "model's own reason"


def test_lead_never_speaking_is_not_scored_as_a_full_conversation(monkeypatch):
    """An all-AGENT transcript (voicemail, or a diarization/role-classification
    failure) has no lead speech to ground BANT/need/budget in. It must get a
    distinct, honest result — not the full scoring schema run against nothing,
    which just fabricates plausible-looking numbers."""
    calls_made = []

    def tracking_extract(*args, **kwargs):
        calls_made.append(kwargs.get("tool_name"))
        return _canned_extract(*args, **kwargs)

    monkeypatch.setattr(lead_analyzer, "sarvam_extract", tracking_extract)

    all_agent_transcript = {
        "turns": [
            {"role": "AGENT", "content": "Hi, this is Raj calling from Acme."},
            {"role": "AGENT", "content": "Hello? Anyone there?"},
        ]
    }

    result = LeadAnalyzer().analyze(all_agent_transcript, org_context=None)

    assert not calls_made, "no LLM scoring call should be made for an all-AGENT transcript"
    assert result is not None
    assert result["lead_verdict"] == "Junk"
    assert result["bant_score"] == 0
    assert "never spoke" in result["lead_verdict_reason"]


def test_a_real_two_sided_call_still_gets_scored_normally(monkeypatch):
    """Guard against over-triggering: any transcript with at least one USER
    turn must still go through full scoring, not the empty-result shortcut."""
    monkeypatch.setattr(lead_analyzer, "sarvam_extract", _canned_extract)

    result = LeadAnalyzer().analyze(_TWO_SIDED_TRANSCRIPT, org_context=None)

    assert result["lead_verdict"] == "Warm"  # from _MINIMAL_ANALYSIS, not the Junk shortcut


def test_low_quality_transcript_gets_a_visible_caveat_and_a_prompt_warning(monkeypatch):
    """sarvam.py's own STT confidence flag (quality="low") was computed and
    stored but never read again by the analyzer — a shaky transcript got
    scored with the exact same trust as a clean one, with nothing surfaced to
    the founder/telecaller."""
    prompts_seen = []

    def extract_and_capture(messages, *, schema, tool_name, **kw):
        if tool_name == "record_analysis":
            prompts_seen.append(messages[0]["content"])
        return _canned_extract(messages, schema=schema, tool_name=tool_name, **kw)

    monkeypatch.setattr(lead_analyzer, "sarvam_extract", extract_and_capture)

    low_quality_transcript = dict(_TWO_SIDED_TRANSCRIPT, quality="low")
    result = LeadAnalyzer().analyze(low_quality_transcript, org_context={"name": "Acme"})

    assert "low-confidence" in result["relevance_reason"]
    assert any("TRANSCRIPT QUALITY WARNING" in p for p in prompts_seen), (
        "the scoring prompt itself must be told about low STT confidence, "
        "not just have a caveat bolted on after the fact"
    )


def test_ok_quality_transcript_gets_no_caveat_or_prompt_warning(monkeypatch):
    """Guard against over-triggering: quality="ok" (the common case) must not
    add any warning to the prompt or a caveat to the result."""
    prompts_seen = []

    def extract_and_capture(messages, *, schema, tool_name, **kw):
        if tool_name == "record_analysis":
            prompts_seen.append(messages[0]["content"])
        return _canned_extract(messages, schema=schema, tool_name=tool_name, **kw)

    monkeypatch.setattr(lead_analyzer, "sarvam_extract", extract_and_capture)

    ok_transcript = dict(_TWO_SIDED_TRANSCRIPT, quality="ok")
    result = LeadAnalyzer().analyze(ok_transcript, org_context={"name": "Acme"})

    assert result["relevance_reason"] == ""
    assert not any("TRANSCRIPT QUALITY WARNING" in p for p in prompts_seen)


def test_sentiment_intent_tags_are_deduped_across_overlapping_chunks(monkeypatch):
    """_CHUNK_OVERLAP turns are seen by two adjacent chunks — arc was already
    deduped by (turn), but intent had no equivalent, so an overlapping turn's
    intent tag was appended twice."""

    def extract_with_duplicate_intent(_messages, *, schema, tool_name, **kw):
        if tool_name == "record_analysis":
            return dict(_MINIMAL_ANALYSIS)
        # Same turn/role reported by two different (overlapping) chunk calls.
        return {
            "arc": [{"turn": 1, "role": "AGENT", "score": 0.0, "label": "neutral"}],
            "intent": [{"turn": 1, "role": "AGENT", "intent": "introduction"}],
        }

    monkeypatch.setattr(lead_analyzer, "sarvam_extract", extract_with_duplicate_intent)

    analyzer = LeadAnalyzer()
    # Two overlapping chunks that both cover turn 1, mirroring what _chunk()
    # produces for a long call — exercises _sentiment's aggregation directly.
    chunks = [
        {"start": 1, "turns": [{"role": "AGENT", "content": "hi"}]},
        {"start": 1, "turns": [{"role": "AGENT", "content": "hi"}]},
    ]
    arc, intent = analyzer._sentiment(chunks)

    assert len(intent) == 1, "the same (turn, role) intent tag must not be duplicated"
    assert len(arc) == 1


def test_chunk_count_is_capped_by_widening_not_dropping_coverage():
    """An extremely long call would otherwise explode into hundreds of
    digest+sentiment LLM calls (one per chunk) for a single analysis. The cap
    must widen the chunk size instead of truncating the transcript — every
    turn still has to appear in at least one chunk."""
    turns = [{"role": "AGENT", "content": f"turn {i}"} for i in range(5000)]

    chunks = _chunk(turns, _CHUNK_TURNS, _CHUNK_OVERLAP)

    assert len(chunks) <= _MAX_CHUNKS
    covered = set()
    for c in chunks:
        covered.update(range(c["start"], c["start"] + len(c["turns"])))
    assert covered == set(range(1, len(turns) + 1)), (
        "every turn must still be covered by at least one chunk after widening"
    )


def test_chunk_count_under_the_cap_is_unaffected():
    """Guard against over-triggering: a call whose normal chunking already
    stays under the cap must chunk exactly as before."""
    turns = [{"role": "AGENT", "content": f"turn {i}"} for i in range(100)]

    chunks = _chunk(turns, _CHUNK_TURNS, _CHUNK_OVERLAP)

    step = _CHUNK_TURNS - _CHUNK_OVERLAP
    expected = [{"start": i + 1, "turns": turns[i:i + _CHUNK_TURNS]}
                for i in range(0, len(turns), step)]
    assert chunks == expected
