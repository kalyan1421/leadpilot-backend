"""Regression cover for the 2026-09-07 AI-engine audit.

Each test here pins a behaviour that was measurably wrong against the stored
call data, and that a well-meaning "cleanup" could silently restore. The
docstrings carry the measurement, because the number is the argument.

See docs/AI_ENGINE_AUDIT_2026-09-07.md for the full findings.
"""

import app.utils.lead_analyzer as lead_analyzer
import app.utils.sarvam as sarvam
from app.utils.lead_analyzer import (
    _SCORE_WINDOW_TURNS,
    _SCORING_SCHEMA,
    LeadAnalyzer,
    _sentiment_items,
)
from app.utils.lead_intelligence import _has_buy_signal, sentiment_timeline
from app.utils.transcription import settings as transcription_settings


# ---------------------------------------------------------------------------
# Repeatability — the headline finding
# ---------------------------------------------------------------------------

def test_structured_extraction_pins_a_temperature(monkeypatch):
    """The scoring path sent NO temperature, so it ran at the provider default.

    Measured on the stored analyses: the same 30-turn transcript scored 16
    times returned BANT 52-90 and agent total 22-74. `sarvam_chat` had always
    sent 0.2; `sarvam_extract` — the path every score actually goes through —
    sent nothing at all.
    """
    captured = {}

    class _Resp:
        class _Choice:
            finish_reason = "stop"

            class message:
                tool_calls = [type("tc", (), {"function": type(
                    "fn", (), {"arguments": '{"ok": true}'})()})()]
        choices = [_Choice()]
        usage = None

    class _Client:
        class chat:
            @staticmethod
            def completions(**kw):
                captured.update(kw)
                return _Resp()

    monkeypatch.setattr(sarvam, "_keys", lambda: ["k"])
    monkeypatch.setattr(sarvam, "_client_for", lambda key: _Client())

    sarvam.sarvam_extract([{"role": "user", "content": "hi"}],
                          schema={"type": "object"}, tool_name="record_analysis")

    assert "temperature" in captured, "scoring must not run at the provider's default temperature"
    assert captured["temperature"] <= 0.2


def test_no_credits_402_rotates_to_the_next_key():
    """Sarvam returns 402 'No credits available' when a key is dry (observed live
    2026-09-07 on all three keys). Only 403/429 were classified, so this rotated
    by accident via a substring match on the body text."""
    err = type("ApiError", (Exception,), {"status_code": 402, "body": None})()

    assert sarvam._is_quota_error(err)


# ---------------------------------------------------------------------------
# Evidence and the scoring window
# ---------------------------------------------------------------------------

def test_every_scored_dimension_must_carry_evidence():
    """34% of scored dimensions in the stored data (53/156) shipped with no
    evidence quote. The prompt called evidence CRITICAL, but a forced tool call
    only guarantees what `required` lists — and evidence was not in it."""
    required = set(_SCORING_SCHEMA["required"])

    for dim in ("opening", "discovery", "pitch", "objection_handling", "closing"):
        assert f"{dim}_evidence_turns" in required, f"{dim} evidence must be required"


def test_an_ordinary_call_is_scored_in_one_pass_not_map_reduce():
    """The single-pass window was 40 turns (~2-3 min of Telugu), so ordinary
    5-minute calls went through map-reduce — two sequential LLM rounds, and a
    reduce step citing 'turn numbers' from digests that contain no transcript.
    Stored data has 47-, 96- and 99-turn calls."""
    assert _SCORE_WINDOW_TURNS >= 100

    turns = [{"role": "AGENT", "content": f"turn {i}"} for i in range(96)]
    chunks = lead_analyzer._chunk(turns, _SCORE_WINDOW_TURNS, lead_analyzer._CHUNK_OVERLAP)

    assert len(chunks) == 1, "a 96-turn call must be scored from the full transcript"


