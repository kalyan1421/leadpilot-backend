"""Founder-dashboard aggregates: the home snapshot, revenue and goal, the
activity feed, lead quality / score distribution / ageing, the two leakage
reports (wastage, zombie) and the rule-based insights feed built on top of
them.

Owns
----
- `snapshot`, `revenue`, `goal`, `activity`
- `lead_quality`, `score_distribution`, `ageing`
- `wasted_leads`, `zombie_leads` and their two routes' payloads
- `insights`: the rule feed, which reuses every one of the above rather than
  re-deriving them.

Shape of the queries
--------------------
Every threshold, status filter and sort that used to run in Python after a
whole-table `.all()` is now in SQL, and the reads that remain select single
columns rather than ORM entities:

- "aged out" / "stalled" are `created_at <= now - threshold` and
  `coalesce(updated_at, created_at) <= now - threshold`, which is exactly
  what `(now - ts).days >= threshold` meant, evaluated by the planner.
- "never called" is a NOT EXISTS on `audio_calls.lead_id` (Phase 3) plus one
  small set of slugs for the calls the backfill could not link — see
  `_legacy_called_keys`.
- counts are `count()`/`sum()`; the "hot leads", verdict and score-band
  figures come from `leads_board.LatestAnalyses`, one window-function
  statement, rather than two whole-table loads of every call and analysis.

Windows
-------
The score/verdict-derived figures (`snapshot`, `lead_quality`,
`score_distribution`, `insights`) take a trailing `days` window, default
`DEFAULT_WINDOW_DAYS`, `None` for all-time — a verdict from last year is not
this period's lead quality. The LEAD-state reports (`ageing`, `wasted_leads`,
`zombie_leads`) are deliberately unwindowed: they exist to surface old rows,
so a recency bound would hide exactly what they are for.

Indexes targeted (all lead with `org_id`, the tenant filter)
------------------------------------------------------------
- lead counts / stage filters: `ix_leads_org_pipeline_stage`.
- revenue and goal: `ix_leads_closed_at` under the org + stage filter.
- wastage / zombie / ageing: `ix_leads_org_pipeline_stage`, then a filter on
  `created_at` / `updated_at` (no composite index on those yet — the stage
  filter is the selective one).
- the NOT EXISTS and the legacy-slug scan: `ix_audio_calls_org_lead_id`.
- activity's per-telecaller last call: `ix_audio_calls_org_created_at` for
  the org filter (the max is over `timestamp`, which has its own index).
- `LatestAnalyses`: see app/services/leads_board.py.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from fastapi import HTTPException, status
from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session

from app.models import AudioCall, Lead, LeadAnalysis, Organization, User
from app.services import telecallers as telecallers_service
from app.services.dashboard_common import (
    DEFAULT_WINDOW_DAYS,
    TERMINAL_STAGES,
    alert_config,
    aware,
    month_bounds,
    prev_month_bounds,
    utc_date,
    window_floor,
)
from app.services.leads_board import LatestAnalyses
from app.utils.memory_bubble import contact_key_from_call_id

# Stages a lead sits in while it is still somebody's to work.
ACTIVE_QUEUE_STAGES = ["New", "Assigned", "Contacted", "Interested", "Proposal Sent", "Negotiation"]
# Wastage only looks at leads nobody has started on yet.
UNTOUCHED_STAGES = ["New", "Assigned"]
# A "zombie" is stalled mid-pipeline: New is not stalled (it is wastage's
# business) and the terminal stages are not stalled at all.
ZOMBIE_EXCLUDED_STAGES = ["New", *TERMINAL_STAGES]

VALID_REVENUE_RANGE_DAYS = {1, 7, 30, 90}
SCORE_BANDS = [(81, 100, "81-100"), (61, 80, "61-80"), (41, 60, "41-60"), (21, 40, "21-40"), (0, 20, "0-20")]
IDLE_THRESHOLD_MINUTES = 30
ACTIVITY_FEED_LIMIT = 8


def _latest(db: Session, org_id: str, days: Optional[int]) -> LatestAnalyses:
    return LatestAnalyses.load(db, org_id, since=window_floor(None, days))


# ---------------------------------------------------------------------------
# Home snapshot
# ---------------------------------------------------------------------------

def snapshot(
    db: Session,
    org_id: str,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    *,
    days: Optional[int] = DEFAULT_WINDOW_DAYS,
) -> Dict[str, Any]:
    """New leads and calls for the window (the Daily Snapshot date picker),
    plus current-state pipeline totals. Three statements: two counts and the
    latest-analysis window function."""
    start_of_today = datetime.combine(datetime.now(timezone.utc).date(), datetime.min.time(), tzinfo=timezone.utc)
    win_start = start if start is not None else start_of_today
    win_end = end if end is not None else start_of_today + timedelta(days=1)

    leads_today = (
        db.query(func.count(Lead.id))
        .filter(Lead.org_id == org_id, Lead.created_at >= win_start, Lead.created_at < win_end)
        .scalar()
    ) or 0
    calls_today = (
        db.query(func.count(AudioCall.call_id))
        .filter(AudioCall.org_id == org_id, AudioCall.timestamp >= win_start, AudioCall.timestamp < win_end)
        .scalar()
    ) or 0

    # Pipeline totals and closes in ONE pass instead of two COUNT queries.
    total_leads, closed_won = db.query(
        func.count(Lead.id),
        func.coalesce(func.sum(case((Lead.pipeline_stage == "Closed Won", 1), else_=0)), 0),
    ).filter(Lead.org_id == org_id).one()

    hot_leads = sum(1 for a in _latest(db, org_id, days).contacts() if a.lead_verdict == "Hot")

    return {
        "leads_today": leads_today,
        "calls_today": calls_today,
        "hot_leads": hot_leads,
        "conversion_rate_pct": round(100 * closed_won / total_leads, 1) if total_leads else 0.0,
        "total_leads": total_leads,
        "ranged": start is not None or end is not None,
    }


# ---------------------------------------------------------------------------
# Revenue + monthly goal
#
# Backed by Lead.deal_value / Lead.closed_at, written when a lead moves to
# "Closed Won" on the kanban board, and by Organization.monthly_revenue_target
# from the settings page. An org with no target gets null target fields rather
# than a fabricated number.
# ---------------------------------------------------------------------------

def _closed_amounts(db: Session, org_id: str, start: datetime, end: datetime) -> List[Tuple[datetime, int]]:
    """(closed_at, deal_value) for the deals closed in `[start, end)` — two
    columns, not whole Lead entities, since that is all the totals need."""
    return [
        (closed_at, amount or 0)
        for closed_at, amount in db.query(Lead.closed_at, Lead.deal_value).filter(
            Lead.org_id == org_id,
            Lead.pipeline_stage == "Closed Won",
            Lead.closed_at.isnot(None),
            Lead.closed_at >= start,
            Lead.closed_at < end,
        )
    ]


def _totals_by_day(rows: Iterable[Tuple[datetime, int]]) -> Dict[str, int]:
    """Bucketed in Python, not by SQL `date()`: psycopg2 hands back a
    timestamptz in the connection's timezone (IST here), so the database's
    idea of the calendar day would disagree with the UTC day every other
    figure on this page uses, for ~5.5h of every day."""
    by_day: Dict[str, int] = {}
    for closed_at, amount in rows:
        key = utc_date(closed_at).isoformat()
        by_day[key] = by_day.get(key, 0) + amount
    return by_day


def revenue(db: Session, org_id: str, org: Optional[Organization], range_days: int) -> Dict[str, Any]:
    """The revenue chart: a daily series over the selected range plus the
    month-to-date totals and the like-for-like previous-month comparison."""
    if range_days not in VALID_REVENUE_RANGE_DAYS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"range must be one of {sorted(VALID_REVENUE_RANGE_DAYS)}",
        )
    today = datetime.now(timezone.utc).date()
    month_start, month_end, days_in_month = month_bounds(today)
    days_elapsed = today.day  # 1-indexed, inclusive of today

    month_by_day = _totals_by_day(_closed_amounts(db, org_id, month_start, month_end))
    mtd_total = sum(month_by_day.values())

    target_per_day: Optional[float] = (
        org.monthly_revenue_target / days_in_month if org and org.monthly_revenue_target else None
    )
    on_target_days = off_target_days = None
    if target_per_day is not None:
        on_target_days = sum(
            1 for i in range(days_elapsed)
            if month_by_day.get((month_start.date() + timedelta(days=i)).isoformat(), 0) >= target_per_day
        )
        off_target_days = days_elapsed - on_target_days

    # Previous month to the same elapsed day — apples-to-apples for "+X% vs
    # last mo", which would otherwise compare a part-month against a full one.
    prev_start, _prev_end, prev_days_in_month = prev_month_bounds(month_start)
    prev_compare_end = prev_start + timedelta(days=min(days_elapsed, prev_days_in_month))
    prev_partial_total = sum(amount for _ts, amount in _closed_amounts(db, org_id, prev_start, prev_compare_end))
    pct_change_vs_last_month = (
        round(100 * (mtd_total - prev_partial_total) / prev_partial_total, 1) if prev_partial_total > 0 else None
    )

    # The chart's range can reach back past the 1st, so anything before this
    # month is fetched separately rather than widening the month query.
    window_start_date = today - timedelta(days=range_days - 1)
    window_by_day = dict(month_by_day)
    window_start = datetime.combine(window_start_date, datetime.min.time(), tzinfo=timezone.utc)
    if window_start < month_start:
        for day, amount in _totals_by_day(_closed_amounts(db, org_id, window_start, month_start)).items():
            window_by_day[day] = window_by_day.get(day, 0) + amount

    series = [
        {"date": d.isoformat(), "day": d.day, "revenue": window_by_day.get(d.isoformat(), 0)}
        for d in (window_start_date + timedelta(days=i) for i in range(range_days))
    ]
    best_day = max(series, key=lambda p: p["revenue"]) if any(p["revenue"] for p in series) else None

    return {
        "range_days": range_days,
        "series": series,
        "mtd_total": mtd_total,
        "avg_per_day": round(mtd_total / days_elapsed) if days_elapsed else 0,
        "best_day": best_day,
        "pct_change_vs_last_month": pct_change_vs_last_month,
        "target_per_day": round(target_per_day) if target_per_day is not None else None,
        "working_days_elapsed": days_elapsed,
        "days_in_month": days_in_month,
        "on_target_days": on_target_days,
        "off_target_days": off_target_days,
    }


def goal(db: Session, org_id: str, org: Optional[Organization]) -> Dict[str, Any]:
    """Month-to-date progress against Organization.monthly_revenue_target —
    ONE aggregate (sum + count), where this used to load every closed lead."""
    today = datetime.now(timezone.utc).date()
    month_start, month_end, days_in_month = month_bounds(today)
    mtd_revenue, deals_closed = db.query(
        func.coalesce(func.sum(Lead.deal_value), 0), func.count(Lead.id)
    ).filter(
        Lead.org_id == org_id,
        Lead.pipeline_stage == "Closed Won",
        Lead.closed_at.isnot(None),
        Lead.closed_at >= month_start,
        Lead.closed_at < month_end,
    ).one()

    days_left = max(0, days_in_month - today.day)
    target = org.monthly_revenue_target if org else None
    remaining = max(0, target - mtd_revenue) if target else None
    needed_per_day = (
        round(remaining / days_left) if remaining is not None and days_left > 0
        else (0 if remaining == 0 else None)
    )
    return {
        "monthly_target": target,
        "mtd_revenue": mtd_revenue,
        "pct_of_target": round(100 * mtd_revenue / target, 1) if target else None,
        "days_left": days_left,
        "needed_per_day": needed_per_day,
        "deals_closed": deals_closed,
        "avg_deal_value": round(mtd_revenue / deals_closed) if deals_closed else None,
    }


# ---------------------------------------------------------------------------
# Live activity feed — real events only. No ad-platform events (budget /
# campaign alerts): the Meta/Google Ads integration is out of scope, and the
# campaigns page's mock data is a deliberate, separate decision.
# ---------------------------------------------------------------------------

def _leads_by_any_key(db: Session, org_id: str, keys: Set[str]) -> Dict[str, Lead]:
    """{id: Lead} ∪ {contact_key: Lead} for these keys, in ONE query. A key is
    a lead id for FK-linked calls and a call_id slug for the legacy rows, and
    the caller does not know which — so both columns are matched."""
    if not keys:
        return {}
    out: Dict[str, Lead] = {}
    for lead in db.query(Lead).filter(
        Lead.org_id == org_id, or_(Lead.id.in_(keys), Lead.contact_key.in_(keys))
    ):
        out[lead.id] = lead
        out[lead.contact_key] = lead
    return out


def activity(db: Session, org_id: str) -> Dict[str, Any]:
    """The eight most recent real events: deals closed, high-score leads, and
    telecallers idling on a non-empty queue."""
    now = datetime.now(timezone.utc)
    events: List[Dict[str, Any]] = []

    for lead_id, name, contact_key, deal_value, closed_at in (
        db.query(Lead.id, Lead.name, Lead.contact_key, Lead.deal_value, Lead.closed_at)
        .filter(Lead.org_id == org_id, Lead.pipeline_stage == "Closed Won", Lead.closed_at.isnot(None))
        .order_by(Lead.closed_at.desc())
        .limit(5)
    ):
        events.append({
            "id": f"deal-{lead_id}",
            "type": "success",
            "time": closed_at.isoformat(),
            "title": "Deal Closed",
            "detail": f"{name or contact_key} · {f'₹{deal_value:,}' if deal_value else 'value not recorded'}",
            "cta": "View",
        })

    hot_rows = (
        db.query(AudioCall.call_id, AudioCall.lead_id, AudioCall.timestamp, LeadAnalysis.bant_score)
        .join(LeadAnalysis, LeadAnalysis.call_id == AudioCall.call_id)
        .filter(
            AudioCall.org_id == org_id,
            LeadAnalysis.status == "completed",
            LeadAnalysis.lead_verdict == "Hot",
        )
        .order_by(AudioCall.timestamp.desc())
        .limit(5)
        .all()
    )
    # Only the five leads these calls point at — this used to load every lead
    # in the org to name five of them.
    keys = {lead_id or contact_key_from_call_id(call_id) for call_id, lead_id, _ts, _score in hot_rows}
    leads_by_key = _leads_by_any_key(db, org_id, keys)
    for call_id, lead_id, ts, bant_score in hot_rows:
        key = lead_id or contact_key_from_call_id(call_id)
        lead = leads_by_key.get(key)
        events.append({
            "id": f"hot-{call_id}",
            "type": "info",
            "time": ts.isoformat() if ts else now.isoformat(),
            "title": "High-score Lead",
            "detail": (
                f"{(lead.source if lead else None) or 'Unknown source'} · "
                f"{(lead.name if lead and lead.name else None) or contact_key_from_call_id(call_id)} · "
                f"Score {round(bant_score)}"
            ),
            "cta": "Assign",
        })

    telecallers = db.query(User.id, User.name).filter(User.org_id == org_id, User.role == "telecaller").all()
    telecaller_ids = [tc_id for tc_id, _name in telecallers]
    last_call_by_tc: Dict[str, datetime] = {}
    queue_counts: Dict[str, int] = {}
    if telecaller_ids:
        last_call_by_tc = dict(
            db.query(AudioCall.telecaller_id, func.max(AudioCall.timestamp))
            .filter(AudioCall.org_id == org_id, AudioCall.telecaller_id.in_(telecaller_ids))
            .group_by(AudioCall.telecaller_id)
        )
        queue_counts = dict(
            db.query(Lead.assigned_to, func.count(Lead.id))
            .filter(
                Lead.org_id == org_id,
                Lead.assigned_to.in_(telecaller_ids),
                Lead.pipeline_stage.in_(ACTIVE_QUEUE_STAGES),
            )
            .group_by(Lead.assigned_to)
        )
    for tc_id, tc_name in telecallers:
        queue = queue_counts.get(tc_id, 0)
        if queue == 0:
            continue  # nothing waiting: idling is not a problem
        last_call = aware(last_call_by_tc.get(tc_id))
        idle_minutes = int((now - last_call).total_seconds() / 60) if last_call else None
        if idle_minutes is not None and idle_minutes < IDLE_THRESHOLD_MINUTES:
            continue
        idle_label = f"idle {idle_minutes} min" if idle_minutes is not None else "no calls yet"
        events.append({
            "id": f"idle-{tc_id}",
            "type": "warning",
            "time": (last_call or now).isoformat(),
            "title": "Telecaller Idle",
            "detail": f"{tc_name} · {idle_label} · {queue} lead{'s' if queue != 1 else ''} in queue",
            "cta": "Review",
        })

    events.sort(key=lambda e: e["time"], reverse=True)
    return {"events": events[:ACTIVITY_FEED_LIMIT]}


# ---------------------------------------------------------------------------
# Lead quality
# ---------------------------------------------------------------------------

def lead_quality(db: Session, org_id: str, *, days: Optional[int] = DEFAULT_WINDOW_DAYS) -> Dict[str, Any]:
    """Verdict mix, per-source volume, and the source × outcome cross-tab —
    "junk % per source" was underivable while the two breakdowns were computed
    from independent queries.

    Two statements: the latest-analysis window function, and four columns of
    every lead in the org (the source breakdown has to see leads that were
    never called, so this one genuinely spans them all)."""
    latest = _latest(db, org_id, days)

    verdict_breakdown = {"Hot": 0, "Warm": 0, "Cold": 0, "Junk": 0}
    for analysis in latest.contacts():
        if analysis.lead_verdict in verdict_breakdown:
            verdict_breakdown[analysis.lead_verdict] += 1

    source_breakdown: Dict[str, int] = {}
    by_source: Dict[str, Dict[str, int]] = {}
    for lead_id, contact_key, source_raw, stage in db.query(
        Lead.id, Lead.contact_key, Lead.source, Lead.pipeline_stage
    ).filter(Lead.org_id == org_id):
        source = source_raw or "Unknown"
        source_breakdown[source] = source_breakdown.get(source, 0) + 1
        row = by_source.setdefault(source, {"total": 0, "junk": 0, "positive": 0, "closed_won": 0})
        row["total"] += 1
        verdict = latest.verdict_for(lead_id, contact_key)
        if verdict == "Junk":
            row["junk"] += 1
        if verdict in ("Hot", "Warm"):
            row["positive"] += 1
        if stage == "Closed Won":
            row["closed_won"] += 1

    source_matrix = sorted(
        (
            {
                "source": source,
                "total": row["total"],
                "junk_pct": round(100 * row["junk"] / row["total"], 1) if row["total"] else 0.0,
                "positive_pct": round(100 * row["positive"] / row["total"], 1) if row["total"] else 0.0,
                "close_pct": round(100 * row["closed_won"] / row["total"], 1) if row["total"] else 0.0,
            }
            for source, row in by_source.items()
        ),
        key=lambda r: r["total"],
        reverse=True,
    )

    scores = latest.scores()
    return {
        "verdict_breakdown": verdict_breakdown,
        "source_breakdown": source_breakdown,
        "source_matrix": source_matrix,
        "avg_bant_score": round(sum(scores) / len(scores), 1) if scores else None,
    }


def score_distribution(db: Session, org_id: str, *, days: Optional[int] = DEFAULT_WINDOW_DAYS) -> Dict[str, Any]:
    """Each contact's latest BANT score bucketed into the PRD's five bands,
    with the close rate per band (PRD Layer 3-B.2). The stage lookup is
    restricted to the scored contacts instead of loading every lead."""
    latest = _latest(db, org_id, days)
    scores_by_key = {key: a.bant_score for key, a in latest.items() if a.bant_score is not None}
    stage_by_key: Dict[str, str] = {}
    if scores_by_key:
        for lead_id, contact_key, stage in db.query(
            Lead.id, Lead.contact_key, Lead.pipeline_stage
        ).filter(
            Lead.org_id == org_id,
            or_(Lead.id.in_(scores_by_key), Lead.contact_key.in_(scores_by_key)),
        ):
            stage_by_key[lead_id] = stage
            stage_by_key[contact_key] = stage

    total = len(scores_by_key)
    bands = []
    for lo, hi, label in SCORE_BANDS:
        keys = [key for key, score in scores_by_key.items() if lo <= score <= hi]
        count = len(keys)
        closed = sum(1 for key in keys if stage_by_key.get(key) == "Closed Won")
        bands.append({
            "label": label,
            "count": count,
            "pct_of_total": round(100 * count / total, 1) if total else 0.0,
            "close_rate_pct": round(100 * closed / count, 1) if count else 0.0,
        })
    return {"bands": bands}


# ---------------------------------------------------------------------------
# Ageing
# ---------------------------------------------------------------------------

def _staleness():
    """`coalesce(updated_at, created_at)` — when a lead was last touched.
    `updated_at` is NOT NULL today, but the coalesce keeps this correct for
    any legacy row and matches what the old Python did."""
    return func.coalesce(Lead.updated_at, Lead.created_at)


def _days_since(now: datetime, ts: Optional[datetime]) -> int:
    moment = aware(ts)
    return max(0, (now - moment).days) if moment else 0


def ageing(db: Session, org_id: str) -> Dict[str, Any]:
    """Open leads bucketed by days-since-last-update (PRD Layer 3-A.2), same
    `days_stuck` derivation as /leads/board. Sorted oldest-first BY SQL — the
    stalest leads are the point of the page, so the order is not a
    post-processing detail. Unwindowed by design: an ageing report that hid
    old leads would be useless."""
    now = datetime.now(timezone.utc)
    summary = {"0-3": 0, "3-7": 0, "7+": 0}
    rows = []
    for lead_id, name, contact_key, source, stage, touched_at in (
        db.query(Lead.id, Lead.name, Lead.contact_key, Lead.source, Lead.pipeline_stage, _staleness())
        .filter(Lead.org_id == org_id, Lead.pipeline_stage.notin_(TERMINAL_STAGES))
        .order_by(_staleness().asc())
    ):
        days = _days_since(now, touched_at)
        bucket = "0-3" if days <= 3 else "3-7" if days <= 7 else "7+"
        summary[bucket] += 1
        rows.append({
            "id": lead_id,
            "name": name or contact_key,
            "source": source,
            "pipeline_stage": stage,
            "days_stuck": days,
            "bucket": bucket,
        })
    return {"summary": summary, "leads": rows}


# ---------------------------------------------------------------------------
# Leakage: wastage (never called) and zombies (stalled mid-pipeline)
# ---------------------------------------------------------------------------

def _legacy_called_keys(db: Session, org_id: str) -> Set[str]:
    """Contact-key slugs of calls that carry NO `lead_id`.

    The Phase-3 FK covers everything ingested since the migration, so the
    "has this lead ever been called?" test is a NOT EXISTS on it. Rows the
    backfill could not match have to keep being matched the legacy way, by the
    slug parsed out of `call_id` — but only THOSE rows are read here, and that
    set only shrinks. Hits `ix_audio_calls_org_lead_id`.
    """
    return {
        contact_key_from_call_id(call_id)
        for (call_id,) in db.query(AudioCall.call_id).filter(
            AudioCall.org_id == org_id, AudioCall.lead_id.is_(None)
        )
    }


def wasted_leads(db: Session, org_id: str, threshold_days: int = 3) -> List[Dict[str, Any]]:
    """Leads still sitting in New/Assigned that nobody has ever called and
    that are at least `threshold_days` old, oldest first.

    `(now - created_at).days >= threshold_days` is `created_at <= now -
    threshold_days` — so the age test, the "never called" test and the sort
    are all in SQL, where this used to load every call id and every New /
    Assigned lead into Python.
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=threshold_days)
    never_called = ~db.query(AudioCall.call_id).filter(
        AudioCall.org_id == org_id, AudioCall.lead_id == Lead.id
    ).exists()
    query = (
        db.query(Lead.id, Lead.name, Lead.contact_key, Lead.source, Lead.pipeline_stage, Lead.created_at)
        .filter(
            Lead.org_id == org_id,
            Lead.pipeline_stage.in_(UNTOUCHED_STAGES),
            Lead.created_at <= cutoff,
            never_called,
        )
        .order_by(Lead.created_at.asc())
    )
    candidates = query.all()
    if not candidates:
        return []  # nothing to disqualify: don't pay for the legacy scan
    legacy_called = _legacy_called_keys(db, org_id)
    return [
        {
            "id": lead_id,
            "name": name or contact_key,
            "source": source,
            "days_since_created": _days_since(now, created_at),
            "pipeline_stage": stage,
        }
        for lead_id, name, contact_key, source, stage, created_at in candidates
        if contact_key not in legacy_called
    ]


