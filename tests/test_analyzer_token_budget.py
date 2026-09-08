"""Regression cover: sarvam-105b truncation used to fail call analysis outright.

Measured against a real recording captured by the telecaller app on 2026-08-31 —
a THREE-turn, 21-word call ("Ya thank you sir. We will get back to you.") — the
analyzer's flat `max_tokens=4000` came back `finish_reason=length,
completion_tokens=4000` with no tool call at all. sarvam-105b is a reasoning
model: hidden reasoning tokens come out of the same budget as the answer, so it
spent the lot thinking and never emitted a byte of output.

The retry loop then re-issued the IDENTICAL request twice more and truncated
identically each time, so `analyze_call` returned None and the pipeline marked
the call `analyse/failed` — "Analyzer returned None (see logs: reasoning-provider
call failed)". Short calls failed just as reliably as long ones, so this was not
a "long transcript" edge case.

Fix: start higher and ESCALATE the budget on truncation instead of repeating a
doomed request. Same root cause and remedy as utils/precall_brief.py — these
tests exist so a future budget "cleanup" cannot quietly restore the failure.
"""

import pytest

import app.utils.lead_analyzer as lead_analyzer
from app.utils.lead_analyzer import _BASE_MAX_TOKENS, LeadAnalyzer
from app.utils.sarvam import SarvamTruncatedError
import app.utils.sarvam as sarvam
import time

# Phase 2 (2026-09-08): every analysis call goes through app.ai.gateway, so the
# stub target is the TRANSPORT (app.utils.sarvam.sarvam_extract) and backoff
# sleeps are the gateway's `time.sleep` — the intent of each test is unchanged.

_SCHEMA = {"type": "object", "properties": {"lead_verdict": {"type": "string"}}}


def test_base_budget_clears_a_measured_real_call():
    """4000 truncated on a 21-word transcript; the floor must sit well above it."""
    assert _BASE_MAX_TOKENS >= 8000


def test_truncation_escalates_the_budget_instead_of_repeating_the_request(monkeypatch):
    budgets = []

    def fake_extract(messages, *, schema, tool_name, model, max_tokens, **kw):
        budgets.append(max_tokens)
        if len(budgets) < 2:
            raise SarvamTruncatedError("truncated", max_tokens=max_tokens,
                                       completion_tokens=max_tokens)
        return {"lead_verdict": "Warm"}

    monkeypatch.setattr(sarvam, "sarvam_extract", fake_extract)
    monkeypatch.setattr(time, "sleep", lambda *_: None)

    result = LeadAnalyzer()._call([{"role": "user", "content": "hi"}], _SCHEMA, "record_analysis")

    assert result == {"lead_verdict": "Warm"}
    assert budgets == [_BASE_MAX_TOKENS, _BASE_MAX_TOKENS * 2], (
        "a retry at the same budget can only truncate again"
    )


def test_a_truncating_provider_is_eventually_given_up_on(monkeypatch):
    """Escalation is bounded — it must not loop forever on a provider that
    truncates at every budget.

    Updated 2026-09-07: this used to assert exactly `_MAX_RETRIES + 1` attempts,
    which baked in the assumption that the ladder always runs to its full count.
    It no longer does. With the floor raised to a measured 32000, doubling twice
    would ask for 128000 — sarvam-105b's ENTIRE 128K context, prompt included —
    so the ladder is capped at `_MAX_TOKEN_CEILING`, and once an attempt has
    truncated AT that ceiling a further retry would be the identical request with
    an identical outcome, costing another multi-minute reasoning pass for
    nothing. Stopping there is strictly better, so the assertion now pins the
    intent (bounded, monotonic, never beyond the ceiling) rather than a
    particular attempt count."""
    attempts = []

    def always_truncates(messages, *, schema, tool_name, model, max_tokens, **kw):
        attempts.append(max_tokens)
        raise SarvamTruncatedError("truncated", max_tokens=max_tokens,
                                   completion_tokens=max_tokens)

    monkeypatch.setattr(sarvam, "sarvam_extract", always_truncates)
    monkeypatch.setattr(time, "sleep", lambda *_: None)

    with pytest.raises(RuntimeError, match="failed after retries"):
        LeadAnalyzer()._call([{"role": "user", "content": "hi"}], _SCHEMA, "record_analysis")

    assert 0 < len(attempts) <= lead_analyzer._MAX_RETRIES + 1, "must be bounded"
    assert attempts == sorted(attempts), "each attempt must ask for more room, never less"
    assert max(attempts) <= lead_analyzer._MAX_TOKEN_CEILING, (
        "must never request more than the ceiling — that is an API error, not a truncation"
    )
    assert len(set(attempts)) == len(attempts), (
        "must never repeat a budget: an identical request can only truncate identically"
    )


def test_an_ordinary_failure_still_backs_off_rather_than_escalating(monkeypatch):
    """A network blip is transient and deserves a pause; a truncation is not and
    must not be given one. Conflating them either wastes a minute per attempt or
    hammers a struggling provider."""
    budgets = []
    slept = []

    def flaky(messages, *, schema, tool_name, model, max_tokens, **kw):
        budgets.append(max_tokens)
        if len(budgets) < 2:
            raise RuntimeError("connection reset")
        return {"lead_verdict": "Hot"}

    monkeypatch.setattr(sarvam, "sarvam_extract", flaky)
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))

    result = LeadAnalyzer()._call([{"role": "user", "content": "hi"}], _SCHEMA, "record_analysis")

    assert result == {"lead_verdict": "Hot"}
    assert budgets == [_BASE_MAX_TOKENS, _BASE_MAX_TOKENS], "budget must not grow on a non-truncation"
    assert slept, "a transient failure must back off"
