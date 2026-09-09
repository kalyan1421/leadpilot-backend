"""Regression cover for the pre-call brief pipeline, from the production
failure logged as:

    WARNING precall_brief attempt 1/2/3 failed: Sarvam returned no tool_call
            and no parseable content
    ERROR   Pre-call brief generation failed for 'kalyan'

Two independent defects produced that log line, and each is pinned here:

1. TRUNCATION. sarvam-105b is a reasoning model — hidden reasoning tokens come
   out of the same max_tokens budget as the answer. The brief was requested with
   max_tokens=1500, which the reasoning phase consumed entirely, so the response
   came back finish_reason=length with NO tool call and NO content. The old error
   text described the symptom ("no tool_call and no parseable content") and sent
   debugging toward the schema/provider instead of the budget.

2. BLOCKING. Generation is a single ~60-90s reasoning call, and it ran inline
   inside GET /api/leads/{contact_key}. The mobile client gives up on any request
   after 20s (ApiConfig.timeout), so merely fixing the budget would have turned a
   6s "no script" into a lead-detail screen that never loads at all. The request
   path must schedule generation and return whatever brief it already has.
"""

import pytest

import app.utils.sarvam as sarvam
from app.services import memory
from app.workers import locks
from app.utils.precall_brief import _MAX_TOKENS
from app.utils.sarvam import SarvamTruncatedError
import time


# ---------------------------------------------------------------------------
# 1. Truncation must be reported as truncation
# ---------------------------------------------------------------------------

class _Msg:
    def __init__(self, tool_calls=None, content=None):
        self.tool_calls = tool_calls
        self.content = content


class _ToolCall:
    def __init__(self, arguments):
        self.function = type("F", (), {"arguments": arguments})()


class _Choice:
    def __init__(self, message, finish_reason=None):
        self.message = message
        self.finish_reason = finish_reason


class _Usage:
    def __init__(self, completion_tokens):
        self.completion_tokens = completion_tokens


class _Response:
    def __init__(self, choice, usage=None):
        self.choices = [choice]
        self.usage = usage


class _Client:
    def __init__(self, response, seen):
        self._response = response
        self._seen = seen

        class _Chat:
            def __init__(inner, outer):
                inner.completions = lambda **kw: (seen.append(kw), outer._response)[1]

        self.chat = _Chat(self)


def _stub(monkeypatch, response):
    seen = []
    monkeypatch.setattr(sarvam, "_client_for", lambda key: _Client(response, seen))
    monkeypatch.setattr(sarvam, "_keys", lambda: ["test-key"])
    return seen


def test_sarvam_extract_names_truncation_when_budget_runs_out(monkeypatch):
    """finish_reason=length with an empty message is a TOO-SMALL max_tokens, and
    the error must say so — retrying the identical request cannot help."""
    response = _Response(
        _Choice(_Msg(tool_calls=None, content=None), finish_reason="length"),
        usage=_Usage(completion_tokens=1500),
    )
    _stub(monkeypatch, response)

    with pytest.raises(ValueError) as exc:
        sarvam.sarvam_extract(
            [{"role": "user", "content": "hi"}],
            schema={"type": "object"}, tool_name="record_precall_brief", max_tokens=1500,
        )

    message = str(exc.value)
    assert "truncated" in message
    assert "max_tokens=1500" in message
    assert "record_precall_brief" in message


def test_half_written_tool_arguments_are_classified_as_truncation(monkeypatch):
    """Running out of room ALSO shows up as a present-but-unparseable tool call:
    the model started emitting arguments and was cut mid-JSON. Observed live at
    max_tokens=8000. That has to escalate the budget like any other truncation,
    not surface as a generic JSON error the caller blindly retries."""
    response = _Response(
        _Choice(_Msg(tool_calls=[_ToolCall('{"opening_line": "Hi Kalyan", "steps": [{"title": "Gre')]),
                finish_reason="length"),
        usage=_Usage(completion_tokens=8000),
    )
    _stub(monkeypatch, response)

    with pytest.raises(SarvamTruncatedError):
        sarvam.sarvam_extract(
            [{"role": "user", "content": "hi"}],
            schema={"type": "object"}, tool_name="record_precall_brief", max_tokens=8000,
        )


def test_malformed_tool_arguments_that_did_not_truncate_still_raise_json_error(monkeypatch):
    """Guard the other side of that classification: a broken payload from a
    generation that FINISHED is a real contract break with Sarvam, and must not
    be laundered into "just needs a bigger budget"."""
    import json as _json

    response = _Response(
        _Choice(_Msg(tool_calls=[_ToolCall('{"opening_line": "Hi"')]), finish_reason="tool_calls"),
        usage=_Usage(completion_tokens=42),
    )
    _stub(monkeypatch, response)

    with pytest.raises(_json.JSONDecodeError):
        sarvam.sarvam_extract(
            [{"role": "user", "content": "hi"}],
            schema={"type": "object"}, tool_name="record_precall_brief", max_tokens=8000,
        )