def test_the_transcript_sent_to_the_model_carries_timestamps():
    """_SCORING_SYS asks the model to judge PUNCTUALITY from "the transcript's
    own turn timestamps" — which _numbered() never included, so the model was
    scoring a dimension it had no data for."""
    text = LeadAnalyzer._numbered([
        {"role": "AGENT", "content": "Hello", "timestamp": "00:03"},
        {"role": "USER", "content": "Yes?", "timestamp": "01:12"},
    ])

    assert "@00:03" in text and "@01:12" in text
    assert "Turn 1 [AGENT]" in text and "Turn 2 [USER]" in text


def test_a_turn_with_no_timestamp_still_renders():
    """Legacy transcripts (and the single-speaker STT fallback) have turns with
    no timestamp — those must not produce a stray '@' or crash."""
    text = LeadAnalyzer._numbered([{"role": "AGENT", "content": "Hello"}])

    assert text == "Turn 1 [AGENT]: Hello"


# ---------------------------------------------------------------------------
# Sentiment
# ---------------------------------------------------------------------------

def test_integer_sentiment_scale_maps_onto_the_stored_contract():
    """954 stored arc points had mean 0.12 / stdev 0.18, 36% exactly 0.0 and
    nothing beyond ±0.8 — the float scale collapsed, so the 0-100 ring was
    effectively constant. The model now emits an anchored integer -2..2, mapped
    back to the -1..1 the database and the rings expect."""
    items = _sentiment_items({"turns": [
        {"turn": 1, "score": -2, "label": "frustrated", "intent": "objection"},
        {"turn": 2, "score": 0, "label": "neutral", "intent": "discovery"},
        {"turn": 3, "score": 2, "label": "interested", "intent": "buy_signal"},
    ]})

    assert [i["score"] for i in items] == [-1.0, 0.0, 1.0]
    assert [i["intent"] for i in items] == ["objection", "discovery", "buy_signal"]


def test_out_of_range_and_non_integer_turns_are_dropped_not_trusted():
    """A provider breaking the schema must not inject junk into the arc.
    `True` is an int in Python, so a bool turn number needs an explicit guard."""
    items = _sentiment_items({"turns": [
        {"turn": True, "score": 1, "label": "interested", "intent": "close"},
        {"turn": 2, "score": 99, "label": "interested", "intent": "close"},
        {"turn": 3, "score": "nonsense", "label": "neutral", "intent": "close"},
    ]})

    turns = [i["turn"] for i in items]
    assert True not in turns, "a bool turn number must be rejected"
    assert next(i["score"] for i in items if i["turn"] == 2) == 1.0, "score must clamp, not pass through"
    assert 3 not in turns, "an unparseable score must be dropped"


def test_the_legacy_two_array_sentiment_shape_still_parses():
    """Stored analyses and any in-flight provider response may still use the old
    {"arc": [...], "intent": [...]} shape. Changing the model-facing schema must
    not orphan those."""
    items = _sentiment_items({
        "arc": [{"turn": 1, "role": "USER", "score": 0.5, "label": "interested"}],
        "intent": [{"turn": 1, "role": "USER", "intent": "buy_signal"}],
    })

    assert len(items) == 1
    assert items[0]["score"] == 0.5 and items[0]["intent"] == "buy_signal"


def test_sentiment_roles_come_from_the_transcript_not_the_model(monkeypatch):
    """Role is known from the transcript, so asking the model to repeat it per
    turn spent output tokens on something we can back-fill exactly — and let the
    model disagree with the transcript."""
    def fake_call(self, messages, schema, tool, max_tokens=None):
        return {"turns": [
            {"turn": 1, "score": 0, "label": "neutral", "intent": "introduction"},
            {"turn": 2, "score": 1, "label": "interested", "intent": "buy_signal"},
        ]}

    monkeypatch.setattr(LeadAnalyzer, "_call", fake_call)
    chunks = [{"start": 1, "turns": [
        {"role": "AGENT", "content": "hi"},
        {"role": "USER", "content": "how much?"},
    ]}]

    arc, intent = LeadAnalyzer()._sentiment(chunks)

    assert [a["role"] for a in arc] == ["AGENT", "USER"]
    assert [i["role"] for i in intent] == ["AGENT", "USER"]