def wastage(db: Session, org_id: str) -> Dict[str, Any]:
    cfg = alert_config(db, org_id)
    wasted = wasted_leads(db, org_id, cfg["wastage_days"])
    # threshold_days mirrors /leads/zombie. Without it the web app had no way
    # to name the org's configured cutoff and was hardcoding its own.
    return {"leads": wasted, "total_wasted": len(wasted), "threshold_days": cfg["wastage_days"]}


def zombie_leads(db: Session, org_id: str, threshold_days: int = 7) -> List[Dict[str, Any]]:
    """Leads stalled in an active mid-pipeline stage for `threshold_days` or
    more, most stalled first. Threshold and order in SQL; the telecaller names
    are one lookup for the ids actually on the list."""
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=threshold_days)
    rows = (
        db.query(Lead.id, Lead.name, Lead.contact_key, Lead.pipeline_stage, Lead.assigned_to, _staleness())
        .filter(
            Lead.org_id == org_id,
            Lead.pipeline_stage.notin_(ZOMBIE_EXCLUDED_STAGES),
            _staleness().isnot(None),
            _staleness() <= cutoff,
        )
        .order_by(_staleness().asc())
        .all()
    )
    owner_ids = {assigned_to for *_rest, assigned_to, _touched in rows if assigned_to}
    names = (
        dict(db.query(User.id, User.name).filter(User.org_id == org_id, User.id.in_(owner_ids)))
        if owner_ids else {}
    )
    return [
        {
            "id": lead_id,
            "name": name or contact_key,
            "pipeline_stage": stage,
            "days_stalled": _days_since(now, touched_at),
            "telecaller_name": names.get(assigned_to),
        }
        for lead_id, name, contact_key, stage, assigned_to, touched_at in rows
    ]


