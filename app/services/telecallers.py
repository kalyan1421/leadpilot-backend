"""Telecaller service — per-telecaller performance figures, the Team Health
board, the coaching queue, the single-telecaller detail page and its
paginated call log.

Owns
----
- `metrics_batch`: the per-telecaller aggregate (calls, connect %, positive %,
  close %, revenue, talk time, /110 quality, trend, dimensions) for many
  telecallers in TWO statements — one join of calls to their completed
  analysis, one grouped lead query — instead of three whole-table loads.
- `performance` (list + team average), `team_status`, `coaching_queue`,
  `performance_detail`, `call_log`.

Windows
-------
Connect %, talk time, quality and trend still have to read two JSON columns
in Python (`audio_calls.transcript` for "did it connect / how long",
`lead_analysis.agent_debrief` for the six dimension scores), so every
call-derived figure is bounded: an explicit `start`/`end` wins, otherwise the
trailing `days` window (`DEFAULT_WINDOW_DAYS`). Lead-derived figures (close %,
revenue, closed_won) stay all-time: a lead's assignment and its close can
straddle any window and there is no non-arbitrary way to range-scope that
ratio. Only the columns the maths needs are selected — never whole ORM rows.
# TODO(typed-columns): replace the transcript/agent_debrief reads with SQL
# AVG over lead_analysis.agent_total / the dimension columns and a
# `connected`/`duration_seconds` column on audio_calls.

Indexes targeted
----------------
- calls per telecaller: `ix_audio_calls_telecaller_id` with the org filter
  (`ix_audio_calls_org_created_at` serves the org+date shape once reads key on
  created_at; today they key on `timestamp`, which has its own index);
  `ix_lead_analysis_call_id` for the join.
- lead stats: `ix_leads_org_assigned_to` (org, assigned_to IN (...)).
- attendance today: `uq_attendance_user_date`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from fastapi import HTTPException, status
from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import Session

from app.api.attendance import IST, _today_ist
from app.models import Attendance, AudioCall, CallLog, Lead, LeadAnalysis, User
from app.services.dashboard_common import (
    ALERT_DEFAULTS,
    DEFAULT_WINDOW_DAYS,
    TERMINAL_STAGES,
    aware,
    merge_alert_config,
    utc_date,
    window_floor,
)
from app.utils.lead_intelligence import DEBRIEF_DIMENSIONS, averaged_debrief_dimensions, mmss_to_seconds
from app.utils.memory_bubble import contact_key_from_call_id

_DIMENSIONS = DEBRIEF_DIMENSIONS


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CallRow:
    """One call plus the parts of its completed analysis the page needs —
    the columns selected by `_call_rows`, nothing more."""

    call_id: str
    telecaller_id: Optional[str]
    timestamp: Optional[datetime]
    transcript: Any
    audio_file_url: Optional[str]
    capture_source: Optional[str]
    lead_id: Optional[str]
    analysed: bool               # a `completed` analysis exists (its verdict may still be NULL)
    lead_verdict: Optional[str]
    agent_debrief: Any

    @property
    def turns(self) -> list:
        return (self.transcript.get("turns") or []) if isinstance(self.transcript, dict) else []

    @property
    def connected(self) -> bool:
        return bool(self.turns)

    @property
    def duration_label(self) -> Optional[str]:
        """"MM:SS" of the last transcript turn ~= how long the call ran. There
        is no duration column; this is the same derivation every other screen
        uses, so a call is quoted the same length everywhere."""
        turns = self.turns
        return turns[-1].get("timestamp") if turns else None

    @property
    def debrief(self) -> Optional[Dict[str, Any]]:
        return self.agent_debrief if self.analysed and isinstance(self.agent_debrief, dict) else None

    @property
    def total_score(self) -> Optional[float]:
        total = (self.debrief or {}).get("total_score")
        return total if isinstance(total, (int, float)) else None

    @property
    def slug(self) -> str:
        return contact_key_from_call_id(self.call_id)


def _call_rows(
    db: Session,
    org_id: str,
    telecaller_ids: Optional[List[str]],
    start: Optional[datetime],
    end: Optional[datetime],
    *,
    offset: int = 0,
    limit: Optional[int] = None,
) -> List[CallRow]:
    """Calls for these telecallers in `[start, end)`, newest first, each with
    its completed analysis LEFT JOINed on (so unanalysed calls still count as
    calls). One statement; `offset`/`limit` page it for the call log.
    `telecaller_ids=None` means the whole org."""
    if telecaller_ids is not None and not telecaller_ids:
        return []
    query = (
        db.query(
            AudioCall.call_id, AudioCall.telecaller_id, AudioCall.timestamp, AudioCall.transcript,
            AudioCall.audio_file_url, AudioCall.capture_source, AudioCall.lead_id,
            LeadAnalysis.status, LeadAnalysis.lead_verdict, LeadAnalysis.agent_debrief,
        )
        .outerjoin(
            LeadAnalysis,
            and_(LeadAnalysis.call_id == AudioCall.call_id, LeadAnalysis.status == "completed"),
        )
        .filter(AudioCall.org_id == org_id)
    )
    if telecaller_ids is not None:
        query = query.filter(AudioCall.telecaller_id.in_(telecaller_ids))
    if start is not None:
        query = query.filter(AudioCall.timestamp >= start)
    if end is not None:
        query = query.filter(AudioCall.timestamp < end)
    query = query.order_by(AudioCall.timestamp.desc(), AudioCall.call_id.desc())
    if offset:
        query = query.offset(offset)
    if limit is not None:
        query = query.limit(limit)
    return [
        CallRow(
            call_id=call_id, telecaller_id=tc_id, timestamp=ts, transcript=transcript,
            audio_file_url=audio_url, capture_source=capture_source, lead_id=lead_id,
            analysed=analysis_status is not None, lead_verdict=verdict, agent_debrief=debrief,
        )
        for call_id, tc_id, ts, transcript, audio_url, capture_source, lead_id, analysis_status, verdict, debrief
        in query
    ]


@dataclass(frozen=True)
class LeadStats:
    assigned: int = 0
    closed_won: int = 0
    revenue: int = 0
    open_leads: int = 0
    closed_today: int = 0
    revenue_today: int = 0


def _lead_stats(
    db: Session, org_id: str, telecaller_ids: List[str], *, start_of_today: Optional[datetime] = None
) -> Dict[str, LeadStats]:
    """Per-telecaller lead figures in one grouped statement. `closed_today` /
    `revenue_today` come from the SAME rows (closed_at >= start_of_today) so
    the "Deals Closed Today" count and its rupee figure can never disagree."""
    if not telecaller_ids:
        return {}
    won = Lead.pipeline_stage == "Closed Won"
    deal = func.coalesce(Lead.deal_value, 0)
    today = and_(won, Lead.closed_at >= start_of_today) if start_of_today is not None else won
    rows = (
        db.query(
            Lead.assigned_to,
            func.count(Lead.id),
            func.sum(case((won, 1), else_=0)),
            func.sum(case((won, deal), else_=0)),
            func.sum(case((Lead.pipeline_stage.notin_(TERMINAL_STAGES), 1), else_=0)),
            func.sum(case((today, 1), else_=0)),
            func.sum(case((today, deal), else_=0)),
        )
        .filter(Lead.org_id == org_id, Lead.assigned_to.in_(telecaller_ids))
        .group_by(Lead.assigned_to)
        .all()
    )
    return {
        tc_id: LeadStats(
            assigned=assigned or 0, closed_won=closed or 0, revenue=int(revenue or 0),
            open_leads=open_leads or 0, closed_today=closed_today or 0, revenue_today=int(revenue_today or 0),
        )
        for tc_id, assigned, closed, revenue, open_leads, closed_today, revenue_today in rows
    }


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def compute_metrics(calls: List[CallRow], stats: LeadStats, *, compute_trend: bool = True) -> Dict[str, Any]:
    """Pure aggregation over already-fetched rows for one telecaller."""
    total_calls = len(calls)
    connected = [c for c in calls if c.connected]
    connect_pct = round(100 * len(connected) / total_calls, 1) if total_calls else 0.0

    verdicts = [c.lead_verdict for c in calls if c.analysed]
    positive = [v for v in verdicts if v in ("Hot", "Warm")]
    positive_pct = round(100 * len(positive) / len(verdicts), 1) if verdicts else 0.0

    close_pct = round(100 * stats.closed_won / stats.assigned, 1) if stats.assigned else 0.0

    # 5 dims * 20pts + punctuality * 10pts = /110 (punctuality is additive, see
    # lead_analyzer.py). Shared with the Manage Team page via
    # averaged_debrief_dimensions so the same telecaller can't show two
    # different quality numbers.
    debriefs = [c.debrief for c in calls if c.debrief is not None]
    dims = averaged_debrief_dimensions(debriefs)
    quality = round(sum(dims.values())) if debriefs else 0

    talk_times = [
        secs for secs in (mmss_to_seconds(c.turns[-1].get("timestamp")) for c in connected) if secs is not None
    ]
    talk_time_seconds = round(sum(talk_times) / len(talk_times)) if talk_times else 0

    # The trailing-14-vs-previous-14-day trend is relative to *now*, not to any
    # caller-supplied date range — comparing it against an arbitrary custom
    # range would be misleading, so range-scoped callers skip it (trend=None).
    trend = None
    if compute_trend:
        now = datetime.now(timezone.utc)
        cur_start, prev_start = now - timedelta(days=14), now - timedelta(days=28)
        cur_scores, prev_scores = [], []
        for c in calls:
            ts = aware(c.timestamp)
            total = c.total_score
            if ts is None or total is None:
                continue
            if ts >= cur_start:
                cur_scores.append(total)
            elif prev_start <= ts < cur_start:
                prev_scores.append(total)
        if cur_scores and prev_scores:
            trend = "up" if (sum(cur_scores) / len(cur_scores)) >= (sum(prev_scores) / len(prev_scores)) else "down"

    return {
        "calls": total_calls,
        "connected": len(connected),
        "connect_pct": connect_pct,
        "positive_pct": positive_pct,
        "closed_won": stats.closed_won,
        "close_pct": close_pct,
        "revenue": stats.revenue,
        "talk_time_seconds": talk_time_seconds,
        "quality": quality,
        "trend": trend,
        "dimensions": dims,
    }


def metrics_batch(
    db: Session,
    org_id: str,
    telecaller_ids: List[str],
    *,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    days: Optional[int] = DEFAULT_WINDOW_DAYS,
) -> Dict[str, Dict[str, Any]]:
    """Metrics for many telecallers in two statements. `start`/`end` (UTC,
    end exclusive) scope the call-derived figures; with no `start` the
    trailing `days` window applies (None = unbounded)."""
    if not telecaller_ids:
        return {}
    floor = window_floor(start, days)
    calls_by_tc: Dict[str, List[CallRow]] = {tid: [] for tid in telecaller_ids}
    for call in _call_rows(db, org_id, telecaller_ids, floor, end):
        calls_by_tc[call.telecaller_id].append(call)
    stats = _lead_stats(db, org_id, telecaller_ids)
    compute_trend = start is None and end is None
    return {
        tid: compute_metrics(calls_by_tc[tid], stats.get(tid, LeadStats()), compute_trend=compute_trend)
        for tid in telecaller_ids
    }


def _telecallers(db: Session, org_id: str) -> List[User]:
    return db.query(User).filter(User.org_id == org_id, User.role == "telecaller").all()


def _one_telecaller(db: Session, org_id: str, telecaller_id: str) -> User:
    telecaller = (
        db.query(User)
        .filter(User.id == telecaller_id, User.org_id == org_id, User.role == "telecaller")
        .first()
    )
    if telecaller is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Telecaller not found")
    return telecaller


def team_average(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    def _avg(key: str) -> float:
        vals = [r[key] for r in results]
        return round(sum(vals) / len(vals), 1) if vals else 0.0

    return {
        "calls": round(_avg("calls")),
        "connect_pct": _avg("connect_pct"),
        "positive_pct": _avg("positive_pct"),
        "close_pct": _avg("close_pct"),
        "talk_time_seconds": round(_avg("talk_time_seconds")),
        "quality": round(_avg("quality")),
        "dimensions": {
            dim: round(sum(r["dimensions"][dim] for r in results) / len(results)) if results else 0
            for dim in _DIMENSIONS
        },
    }


def performance(
    db: Session,
    org_id: str,
    *,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    days: Optional[int] = DEFAULT_WINDOW_DAYS,
) -> Dict[str, Any]:
    """The Performance List page and the telecaller_performance report."""
    telecallers = _telecallers(db, org_id)
    metrics_by_tc = metrics_batch(db, org_id, [tc.id for tc in telecallers], start=start, end=end, days=days)
    results = [{"id": tc.id, "name": tc.name, **metrics_by_tc[tc.id]} for tc in telecallers]
    return {"telecallers": results, "team_average": team_average(results)}


# ---------------------------------------------------------------------------
# Team health board (Active/Break/Inactive/Absent) — PRD Layer 1-B
# ---------------------------------------------------------------------------

def telecaller_status(
    now: datetime,
    attendance: Optional[Attendance],
    last_call_at: Optional[datetime],
    break_threshold_min: int = ALERT_DEFAULTS["break_threshold_min"],
    inactive_threshold_min: int = ALERT_DEFAULTS["inactive_threshold_min"],
) -> str:
    """Heuristic status derived from existing Attendance + AudioCall timestamps.
    There's no live presence/break-toggle system, so this approximates the
    PRD's board (Active = on shift and called within the break threshold,
    Break = quiet for longer, Inactive = longer still or checked out, Absent =
    never checked in today)."""
    if attendance is None or attendance.check_in_at is None:
        return "Absent"
    if attendance.check_out_at is not None:
        return "Inactive"
    reference = aware(last_call_at or attendance.check_in_at)
    minutes_since = (now - reference).total_seconds() / 60
    if minutes_since <= break_threshold_min:
        return "Active"
    if minutes_since <= inactive_threshold_min:
        return "Break"
    return "Inactive"


def _idle_minutes(now: datetime, attendance: Optional[Attendance], last_call_at: Optional[datetime]) -> Optional[int]:
    if attendance is None or attendance.check_in_at is None or attendance.check_out_at is not None:
        return None  # Absent/Inactive telecallers aren't "idling" — they're not on shift
    reference = aware(last_call_at or attendance.check_in_at)
    return max(0, round((now - reference).total_seconds() / 60))


def _start_of_today_ist() -> datetime:
    # "Today" is bucketed in IST (see attendance.py) — using the UTC calendar
    # date would miss a just-checked-in telecaller's Attendance row during the
    # ~5.5h window where IST's date is already ahead of UTC's.
    return datetime.combine(_today_ist(), datetime.min.time(), tzinfo=IST).astimezone(timezone.utc)


def team_status(db: Session, user: User, *, days: Optional[int] = DEFAULT_WINDOW_DAYS) -> Dict[str, Any]:
    """One row per telecaller with a derived status plus calls/connected/
    closed/quality/revenue, from the same batch metrics as `performance`."""
    org_id = user.org_id
    telecallers = _telecallers(db, org_id)
    telecaller_ids = [tc.id for tc in telecallers]
    now = datetime.now(timezone.utc)
    today = _today_ist()
    start_of_today = _start_of_today_ist()
    cfg = merge_alert_config(user.organization.alert_config if user.organization else None)

    floor = window_floor(None, days)
    calls_by_tc: Dict[str, List[CallRow]] = {tid: [] for tid in telecaller_ids}
    for call in _call_rows(db, org_id, telecaller_ids, floor, None):
        calls_by_tc[call.telecaller_id].append(call)
    stats = _lead_stats(db, org_id, telecaller_ids, start_of_today=start_of_today)

    attendance_by_tc: Dict[str, Attendance] = {
        a.user_id: a
        for a in db.query(Attendance).filter(
            Attendance.org_id == org_id, Attendance.user_id.in_(telecaller_ids), Attendance.date == today
        )
    } if telecaller_ids else {}
    last_call_by_tc: Dict[str, datetime] = dict(
        db.query(AudioCall.telecaller_id, func.max(AudioCall.timestamp))
        .filter(
            AudioCall.org_id == org_id,
            AudioCall.telecaller_id.in_(telecaller_ids),
            AudioCall.timestamp >= start_of_today,
        )
        .group_by(AudioCall.telecaller_id)
    ) if telecaller_ids else {}

    results = []
    for tc in telecallers:
        metrics = compute_metrics(calls_by_tc[tc.id], stats.get(tc.id, LeadStats()))
        tc_stats = stats.get(tc.id, LeadStats())
        attendance = attendance_by_tc.get(tc.id)
        last_call = last_call_by_tc.get(tc.id)
        results.append({
            "id": tc.id,
            "name": tc.name,
            "status": telecaller_status(
                now, attendance, last_call, cfg["break_threshold_min"], cfg["inactive_threshold_min"]
            ),
            "calls": metrics["calls"],
            "connected": metrics["connected"],
            # All-time: every lead of theirs currently sitting in Closed Won.
            "closed_won": metrics["closed_won"],
            # Just today, and paired with revenue_today off the same rows.
            "closed_today": tc_stats.closed_today,
            "quality": metrics["quality"],
            "trend": metrics["trend"],
            "revenue_today": tc_stats.revenue_today,
            # Currently-open leads sitting with each telecaller — their working
            # queue, not their all-time assignment count.
            "leads_assigned": tc_stats.open_leads,
            "last_call_at": last_call.isoformat() if last_call else None,
            "idle_minutes": _idle_minutes(now, attendance, last_call),
        })
    return {"telecallers": results}


# ---------------------------------------------------------------------------
# Coaching & Development recommendation queue (read-only) — PRD Layer 2-D
# ---------------------------------------------------------------------------

# /20 for the 5 original dimensions, /10 for punctuality (see lead_analyzer.py).
_COACHING_THRESHOLDS = {
    "opening": 12, "discovery": 12, "pitch": 12,
    "objection_handling": 12, "closing": 12, "punctuality": 5,
}
_COACHING_LABELS = {
    "opening": "Opening", "discovery": "Discovery", "pitch": "Pitch",
    "objection_handling": "Objection Handling", "closing": "Closing", "punctuality": "Punctuality",
}
_COACHING_ACTIONS = {
    "opening": "Review opening scripts and greeting technique",
    "discovery": "Coach on asking better discovery/qualifying questions",
    "pitch": "Practice pitch delivery and value-proposition framing",
    "objection_handling": "Role-play the team's most common objections",
    "closing": "Review closing techniques and call-to-action phrasing",
    "punctuality": "Work on call pacing — avoid dead air and rambling",
}
_COACHING_WINDOW_DAYS = 14
_COACHING_MIN_CALLS = 3  # below this, a low average isn't a confident signal


def coaching_queue(db: Session, org_id: str) -> Dict[str, Any]:
    """Flags telecallers whose trailing-14-day average on any scoring
    dimension falls below a threshold. Derived entirely from existing
    call/analysis data — one lean statement (telecaller_id + agent_debrief)."""
    telecallers = _telecallers(db, org_id)
    telecaller_ids = [tc.id for tc in telecallers]
    window_start = datetime.now(timezone.utc) - timedelta(days=_COACHING_WINDOW_DAYS)

    # TODO(typed-columns): replace with SQL AVG over the six dimension columns.
    debriefs_by_tc: Dict[str, List[Dict[str, Any]]] = {tid: [] for tid in telecaller_ids}
    if telecaller_ids:
        for tc_id, debrief in (
            db.query(AudioCall.telecaller_id, LeadAnalysis.agent_debrief)
            .join(LeadAnalysis, LeadAnalysis.call_id == AudioCall.call_id)
            .filter(
                AudioCall.org_id == org_id,
                AudioCall.telecaller_id.in_(telecaller_ids),
                AudioCall.timestamp >= window_start,
                LeadAnalysis.status == "completed",
            )
        ):
            if isinstance(debrief, dict):
                debriefs_by_tc[tc_id].append(debrief)

    queue: List[Dict[str, Any]] = []
    for tc in telecallers:
        debriefs = debriefs_by_tc[tc.id]
        # Telecallers with no scored calls are surfaced as their own queue
        # items — dropping them made an otherwise-empty queue read as "the
        # whole team is above threshold" even when someone had a 0/110.
        if not debriefs:
            queue.append({
                "telecaller_id": tc.id,
                "telecaller_name": tc.name,
                "issue": f"No scored calls in the last {_COACHING_WINDOW_DAYS} days — nothing to coach on yet",
                "recommended_action": "Check that this telecaller is active and their calls are being recorded and analysed.",
                "priority": "High",
            })
            continue
        if len(debriefs) < _COACHING_MIN_CALLS:
            queue.append({
                "telecaller_id": tc.id,
                "telecaller_name": tc.name,
                "issue": (
                    f"Only {len(debriefs)} scored call(s) in the last {_COACHING_WINDOW_DAYS} days — "
                    "too few to assess dimensions reliably"
                ),
                "recommended_action": "Revisit once there are a few more scored calls this period.",
                "priority": "Low",
            })
            continue

        for dim, threshold in _COACHING_THRESHOLDS.items():
            vals = [d.get(f"{dim}_score") for d in debriefs if isinstance(d.get(f"{dim}_score"), (int, float))]
            if not vals:
                continue
            avg = sum(vals) / len(vals)
            if avg >= threshold:
                continue
            gap_ratio = (threshold - avg) / threshold
            priority = "High" if gap_ratio >= 0.5 else "Medium" if gap_ratio >= 0.25 else "Low"
            max_score = 10 if dim == "punctuality" else 20
            queue.append({
                "telecaller_id": tc.id,
                "telecaller_name": tc.name,
                "issue": (
                    f"{_COACHING_LABELS[dim]} averaging {round(avg, 1)}/{max_score} "
                    f"over the last {_COACHING_WINDOW_DAYS} days ({len(debriefs)} calls)"
                ),
                "recommended_action": _COACHING_ACTIONS[dim],
                "priority": priority,
            })

    priority_rank = {"High": 0, "Medium": 1, "Low": 2}
    queue.sort(key=lambda r: priority_rank[r["priority"]])
    return {"queue": queue}


# ---------------------------------------------------------------------------
# Telecaller detail + paginated call log
# ---------------------------------------------------------------------------

def _leads_for_calls(db: Session, org_id: str, calls: Iterable[CallRow]) -> Dict[str, Lead]:
    """{lead.id: Lead} ∪ {lead.contact_key: Lead} for the contacts these calls
    belong to, in ONE query: FK-linked calls resolve by `lead_id`, legacy rows
    (NULL `lead_id`) by the call_id slug against `contact_key`."""
    ids = {c.lead_id for c in calls if c.lead_id}
    slugs = {c.slug for c in calls if not c.lead_id}
    if not ids and not slugs:
        return {}
    clauses = []
    if ids:
        clauses.append(Lead.id.in_(ids))
    if slugs:
        clauses.append(Lead.contact_key.in_(slugs))
    out: Dict[str, Lead] = {}
    for lead in db.query(Lead).filter(Lead.org_id == org_id, or_(*clauses)):
        out[lead.id] = lead
        out[lead.contact_key] = lead
    return out


def call_row(call: CallRow, leads_by_key: Dict[str, Lead]) -> Dict[str, Any]:
    """One call as every list on the Telecaller Detail page renders it —
    shared by Call Log / Best Calls / Needs Review and the paginated log, so a
    call can't describe itself differently depending on the tab."""
    slug = call.slug
    lead = (leads_by_key.get(call.lead_id) if call.lead_id else None) or leads_by_key.get(slug)
    return {
        "call_id": call.call_id,
        "timestamp": call.timestamp.isoformat() if call.timestamp else None,
        "duration_label": call.duration_label,
        # Who the call was with. Falls back to the contact key (a phone number
        # in production) rather than "Unknown" when no Lead row exists — a call
        # can land before a lead is formally created.
        "lead_id": lead.id if lead else None,
        "lead_name": (lead.name if lead and lead.name else None) or slug.replace("_", " ").title(),
        "phone": (lead.phone if lead else None) or (slug if slug.isdigit() else None),
        "lead_verdict": call.lead_verdict if call.analysed else None,
        "total_score": call.total_score,
        "has_audio": bool(call.audio_file_url),
        "capture_source": call.capture_source,
    }