# ---------------------------------------------------------------------------
# Downstream aggregation
# ---------------------------------------------------------------------------

def test_the_agents_own_closing_attempt_is_not_a_lead_buy_signal():
    """`close` tags on AGENT turns counted as buy signals, so any call where the
    rep merely ASKED for a commitment promoted the lead to High Intent —
    regardless of what the prospect answered."""
    agent_only = [{"intent_tags": [{"turn": 1, "role": "AGENT", "intent": "close"}]}]
    prospect = [{"intent_tags": [{"turn": 2, "role": "USER", "intent": "buy_signal"}]}]

    assert not _has_buy_signal(agent_only)
    assert _has_buy_signal(prospect)


def test_legacy_intent_tags_without_a_role_still_count():
    """Older stored analyses have no role on intent tags — dropping those would
    silently down-rank every historical lead."""
    assert _has_buy_signal([{"intent_tags": [{"turn": 1, "intent": "buy_signal"}]}])


def test_the_timeline_reads_the_prospect_like_the_ring_does():
    """sentiment_score() averages the PROSPECT's turns; the timeline averaged
    every turn, mixing in the agent's near-constant polite tone. The two sat
    next to each other on the Score tab disagreeing."""
    arc = [
        {"turn": 1, "role": "AGENT", "score": 1.0},
        {"turn": 2, "role": "USER", "score": -1.0},
    ]

    out = sentiment_timeline(arc, segments=1)

    assert out["segments"][0]["avg_score"] == -1.0, "agent tone must not dilute the prospect's"


def test_the_timeline_still_works_when_no_roles_are_present():
    """Legacy arcs have no role — falling back to every turn keeps them rendering
    instead of producing an empty bar."""
    out = sentiment_timeline([{"turn": 1, "score": 0.5}, {"turn": 2, "score": 0.5}], segments=1)

    assert out["segments"], "a role-less arc must still produce a timeline"


# ---------------------------------------------------------------------------
# Speaker-attribution reliability
# ---------------------------------------------------------------------------

def _turns(n, role="AGENT", speaker_id="0"):
    return [{"role": role, "content": f"t{i}", "speaker_id": speaker_id} for i in range(n)]


def test_a_failed_role_classification_is_treated_as_unreliable():
    """sarvam.py records HOW the AGENT/USER mapping was decided, and nothing
    downstream read it. All five telecaller dimensions are judgments about which
    PERSON did what, so a swapped mapping inverts them rather than degrading
    them."""
    healthy = [{"role": "AGENT", "content": "a", "speaker_id": "0"},
               {"role": "USER", "content": "b", "speaker_id": "1"}] * 6

    assert LeadAnalyzer._roles_are_unreliable("first_speaker_fallback_v1", healthy)
    assert LeadAnalyzer._roles_are_unreliable("semantic_v1_low_confidence", healthy)
    assert not LeadAnalyzer._roles_are_unreliable("semantic_v1", healthy)


def test_a_transcript_with_no_speaker_separation_is_unreliable():
    """Stored data has a 99-turn call with every speaker_id null and 92
    consecutive turns on one role — it was scored exactly like a clean
    two-speaker recording."""
    no_diarization = [{"role": "AGENT", "content": f"t{i}"} for i in range(20)]

    assert LeadAnalyzer._roles_are_unreliable("semantic_v1", no_diarization)


def test_an_extremely_one_sided_split_is_unreliable():
    """Both speaker ids present but 95% of turns on one role — diarization ran
    and produced an implausible conversation."""
    turns = _turns(19, "AGENT", "0") + [{"role": "USER", "content": "ok", "speaker_id": "1"}]

    assert LeadAnalyzer._roles_are_unreliable("semantic_v1", turns)