def zombie(db: Session, org_id: str) -> Dict[str, Any]:
    cfg = alert_config(db, org_id)
    return {"leads": zombie_leads(db, org_id, cfg["zombie_days"]), "threshold_days": cfg["zombie_days"]}


# ---------------------------------------------------------------------------
# Rule-based insights
# ---------------------------------------------------------------------------

def _insight(category: str, severity: str, title: str, description: str) -> Dict[str, str]:
    return {
        "id": uuid.uuid4().hex,
        "category": category,
        "severity": severity,
        "title": title,
        "description": description,
    }


def insights(db: Session, org_id: str, *, days: Optional[int] = DEFAULT_WINDOW_DAYS) -> List[Dict[str, str]]:
    """The AI Insights feed: leakage, per-telecaller performance gaps and lead
    quality, each against the org's own configured threshold. Built by reusing
    the endpoints' own services, so an insight can never state a number the
    page it links to disagrees with."""
    cfg = alert_config(db, org_id)
    out: List[Dict[str, str]] = []

    wasted = wasted_leads(db, org_id, cfg["wastage_days"])
    if wasted:
        out.append(_insight(
            "wastage",
            "high" if len(wasted) >= 5 else "medium",
            f"{len(wasted)} leads have gone untouched for {cfg['wastage_days']}+ days",
            f"{len(wasted)} leads are still in New/Assigned with no calls made, "
            f"and have sat for {cfg['wastage_days']} or more days without contact.",
        ))

    zombies = zombie_leads(db, org_id, cfg["zombie_days"])
    if zombies:
        out.append(_insight(
            "zombie",
            "high" if len(zombies) >= 5 else "medium",
            f"{len(zombies)} leads stalled mid-pipeline for {cfg['zombie_days']}+ days",
            f"{len(zombies)} leads have been sitting in an active pipeline stage "
            f"for {cfg['zombie_days']} or more days without progressing.",
        ))

    tc_metrics = telecallers_service.performance(db, org_id, days=days)["telecallers"]
    if tc_metrics:
        team_avg_quality = sum(t["quality"] for t in tc_metrics) / len(tc_metrics)
        for t in tc_metrics:
            if team_avg_quality - t["quality"] > cfg["performance_gap"]:
                gap = round(team_avg_quality - t["quality"])
                out.append(_insight(
                    "performance",
                    "medium",
                    f"{t['name']}'s quality score is {gap} points below team average",
                    f"{t['name']} has a quality score of {t['quality']}, compared to the "
                    f"team average of {round(team_avg_quality, 1)}.",
                ))

    quality = lead_quality(db, org_id, days=days)
    if quality["avg_bant_score"] is not None and quality["avg_bant_score"] < cfg["quality_floor"]:
        out.append(_insight(
            "quality",
            "low",
            f"Average lead quality this period is below {cfg['quality_floor']}/100",
            f"The average BANT score across scored leads is {quality['avg_bant_score']}, "
            f"below the healthy threshold of {cfg['quality_floor']}.",
        ))

    return out
