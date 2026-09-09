"""Cost, latency and drift metrics — the read side of the measurement loop.

Audit §5.5 ("a closed measurement loop") asks for two things that live here:

  * **Cost and latency, live.** `SELECT stage, AVG(cost_inr), P95(latency_ms)
    FROM llm_generations GROUP BY date, stage` on a founder-visible page, so
    docs/COST_ANALYSIS.md stops being a hand-measured snapshot.
  * **Drift, weekly.** This week's verdict distribution and mean BANT per org
    against the trailing eight weeks, flagged when either moves.

Everything is SQL over the `llm_generations` ledger (app/models_llm.py) and
`lead_analysis`, executed through the ORM session so the tenant hook in
app/database.py applies — AND every statement carries an explicit
`org_id == ...` filter. Belt and braces: the hook is the safety net for a
forgotten filter, not a licence to forget it, and the drift job runs outside
a request where a tenant may not be set.

Pure computation is kept separate from the queries (`percentile`,
`drift_from_counts`, `transcript_duration_seconds`) so it can be unit-tested
with fixture rows and reused by scripts/drift_report.py and the Celery task
in app/workers/tasks_ops.py without a request context.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models import AudioCall, LeadAnalysis, User
from app.models_llm import LlmGeneration

# Sarvam Saarika STT list price (docs/COST_ANALYSIS.md §5): ₹45 per audio hour.
# STT does not go through the LLM gateway, so it has no ledger row; the
# projection adds it from call durations instead.
STT_INR_PER_HOUR = Decimal("45")

VERDICTS: Tuple[str, ...] = ("Hot", "Warm", "Cold", "Junk")
OTHER_VERDICT = "Other"

# Drift thresholds (audit §5.5, Phase 6 brief): a verdict share that moves by
# more than 15 percentage points, or a mean BANT that moves by more than 10
# points, against the trailing eight weeks.
DRIFT_SHARE_POINTS = 15.0
DRIFT_BANT_POINTS = 10.0
DRIFT_RECENT_DAYS = 7
DRIFT_BASELINE_WEEKS = 8

_TIMESTAMP_RE = re.compile(r"^\s*(?:(\d+):)?(\d{1,2}):(\d{2}(?:\.\d+)?)\s*$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _is_postgres(db: Session) -> bool:
    return db.get_bind().dialect.name == "postgresql"


def _money(value: Any) -> float:
    """Ledger money is Numeric(10,4); SQLite hands back floats, Postgres
    Decimals. Normalise to a 4-dp float for JSON."""
    return round(float(value or 0), 4)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def percentile(values: Sequence[float], q: float) -> Optional[float]:
    """Linear-interpolation percentile, identical to Postgres
    `percentile_cont(q)`: index = q * (n - 1), interpolated between the two
    neighbouring order statistics. Used on SQLite, where there is no
    ordered-set aggregate, so both dialects report the same p95 for the same
    rows."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def transcript_duration_seconds(transcript: Any) -> float:
    """Seconds a call ran, from the last transcript turn's "MM:SS" timestamp.

    AudioCall has no duration column. Every screen derives call length the
    same way — `_call_duration_label` in app/api/dashboard.py and
    `get_call_header` in app/api/calls.py return the last turn's timestamp
    as the label — and this is the numeric form of that derivation.
    Re-implemented here (three lines) rather than imported, so the service
    layer does not depend on a router module. Accepts "MM:SS", "H:MM:SS",
    a fractional-seconds tail, or a bare number of seconds; anything else
    is 0 (a transcript with no turns has no billable length to report).
    """
    if not isinstance(transcript, dict):
        return 0.0
    turns = transcript.get("turns") or []
    if not turns:
        return 0.0
    last = turns[-1] if isinstance(turns[-1], dict) else {}
    stamp = last.get("timestamp")
    if isinstance(stamp, (int, float)):
        return max(float(stamp), 0.0)
    if not isinstance(stamp, str):
        return 0.0
    m = _TIMESTAMP_RE.match(stamp)
    if not m:
        return 0.0
    hours = int(m.group(1) or 0)
    return hours * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def _normalise_verdict(raw: Optional[str]) -> str:
    v = (raw or "").strip().title()
    return v if v in VERDICTS else OTHER_VERDICT