def test_a_short_call_is_not_flagged_on_structure_alone():
    """A 4-turn call is legitimately lopsided; flagging it would put a caveat on
    most voicemails and train users to ignore the warning."""
    assert not LeadAnalyzer._roles_are_unreliable("semantic_v1", _turns(4))


def test_unreliable_roles_warn_the_model_and_the_user(monkeypatch):
    """The warning has to reach both: the model (so it can re-derive roles from
    content) and the user (so a swapped-label score isn't read as fact)."""
    prompts = []

    def capture(_messages, *, schema, tool_name, model=None, max_tokens=None, **kw):
        prompts.append(_messages[0]["content"])
        if tool_name == "record_sentiment":
            return {"turns": []}
        return {
            "lead_verdict": "Warm", "lead_verdict_reason": "r",
            "budget_score": 5, "authority_score": 5, "need_score": 5, "timeline_score": 5,
            "opening_score": 5, "discovery_score": 5, "pitch_score": 5,
            "objection_handling_score": 5, "closing_score": 5, "punctuality_score": 5,
            "script_compliance": [], "key_points": [], "next_steps": [],
            "overall_tone": "neutral", "is_relevant": True, "relevance_reason": "",
        }

    monkeypatch.setattr(lead_analyzer, "sarvam_extract", capture)
    transcript = {
        "role_mapping": "first_speaker_fallback_v1",
        "turns": [{"role": "AGENT", "content": "a", "speaker_id": "0"},
                  {"role": "USER", "content": "b", "speaker_id": "1"}] * 6,
    }

    result = LeadAnalyzer().analyze(transcript, org_context={"name": "Acme"})

    assert any("SPEAKER ATTRIBUTION WARNING" in p for p in prompts)
    assert "unverified" in (result["relevance_reason"] or "").lower()


def test_a_clean_transcript_gets_no_speaker_warning(monkeypatch):
    """Guard against over-triggering — a caveat on every call is a caveat on
    none."""
    prompts = []

    def capture(_messages, *, schema, tool_name, model=None, max_tokens=None, **kw):
        prompts.append(_messages[0]["content"])
        if tool_name == "record_sentiment":
            return {"turns": []}
        return {
            "lead_verdict": "Warm", "lead_verdict_reason": "r",
            "budget_score": 5, "authority_score": 5, "need_score": 5, "timeline_score": 5,
            "opening_score": 5, "discovery_score": 5, "pitch_score": 5,
            "objection_handling_score": 5, "closing_score": 5, "punctuality_score": 5,
            "script_compliance": [], "key_points": [], "next_steps": [],
            "overall_tone": "neutral", "is_relevant": True, "relevance_reason": "",
        }

    monkeypatch.setattr(lead_analyzer, "sarvam_extract", capture)
    transcript = {
        "role_mapping": "semantic_v1",
        "turns": [{"role": "AGENT", "content": "a", "speaker_id": "0"},
                  {"role": "USER", "content": "b", "speaker_id": "1"}] * 6,
    }

    LeadAnalyzer().analyze(transcript, org_context={"name": "Acme"})

    assert not any("SPEAKER ATTRIBUTION WARNING" in p for p in prompts)


def test_the_timeline_bands_match_the_scale_the_model_now_emits():
    """The four Figma bands were cut for the old free-float output (measured
    mean 0.12 / stdev 0.18). Against the anchored integer scale, -1 ("cautious"
    per the prompt's own anchors) rescales to -0.5 and the old cut points
    rendered it "frustrated" — the turn label and the timeline segment beside it
    disagreeing about the same moment."""
    from app.utils.lead_intelligence import sentiment_label

    assert sentiment_label(-1.0) == "frustrated"   # model score -2
    assert sentiment_label(-0.5) == "cautious"     # model score -1
    assert sentiment_label(0.0) == "neutral"       # model score  0
    assert sentiment_label(0.5) == "interested"    # model score +1
    assert sentiment_label(1.0) == "interested"    # model score +2


