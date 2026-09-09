"""Phase 6 — cost/latency metrics over the LLM ledger (app/services/ai_metrics.py).

The audit's §5.5 loop table asks for `SELECT stage, AVG(cost_inr), P95(latency_ms)
FROM llm_generations GROUP BY date, stage` on a founder-visible page. These
tests pin the aggregation on SQLite (the suite's engine): sums, rates, the
Python p95 that mirrors Postgres percentile_cont, the per-call breakdown,
the 7-day -> 30-day projection with STT added from transcript length, and
that a second org's rows never leak into the first's numbers.
"""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.models import AudioCall, Organization, User
from app.models_llm import LlmGeneration
from app.services import ai_metrics

NOW = datetime(2026, 9, 9, 12, 0, tzinfo=timezone.utc)


def _org(db, name="Acme"):
    org = Organization(id=str(uuid.uuid4()), name=name, slug=f"{name.lower()}-{uuid.uuid4().hex[:6]}")
    db.add(org)
    db.commit()
    return org


def _user(db, org_id, name="TC"):
    u = User(id=str(uuid.uuid4()), org_id=org_id, email=f"{uuid.uuid4().hex[:8]}@x.com",
             hashed_password="x", name=name, role="telecaller", is_active=True)
    db.add(u)
    db.commit()
    return u


def _gen(db, org_id, *, stage="score", call_id=None, cost="1.5", latency=1000, when=NOW,
         finish="stop", prompt_tokens=100, completion_tokens=50, thinking=0, attempt=1, model="sarvam-105b"):
    row = LlmGeneration(
        org_id=org_id, call_id=call_id, stage=stage, provider="sarvam", model=model,
        prompt_name="scoring", prompt_version="v3", prompt_sha256="0" * 64, temperature=0.1,
        max_output_tokens=8000, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
        thinking_tokens=thinking, latency_ms=latency, cost_inr=Decimal(cost), finish_reason=finish,
        attempt=attempt, raw_response="{}", created_at=when,
    )
    db.add(row)
    db.commit()
    return row


def _call(db, org_id, telecaller_id=None, last_ts="02:00", when=NOW, call_id=None):
    call = AudioCall(
        call_id=call_id or f"call_{uuid.uuid4().hex[:8]}", org_id=org_id, telecaller_id=telecaller_id,
        transcript={"turns": [{"role": "agent", "content": "hi", "timestamp": "00:01"},
                              {"role": "user", "content": "bye", "timestamp": last_ts}]},
        audio_file_url="local://x.mp3", created_at=when, timestamp=when,
    )
    db.add(call)
    db.commit()
    return call


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("values,q,expected", [
    ([], 0.95, None),
    ([7], 0.95, 7.0),
    ([10, 20, 30, 40, 100], 0.95, 88.0),        # 0.95*4 = 3.8 -> 40 + 0.8*(100-40)
    ([100, 10, 30, 20, 40], 0.5, 30.0),         # order-insensitive
    ([1, 2, 3, 4], 0.95, 3.85),
])
def test_percentile_matches_percentile_cont_semantics(values, q, expected):
    got = ai_metrics.percentile(values, q)
    assert got == pytest.approx(expected) if expected is not None else got is None


@pytest.mark.parametrize("transcript,seconds", [
    ({"turns": [{"timestamp": "02:30"}]}, 150.0),
    ({"turns": [{"timestamp": "1:02:03"}]}, 3723.0),
    ({"turns": [{"timestamp": "00:05.5"}]}, 5.5),
    ({"turns": [{"timestamp": 42}]}, 42.0),
    ({"turns": [{"timestamp": "garbage"}]}, 0.0),
    ({"turns": []}, 0.0),
    (None, 0.0),
    ("not a dict", 0.0),
])
def test_transcript_duration_from_last_turn_timestamp(transcript, seconds):
    assert ai_metrics.transcript_duration_seconds(transcript) == seconds


# ---------------------------------------------------------------------------
# daily_cost
# ---------------------------------------------------------------------------

