import json

from app.utils import sarvam
from app.utils.transcription import SarvamTranscriber
from app.utils.translation import translate_strings, translate_turns


def test_telugu_turns_use_dedicated_translation_and_preserve_roles(monkeypatch):
    calls = []

    def fake_translate(text, *, source_language_code, target_language_code, mode="modern-colloquial"):
        calls.append((text, source_language_code, target_language_code, mode))
        return {"నమస్కారం": "Hello", "అవును": "Yes"}[text]

    monkeypatch.setattr(sarvam, "sarvam_translate_text", fake_translate)
    turns = [
        {"role": "USER", "speaker_id": "speaker-a", "content": "నమస్కారం"},
        {"role": "AGENT", "speaker_id": "speaker-b", "content": "అవును"},
    ]

    translated = translate_turns(turns, "te", "en")

    assert [turn["content_translated"] for turn in translated] == ["Hello", "Yes"]
    assert [turn["role"] for turn in translated] == ["USER", "AGENT"]
    assert [turn["speaker_id"] for turn in translated] == ["speaker-a", "speaker-b"]
    assert all(call[1:3] == ("te-IN", "en-IN") for call in calls)


def test_translation_batch_leaves_existing_english_unchanged(monkeypatch):
    monkeypatch.setattr(
        sarvam,
        "sarvam_translate_text",
        lambda text, **_: "Please call tomorrow" if text == "రేపు కాల్ చేయండి" else "unexpected",
    )

    assert translate_strings(["రేపు కాల్ చేయండి", "Already English"]) == [
        "Please call tomorrow",
        "Already English",
    ]


def test_diarization_uses_semantic_role_not_first_speaker(monkeypatch, tmp_path):
    payload = {
        "language_code": "te-IN",
        "diarized_transcript": {
            "entries": [
                {
                    "speaker_id": "lead-voice",
                    "transcript": "హలో, ఎవరు మాట్లాడుతున్నారు?",
                    "start_time_seconds": 0,
                },
                {
                    "speaker_id": "agent-voice",
                    "transcript": "నేను ఆసన్ కంపెనీ నుండి మాట్లాడుతున్నాను.",
                    "start_time_seconds": 2,
                },
                {
                    "speaker_id": "lead-voice",
                    "transcript": "సరే, వివరాలు చెప్పండి.",
                    "start_time_seconds": 5,
                },
            ]
        },
    }
    (tmp_path / "result.json").write_text(json.dumps(payload), encoding="utf-8")

    def fake_extract(_messages, *, schema, **_kwargs):
        assert schema["properties"]["agent_speaker"]["enum"] == [
            "SPEAKER_1",
            "SPEAKER_2",
        ]
        return {"agent_speaker": "SPEAKER_2", "confidence": "high"}

    # Force the Sarvam path — without this, _identify_roles prefers Gemini
    # whenever gemini_api_keys is set (e.g. a real key present in a local
    # .env during test runs), silently making a REAL network call instead of
    # exercising fake_extract, and asserting against whatever Gemini happens
    # to answer rather than this test's own fixture.
    monkeypatch.setattr(sarvam.settings, "gemini_api_keys", None)
    monkeypatch.setattr(sarvam, "sarvam_extract", fake_extract)

    transcript = sarvam._parse_diarized(str(tmp_path))

    assert [turn["role"] for turn in transcript["turns"]] == [
        "USER",
        "AGENT",
        "USER",
    ]
    assert transcript["language"] == "te"
    assert transcript["role_mapping"] == "semantic_v1"


def test_diarization_flags_low_confidence_role_mapping(monkeypatch, tmp_path):
    """A classifier answer the model itself rates 'low' confidence must not be
    persisted identically to a confident one — that's exactly how a swapped
    AGENT/USER label goes unnoticed downstream."""
    payload = {
        "language_code": "te-IN",
        "diarized_transcript": {
            "entries": [
                {"speaker_id": "lead-voice", "transcript": "Hello?", "start_time_seconds": 0},
                {"speaker_id": "agent-voice", "transcript": "Hi, calling from Acme.", "start_time_seconds": 2},
            ]
        },
    }
    (tmp_path / "result.json").write_text(json.dumps(payload), encoding="utf-8")

    # Force the Sarvam path (not a real Gemini call) — _identify_roles prefers
    # Gemini whenever gemini_api_keys is set, same isolation the other
    # Sarvam-path tests in this file use.
    monkeypatch.setattr(sarvam.settings, "gemini_api_keys", None)
    monkeypatch.setattr(
        sarvam, "sarvam_extract",
        lambda *a, **k: {"agent_speaker": "SPEAKER_2", "confidence": "low"},
    )

    transcript = sarvam._parse_diarized(str(tmp_path))

    assert transcript["role_mapping"] == "semantic_v1_low_confidence"
    # The classifier's answer is still USED (better than a coin flip) — only
    # the confidence label changes, not the mapping itself.
    assert [turn["role"] for turn in transcript["turns"]] == ["USER", "AGENT"]