def test_the_base_token_budget_clears_the_measured_tail():
    """Measured 2026-09-07 over 22 real generations via the new usage logging:

        budget  8000 -> 8/14 truncated (57%)
        budget 16000 -> 2/8  truncated (25%)

    Successful runs landed anywhere in 4,686..13,964 tokens for the SAME tasks,
    and both stages were seen to exceed 16,000. Unused budget is free (generation
    stops when the model is done) while a truncation costs an entire wasted
    generation plus its billed tokens — so the floor belongs above the tail, not
    near the median."""
    from app.utils.lead_analyzer import _BASE_MAX_TOKENS

    assert _BASE_MAX_TOKENS >= 24000, "must clear the measured >16k tail"


def test_the_escalation_ladder_cannot_exceed_the_models_context():
    """sarvam-105b's context is 128K TOTAL (prompt + hidden reasoning + answer).
    Doubling from a 32000 floor would ask for the whole window on the third
    attempt — an API error instead of the clean truncation the retry path
    expects."""
    from app.utils.lead_analyzer import (
        _BASE_MAX_TOKENS, _MAX_TOKEN_CEILING, _MAX_RETRIES, _TOKEN_ESCALATION,
    )

    budget = _BASE_MAX_TOKENS
    for _ in range(_MAX_RETRIES + 1):
        budget = min(budget * _TOKEN_ESCALATION, _MAX_TOKEN_CEILING)
    assert budget <= _MAX_TOKEN_CEILING <= 120_000


def test_truncation_at_the_ceiling_stops_instead_of_retrying_identically(monkeypatch):
    """At the ceiling a further retry would issue the identical request and
    truncate identically — burning another multi-minute reasoning pass for a
    guaranteed-same result. Fail out and let the caller persist a zeroed,
    retryable analysis instead."""
    from app.utils.lead_analyzer import _MAX_TOKEN_CEILING
    from app.utils.sarvam import SarvamTruncatedError

    attempts = []

    def always_truncates(_messages, *, schema, tool_name, model=None, max_tokens=None, **kw):
        attempts.append(max_tokens)
        raise SarvamTruncatedError("truncated", max_tokens=max_tokens,
                                   completion_tokens=max_tokens)

    monkeypatch.setattr(lead_analyzer, "sarvam_extract", always_truncates)
    monkeypatch.setattr(lead_analyzer.time, "sleep", lambda *_: None)

    try:
        LeadAnalyzer()._call([{"role": "user", "content": "hi"}],
                             {"type": "object"}, "record_analysis")
    except Exception:
        pass

    assert max(attempts) <= _MAX_TOKEN_CEILING, "must never request beyond the ceiling"
    assert len(attempts) <= 3, "must not keep retrying once it is stuck at the ceiling"


def test_a_failed_sentiment_stage_is_omitted_from_the_composite_not_scored_zero():
    """Measured 2026-09-07: one re-run in three came back with an EMPTY sentiment
    arc (every chunk truncated). `sentiment_score` returns 0 for that, which is
    right for drawing an empty ring and wrong for the composite — 0 is the worst
    possible value, so an analysis failure penalised the call exactly like a
    furious prospect. call_score renormalises over the components it is given."""
    from app.utils.lead_intelligence import (
        call_score, sentiment_score, sentiment_score_or_none,
    )

    assert sentiment_score([]) == 0, "the ring still shows an empty circle"
    assert sentiment_score_or_none([]) is None, "the composite must see 'no data'"

    failed_as_zero = call_score(80, 70, sentiment_score([]))
    failed_omitted = call_score(80, 70, sentiment_score_or_none([]))

    assert failed_omitted > failed_as_zero
    assert failed_omitted == call_score(80, 70, None)


def test_a_real_sentiment_reading_is_still_counted():
    """Guard the other direction: a genuinely negative prospect must still drag
    the composite down. Only ABSENT data is omitted, never low data."""
    from app.utils.lead_intelligence import call_score, sentiment_score_or_none

    genuinely_negative = [{"turn": 1, "role": "USER", "score": -1.0}]

    assert sentiment_score_or_none(genuinely_negative) == 0
    assert call_score(80, 70, sentiment_score_or_none(genuinely_negative)) < call_score(80, 70, None)