def performance_detail(
    db: Session,
    user: User,
    telecaller_id: str,
    *,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    days: Optional[int] = DEFAULT_WINDOW_DAYS,
) -> Dict[str, Any]:
    """Single-telecaller page: live status, windowed metrics, best / needs-
    review / timeline tabs, a fixed 14-day daily chart and the open leads
    with their latest call. The calls are fetched ONCE and reused by every
    section (they used to be loaded three times)."""
    org_id = user.org_id
    telecaller = _one_telecaller(db, org_id, telecaller_id)
    now = datetime.now(timezone.utc)
    today_ist = _today_ist()
    today_start = _start_of_today_ist()
    cfg = merge_alert_config(user.organization.alert_config if user.organization else None)

    # Live status/idle — same rule as team_status, computed fresh regardless
    # of the window params, which scope the historical metrics, not "is on
    # shift now".
    today_attendance = (
        db.query(Attendance)
        .filter(Attendance.org_id == org_id, Attendance.user_id == telecaller_id, Attendance.date == today_ist)
        .first()
    )
    today_last_call_at = aware(
        db.query(func.max(AudioCall.timestamp))
        .filter(AudioCall.org_id == org_id, AudioCall.telecaller_id == telecaller_id, AudioCall.timestamp >= today_start)
        .scalar()
    )
    live_status = telecaller_status(
        now, today_attendance, today_last_call_at, cfg["break_threshold_min"], cfg["inactive_threshold_min"]
    )

    floor = window_floor(start, days)
    calls = _call_rows(db, org_id, [telecaller_id], floor, end)  # newest first
    stats = _lead_stats(db, org_id, [telecaller_id]).get(telecaller_id, LeadStats())
    metrics = compute_metrics(calls, stats, compute_trend=start is None and end is None)

    leads_by_key = _leads_for_calls(db, org_id, calls)
    scored_calls = [row for row in (call_row(c, leads_by_key) for c in calls) if row["total_score"] is not None]
    best_calls = sorted(scored_calls, key=lambda c: c["total_score"], reverse=True)[:5]
    needs_review = sorted(scored_calls, key=lambda c: c["total_score"])[:5]
    timeline = [call_row(c, leads_by_key) for c in calls if c.timestamp is not None][:20]

    # Last 14 real calendar days, zero-filled — the chart's own fixed window,
    # independent of the params above. Bucketed in Python because the UTC day
    # of a timestamptz is not what SQL's date() gives on an IST connection.
    window_start_date = now.date() - timedelta(days=13)
    window_start = datetime.combine(window_start_date, datetime.min.time(), tzinfo=timezone.utc)
    counts_by_day: Dict[str, int] = {}
    for (ts,) in db.query(AudioCall.timestamp).filter(
        AudioCall.org_id == org_id, AudioCall.telecaller_id == telecaller_id, AudioCall.timestamp >= window_start
    ):
        if ts is not None:
            key = utc_date(ts).isoformat()
            counts_by_day[key] = counts_by_day.get(key, 0) + 1
    daily_calls = [
        {"date": day, "count": counts_by_day.get(day, 0)}
        for day in ((window_start_date + timedelta(days=i)).isoformat() for i in range(14))
    ]

    # Open leads with this telecaller, each with its most recent call from
    # the rows already fetched (no query per lead).
    latest_by_key: Dict[str, CallRow] = {}
    for c in calls:  # newest first, so the first sighting of a key is its latest call
        if c.timestamp is None:
            continue
        for key in (c.lead_id, c.slug):
            if key and key not in latest_by_key:
                latest_by_key[key] = c
    open_leads = (
        db.query(Lead)
        .filter(Lead.org_id == org_id, Lead.assigned_to == telecaller_id, Lead.pipeline_stage.notin_(TERMINAL_STAGES))
        .all()
    )
    leads_assigned = []
    for lead in open_leads:
        last = latest_by_key.get(lead.id) or latest_by_key.get(lead.contact_key)
        updated_at = aware(lead.updated_at or lead.created_at)
        leads_assigned.append({
            "id": lead.id,
            "name": lead.name or lead.contact_key,
            "pipeline_stage": lead.pipeline_stage,
            "deal_value": lead.deal_value,
            "phone": lead.phone,
            "source": lead.source,
            "reason": lead.reason,
            "created_at": lead.created_at.isoformat() if lead.created_at else None,
            "days_stuck": max(0, (now - updated_at).days) if updated_at else 0,
            # None when this telecaller has never called them — rendered as
            # "No calls yet", which is the actionable state.
            "last_call": call_row(last, leads_by_key) if last else None,
        })

    return {
        "id": telecaller.id,
        "name": telecaller.name,
        "status": live_status,
        "idle_minutes": _idle_minutes(now, today_attendance, today_last_call_at),
        **metrics,
        "best_calls": best_calls,
        "needs_review": needs_review,
        "timeline": timeline,
        "daily_calls": daily_calls,
        "leads_assigned": leads_assigned,
    }


