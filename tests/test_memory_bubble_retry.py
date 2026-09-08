"""Regression cover: MemoryBubbleBuilder.build() used to have no retry
(unlike lead_analyzer.py/precall_brief.py) and returned a minimal-but-truthy
"empty bubble" on any failure — since every caller in app/api/calls.py
guards on `if not bubble: return None` before writing to the DB, that
truthy empty dict sailed past the guard and overwrote a contact's real,
multi-call memory with "no history yet" on a single transient Sarvam error.
Fixed to retry like the other two AI-calling modules, and to return None
(not an empty bubble) so callers correctly skip the write on failure."""

from unittest.mock import patch

import app.utils.memory_bubble as memory_bubble
import app.utils.sarvam as sarvam
import time

# Phase 2 (2026-09-08): every analysis call goes through app.ai.gateway, so the
# stub target is the TRANSPORT (app.utils.sarvam.sarvam_extract) and backoff
# sleeps are the gateway's `time.sleep` — the intent of each test is unchanged.


def _calls(n=1):
    return [
        {"call_id": f"c{i}", "timestamp": "2026-01-01T00:00:00Z", "analysis": {"lead_verdict": "Warm", "bant_score": 60}}
        for i in range(n)
    ]


def test_no_calls_returns_none_not_an_empty_bubble():
    builder = memory_bubble.MemoryBubbleBuilder()
    assert builder.build("priya", []) is None


def test_persistent_failure_retries_then_returns_none():
    call_count = 0

    def _always_fails(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        raise RuntimeError("provider down")

    builder = memory_bubble.MemoryBubbleBuilder()
    with patch.object(sarvam, "sarvam_extract", side_effect=_always_fails), \
         patch("time.sleep"):
        result = builder.build("priya", _calls(3))

    assert result is None
    assert call_count == memory_bubble._MAX_RETRIES + 1, "must retry before giving up, not fail on the first error"


def test_succeeds_after_a_transient_failure():
    call_count = 0
    good_response = {
        "facts": [{"category": "budget", "text": "80L confirmed"}],
        "running_verdict": "Hot",
        "headline": "Ready to close",
    }

    def _fails_once_then_succeeds(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("transient timeout")
        return dict(good_response)

    builder = memory_bubble.MemoryBubbleBuilder()
    with patch.object(sarvam, "sarvam_extract", side_effect=_fails_once_then_succeeds), \
         patch("time.sleep"):
        result = builder.build("priya", _calls(2))

    assert call_count == 2
    assert result is not None
    assert result["contact_key"] == "priya"
    assert result["headline"] == "Ready to close"


def test_a_falsy_but_non_exception_response_also_returns_none():
    """sarvam_extract can return None/empty without raising (e.g. the model
    declined to call the tool) — build() must not crash trying to treat that
    as a real bubble, and must not silently write an empty one either."""
    builder = memory_bubble.MemoryBubbleBuilder()
    with patch.object(sarvam, "sarvam_extract", return_value=None), \
         patch("time.sleep"):
        result = builder.build("priya", _calls(1))
    assert result is None


def test_truncation_escalates_the_budget_instead_of_repeating_the_request(monkeypatch):
    """Measured 2026-08-31 against six real analysed calls: the old flat
    max_tokens=2000 truncated on all three attempts (finish_reason=length,
    completion_tokens=2000), so build() returned None — and since every caller
    guards on `if not bubble`, the contact's memory silently never updated. A
    retry at the same budget cannot help; each one must ask for more room."""
    from app.utils.sarvam import SarvamTruncatedError

    budgets = []

    def truncates_once(*args, **kwargs):
        budgets.append(kwargs["max_tokens"])
        if len(budgets) < 2:
            raise SarvamTruncatedError("truncated", max_tokens=kwargs["max_tokens"],
                                       completion_tokens=kwargs["max_tokens"])
        return {"headline": "Warm prospect", "facts": []}

    monkeypatch.setattr(sarvam, "sarvam_extract", truncates_once)
    monkeypatch.setattr(time, "sleep", lambda *_: None)

    out = memory_bubble.MemoryBubbleBuilder().build("priya", _calls(2))

    assert out is not None and out["headline"] == "Warm prospect"
    assert budgets == [
        memory_bubble._BASE_MAX_TOKENS,
        memory_bubble._BASE_MAX_TOKENS * memory_bubble._TOKEN_ESCALATION,
    ]