# ---------------------------------------------------------------------------
# Silent all-zero analysis (found live, 2026-09-07, run 2 of a 3-run measurement)
# ---------------------------------------------------------------------------

def test_an_empty_tool_call_payload_raises_instead_of_zeroing_the_analysis(monkeypatch):
    """Observed live: sarvam-105b emitted a tool call with EMPTY arguments.

    `sarvam_extract` mapped that to `{}`; `_assemble` then filled every score
    with its clamp floor and defaulted the absent `lead_verdict` to "Cold", and
    the pipeline persisted a complete, plausible, entirely fabricated analysis
    with status "completed" — a call that scored 0/100 on every dimension and
    looked exactly like a genuinely terrible call to every screen and aggregate
    that reads it. No exception, no retry, no warning.

    An empty payload is a contract violation and must raise so the retry loop
    re-issues (it IS transient — the surrounding runs of the same call
    succeeded) and, failing that, the call is marked FAILED with a retry banner.
    """
    class _Resp:
        class _Choice:
            finish_reason = "stop"

            class message:
                tool_calls = [type("tc", (), {"function": type(
                    "fn", (), {"arguments": "   "})()})()]
        choices = [_Choice()]
        usage = None

    class _Client:
        class chat:
            @staticmethod
            def completions(**kw):
                return _Resp()

    monkeypatch.setattr(sarvam, "_keys", lambda: ["k"])
    monkeypatch.setattr(sarvam, "_client_for", lambda key: _Client())

    import pytest
    with pytest.raises(ValueError, match="EMPTY arguments"):
        sarvam.sarvam_extract([{"role": "user", "content": "hi"}],
                              schema={"type": "object"}, tool_name="record_analysis")


def test_a_scoring_payload_with_no_verdict_is_logged_not_silently_cold(monkeypatch, caplog):
    """Defence in depth for the same failure: if an incomplete payload ever gets
    past the provider layer, defaulting the verdict to Cold is safe but must
    never be silent — that silence is what made the bug above invisible."""
    import logging

    with caplog.at_level(logging.ERROR, logger="app.utils.lead_analyzer"):
        result = LeadAnalyzer()._assemble({}, [], [], [{"role": "USER", "content": "hi"}])

    assert result["lead_verdict"] == "Cold"
    assert any("NO lead_verdict" in r.message for r in caplog.records), (
        "an incomplete scoring payload must be reported, not silently scored"
    )


# ---------------------------------------------------------------------------
# STT mode (measured 2026-09-07 on real Telugu-English calls)
# ---------------------------------------------------------------------------

def test_stt_mode_is_configurable_and_defaults_to_codemix(monkeypatch):
    """The production path hardcoded mode="transcribe", so SARVAM_STT_MODE was
    dead config — `codemix` could never be switched on however the environment
    was set.

    That mattered: measured on real calls, `transcribe` writes English words
    phonetically in Telugu script ("పర్సోనిక్ సెంటర్" for the client's own
    business name "Personics Center", "అపాయింట్మెంట్" for "appointment",
    "సెవెన్ నుంచి ఫైవ్" for "7 to 5"). `codemix` returns "Hello is this Sapan?"
    where `transcribe` returned "హలో ఈజ్ ది సపన్?" — and leaves genuine Telugu
    in Telugu script."""
    from app.utils.transcription import SarvamTranscriber

    monkeypatch.setattr(transcription_settings, "sarvam_stt_mode", "codemix")
    assert SarvamTranscriber._mode() == "codemix"

    monkeypatch.setattr(transcription_settings, "sarvam_stt_mode", "verbatim")
    assert SarvamTranscriber._mode() == "verbatim", "any non-destructive mode must pass through"