# ---------------------------------------------------------------------------
# Cost and latency over the ledger
# ---------------------------------------------------------------------------

def daily_cost(db: Session, org_id: str, days: int = 30, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Per day, per stage: calls, cost, tokens, avg/p95 latency, truncation and
    error rates, for the last `days` days of one org's ledger.

    One GROUP BY on both dialects; p95 is `percentile_cont` on Postgres and
    computed in Python from the ordered latencies on SQLite (tests), giving
    the same number for the same rows (see `percentile`).
    """
    now = now or utcnow()
    since = now - timedelta(days=days)
    g = LlmGeneration
    day = func.date(g.created_at).label("day")
    postgres = _is_postgres(db)

    columns = [
        day,
        g.stage,
        func.count().label("calls"),
        func.coalesce(func.sum(g.cost_inr), 0).label("cost_inr"),
        func.coalesce(func.sum(g.prompt_tokens + g.completion_tokens + g.thinking_tokens), 0).label("tokens"),
        func.avg(g.latency_ms).label("avg_latency_ms"),
        func.sum(case((g.finish_reason == "length", 1), else_=0)).label("truncated"),
        func.sum(case((g.finish_reason == "error", 1), else_=0)).label("errors"),
    ]
    if postgres:
        columns.append(func.percentile_cont(0.95).within_group(g.latency_ms).label("p95_latency_ms"))

    stmt = (
        select(*columns)
        .where(g.org_id == org_id, g.created_at >= since)
        .group_by(day, g.stage)
        .order_by(day, g.stage)
    )
    rows = db.execute(stmt).all()

    p95_by_key: Dict[Tuple[str, str], Optional[float]] = {}
    if not postgres:
        lat_stmt = (
            select(day, g.stage, g.latency_ms)
            .where(g.org_id == org_id, g.created_at >= since)
            .order_by(day, g.stage, g.latency_ms)
        )
        buckets: Dict[Tuple[str, str], List[int]] = defaultdict(list)
        for d, stage, latency in db.execute(lat_stmt):
            buckets[(str(d), stage)].append(latency or 0)
        p95_by_key = {k: percentile(v, 0.95) for k, v in buckets.items()}

    out_rows: List[Dict[str, Any]] = []
    total_cost = Decimal(0)
    total_calls = 0
    for r in rows:
        key = (str(r.day), r.stage)
        p95 = r.p95_latency_ms if postgres else p95_by_key.get(key)
        calls = int(r.calls or 0)
        out_rows.append({
            "day": key[0],
            "stage": r.stage,
            "calls": calls,
            "cost_inr": _money(r.cost_inr),
            "tokens": int(r.tokens or 0),
            "avg_latency_ms": round(float(r.avg_latency_ms or 0), 1),
            "p95_latency_ms": round(float(p95), 1) if p95 is not None else None,
            "truncation_rate": round(int(r.truncated or 0) / calls, 4) if calls else 0.0,
            "error_rate": round(int(r.errors or 0) / calls, 4) if calls else 0.0,
        })
        total_cost += Decimal(str(r.cost_inr or 0))
        total_calls += calls

    by_stage: Dict[str, Dict[str, Any]] = {}
    for row in out_rows:
        agg = by_stage.setdefault(row["stage"], {"calls": 0, "cost_inr": Decimal(0)})
        agg["calls"] += row["calls"]
        agg["cost_inr"] += Decimal(str(row["cost_inr"]))

    return {
        "org_id": org_id,
        "days": days,
        "from": since.isoformat(),
        "to": now.isoformat(),
        "rows": out_rows,
        "totals": {
            "calls": total_calls,
            "cost_inr": _money(total_cost),
            "by_stage": {s: {"calls": a["calls"], "cost_inr": _money(a["cost_inr"])} for s, a in sorted(by_stage.items())},
        },
    }


def per_call_cost(db: Session, org_id: str, call_id: str) -> Dict[str, Any]:
    """Every ledger row for one call (all stages, all attempts) plus totals.
    `raw_response` is deliberately not returned — it is the model's full
    output and can be tens of KB per row; its size is reported instead."""
    g = LlmGeneration
    stmt = (
        select(g)
        .where(g.org_id == org_id, g.call_id == call_id)
        .order_by(g.created_at, g.stage, g.attempt)
    )
    rows = db.execute(stmt).scalars().all()
    generations = [{
        "id": r.id,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "stage": r.stage,
        "provider": r.provider,
        "model": r.model,
        "prompt_name": r.prompt_name,
        "prompt_version": r.prompt_version,
        "attempt": r.attempt,
        "finish_reason": r.finish_reason,
        "prompt_tokens": r.prompt_tokens,
        "completion_tokens": r.completion_tokens,
        "thinking_tokens": r.thinking_tokens,
        "latency_ms": r.latency_ms,
        "cost_inr": _money(r.cost_inr),
        "raw_response_chars": len(r.raw_response or ""),
        "error": r.error,
    } for r in rows]
    total = sum((Decimal(str(r.cost_inr or 0)) for r in rows), Decimal(0))
    return {
        "org_id": org_id,
        "call_id": call_id,
        "generations": generations,
        "totals": {
            "generations": len(rows),
            "cost_inr": _money(total),
            "latency_ms": sum(r.latency_ms or 0 for r in rows),
            "tokens": sum((r.prompt_tokens or 0) + (r.completion_tokens or 0) + (r.thinking_tokens or 0) for r in rows),
        },
    }


def monthly_projection(db: Session, org_id: str, now: Optional[datetime] = None,
                       window_days: int = 7) -> Dict[str, Any]:
    """Last-`window_days` spend × (30 / window_days), per telecaller.

    LLM spend comes from the ledger joined to `audio_calls.telecaller_id` via
    call_id (generations with no call — briefs, or rows whose call was
    deleted — land in the `unattributed` bucket). STT spend is not in the
    ledger; it is `transcript_duration_seconds` over the window's calls at
    STT_INR_PER_HOUR.
    """
    now = now or utcnow()
    since = now - timedelta(days=window_days)
    g = LlmGeneration

    llm_stmt = (
        select(
            AudioCall.telecaller_id.label("telecaller_id"),
            func.coalesce(func.sum(g.cost_inr), 0).label("cost_inr"),
            func.count().label("generations"),
        )
        .select_from(g)
        .outerjoin(AudioCall, AudioCall.call_id == g.call_id)
        .where(g.org_id == org_id, g.created_at >= since)
        .group_by(AudioCall.telecaller_id)
    )
    per_tc: Dict[Optional[str], Dict[str, Any]] = defaultdict(
        lambda: {"llm_inr": Decimal(0), "generations": 0, "calls": 0, "audio_seconds": 0.0}
    )
    for tc_id, cost, n in db.execute(llm_stmt):
        per_tc[tc_id]["llm_inr"] += Decimal(str(cost or 0))
        per_tc[tc_id]["generations"] += int(n or 0)

    calls_stmt = (
        select(AudioCall.telecaller_id, AudioCall.transcript)
        .where(AudioCall.org_id == org_id, AudioCall.created_at >= since)
    )
    for tc_id, transcript in db.execute(calls_stmt):
        per_tc[tc_id]["calls"] += 1
        per_tc[tc_id]["audio_seconds"] += transcript_duration_seconds(transcript)

    ids = [tc for tc in per_tc if tc]
    names: Dict[str, str] = {}
    if ids:
        names = {uid: name for uid, name in db.execute(select(User.id, User.name).where(User.id.in_(ids)))}

    factor = Decimal(30) / Decimal(window_days)
    telecallers: List[Dict[str, Any]] = []
    totals = {"llm_inr": Decimal(0), "stt_inr": Decimal(0), "calls": 0, "audio_seconds": 0.0}
    for tc_id, agg in per_tc.items():
        stt = (Decimal(str(agg["audio_seconds"])) / Decimal(3600)) * STT_INR_PER_HOUR
        window_total = agg["llm_inr"] + stt
        telecallers.append({
            "telecaller_id": tc_id,
            "telecaller_name": names.get(tc_id) if tc_id else None,
            "calls": agg["calls"],
            "generations": agg["generations"],
            "audio_hours": round(agg["audio_seconds"] / 3600, 3),
            "llm_inr": _money(agg["llm_inr"]),
            "stt_inr": _money(stt),
            "window_inr": _money(window_total),
            "projected_30d_inr": _money(window_total * factor),
        })
        totals["llm_inr"] += agg["llm_inr"]
        totals["stt_inr"] += stt
        totals["calls"] += agg["calls"]
        totals["audio_seconds"] += agg["audio_seconds"]
    # Named telecallers first (by spend), the unattributed bucket last.
    telecallers.sort(key=lambda t: (t["telecaller_id"] is None, -t["window_inr"]))

    window_total = totals["llm_inr"] + totals["stt_inr"]
    return {
        "org_id": org_id,
        "window_days": window_days,
        "from": since.isoformat(),
        "to": now.isoformat(),
        "stt_inr_per_hour": _money(STT_INR_PER_HOUR),
        "telecallers": telecallers,
        "totals": {
            "calls": totals["calls"],
            "audio_hours": round(totals["audio_seconds"] / 3600, 3),
            "llm_inr": _money(totals["llm_inr"]),
            "stt_inr": _money(totals["stt_inr"]),
            "window_inr": _money(window_total),
            "projected_30d_inr": _money(window_total * factor),
        },
    }


# ---------------------------------------------------------------------------
# Drift over lead_analysis
# ---------------------------------------------------------------------------

def _verdict_counts(db: Session, org_id: str, start: datetime, end: datetime) -> Dict[str, Dict[str, float]]:
    """{verdict: {"n": count, "bant_sum": sum, "bant_n": non-null count}} for
    completed analyses created in [start, end)."""
    la = LeadAnalysis
    stmt = (
        select(
            la.lead_verdict,
            func.count().label("n"),
            func.coalesce(func.sum(la.bant_score), 0).label("bant_sum"),
            func.count(la.bant_score).label("bant_n"),
        )
        .where(la.org_id == org_id, la.status == "completed", la.created_at >= start, la.created_at < end)
        .group_by(la.lead_verdict)
    )
    counts: Dict[str, Dict[str, float]] = defaultdict(lambda: {"n": 0, "bant_sum": 0.0, "bant_n": 0})
    for verdict, n, bant_sum, bant_n in db.execute(stmt):
        bucket = counts[_normalise_verdict(verdict)]
        bucket["n"] += int(n or 0)
        bucket["bant_sum"] += float(bant_sum or 0)
        bucket["bant_n"] += int(bant_n or 0)
    return dict(counts)


def _window_summary(counts: Mapping[str, Mapping[str, float]]) -> Dict[str, Any]:
    n = sum(int(c["n"]) for c in counts.values())
    bant_sum = sum(float(c["bant_sum"]) for c in counts.values())
    bant_n = sum(int(c["bant_n"]) for c in counts.values())
    shares = {v: round(100.0 * counts.get(v, {"n": 0})["n"] / n, 1) if n else 0.0 for v in (*VERDICTS, OTHER_VERDICT)}
    return {
        "n": n,
        "shares": shares,
        "mean_bant": round(bant_sum / bant_n, 1) if bant_n else None,
    }


def drift_from_counts(recent: Mapping[str, Mapping[str, float]],
                      baseline: Mapping[str, Mapping[str, float]],
                      share_points: float = DRIFT_SHARE_POINTS,
                      bant_points: float = DRIFT_BANT_POINTS) -> Dict[str, Any]:
    """The pure comparison: verdict shares and mean BANT, recent vs baseline,
    with one flag per threshold crossed. Either window empty => no flags and
    `insufficient_data` — an org with no calls last week has not drifted."""
    r, b = _window_summary(recent), _window_summary(baseline)
    flags: List[Dict[str, Any]] = []
    insufficient = r["n"] == 0 or b["n"] == 0
    share_deltas = {v: round(r["shares"][v] - b["shares"][v], 1) for v in r["shares"]}
    bant_delta = (round(r["mean_bant"] - b["mean_bant"], 1)
                  if r["mean_bant"] is not None and b["mean_bant"] is not None else None)
    if not insufficient:
        for v, delta in share_deltas.items():
            if abs(delta) > share_points:
                flags.append({"metric": f"share:{v}", "baseline": b["shares"][v], "recent": r["shares"][v],
                              "delta": delta, "threshold": share_points})
        if bant_delta is not None and abs(bant_delta) > bant_points:
            flags.append({"metric": "mean_bant", "baseline": b["mean_bant"], "recent": r["mean_bant"],
                          "delta": bant_delta, "threshold": bant_points})
    return {
        "recent": r,
        "baseline": b,
        "deltas": {"shares": share_deltas, "mean_bant": bant_delta},
        "flags": flags,
        "drifted": bool(flags),
        "insufficient_data": insufficient,
        "thresholds": {"share_points": share_points, "bant_points": bant_points},
    }


def drift(db: Session, org_id: str, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Last 7 days of completed analyses vs the 8 weeks before them, one org."""
    now = now or utcnow()
    recent_start = now - timedelta(days=DRIFT_RECENT_DAYS)
    baseline_start = recent_start - timedelta(weeks=DRIFT_BASELINE_WEEKS)
    report = drift_from_counts(
        _verdict_counts(db, org_id, recent_start, now),
        _verdict_counts(db, org_id, baseline_start, recent_start),
    )
    report["recent"].update({"from": recent_start.isoformat(), "to": now.isoformat()})
    report["baseline"].update({"from": baseline_start.isoformat(), "to": recent_start.isoformat()})
    report.update({"org_id": org_id, "computed_at": now.isoformat()})
    return report


def drift_message(report: Mapping[str, Any]) -> str:
    """One-paragraph human summary of a drift report, for the founder
    notification and the CLI."""
    r, b = report["recent"], report["baseline"]
    if report.get("insufficient_data"):
        return (f"Not enough data to compare: {r['n']} completed analyses in the last "
                f"{DRIFT_RECENT_DAYS} days vs {b['n']} in the trailing {DRIFT_BASELINE_WEEKS} weeks.")
    parts = []
    for f in report["flags"]:
        if f["metric"].startswith("share:"):
            parts.append(f"{f['metric'][6:]} share {f['baseline']:.0f}% -> {f['recent']:.0f}% ({f['delta']:+.0f} pts)")
        else:
            parts.append(f"mean BANT {f['baseline']:.0f} -> {f['recent']:.0f} ({f['delta']:+.0f})")
    head = (f"{r['n']} analyses this week vs {b['n']} over the trailing {DRIFT_BASELINE_WEEKS} weeks. ")
    if not parts:
        return head + "No verdict share or mean BANT moved past its threshold."
    return head + "Shifted: " + "; ".join(parts) + ". Check for a prompt/model change or a real change in lead quality."


def iter_org_ids(db: Session) -> Iterable[str]:
    """Every organisation id. Organization has no org_id column, so the
    tenant hook does not filter it; kept here so callers do not import the
    model just for this."""
    from app.models import Organization

    return [row[0] for row in db.execute(select(Organization.id).order_by(Organization.id))]
