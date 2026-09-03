"""Contract cover for the two reasoning-provider response parsers:
app.utils.sarvam's inline tool-call extraction (inside sarvam_extract) and
app.utils.gemini's _parse(). Both consume a hand-shaped JSON contract from a
third-party API (Sarvam's chat/tool-call response, Gemini's generateContent
response) that this codebase does not control the schema of.

These feed a MINIMAL REALISTIC canned response through the actual parsing
code (not a re-implementation/re-mock of it) so that if Sarvam or Google ever
change their response shape, the failure shows up HERE — immediately and
specifically — instead of mysteriously downstream (e.g. as a blank
LeadAnalysis in production).

Sarvam: sarvam_extract() has no standalone parse function — the tool-call
extraction is inline in its `call(client)` closure — so it's exercised by
monkeypatching `app.utils.sarvam._client_for` to return a minimal fake SDK
client shaped like the real `sarvamai` client (`client.chat.completions(**kw)
-> response.choices[0].message`), and calling the real sarvam_extract().

Gemini: gemini._parse(data) IS the standalone parser — called directly with
canned `generateContent` response bodies.

Also covers app.utils.sarvam._parse_diarized() — the parser for Sarvam's
BATCH STT job output (a directory of downloaded JSON files), which is a
separate contract from the chat/tool-call one above.
"""

import json
import os
import tempfile

import pytest

import app.utils.gemini as gemini
import app.utils.sarvam as sarvam


# ---------------------------------------------------------------------------
# Sarvam: sarvam_extract()'s forced-tool-calling response contract
# ---------------------------------------------------------------------------

class _FakeFunction:
    def __init__(self, arguments):
        self.arguments = arguments


class _FakeToolCall:
    def __init__(self, arguments):
        self.function = _FakeFunction(arguments)


class _FakeMessage:
    def __init__(self, tool_calls=None, content=None):
        self.tool_calls = tool_calls
        self.content = content


class _FakeChoice:
    def __init__(self, message):
        self.message = message


class _FakeCompletionResponse:
    def __init__(self, message):
        self.choices = [_FakeChoice(message)]


class _FakeChatCompletions:
    def __init__(self, response):
        self._response = response

    def __call__(self, **kw):
        return self._response


class _FakeChat:
    def __init__(self, response):
        self.completions = _FakeChatCompletions(response)


class _FakeSarvamClient:
    def __init__(self, response):
        self.chat = _FakeChat(response)


def _stub_sarvam_client(monkeypatch, message: _FakeMessage):
    response = _FakeCompletionResponse(message)
    monkeypatch.setattr(sarvam, "_client_for", lambda key: _FakeSarvamClient(response))


_SCHEMA = {"type": "object", "properties": {"lead_verdict": {"type": "string"}}}


def test_sarvam_extract_parses_tool_call_arguments_as_json_string(monkeypatch):
    """The real sarvamai SDK returns tool arguments as a JSON-encoded string —
    the common case."""
    args_json = json.dumps({"lead_verdict": "Hot", "bant_score": 80})
    _stub_sarvam_client(monkeypatch, _FakeMessage(tool_calls=[_FakeToolCall(args_json)]))

    result = sarvam.sarvam_extract([{"role": "user", "content": "hi"}], schema=_SCHEMA, tool_name="extract")

    assert result == {"lead_verdict": "Hot", "bant_score": 80}


def test_sarvam_extract_accepts_tool_call_arguments_already_parsed(monkeypatch):
    """Defensive: if a future SDK version hands back an already-parsed dict
    instead of a JSON string, extraction must still work."""
    _stub_sarvam_client(monkeypatch, _FakeMessage(tool_calls=[_FakeToolCall({"lead_verdict": "Cold"})]))

    result = sarvam.sarvam_extract([{"role": "user", "content": "hi"}], schema=_SCHEMA, tool_name="extract")

    assert result == {"lead_verdict": "Cold"}


def test_sarvam_extract_falls_back_to_parsing_json_from_plain_content(monkeypatch):
    """If the model answers in `content` instead of calling the forced tool
    (no tool_calls), the fallback must locate and parse the embedded JSON
    object."""
    content = 'Sure, here is the result: {"lead_verdict": "Warm"} — hope that helps.'
    _stub_sarvam_client(monkeypatch, _FakeMessage(tool_calls=None, content=content))

    result = sarvam.sarvam_extract([{"role": "user", "content": "hi"}], schema=_SCHEMA, tool_name="extract")

    assert result == {"lead_verdict": "Warm"}


def test_sarvam_extract_raises_loudly_when_no_tool_call_and_no_parseable_content(monkeypatch):
    """Contract-break case: neither a tool call nor any content at all. This
    must raise immediately and specifically, not return an empty/garbage
    dict that quietly sails through downstream scoring."""
    _stub_sarvam_client(monkeypatch, _FakeMessage(tool_calls=None, content=None))

    with pytest.raises(ValueError, match="no tool_call and no parseable content"):
        sarvam.sarvam_extract([{"role": "user", "content": "hi"}], schema=_SCHEMA, tool_name="extract")


