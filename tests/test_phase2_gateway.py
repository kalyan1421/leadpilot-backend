"""Phase 2 — AI gateway and ledger (LeadPilot_Architecture_Audit_and_Target_2026-09-08, §5.2/5.3).

Pins every behaviour the gateway took over from the four modules that used
to each carry their own copy of it: the provider registry, ONE truncation
error, the escalation ladder that now works on Gemini, the circuit breaker,
the per-attempt ledger row with a rupee cost, versioned prompt files with
stable hashes, the single org-context renderer, schema bounds with logged
(never silent) clamping, the generated scoring spec, the bounded STT wait,
and the strict/shim split of analyze_call.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from decimal import Decimal

import pytest

import app.utils.gemini as gemini
import app.utils.lead_analyzer as lead_analyzer
import app.utils.memory_bubble as memory_bubble
import app.utils.precall_brief as precall_brief
import app.utils.sarvam as sarvam
from app.ai import gateway, pricing
from app.ai.errors import AnalysisFailed, CircuitOpenError, GatewayError, SttTimeoutError, TruncatedError
from app.ai.prompts import list_prompts, load_prompt, render_org_context
from app.config import settings
from app.models_llm import LlmGeneration

_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
_MSGS = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]


def _gen(provider="sarvam", **overrides):
    kw = dict(prompt=load_prompt("scoring"), schema=_SCHEMA, messages=_MSGS, input_text="hi",
              stage="score", max_output_tokens=1000)
    kw.update(overrides)
    return gateway.get_provider(provider).generate_structured(**kw)


# ---------------------------------------------------------------------------
# 1. Provider registry
# ---------------------------------------------------------------------------

def test_registry_follows_reasoning_provider_and_accepts_explicit_names(monkeypatch):
    monkeypatch.setattr(settings, "reasoning_provider", "gemini")
    assert gateway.get_provider().name == "gemini"
    monkeypatch.setattr(settings, "reasoning_provider", "sarvam")
    assert gateway.get_provider().name == "sarvam"
    assert gateway.get_provider("GEMINI").name == "gemini"
    assert gateway.get_provider("sarvam") is gateway.get_provider("sarvam"), "adapters are singletons"
    with pytest.raises(ValueError, match="unknown reasoning provider"):
        gateway.get_provider("openai")


def test_the_four_callers_all_go_through_the_registry(monkeypatch):
    """No module may keep its own `if provider == "gemini"` branch."""
    import inspect

    for mod in (lead_analyzer, memory_bubble, precall_brief):
        src = inspect.getsource(mod)
        assert 'provider == "gemini"' not in src, mod.__name__
        assert "gemini_extract(" not in src and "sarvam_extract(" not in src, mod.__name__
    assert 'provider == "gemini"' not in inspect.getsource(sarvam._identify_roles)


# ---------------------------------------------------------------------------
# 2. ONE truncation error
# ---------------------------------------------------------------------------

def test_both_adapters_raise_the_shared_truncated_error(monkeypatch):
    assert issubclass(sarvam.SarvamTruncatedError, TruncatedError)
    assert issubclass(gemini.GeminiTruncatedError, TruncatedError)
    assert gateway.TruncatedError is TruncatedError

    with pytest.raises(TruncatedError):
        gemini._parse({"candidates": [{"content": {"parts": []}, "finishReason": "MAX_TOKENS"}]},
                      effective_max_tokens=4096)

    class _Resp:
        class _Choice:
            finish_reason = "length"

            class message:
                tool_calls = None
                content = None
        choices = [_Choice()]
        usage = type("U", (), {"prompt_tokens": 10, "completion_tokens": 500})()

    class _Client:
        class chat:
            @staticmethod
            def completions(**kw):
                return _Resp()

    monkeypatch.setattr(sarvam, "_keys", lambda: ["k"])
    monkeypatch.setattr(sarvam, "_client_for", lambda key: _Client())
    with pytest.raises(TruncatedError) as exc:
        sarvam.sarvam_extract(_MSGS, schema=_SCHEMA, tool_name="record_analysis", max_tokens=500)
    assert exc.value.max_tokens == 500 and exc.value.completion_tokens == 500


def test_gateway_ladder_reacts_to_the_base_class_from_either_provider(monkeypatch):
    budgets = []

    def truncates_once(messages, **kw):
        budgets.append(kw["max_tokens"])
        if len(budgets) == 1:
            raise TruncatedError("cut", max_tokens=kw["max_tokens"], completion_tokens=kw["max_tokens"])
        return {"ok": True}

    monkeypatch.setattr(sarvam, "sarvam_extract", truncates_once)
    gen = _gen(max_output_tokens=1000, ceiling=4000)
    assert gen.parsed == {"ok": True}
    assert budgets == [1000, 2000]


# ---------------------------------------------------------------------------
# 3. Escalation honours the requested budget on Gemini (no 32,768 floor)
# ---------------------------------------------------------------------------

class _HttpResp:
    def __init__(self, payload, status=200):
        self._payload, self.status_code, self.text = payload, status, json.dumps(payload)

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _gemini_ok(text='{"ok": true}', prompt=100, out=50, thoughts=25):
    return {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": prompt, "candidatesTokenCount": out, "thoughtsTokenCount": thoughts}}


def _gemini_truncated():
    return {"candidates": [{"content": {"parts": []}, "finishReason": "MAX_TOKENS"}],
            "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 8000}}


def test_gemini_honours_the_requested_budget_and_the_ladder_escalates(monkeypatch):
    """Audit A4: the transport floored every request at 32,768, so the memory
    and brief ladders were [32768, 32768, 32768] — three identical doomed
    attempts. The ladder must now be visible on the wire."""
    monkeypatch.setattr(settings, "gemini_api_keys", "k1")
    seen = []
    responses = [_HttpResp(_gemini_truncated()), _HttpResp(_gemini_ok())]

    def fake_post(url, *, json, timeout, headers):
        seen.append(json["generationConfig"]["maxOutputTokens"])
        return responses.pop(0)

    monkeypatch.setattr(gemini.httpx, "post", fake_post)
    monkeypatch.setattr(time, "sleep", lambda *_: None)

    gen = precall_brief.PreCallBriefGenerator()
    gen.provider = "gemini"
    out = gen._call(_MSGS)

    assert out == {"ok": True}
    assert seen == [precall_brief._MAX_TOKENS, precall_brief._MAX_TOKENS * 2]
    assert seen[0] < 32768, "the old transport floor would have hidden the ladder"


def test_gemini_keeps_a_sane_minimum_for_tiny_requests(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_keys", "k1")
    seen = {}

    def fake_post(url, *, json, timeout, headers):
        seen.update(json["generationConfig"])
        return _HttpResp(_gemini_ok())

    monkeypatch.setattr(gemini.httpx, "post", fake_post)
    gemini.gemini_extract(_MSGS, schema=_SCHEMA, max_tokens=500)
    assert seen["maxOutputTokens"] == gemini.MIN_OUTPUT_TOKENS
    assert seen["temperature"] == gateway.EXTRACT_TEMPERATURE, "Gemini no longer hardcodes 0.2"


def test_gemini_transport_reports_usage_for_the_ledger(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_keys", "k1")
    monkeypatch.setattr(gemini.httpx, "post", lambda *a, **k: _HttpResp(_gemini_ok(prompt=300, out=40, thoughts=60)))
    result = gemini.gemini_extract(_MSGS, schema=_SCHEMA, model="gemini-3.5-flash-lite")
    assert result == {"ok": True}
    assert (result.prompt_tokens, result.completion_tokens, result.thinking_tokens) == (300, 40, 60)
    assert result.raw == '{"ok": true}'


# ---------------------------------------------------------------------------
# 4. Circuit breaker
# ---------------------------------------------------------------------------

def test_breaker_opens_after_consecutive_failures_then_half_opens_for_one_probe():
    now = [1000.0]
    b = gateway.CircuitBreaker("t", threshold=3, cooldown=60, clock=lambda: now[0])
    for _ in range(3):
        b.acquire()
        b.record_failure()
    assert b.state == "open"
    with pytest.raises(CircuitOpenError):
        b.acquire()
    now[0] += 61
    b.acquire()                      # the probe
    assert b.state == "half_open"
    with pytest.raises(CircuitOpenError):
        b.acquire()                  # only one probe at a time
    b.record_success()
    assert b.state == "closed" and b.consecutive_failures == 0


def test_breaker_reopens_when_the_probe_fails():
    now = [0.0]
    b = gateway.CircuitBreaker("t", threshold=2, cooldown=10, clock=lambda: now[0])
    for _ in range(2):
        b.acquire()
        b.record_failure()
    now[0] += 11
    b.acquire()
    b.record_failure()
    assert b.state == "open"
    with pytest.raises(CircuitOpenError):
        b.acquire()


def test_gateway_trips_the_breaker_and_refuses_calls_while_open(monkeypatch):
    calls = []

    def always_fails(messages, **kw):
        calls.append(1)
        raise RuntimeError("provider down")

    monkeypatch.setattr(sarvam, "sarvam_extract", always_fails)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    for _ in range(gateway.BREAKER_FAILURE_THRESHOLD):
        with pytest.raises(GatewayError, match="failed after retries"):
            _gen(max_retries=0)
    assert len(calls) == gateway.BREAKER_FAILURE_THRESHOLD
    with pytest.raises(CircuitOpenError):
        _gen(max_retries=0)
    assert len(calls) == gateway.BREAKER_FAILURE_THRESHOLD, "an open breaker must not reach the provider"
    assert gateway.breaker_for("gemini").state == "closed", "breakers are per provider"


def test_truncation_does_not_count_as_a_provider_failure(monkeypatch):
    def truncates(messages, **kw):
        raise TruncatedError("cut", max_tokens=kw["max_tokens"])

    monkeypatch.setattr(sarvam, "sarvam_extract", truncates)
    for _ in range(gateway.BREAKER_FAILURE_THRESHOLD + 1):
        with pytest.raises(GatewayError):
            _gen(max_output_tokens=1000, ceiling=1000)
    assert gateway.breaker_for("sarvam").state == "closed"


# ---------------------------------------------------------------------------
# 5. Retry policy, concurrency cap, timeouts
# ---------------------------------------------------------------------------

def test_transient_failures_back_off_with_jitter_and_are_bounded(monkeypatch):
    slept = []
    attempts = []

    def always_fails(messages, **kw):
        attempts.append(1)
        raise RuntimeError("blip")

    monkeypatch.setattr(sarvam, "sarvam_extract", always_fails)
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))
    # conftest zeroes the back-off for every test (background stubs must not
    # sleep); this test is *about* the back-off, so restore real values.
    monkeypatch.setattr(gateway, "RETRY_BASE_SECONDS", 1.0)
    monkeypatch.setattr(gateway, "RETRY_JITTER_SECONDS", 0.5)
    with pytest.raises(GatewayError):
        _gen()
    assert len(attempts) == gateway.MAX_RETRIES + 1
    assert len(slept) == gateway.MAX_RETRIES, "no sleep after the final attempt"
    assert slept[1] > slept[0] >= gateway.RETRY_BASE_SECONDS, "exponential"
    assert all(s < gateway.RETRY_BASE_SECONDS * 2 ** i + gateway.RETRY_JITTER_SECONDS + 1e-9
               for i, s in enumerate(slept)), "bounded jitter"


def test_semaphore_size_comes_from_env_per_provider(monkeypatch):
    monkeypatch.setenv("AI_MAX_CONCURRENCY_SARVAM", "2")
    monkeypatch.setenv("AI_MAX_CONCURRENCY_GEMINI", "not-a-number")
    gateway.reset_resilience_state()
    assert gateway.max_concurrency("sarvam") == 2
    assert gateway.max_concurrency("gemini") == gateway.DEFAULT_MAX_CONCURRENCY
    sem = gateway.semaphore_for("sarvam")
    assert sem.acquire(blocking=False) and sem.acquire(blocking=False)
    assert not sem.acquire(blocking=False), "third concurrent call must wait"


def test_sarvam_stt_wait_is_bounded_and_raises_a_clear_error(monkeypatch, tmp_path):
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"RIFF")
    seen = {}

    class _Job:
        job_id = "job-1"

        def upload_files(self, **kw):
            pass

        def start(self):
            pass

        def wait_until_complete(self, poll_interval, timeout):
            seen["timeout"] = timeout
            raise TimeoutError("sdk timeout")

    class _Client:
        class speech_to_text_job:
            @staticmethod
            def create_job(**kw):
                return _Job()

    monkeypatch.setattr(sarvam, "_keys", lambda: ["k"])
    monkeypatch.setattr(sarvam, "_client_for", lambda key: _Client())
    with pytest.raises(SttTimeoutError, match="did not complete within"):
        sarvam.transcribe_file(str(audio))
    assert seen["timeout"] == sarvam.STT_WAIT_TIMEOUT_SECONDS > 0


# ---------------------------------------------------------------------------
# 6. Ledger: one row per attempt, with cost
# ---------------------------------------------------------------------------

def test_a_successful_generation_writes_one_ledger_row_with_cost(db_session, monkeypatch):
    monkeypatch.setenv("AI_LEDGER_ENABLED", "1")
    monkeypatch.setattr(sarvam, "sarvam_extract", lambda messages, **kw: gateway.ExtractResult(
        {"ok": True}, raw='{"ok": true}', model="sarvam-105b", prompt_tokens=1_000_000,
        completion_tokens=1_000_000))

    gen = _gen(call_id="call_1", org_id="org_1", max_output_tokens=32000)

    assert gen.cost_inr == Decimal("102.4800")  # 29.28 in + 73.20 out per 1M tokens
    rows = db_session.query(LlmGeneration).all()
    assert len(rows) == 1
    row = rows[0]
    assert (row.call_id, row.org_id, row.stage, row.provider, row.model) == ("call_1", "org_1", "score", "sarvam", "sarvam-105b")
    assert (row.prompt_name, row.prompt_version, row.prompt_sha256) == ("scoring", "v3", load_prompt("scoring").sha256)
    assert (row.prompt_tokens, row.completion_tokens, row.finish_reason, row.attempt) == (1_000_000, 1_000_000, "stop", 1)
    assert Decimal(str(row.cost_inr)) == Decimal("102.4800")
    assert row.raw_response == '{"ok": true}' and row.error is None
    assert row.temperature == gateway.EXTRACT_TEMPERATURE and row.max_output_tokens == 32000


def test_failed_and_truncated_attempts_are_ledgered_too(db_session, monkeypatch):
    monkeypatch.setenv("AI_LEDGER_ENABLED", "1")
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    n = {"calls": 0}

    def flaky(messages, **kw):
        n["calls"] += 1
        if n["calls"] == 1:
            raise RuntimeError("connection reset")
        if n["calls"] == 2:
            raise TruncatedError("cut", max_tokens=kw["max_tokens"], completion_tokens=kw["max_tokens"])
        return {"ok": True}

    monkeypatch.setattr(sarvam, "sarvam_extract", flaky)
    _gen(call_id="c", max_output_tokens=1000, ceiling=4000)
    rows = sorted(db_session.query(LlmGeneration).all(), key=lambda r: r.attempt)
    assert [(r.attempt, r.finish_reason) for r in rows] == [(1, "error"), (2, "length"), (3, "stop")]
    assert "connection reset" in rows[0].error and rows[1].completion_tokens == 1000
    assert [r.max_output_tokens for r in rows] == [1000, 1000, 2000]


def test_a_ledger_failure_never_breaks_the_caller(db_session, monkeypatch, caplog):
    monkeypatch.setenv("AI_LEDGER_ENABLED", "1")
    monkeypatch.setattr(sarvam, "sarvam_extract", lambda messages, **kw: {"ok": True})
    import app.database as app_database

    def boom():
        raise RuntimeError("db is down")

    monkeypatch.setattr(app_database, "SessionLocal", boom)
    with caplog.at_level(logging.WARNING):
        assert _gen().parsed == {"ok": True}
    assert any("llm ledger write failed" in r.message for r in caplog.records)


def test_ledger_is_off_by_default_in_tests_and_context_propagates_through_the_analyzer(db_session, monkeypatch):
    """analyze_call(call_id=...) attaches the id to every row, including the
    ones made on the analyzer's worker threads (scoring + sentiment run in
    parallel)."""
    monkeypatch.setenv("AI_LEDGER_ENABLED", "1")

    def canned(messages, *, schema, tool_name, **kw):
        if tool_name == "record_sentiment":
            return {"turns": [{"turn": 1, "score": 1, "label": "interested", "intent": "buy_signal"}]}
        return {"lead_verdict": "Warm", "budget_score": 5, "authority_score": 5, "need_score": 5,
                "timeline_score": 5, "opening_score": 5, "discovery_score": 5, "pitch_score": 5,
                "objection_handling_score": 5, "closing_score": 5, "punctuality_score": 5,
                "script_compliance": [], "key_points": [], "next_steps": [], "overall_tone": "neutral",
                "is_relevant": True}

    monkeypatch.setattr(sarvam, "sarvam_extract", canned)
    transcript = {"turns": [{"role": "AGENT", "content": "hi"}, {"role": "USER", "content": "price?"}]}
    result = lead_analyzer.analyze_call(transcript, call_id="call_x", org_id="org_y")
    assert result and result["lead_verdict"] == "Warm"
    rows = db_session.query(LlmGeneration).all()
    assert sorted(r.stage for r in rows) == ["score", "sentiment"]
    assert {r.call_id for r in rows} == {"call_x"} and {r.org_id for r in rows} == {"org_y"}


def test_every_generation_logs_the_joinable_line(monkeypatch, caplog):
    monkeypatch.setattr(sarvam, "sarvam_extract", lambda messages, **kw: gateway.ExtractResult(
        {"ok": True}, model="sarvam-105b", prompt_tokens=10, completion_tokens=20))
    with caplog.at_level(logging.INFO, logger="app.ai.gateway"):
        _gen(call_id="c9", stage="memory")
    line = next(r.message for r in caplog.records if r.message.startswith("llm "))
    for key in ("call_id=c9", "stage=memory", "provider=sarvam", "model=sarvam-105b", "tokens=10/20/0",
                "latency_ms=", "cost_inr=", "finish_reason=stop"):
        assert key in line, line


def test_unknown_model_costs_zero_and_warns_once(caplog):
    pricing._warned_unknown.clear()
    with caplog.at_level(logging.WARNING):
        assert pricing.cost_inr("mystery-model", 1000, 1000) == Decimal("0.0000")
        assert pricing.cost_inr("mystery-model", 1000, 1000) == Decimal("0.0000")
    assert sum("no price for model" in r.message for r in caplog.records) == 1
    assert pricing.cost_inr("gemini-3.5-flash-lite", 1_000_000, 500_000, 500_000) == Decimal("266.0000")


# ---------------------------------------------------------------------------
# 7. Prompts as versioned files
# ---------------------------------------------------------------------------

# Changing a prompt's TEXT without bumping its version would silently rescale
# every future score under the same version label. Bump the version and
# update the hash here together.
_PINNED_PROMPTS = {
    "_org_context": ("v2", "8d804f6b767d472906aca34a2af6eb25324f67cb91380455995dc36d62cdb89d"),
    "brief": ("v2", "64c7338761cefc4777fc3d34bb407328e9d8c626fae42398c154b1a6b9504485"),
    "digest": ("v1", "5e5a9d99c9ca98985f5fbab21b0ad0fc16015ac1e7f3de9ce166deea9cedec59"),
    "extract": ("v1", "3f29586a655cd4e4c38263a8e657bc1061f147e975db73792dbe2c8e1b8b637d"),
    "memory": ("v2", "fffb47fd2583a04552ae69a4cc4373652ceb0c4a4dd13c1e4669cb196df64b60"),
    "memory_narrative": ("v1", "999d2c4066a969e66523a7db279cdf515bebeac7ccc53e1a32a331b1cf289f5a"),
    "role_classify": ("v1", "6ff73fb752972fbcb46ded8fd905bf0fdbefded35273d1c9b1a2b620b80a9a68"),
    "scoring": ("v3", "7dd8af13ad23bf22cf6329ac23f69bd7116fc1df1d61f921105ff6c6a28264b5"),
    "sentiment": ("v2", "02dc90b94e407284333d8773ad8258c52fec8219efc667f86825daa31fab75cf"),
}


def test_prompt_hashes_are_stable_and_pinned():
    assert set(list_prompts()) == set(_PINNED_PROMPTS)
    for name, (version, sha) in _PINNED_PROMPTS.items():
        p = load_prompt(name)
        assert p.name == name
        assert (p.version, p.sha256) == (version, sha), (
            f"{name}.md changed — bump `version` in its frontmatter and update _PINNED_PROMPTS")
        assert p.sha256 == hashlib.sha256(p.text.encode("utf-8")).hexdigest()
        assert load_prompt(name) is p, "loaded once, cached"


def test_module_level_prompt_names_are_the_file_bodies():
    assert lead_analyzer._SCORING_SYS == load_prompt("scoring").text
    assert lead_analyzer._SENTIMENT_SYS == load_prompt("sentiment").text
    assert lead_analyzer._DIGEST_SYS == load_prompt("digest").text
    assert precall_brief._BRIEF_SYS == load_prompt("brief").text
    assert memory_bubble._MEMORY_PROMPT == load_prompt("memory").text
    # The memory template still renders (its literal braces are doubled).
    rendered = memory_bubble._MEMORY_PROMPT.format(calls_block="X", shown_desc="every")
    assert '"facts": [' in rendered and "CALLS (oldest first):\nX" in rendered


def test_org_context_has_one_renderer_shared_by_analyzer_and_brief():
    org = {"name": "Personiks", "industry": "cosmetic surgery", "services": ["rhinoplasty"],
           "pricing_min": 0, "pricing_max": 250000, "website_url": "https://p.example",
           "languages": ["Telugu", "English"], "usps": ["board-certified"]}
    analyzer_block = lead_analyzer.LeadAnalyzer._org_context_block(org)
    brief_block = precall_brief.PreCallBriefGenerator._org_block(org)
    assert analyzer_block == brief_block == render_org_context(org)
    assert "Website: https://p.example" in brief_block and "Languages spoken: Telugu, English" in brief_block
    assert "Pricing range: ? - 250000" in brief_block, "pricing_min=0 is a value, not 'not specified'"
    assert "Competitors: not specified" in brief_block
    # Empty cases differ by design, and both go through the same function.
    assert lead_analyzer.LeadAnalyzer._org_context_block(None) == ""
    assert precall_brief.PreCallBriefGenerator._org_block(None).startswith("\n\nORGANISATION CONTEXT: none configured")


def test_role_classifier_prompt_comes_from_the_file(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_keys", None)
    seen = {}

    def capture(messages, **kw):
        seen["system"] = messages[0]["content"]
        return {"agent_speaker": "SPEAKER_1", "confidence": "high"}

    monkeypatch.setattr(sarvam, "sarvam_extract", capture)
    entries = [{"speaker_id": "a", "transcript": "hello from Acme"}, {"speaker_id": "b", "transcript": "who is this"}]
    assert sarvam._infer_agent_speaker(entries, ["a", "b"]) == ("a", "high")
    assert seen["system"] == load_prompt("role_classify").text


# ---------------------------------------------------------------------------
# 8. Schema bounds + logged clamping
# ---------------------------------------------------------------------------

def test_every_score_field_carries_min_max_in_the_schema():
    props = lead_analyzer._SCORING_SCHEMA["properties"]
    for field, (lo, hi) in lead_analyzer.SCORE_BOUNDS.items():
        assert props[field] == {"type": "integer", "minimum": lo, "maximum": hi}, field
    assert lead_analyzer.SCORE_BOUNDS["budget_score"] == (0, 25)
    assert lead_analyzer.SCORE_BOUNDS["opening_score"] == (0, 20)
    assert lead_analyzer.SCORE_BOUNDS["punctuality_score"] == (0, 10)
    turn = lead_analyzer._SENTIMENT_SCHEMA["properties"]["turns"]["items"]["properties"]
    assert turn["score"] == {"type": "integer", "minimum": -2, "maximum": 2}
    bant = memory_bubble._MEMORY_SCHEMA["properties"]["cumulative_bant"]["properties"]
    assert all(bant[d]["properties"]["score"] == {"type": "integer", "minimum": 0, "maximum": 25}
               for d in ("budget", "authority", "need", "timeline"))


def test_gemini_response_schema_keeps_bounds_and_strips_what_gemini_rejects():
    out = gemini.sanitize_response_schema({
        "type": "object", "additionalProperties": False, "$schema": "x",
        "properties": {"s": {"type": "integer", "minimum": 0, "maximum": 25, "examples": [1]}},
    })
    assert out == {"type": "object", "properties": {"s": {"type": "integer", "minimum": 0, "maximum": 25}}}


def test_out_of_range_scores_are_logged_with_field_and_value_before_clamping(caplog):
    with caplog.at_level(logging.WARNING, logger="app.utils.lead_analyzer"):
        assert lead_analyzer._bounded(40, (0, 25), "budget_score") == 25
        assert lead_analyzer._bounded("high", (0, 20), "pitch_score") == 0
        assert lead_analyzer._bounded(float("inf"), (0, 10), "punctuality_score") == 0
        assert lead_analyzer._bounded(17, (0, 20), "opening_score") == 17
    messages = [r.message for r in caplog.records]
    assert any("budget_score=40" in m and "clamped to 25" in m for m in messages)
    assert any("pitch_score='high'" in m and "not numeric" in m for m in messages)
    assert any("punctuality_score=inf" in m and "not finite" in m for m in messages)
    assert not any("opening_score" in m for m in messages), "in-range values are silent"


def test_assemble_uses_the_logged_bounds(caplog):
    payload = {"lead_verdict": "Hot", "budget_score": 99, "authority_score": 25, "need_score": 25,
               "timeline_score": 25, "opening_score": 20, "discovery_score": "n/a", "pitch_score": 20,
               "objection_handling_score": 20, "closing_score": 20, "punctuality_score": 10}
    with caplog.at_level(logging.WARNING, logger="app.utils.lead_analyzer"):
        out = lead_analyzer.LeadAnalyzer()._assemble(payload, [], [], [])
    assert out["bant_breakdown"]["budget"]["score"] == 25 and out["bant_score"] == 100
    assert out["agent_debrief"]["discovery_score"] == 0
    assert any("budget_score=99" in r.message for r in caplog.records)
    assert any("discovery_score='n/a'" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# 9. Failed analysis: typed error, compatibility shim
# ---------------------------------------------------------------------------

def test_strict_analysis_raises_a_typed_error_and_the_shim_returns_none(monkeypatch, caplog):
    def broken(messages, **kw):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(sarvam, "sarvam_extract", broken)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    transcript = {"turns": [{"role": "AGENT", "content": "hi"}, {"role": "USER", "content": "yes"}]}

    with pytest.raises(AnalysisFailed) as exc:
        lead_analyzer.analyze_call_strict(transcript)
    assert "provider exploded" in exc.value.reason and isinstance(exc.value.cause, GatewayError)

    with caplog.at_level(logging.ERROR):
        assert lead_analyzer.analyze_call(transcript) is None
    assert any("Lead analysis failed" in r.message for r in caplog.records)


def test_nothing_to_score_is_an_honest_empty_result_not_a_failure():
    out = lead_analyzer.analyze_call_strict({"turns": [{"role": "AGENT", "content": "voicemail"}]})
    assert out["lead_verdict"] == "Junk" and "never spoke" in out["lead_verdict_reason"]


# ---------------------------------------------------------------------------
# 10. Generated scoring spec must not be stale
# ---------------------------------------------------------------------------

def test_scoring_spec_is_generated_and_up_to_date():
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("gen_scoring_spec", root / "scripts" / "gen_scoring_spec.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    current = (root / "docs" / "SCORING_SPEC.md").read_text(encoding="utf-8")
    assert current == mod.render(), "docs/SCORING_SPEC.md is stale — run: python scripts/gen_scoring_spec.py"
    assert "GENERATED by scripts/gen_scoring_spec.py" in current
    assert load_prompt("scoring").sha256 in current


# ---------------------------------------------------------------------------
# 11. Temperature pin travels through the gateway
# ---------------------------------------------------------------------------

def test_gateway_passes_the_pinned_temperature_unless_overridden(monkeypatch):
    seen = []
    monkeypatch.setattr(sarvam, "sarvam_extract", lambda messages, **kw: (seen.append(kw["temperature"]), {"ok": 1})[1])
    _gen()
    _gen(temperature=0.0)
    assert seen == [gateway.EXTRACT_TEMPERATURE, 0.0]
    assert gateway.EXTRACT_TEMPERATURE == sarvam._EXTRACT_TEMPERATURE == 0.1