def test_stored_transcript_role_repair_preserves_every_turn(monkeypatch):
    turns = [
        {"speaker_id": "lead", "role": "AGENT", "content": "హలో"},
        {"speaker_id": "rep", "role": "USER", "content": "ఆసన్ నుండి మాట్లాడుతున్నాను"},
        {"speaker_id": "lead", "role": "AGENT", "content": "చెప్పండి"},
    ]
    monkeypatch.setattr(sarvam, "_infer_agent_speaker", lambda _entries, _ids: ("rep", "high"))

    repaired = sarvam.reclassify_transcript_roles(turns)

    assert [turn["role"] for turn in repaired] == ["USER", "AGENT", "USER"]
    assert [turn["content"] for turn in repaired] == [
        "హలో",
        "ఆసన్ నుండి మాట్లాడుతున్నాను",
        "చెప్పండి",
    ]


def test_canonical_transcript_is_always_original_language(monkeypatch):
    """The stored transcript must never be an English translation.

    Updated 2026-09-07: this used to assert `mode == "transcribe"`, which pinned
    the IMPLEMENTATION (a hardcoded literal) rather than the invariant in its own
    name. Saaras has several modes that all preserve what was actually said —
    transcribe, codemix, verbatim, translit — and only ONE, `translate`, replaces
    it with English. Pinning the literal meant `codemix` could never be enabled,
    which measurably mattered: in `transcribe` mode English words come back
    spelled phonetically in Telugu script ("పర్సోనిక్ సెంటర్" for the client's
    own business name "Personics Center"). The assertion now pins the invariant:
    whatever mode is configured, it is never the destructive one."""
    received = {}

    def fake_transcribe_file(_path, **kwargs):
        received.update(kwargs)
        return {"turns": [], "language": "te"}

    monkeypatch.setattr(sarvam, "transcribe_file", fake_transcribe_file)

    result = SarvamTranscriber().transcribe("call.m4a")

    assert result["language"] == "te"
    assert received["mode"] != "translate", "the stored transcript must not be translated"
    assert received["language_code"] == "unknown"
    assert received["with_diarization"] is True


def test_a_deployment_setting_cannot_translate_the_canonical_transcript(monkeypatch):
    """The hardcode this replaced existed for a real reason — keep that covered
    explicitly now that the setting is honoured."""
    from app.utils.transcription import settings as transcription_settings

    received = {}

    def fake_transcribe_file(_path, **kwargs):
        received.update(kwargs)
        return {"turns": [], "language": "te"}

    monkeypatch.setattr(sarvam, "transcribe_file", fake_transcribe_file)
    monkeypatch.setattr(transcription_settings, "sarvam_stt_mode", "translate")

    SarvamTranscriber().transcribe("call.m4a")

    assert received["mode"] != "translate"


# ---------------------------------------------------------------------------
# Speaker-role classification: which provider actually answers it
#
# Measured 2026-08-31 on a real 30-turn call: at the shipped max_tokens=500,
# sarvam-105b truncated 5 runs out of 5 (finish_reason=length, no tool call), and
# it still truncated at 2000, 4000 and 8000 — it reasons unboundedly on this task.
# Every one of those failures was swallowed, so role mapping silently degraded to
# "first speaker = agent" — precisely the mistake _infer_agent_speaker exists to
# prevent, and one that hands the analyzer the LEAD's words as the telecaller's.
# ---------------------------------------------------------------------------

_ROLE_SCHEMA = {"type": "object", "properties": {"agent_speaker": {"type": "string"}}}
_ROLE_MSGS = [{"role": "user", "content": "SPEAKER_1: hello"}]