def test_sarvam_extract_prose_fallback_rejects_an_invalid_brace_span(monkeypatch):
    """The prose fallback locates content between the FIRST '{' and LAST '}'
    in free text — if the model discusses more than one JSON-looking snippet
    (e.g. two separate examples), that span is not valid JSON on its own and
    used to raise a raw, uncaught JSONDecodeError instead of the same clear
    "no tool_call and no parseable content" error truly empty content
    already gets."""
    content = 'Two examples: {"a": 1} and separately {"b": 2}'
    _stub_sarvam_client(monkeypatch, _FakeMessage(tool_calls=None, content=content))

    with pytest.raises(ValueError, match="no tool_call and no parseable content"):
        sarvam.sarvam_extract([{"role": "user", "content": "hi"}], schema=_SCHEMA, tool_name="extract")


def test_sarvam_extract_raises_loudly_on_malformed_tool_call_json(monkeypatch):
    """Contract-break case: the tool call arguments string itself is not
    valid JSON (e.g. Sarvam changed how it encodes them, or truncated
    output) — must raise, not silently return a partial/empty dict."""
    _stub_sarvam_client(monkeypatch, _FakeMessage(tool_calls=[_FakeToolCall('{"lead_verdict": "Hot"')]))  # truncated

    with pytest.raises(json.JSONDecodeError):
        sarvam.sarvam_extract([{"role": "user", "content": "hi"}], schema=_SCHEMA, tool_name="extract")


# ---------------------------------------------------------------------------
# Gemini: _parse()'s generateContent response contract
# ---------------------------------------------------------------------------

def _gemini_response(*, candidates=None, prompt_feedback=None):
    data = {}
    if candidates is not None:
        data["candidates"] = candidates
    if prompt_feedback is not None:
        data["promptFeedback"] = prompt_feedback
    return data


def test_gemini_parse_extracts_json_from_a_normal_structured_response():
    data = _gemini_response(candidates=[{
        "content": {"parts": [{"text": '{"lead_verdict": "Hot", "bant_score": 90}'}]},
        "finishReason": "STOP",
    }])

    result = gemini._parse(data)

    assert result == {"lead_verdict": "Hot", "bant_score": 90}


def test_gemini_parse_ignores_thought_parts_and_uses_the_real_answer():
    """Gemini 3's thinking budget can emit `thought: true` parts alongside the
    real answer — these must be excluded, matching the documented contract."""
    data = _gemini_response(candidates=[{
        "content": {"parts": [
            {"text": "reasoning about budget and timeline...", "thought": True},
            {"text": '{"lead_verdict": "Warm"}'},
        ]},
        "finishReason": "STOP",
    }])

    result = gemini._parse(data)

    assert result == {"lead_verdict": "Warm"}


def test_gemini_parse_raises_loudly_when_blocked_with_no_candidates():
    """Contract-break / safety-block case: no candidates at all. Must raise
    with the block reason surfaced, not return an empty dict that gets
    silently persisted as a real (blank) analysis."""
    data = _gemini_response(candidates=[], prompt_feedback={"blockReason": "SAFETY"})

    with pytest.raises(ValueError, match="SAFETY"):
        gemini._parse(data)


def test_gemini_parse_raises_loudly_on_empty_content():
    """Contract-break case: a candidate exists but produced no usable text
    (e.g. the whole budget went to thinking and got cut off at
    finishReason=MAX_TOKENS) — must raise, not return {}."""
    data = _gemini_response(candidates=[{
        "content": {"parts": []},
        "finishReason": "MAX_TOKENS",
    }])

    with pytest.raises(ValueError, match="MAX_TOKENS"):
        gemini._parse(data)


def test_gemini_parse_raises_loudly_on_unparseable_text():
    """Contract-break case: the model's structured-output guarantee is
    violated (freeform prose instead of JSON) — must raise, not silently
    swallow it."""
    data = _gemini_response(candidates=[{
        "content": {"parts": [{"text": "I cannot provide a structured answer for this."}]},
        "finishReason": "STOP",
    }])

    with pytest.raises(ValueError, match="not valid JSON"):
        gemini._parse(data)


def test_gemini_parse_recovers_json_embedded_in_surrounding_text():
    """Same salvage behaviour as the Sarvam content fallback: JSON wrapped in
    prose text should still be extracted."""
    data = _gemini_response(candidates=[{
        "content": {"parts": [{"text": 'Here you go: {"lead_verdict": "Cold"} — done.'}]},
        "finishReason": "STOP",
    }])

    result = gemini._parse(data)

    assert result == {"lead_verdict": "Cold"}