def test_translate_mode_is_still_refused_for_the_stored_transcript(monkeypatch):
    """The original hardcode existed for a real reason: SARVAM_STT_MODE=translate
    would replace the spoken Telugu/Hindi with English in the CANONICAL
    transcript, destroying the source of truth. Loosening the guard to allow
    codemix must not loosen it to allow that."""
    from app.utils.transcription import SarvamTranscriber

    monkeypatch.setattr(transcription_settings, "sarvam_stt_mode", "translate")

    assert SarvamTranscriber._mode() != "translate"
    assert SarvamTranscriber._mode() == SarvamTranscriber._FALLBACK_MODE


def test_the_configured_mode_actually_reaches_the_provider(monkeypatch):
    """Guard the wiring, not just the helper — the bug was that a correct
    setting never reached transcribe_file."""
    import app.utils.sarvam as sarvam_mod
    from app.utils.transcription import SarvamTranscriber

    seen = {}

    def fake_transcribe_file(path, *, mode, with_diarization, num_speakers, language_code):
        seen["mode"] = mode
        return {"turns": [], "full_text": "", "language": "te", "quality": "ok"}

    monkeypatch.setattr(sarvam_mod, "transcribe_file", fake_transcribe_file)
    monkeypatch.setattr(transcription_settings, "sarvam_stt_mode", "codemix")

    SarvamTranscriber().transcribe("/tmp/whatever.mp3")

    assert seen["mode"] == "codemix"


# ---------------------------------------------------------------------------
# Reasoning-provider configuration (default switched to Gemini 2026-09-08)
# ---------------------------------------------------------------------------

def _settings(**over):
    """Build a Settings with the required non-AI fields satisfied, so these
    tests fail only on the provider rules they are actually about."""
    from app.config import Settings

    base = dict(jwt_secret_key="x" * 32, sarvam_api_keys="sk-sarvam")
    base.update(over)
    return Settings(**base)


def test_gemini_provider_without_a_key_refuses_to_boot():
    """The failure this prevents is silent: `gemini_extract` raises "No
    GEMINI_API_KEYS configured" on the FIRST upload, the analyzer swallows it,
    and every call is persisted as a zeroed analysis marked failed. The API
    keeps serving leads and dashboards, so nothing looks broken — scoring just
    stops. Better to refuse to start with a precise message."""
    import pytest

    with pytest.raises(Exception, match="GEMINI_API_KEYS"):
        _settings(reasoning_provider="gemini", gemini_api_keys=None)


def test_gemini_provider_with_a_key_is_accepted():
    s = _settings(reasoning_provider="gemini", gemini_api_keys="gk-1,gk-2")

    assert s.reasoning_provider == "gemini"
    assert s.gemini_model == "gemini-3.5-flash-lite", (
        "full 3.5-flash measured ~5x the cost of flash-lite for no quality gain"
    )


def test_sarvam_provider_needs_no_gemini_key():
    """Staying on Sarvam for analysis must remain a one-variable change — the
    INR-native, India-hosted option is a legitimate choice (forex, DPDP)."""
    s = _settings(reasoning_provider="sarvam", gemini_api_keys=None)

    assert s.reasoning_provider == "sarvam"


def test_speech_to_text_keys_are_required_whichever_brain_is_selected():
    """STT is Sarvam-only regardless of REASONING_PROVIDER. Switching the
    reasoning brain to Gemini does not remove the Sarvam dependency, and a
    deploy that drops SARVAM_API_KEYS would transcribe nothing."""
    import pytest

    with pytest.raises(Exception, match="SARVAM_API_KEYS"):
        _settings(reasoning_provider="gemini", gemini_api_keys="gk-1",
                  sarvam_api_keys=None)


def test_an_unrecognised_provider_is_rejected_not_silently_defaulted():
    """A typo like REASONING_PROVIDER=gemeni used to fall through every
    `== "gemini"` check and silently run Sarvam."""
    import pytest

    with pytest.raises(Exception, match="not recognised"):
        _settings(reasoning_provider="gemeni", gemini_api_keys="gk-1")