def call_log(
    db: Session,
    org_id: str,
    telecaller_id: str,
    *,
    start: Optional[datetime],
    end: Optional[datetime],
    skip: int,
    limit: int,
) -> Dict[str, Any]:
    """Paginated call log for one telecaller — the "View all" destination for
    the detail page's Call Log card (whose inline timeline is capped at 20)."""
    _one_telecaller(db, org_id, telecaller_id)
    limit = max(1, min(limit, 100))
    skip = max(0, skip)

    base = db.query(AudioCall).filter(AudioCall.telecaller_id == telecaller_id, AudioCall.org_id == org_id)
    if start is not None:
        base = base.filter(AudioCall.timestamp >= start)
    if end is not None:
        base = base.filter(AudioCall.timestamp < end)
    total = base.count()

    calls = _call_rows(db, org_id, [telecaller_id], start, end, offset=skip, limit=limit)
    leads_by_key = _leads_for_calls(db, org_id, calls)
    return {"calls": [call_row(c, leads_by_key) for c in calls], "total": total, "skip": skip, "limit": limit}


def org_calls(
    db: Session, org_id: str, *, telecaller_ids: Optional[List[str]] = None, start: Optional[datetime] = None,
    end: Optional[datetime] = None, skip: int = 0, limit: int = 50,
) -> Dict[str, Any]:
    """Every recorded call in the org, newest first, with who made it and the
    outcome they tapped. Calls by founders and admins are included."""
    base = db.query(func.count(AudioCall.call_id)).filter(AudioCall.org_id == org_id)
    if telecaller_ids:
        base = base.filter(AudioCall.telecaller_id.in_(telecaller_ids))
    if start is not None:
        base = base.filter(AudioCall.timestamp >= start)
    if end is not None:
        base = base.filter(AudioCall.timestamp < end)
    calls = _call_rows(db, org_id, telecaller_ids or None, start, end, offset=skip, limit=limit)
    leads_by_key = _leads_for_calls(db, org_id, calls)
    names = dict(db.query(User.id, User.name).filter(User.org_id == org_id))
    outcomes = dict(
        db.query(CallLog.audio_call_id, CallLog.disposition).filter(
            CallLog.org_id == org_id, CallLog.disposition.isnot(None),
            CallLog.audio_call_id.in_([c.call_id for c in calls] or [""]),
        )
    )
    return {
        "calls": [
            {**call_row(c, leads_by_key), "telecaller_id": c.telecaller_id,
             "telecaller_name": names.get(c.telecaller_id), "disposition": outcomes.get(c.call_id)}
            for c in calls
        ],
        "total": base.scalar() or 0, "skip": skip, "limit": limit,
    }