# ---------------------------------------------------------------------------
# Sarvam: _parse_diarized()'s BATCH STT JOB response contract (a separate
# contract from the chat/tool-call one above — this is what transcribe_file()
# downloads and reads after the diarization job completes).
# ---------------------------------------------------------------------------

def _write_job_output(tmp_path, payload: dict) -> str:
    out_dir = tmp_path / "sarvam_stt_out"
    out_dir.mkdir()
    with open(out_dir / "result.json", "w", encoding="utf-8") as f:
        json.dump(payload, f)
    return str(out_dir)


def test_parse_diarized_extracts_turns_from_a_realistic_two_speaker_job_output(monkeypatch, tmp_path):
    """Minimal realistic shape of a completed Sarvam batch diarization job."""
    payload = {
        "language_code": "en-IN",
        "diarized_transcript": {
            "entries": [
                {"speaker_id": "spk_0", "transcript": "Hello, this is Raj calling from Acme Corporation today.", "start_time_seconds": 0.0},
                {"speaker_id": "spk_1", "transcript": "Hi Raj, yes go ahead, I have a few minutes free.", "start_time_seconds": 4.5},
                {"speaker_id": "spk_0", "transcript": "We offer premium plans starting at five thousand rupees monthly.", "start_time_seconds": 9.0},
            ]
        },
    }
    out_dir = _write_job_output(tmp_path, payload)
    # Two speakers -> _infer_agent_speaker calls sarvam_extract for role
    # classification; stub it rather than hitting the network. The classifier's
    # schema constrains the answer to the synthetic "SPEAKER_N" labels
    # (SPEAKER_1 = first speaker encountered = spk_0 here), not the raw
    # speaker_id — see _infer_agent_speaker's `labels` mapping.
    monkeypatch.setattr(sarvam, "sarvam_extract", lambda *a, **k: {"agent_speaker": "SPEAKER_1", "confidence": "high"})

    result = sarvam._parse_diarized(out_dir)

    assert result["language"] == "en"
    assert result["role_mapping"] == "semantic_v1"
    assert len(result["turns"]) == 3
    assert [t["role"] for t in result["turns"]] == ["AGENT", "USER", "AGENT"]
    assert result["turns"][0]["timestamp"] == "00:00"
    assert result["turns"][1]["timestamp"] == "00:04"
    assert result["quality"] == "ok"
    assert "Raj" in result["full_text"]


def test_parse_diarized_returns_a_clear_error_when_the_job_produced_no_output_files():
    with tempfile.TemporaryDirectory() as empty_dir:
        result = sarvam._parse_diarized(empty_dir)

    assert result["turns"] == []
    assert result["quality"] == "failed"
    assert result["error"] == "no Sarvam output json"


def test_parse_diarized_returns_a_clear_error_on_a_corrupted_output_file(tmp_path):
    """A truncated/corrupted download (network blip mid-download_outputs, disk
    full, etc.) must degrade to the same clear failed-quality shape as "no
    output files" — not raise a raw JSONDecodeError up through
    transcribe_file() -> _run_with_rotation() into the caller's generic
    exception handler."""
    out_dir = tmp_path / "job_output"
    out_dir.mkdir()
    (out_dir / "result.json").write_text("{not valid json", encoding="utf-8")

    result = sarvam._parse_diarized(str(out_dir))

    assert result["turns"] == []
    assert result["quality"] == "failed"
    assert "corrupt Sarvam output json" in result["error"]


def test_parse_diarized_raises_loudly_on_an_unrecognized_output_shape(tmp_path):
    """Contract-break case: if Sarvam renames/restructures the batch job's output
    JSON (e.g. `diarized_transcript` -> something else, with no `transcript`
    fallback either), _parse_diarized must raise instead of silently degrading to
    an empty entries list — which would otherwise be indistinguishable from a
    genuinely silent recording."""
    payload = {"language_code": "en-IN", "diarization_result": {"segments": [
        {"speaker": "spk_0", "text": "this uses a hypothetically renamed schema"},
    ]}}
    out_dir = _write_job_output(tmp_path, payload)

    with pytest.raises(RuntimeError, match="Sarvam STT response shape not recognized"):
        sarvam._parse_diarized(out_dir)


def test_parse_diarized_handles_a_completed_but_empty_job_without_crashing(tmp_path):
    """A job that completed with zero diarized entries and no fallback
    transcript text (e.g. the recording really was silence) must degrade to
    an empty, well-shaped result rather than raising/crashing."""
    payload = {"language_code": "en-IN", "diarized_transcript": {"entries": []}}
    out_dir = _write_job_output(tmp_path, payload)

    result = sarvam._parse_diarized(out_dir)

    assert result["turns"] == []
    assert result["quality"] == "failed"
    assert result["full_text"] == ""