def test_precall_brief_budget_covers_a_real_generation():
    """A measured brief (org KB + contact memory + follow-up note) spends ~4.8k
    completion tokens on reasoning + tool arguments. The budget must clear that
    with headroom, not sit under it as 1500 did."""
    assert _MAX_TOKENS >= 6000


def test_truncation_escalates_the_budget_instead_of_repeating_the_request(monkeypatch):
    """Reasoning length is not stable run-to-run — the same prompt measured 4.8k
    tokens once and blew past 8k the next time. A retry at the SAME budget can
    only truncate again (and costs another ~60-90s), so each retry must ask for
    more room."""
    import app.utils.precall_brief as pb

    budgets = []

    def fake_extract(messages, *, schema, tool_name, model, max_tokens, **kw):
        budgets.append(max_tokens)
        if len(budgets) < 2:
            raise SarvamTruncatedError("truncated", max_tokens=max_tokens, completion_tokens=max_tokens)
        return {"opening_line": "hi", "key_points": [], "steps": [], "checklist": []}

    monkeypatch.setattr(sarvam, "sarvam_extract", fake_extract)
    monkeypatch.setattr(time, "sleep", lambda *_: None)

    result = pb.PreCallBriefGenerator()._call([{"role": "user", "content": "hi"}])

    assert result["opening_line"] == "hi"
    assert budgets == [_MAX_TOKENS, _MAX_TOKENS * 2]


# ---------------------------------------------------------------------------
# 2. The request path must never block on generation
# ---------------------------------------------------------------------------

class _Bubble:
    def __init__(self, brief=None, total_calls=0, snapshot=None, generated_at=None):
        self.pre_call_brief = brief
        self.total_calls = total_calls
        self.pre_call_brief_total_calls = snapshot
        self.pre_call_brief_generated_at = generated_at


@pytest.fixture(autouse=True)
def _clear_job_state():
    """Fresh in-process brief locks for every test (the in-flight guard and the
    failure cooldown live in app.workers.locks since Phase 1)."""
    from app.workers import locks

    locks.use(locks.LocalLock())
    yield
    locks.use(None)


def _set_cooldown(org_id, contact_key):
    locks.get_lock().acquire(memory.brief_lock_key("cooldown", org_id, contact_key), 10 ** 6)


def _capture_scheduling(monkeypatch):
    """Replace the task dispatch with a recorder — the scheduling decision is
    what's under test, not the worker itself."""
    started = []
    monkeypatch.setattr(memory, "enqueue", lambda task, *args, **kwargs: started.append(args))
    return started


def test_fresh_brief_is_served_from_cache_without_scheduling(monkeypatch):
    started = _capture_scheduling(monkeypatch)
    bubble = _Bubble(brief={"opening_line": "hi"}, total_calls=3, snapshot=3)

    result = memory.get_or_build_precall_brief(
        None, "org-1", "9063290012", bubble, None, "kalyan", "hot")

    assert result["status"] == "ready"
    assert result["brief"] == {"opening_line": "hi"}
    assert started == []


def test_stale_brief_is_served_immediately_while_regenerating(monkeypatch):
    """A call landed since the brief was built. The telecaller gets the previous
    script NOW rather than waiting a minute (or timing out) for a new one."""
    started = _capture_scheduling(monkeypatch)
    bubble = _Bubble(brief={"opening_line": "old"}, total_calls=4, snapshot=3)

    result = memory.get_or_build_precall_brief(
        None, "org-1", "9063290012", bubble, None, "kalyan", "hot")

    assert result["status"] == "generating"
    assert result["brief"] == {"opening_line": "old"}
    assert len(started) == 1


def test_missing_brief_returns_none_and_schedules_one_job(monkeypatch):
    started = _capture_scheduling(monkeypatch)

    first = memory.get_or_build_precall_brief(
        None, "org-1", "9063290012", None, None, "kalyan", None)
    # Pre-Call screen reopened / pulled to refresh while the first job runs.
    second = memory.get_or_build_precall_brief(
        None, "org-1", "9063290012", None, None, "kalyan", None)

    assert first["brief"] is None and first["status"] == "generating"
    assert second["status"] == "generating"
    assert len(started) == 1, "a re-open must not start a second paid generation"


def test_failed_generation_is_not_retried_on_every_screen_open(monkeypatch):
    started = _capture_scheduling(monkeypatch)
    _set_cooldown("org-1", "9063290012")

    result = memory.get_or_build_precall_brief(
        None, "org-1", "9063290012", None, None, "kalyan", None)

    assert result["brief"] is None
    assert started == [], "a standing failure must back off, not re-fire per request"


def test_explicit_rebuild_overrides_the_failure_cooldown(monkeypatch):
    started = _capture_scheduling(monkeypatch)
    _set_cooldown("org-1", "9063290012")

    memory.get_or_build_precall_brief(
        None, "org-1", "9063290012", None, None, "kalyan", None, force=True)

    assert len(started) == 1
