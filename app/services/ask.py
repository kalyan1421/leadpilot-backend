"""R21: "Ask LeadPilot". Plain questions over a FIXED set of reports.

No model writes SQL and no question leaves the server: words in the question
pick one report and one period, and the report is an ordinary org-scoped
query. A question that matches nothing says so and offers ones that work,
rather than guessing.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session

from app.models import CallLog, ClientVisit, FollowUp, Lead, MemoryBubble, User
from app.services.dashboard_common import TERMINAL_STAGES
from app.services.digest import IST, rupees

SUGGESTIONS = [
    "How many calls did each telecaller make this week?",
    "Which leads have never been called?",
    "How much revenue did we close this month?",
    "Which lead source brings the most revenue?",
    "Who has overdue callbacks?",
    "Which hot leads are still open?",
    "What were the call outcomes in the last 7 days?",
    "How many visits were no-shows in the last 30 days?",
]
ROW_LIMIT = 25
Period = Tuple[datetime, datetime, str]


def period_for(question: str, now: datetime, default_days: int = 30) -> Period:
    q = question.lower()
    day = now.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    month = day.replace(day=1)
    if match := re.search(r"(?:last|past)\s+(\d{1,3})\s+days?", q):
        days = max(1, min(int(match.group(1)), 365))
        start, end, label = now - timedelta(days=days), now, f"in the last {days} days"
    elif "yesterday" in q:
        start, end, label = day - timedelta(days=1), day, "yesterday"
    elif "today" in q:
        start, end, label = day, now, "today"
    elif "last week" in q:
        monday = day - timedelta(days=day.weekday())
        start, end, label = monday - timedelta(days=7), monday, "last week"
    elif "week" in q:
        start, end, label = day - timedelta(days=day.weekday()), now, "this week"
    elif "last month" in q:
        start, end, label = (month - timedelta(days=1)).replace(day=1), month, "last month"
    elif "month" in q:
        start, end, label = month, now, "this month"
    else:
        start, end, label = now - timedelta(days=default_days), now, f"in the last {default_days} days"
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc), label


def _result(answer: str, columns: List[str], rows: List[list], link: Optional[str] = None,
            total: Optional[int] = None) -> Dict[str, Any]:
    return {"matched": True, "answer": answer, "columns": columns, "rows": rows[:ROW_LIMIT],
            "total_rows": total if total is not None else len(rows), "link": link}


def _open(query):
    return query.filter(or_(Lead.pipeline_stage.is_(None), ~Lead.pipeline_stage.in_(TERMINAL_STAGES)))


def _calls(db: Session, org_id: str, p: Period, now: datetime) -> Dict[str, Any]:
    rows = (
        db.query(User.name, func.count(CallLog.id), func.sum(case((CallLog.duration_seconds > 0, 1), else_=0)))
        .join(CallLog, CallLog.telecaller_id == User.id)
        .filter(CallLog.org_id == org_id, CallLog.direction == "outbound", CallLog.called_at >= p[0], CallLog.called_at < p[1])
        .group_by(User.id, User.name).order_by(func.count(CallLog.id).desc(), User.name).all()
    )
    total = sum(r[1] for r in rows)
    lead = f" {rows[0][0]} made the most, {rows[0][1]}." if len(rows) > 1 else ""
    return _result(f"The team made {total} outgoing calls {p[2]}.{lead}",
                   ["Telecaller", "Calls", "Answered"], [[n, c, int(a or 0)] for n, c, a in rows],
                   "/dashboard/telecallers/performance")


def _uncalled(db: Session, org_id: str, p: Period, now: datetime) -> Dict[str, Any]:
    called = db.query(CallLog.lead_id).filter(CallLog.org_id == org_id, CallLog.lead_id.isnot(None))
    q = _open(db.query(Lead.name, Lead.source, User.name, Lead.created_at).outerjoin(User, User.id == Lead.assigned_to)
              .filter(Lead.org_id == org_id, Lead.dnd.is_(False), Lead.pipeline_stage.in_(("New", "Assigned")),
                      ~Lead.id.in_(called)))
    total = q.count()
    rows = q.order_by(Lead.created_at.desc()).limit(ROW_LIMIT).all()
    return _result(f"{total} open lead{' has' if total == 1 else 's have'} never been called.",
                   ["Lead", "Source", "Owner", "Added"],
                   [[n, s or "-", o or "Unassigned", c.astimezone(IST).strftime("%d %b") if c else "-"] for n, s, o, c in rows],
                   "/dashboard/leakage", total)


def _revenue(db: Session, org_id: str, p: Period, now: datetime) -> Dict[str, Any]:
    q = db.query(Lead.name, Lead.deal_value, User.name).outerjoin(User, User.id == Lead.assigned_to).filter(
        Lead.org_id == org_id, Lead.pipeline_stage == "Closed Won", Lead.closed_at >= p[0], Lead.closed_at < p[1])
    rows = q.order_by(Lead.deal_value.desc()).all()
    total = sum(r[1] or 0 for r in rows)
    return _result(f"You closed {rupees(total)} from {len(rows)} deal{'' if len(rows) == 1 else 's'} {p[2]}.",
                   ["Client", "Value", "Telecaller"], [[n, rupees(v or 0), t or "-"] for n, v, t in rows], "/dashboard")


def _sources(db: Session, org_id: str, p: Period, now: datetime) -> Dict[str, Any]:
    won = case((Lead.pipeline_stage == "Closed Won", 1), else_=0)
    money = case((Lead.pipeline_stage == "Closed Won", Lead.deal_value), else_=0)
    rows = (
        db.query(Lead.source, func.count(Lead.id), func.sum(won), func.sum(money))
        .filter(Lead.org_id == org_id, Lead.created_at >= p[0], Lead.created_at < p[1])
        .group_by(Lead.source).order_by(func.sum(money).desc(), func.count(Lead.id).desc()).all()
    )
    if not rows:
        answer = f"No leads were added {p[2]}."
    elif rows[0][3]:
        answer = f"{rows[0][0] or 'Unknown'} brought the most revenue from leads added {p[2]}: {rupees(rows[0][3])}."
    else:
        answer = f"No leads added {p[2]} have closed yet. The list is ordered by lead count."
    return _result(answer, ["Source", "Leads", "Won", "Revenue"],
                   [[s or "Unknown", c, int(w or 0), rupees(m or 0)] for s, c, w, m in rows], "/dashboard/campaigns")


def _overdue(db: Session, org_id: str, p: Period, now: datetime) -> Dict[str, Any]:
    rows = (
        db.query(User.name, func.count(FollowUp.id), func.min(FollowUp.due_at))
        .join(FollowUp, FollowUp.telecaller_id == User.id)
        .filter(FollowUp.org_id == org_id, FollowUp.completed_at.is_(None), FollowUp.due_at < now)
        .group_by(User.id, User.name).order_by(func.count(FollowUp.id).desc()).all()
    )
    total = sum(r[1] for r in rows)
    return _result(f"{total} callback{' is' if total == 1 else 's are'} overdue right now.",
                   ["Telecaller", "Overdue", "Oldest"],
                   [[n, c, d.astimezone(IST).strftime("%d %b") if d.tzinfo else d.strftime("%d %b")] for n, c, d in rows],
                   "/dashboard/leakage")


def _hot(db: Session, org_id: str, p: Period, now: datetime) -> Dict[str, Any]:
    q = _open(db.query(Lead.name, User.name, MemoryBubble.headline)
              .join(MemoryBubble, (MemoryBubble.contact_key == Lead.contact_key) & (MemoryBubble.org_id == Lead.org_id))
              .outerjoin(User, User.id == Lead.assigned_to)
              .filter(Lead.org_id == org_id, func.lower(MemoryBubble.running_verdict) == "hot"))
    total = q.count()
    return _result(f"{total} open lead{' is' if total == 1 else 's are'} marked Hot.",
                   ["Lead", "Owner", "Summary"], [[n, o or "Unassigned", h or "-"] for n, o, h in q.limit(ROW_LIMIT)],
                   "/dashboard/leads", total)


OUTCOME_LABELS = {"no_answer": "No answer", "busy": "Busy", "switched_off": "Switched off",
                  "wrong_number": "Wrong number", "call_back": "Call back", "connected": "Connected"}


def _outcomes(db: Session, org_id: str, p: Period, now: datetime) -> Dict[str, Any]:
    rows = (
        db.query(CallLog.disposition, func.count(CallLog.id))
        .filter(CallLog.org_id == org_id, CallLog.disposition.isnot(None), CallLog.called_at >= p[0], CallLog.called_at < p[1])
        .group_by(CallLog.disposition).order_by(func.count(CallLog.id).desc()).all()
    )
    total = sum(c for _, c in rows)
    answer = f"Telecallers recorded an outcome on {total} call{'' if total == 1 else 's'} {p[2]}."
    if rows:
        answer += f" The most common was {OUTCOME_LABELS.get(rows[0][0], rows[0][0]).lower()}."
    return _result(answer, ["Outcome", "Calls"], [[OUTCOME_LABELS.get(d, d), c] for d, c in rows], "/dashboard/calls")


def _visits(db: Session, org_id: str, p: Period, now: datetime) -> Dict[str, Any]:
    counts = dict(
        db.query(ClientVisit.status, func.count(ClientVisit.id))
        .filter(ClientVisit.org_id == org_id, ClientVisit.scheduled_at >= p[0], ClientVisit.scheduled_at < p[1])
        .group_by(ClientVisit.status)
    )
    labels = (("scheduled", "Scheduled"), ("confirmed", "Confirmed"), ("attended", "Attended"),
              ("no_show", "No-show"), ("cancelled", "Cancelled"))
    return _result(f"{sum(counts.values())} visits were booked for {p[2].removeprefix('in ')}: "
                   f"{counts.get('attended', 0)} attended and {counts.get('no_show', 0)} no-shows.",
                   ["Status", "Visits"], [[label, counts.get(k, 0)] for k, label in labels], "/dashboard/appointments")


# First match wins, so the narrower questions come first.
INTENTS: List[Tuple[str, Callable[..., Dict[str, Any]]]] = [
    (r"no.?shows?|visits?|appointments?|meetings?", _visits),
    (r"outcomes?|no answer|wrong numbers?|switched off|dispositions?", _outcomes),
    (r"(never|not|n't)\s+(been\s+)?(yet\s+)?call|uncalled|untouched", _uncalled),
    (r"overdue|call.?backs?|follow.?ups?", _overdue),
    (r"\bsources?\b|channels?|campaigns?|facebook|google|instagram", _sources),
    (r"\bhot\b|warmest|best leads?", _hot),
    (r"revenue|sales|closed|\bwon\b|deals?|money|earn", _revenue),
    (r"\bcalls?\b|called|dial|telecallers?|\bteam\b", _calls),
]


def ask(db: Session, org_id: str, question: str, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    text = question.strip().lower()
    for pattern, report in INTENTS:
        if re.search(pattern, text):
            return {**report(db, org_id, period_for(text, now), now), "question": question.strip(), "suggestions": []}
    return {"matched": False, "question": question.strip(), "columns": [], "rows": [], "total_rows": 0, "link": None,
            "answer": "I can't answer that one yet. Try one of these.", "suggestions": SUGGESTIONS}