def test_role_classification_prefers_the_provider_that_can_answer(monkeypatch):
    """Gemini returns in ~6s where Sarvam emits nothing at any budget. This step
    blocks the STT pipeline, so it must not be routed by reasoning_provider."""
    monkeypatch.setattr(sarvam.settings, "gemini_api_keys", "key-1")
    monkeypatch.setattr(sarvam.settings, "reasoning_provider", "sarvam")

    def fake_gemini(messages, *, schema, tool_name, max_tokens, **kw):
        return {"agent_speaker": "SPEAKER_2"}

    def unexpected_sarvam(*args, **kwargs):
        raise AssertionError("Sarvam must not be called while Gemini is configured")

    monkeypatch.setattr("app.utils.gemini.gemini_extract", fake_gemini)
    monkeypatch.setattr(sarvam, "sarvam_extract", unexpected_sarvam)

    assert sarvam._identify_roles(_ROLE_MSGS, _ROLE_SCHEMA) == {"agent_speaker": "SPEAKER_2"}


def test_role_classification_still_works_with_no_gemini_configured(monkeypatch):
    """A deployment without GEMINI_API_KEYS must keep classifying, just less
    reliably — never silently stop trying."""
    monkeypatch.setattr(sarvam.settings, "gemini_api_keys", None)
    monkeypatch.setattr(
        sarvam, "sarvam_extract",
        lambda messages, **kw: {"agent_speaker": "SPEAKER_1"},
    )

    assert sarvam._identify_roles(_ROLE_MSGS, _ROLE_SCHEMA) == {"agent_speaker": "SPEAKER_1"}


def test_role_classification_falls_back_to_sarvam_when_gemini_errors(monkeypatch):
    def broken_gemini(messages, *, schema, tool_name, max_tokens, **kw):
        raise RuntimeError("No GEMINI_API_KEYS configured in .env")

    monkeypatch.setattr(sarvam.settings, "gemini_api_keys", "key-1")
    monkeypatch.setattr("app.utils.gemini.gemini_extract", broken_gemini)
    monkeypatch.setattr(
        sarvam, "sarvam_extract",
        lambda messages, **kw: {"agent_speaker": "SPEAKER_1"},
    )

    assert sarvam._identify_roles(_ROLE_MSGS, _ROLE_SCHEMA) == {"agent_speaker": "SPEAKER_1"}


def test_sarvam_truncation_escalates_once_then_gives_up(monkeypatch):
    """Bounded on purpose: each attempt costs 40-90s inside the STT path, and the
    caller's first-speaker fallback is a tolerable degradation where a
    multi-minute upload is not."""
    budgets = []

    def always_truncates(messages, **kw):
        budgets.append(kw["max_tokens"])
        raise sarvam.SarvamTruncatedError("truncated", max_tokens=kw["max_tokens"],
                                          completion_tokens=kw["max_tokens"])

    monkeypatch.setattr(sarvam.settings, "gemini_api_keys", None)
    monkeypatch.setattr(sarvam, "sarvam_extract", always_truncates)

    assert sarvam._identify_roles(_ROLE_MSGS, _ROLE_SCHEMA) is None
    assert budgets == [
        sarvam._ROLE_CLASSIFY_SARVAM_TOKENS,
        sarvam._ROLE_CLASSIFY_SARVAM_TOKENS * sarvam._ROLE_CLASSIFY_ESCALATION,
    ]


def test_a_failed_classification_never_breaks_transcription(monkeypatch):
    """The whole point of the fail-soft: a usable transcript with an unverified
    role mapping beats losing the recording."""
    monkeypatch.setattr(sarvam.settings, "gemini_api_keys", None)
    monkeypatch.setattr(
        sarvam, "sarvam_extract",
        lambda messages, **kw: (_ for _ in ()).throw(RuntimeError("provider down")),
    )

    assert sarvam._identify_roles(_ROLE_MSGS, _ROLE_SCHEMA) is None
    assert _infer_agent_speaker_returns_none_on_failure(monkeypatch) == (None, None)


def _infer_agent_speaker_returns_none_on_failure(monkeypatch):
    entries = [
        {"speaker_id": "a", "transcript": "hello"},
        {"speaker_id": "b", "transcript": "hi there"},
    ]
    return sarvam._infer_agent_speaker(entries, ["a", "b"])