def test_daily_cost_aggregates_per_day_and_stage_with_p95_on_sqlite(db_session):
    org = _org(db_session)
    today = NOW
    yesterday = NOW - timedelta(days=1)
    # five score generations today: latencies 10..100 -> p95 = 88 (see percentile test)
    for lat, cost in zip((10, 20, 30, 40, 100), ("1.0", "1.0", "1.0", "1.0", "2.5")):
        _gen(db_session, org.id, latency=lat, cost=cost, when=today)
    # one truncated + one errored sentiment generation today
    _gen(db_session, org.id, stage="sentiment", latency=500, cost="0.25", finish="length", when=today)
    _gen(db_session, org.id, stage="sentiment", latency=700, cost="0", finish="error", when=today, attempt=2)
    # yesterday: a single memory row
    _gen(db_session, org.id, stage="memory", latency=3000, cost="0.5", when=yesterday, thinking=10)
    # outside the window
    _gen(db_session, org.id, stage="score", latency=1, cost="999", when=NOW - timedelta(days=40))

    report = ai_metrics.daily_cost(db_session, org.id, days=30, now=NOW)

    rows = {(r["day"], r["stage"]): r for r in report["rows"]}
    assert set(rows) == {("2026-09-09", "score"), ("2026-09-09", "sentiment"), ("2026-09-08", "memory")}

    score = rows[("2026-09-09", "score")]
    assert score["calls"] == 5
    assert score["cost_inr"] == pytest.approx(6.5)
    assert score["tokens"] == 5 * 150
    assert score["avg_latency_ms"] == pytest.approx(40.0)
    assert score["p95_latency_ms"] == pytest.approx(88.0)
    assert score["truncation_rate"] == 0.0 and score["error_rate"] == 0.0

    sent = rows[("2026-09-09", "sentiment")]
    assert sent["calls"] == 2
    assert sent["truncation_rate"] == 0.5 and sent["error_rate"] == 0.5
    assert sent["p95_latency_ms"] == pytest.approx(690.0)   # 500 + 0.95*(700-500)

    mem = rows[("2026-09-08", "memory")]
    assert mem["tokens"] == 160 and mem["p95_latency_ms"] == 3000.0

    assert report["totals"]["calls"] == 8
    assert report["totals"]["cost_inr"] == pytest.approx(7.25)
    assert report["totals"]["by_stage"]["score"] == {"calls": 5, "cost_inr": 6.5}
    assert report["rows"] == sorted(report["rows"], key=lambda r: (r["day"], r["stage"]))


def test_daily_cost_is_empty_for_an_org_with_no_ledger_rows(db_session):
    org = _org(db_session)
    report = ai_metrics.daily_cost(db_session, org.id, days=7, now=NOW)
    assert report["rows"] == [] and report["totals"] == {"calls": 0, "cost_inr": 0.0, "by_stage": {}}


def test_daily_cost_never_counts_another_orgs_rows(db_session):
    a, b = _org(db_session, "A"), _org(db_session, "B")
    _gen(db_session, a.id, cost="1.0")
    _gen(db_session, b.id, cost="50.0")
    _gen(db_session, None, cost="50.0")   # unscoped legacy row: nobody's

    assert ai_metrics.daily_cost(db_session, a.id, now=NOW)["totals"]["cost_inr"] == 1.0
    assert ai_metrics.daily_cost(db_session, b.id, now=NOW)["totals"]["cost_inr"] == 50.0


# ---------------------------------------------------------------------------
# per_call_cost
# ---------------------------------------------------------------------------

def test_per_call_cost_lists_every_attempt_without_the_raw_response(db_session):
    org = _org(db_session)
    _gen(db_session, org.id, call_id="call_x", stage="score", cost="1.25", latency=1000, finish="length", attempt=1)
    _gen(db_session, org.id, call_id="call_x", stage="score", cost="2.50", latency=2000, attempt=2)
    _gen(db_session, org.id, call_id="call_x", stage="sentiment", cost="0.25", latency=300)
    _gen(db_session, org.id, call_id="call_other", cost="9.0")

    report = ai_metrics.per_call_cost(db_session, org.id, "call_x")

    assert [(g["stage"], g["attempt"], g["finish_reason"]) for g in report["generations"]] == [
        ("score", 1, "length"), ("score", 2, "stop"), ("sentiment", 1, "stop")]
    assert report["totals"] == {"generations": 3, "cost_inr": 4.0, "latency_ms": 3300, "tokens": 450}
    assert all("raw_response" not in g and g["raw_response_chars"] == 2 for g in report["generations"])


def test_per_call_cost_is_org_scoped(db_session):
    a, b = _org(db_session, "A"), _org(db_session, "B")
    _gen(db_session, b.id, call_id="call_x", cost="9.0")
    assert ai_metrics.per_call_cost(db_session, a.id, "call_x")["totals"]["generations"] == 0


# ---------------------------------------------------------------------------
# monthly_projection
# ---------------------------------------------------------------------------

def test_projection_attributes_llm_spend_to_telecallers_and_adds_stt_from_duration(db_session):
    org = _org(db_session)
    tc = _user(db_session, org.id, name="Priya")
    # two 30-minute calls by Priya in the window -> 1 audio hour -> ₹45 STT
    c1 = _call(db_session, org.id, tc.id, last_ts="30:00", when=NOW - timedelta(days=1))
    c2 = _call(db_session, org.id, tc.id, last_ts="30:00", when=NOW - timedelta(days=2))
    _gen(db_session, org.id, call_id=c1.call_id, cost="2.0", when=NOW - timedelta(days=1))
    _gen(db_session, org.id, call_id=c2.call_id, cost="3.0", when=NOW - timedelta(days=2))
    # a brief with no call: unattributed LLM spend
    _gen(db_session, org.id, call_id=None, stage="brief", cost="1.0", when=NOW - timedelta(days=3))
    # outside the 7-day window: ignored for both LLM and STT
    old = _call(db_session, org.id, tc.id, last_ts="60:00", when=NOW - timedelta(days=10))
    _gen(db_session, org.id, call_id=old.call_id, cost="100.0", when=NOW - timedelta(days=10))

    report = ai_metrics.monthly_projection(db_session, org.id, now=NOW)

    by_id = {t["telecaller_id"]: t for t in report["telecallers"]}
    priya = by_id[tc.id]
    assert priya["telecaller_name"] == "Priya"
    assert priya["calls"] == 2 and priya["generations"] == 2
    assert priya["audio_hours"] == 1.0
    assert priya["llm_inr"] == 5.0 and priya["stt_inr"] == 45.0 and priya["window_inr"] == 50.0
    assert priya["projected_30d_inr"] == pytest.approx(50.0 * 30 / 7, abs=0.001)

    unattributed = by_id[None]
    assert unattributed["llm_inr"] == 1.0 and unattributed["stt_inr"] == 0.0 and unattributed["calls"] == 0
    assert report["telecallers"][-1]["telecaller_id"] is None   # bucket sorts last

    assert report["totals"]["llm_inr"] == 6.0
    assert report["totals"]["stt_inr"] == 45.0
    assert report["totals"]["window_inr"] == 51.0
    assert report["totals"]["projected_30d_inr"] == pytest.approx(51.0 * 30 / 7, abs=0.001)
    assert report["stt_inr_per_hour"] == 45.0


def test_projection_is_org_scoped(db_session):
    a, b = _org(db_session, "A"), _org(db_session, "B")
    tc_b = _user(db_session, b.id)
    cb = _call(db_session, b.id, tc_b.id, last_ts="60:00")
    _gen(db_session, b.id, call_id=cb.call_id, cost="10.0")

    report = ai_metrics.monthly_projection(db_session, a.id, now=NOW)
    assert report["telecallers"] == []
    assert report["totals"]["window_inr"] == 0.0 and report["totals"]["projected_30d_inr"] == 0.0
