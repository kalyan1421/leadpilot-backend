"""R15: the founder's morning digest. Counted, not written by an AI, so it is
free, instant and never wrong about a number.

"Yesterday" is the previous IST calendar day. The backlog figures (uncalled
leads, overdue callbacks, open escalations) are as of now.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models import AudioCall, CallLog, ClientVisit, FollowUp, Lead, Notification, User
from app.services.dashboard_common import TERMINAL_STAGES
from app.services.escalations import TYPES as ESCALATION_TYPES
from app.utils.notifications import add_notification

IST = timezone(timedelta(hours=5, minutes=30))
DIGEST_TYPE = "daily_digest"


def rupees(amount: int) -> str:
    """12,34,567 grouping."""
    s = str(abs(int(amount)))
    if len(s) > 3:
        head, tail, parts = s[:-3], s[-3:], []
        while head:
            parts.insert(0, head[-2:])
            head = head[:-2]
        s = ",".join(parts + [tail])
    return f"{'-' if amount < 0 else ''}₹{s}"


def _n(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def called_lead_ids(db: Session, org_id: str):
    """Leads with a call: in a phone's log, or recorded and uploaded."""
    return db.query(CallLog.lead_id).filter(CallLog.org_id == org_id, CallLog.lead_id.isnot(None)).union(
        db.query(AudioCall.lead_id).filter(AudioCall.org_id == org_id, AudioCall.lead_id.isnot(None)))


def compute(db: Session, org_id: str, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    start, end = (today - timedelta(days=1)).astimezone(timezone.utc), today.astimezone(timezone.utc)
    count = lambda q: int(q.scalar() or 0)  # noqa: E731
    leads = lambda *f: db.query(func.count(Lead.id)).filter(Lead.org_id == org_id, *f)  # noqa: E731
    logs = lambda *f: db.query(func.count(CallLog.id)).filter(  # noqa: E731
        CallLog.org_id == org_id, CallLog.called_at >= start, CallLog.called_at < end, *f)

    called = called_lead_ids(db, org_id)
    won = (Lead.pipeline_stage == "Closed Won", Lead.closed_at >= start, Lead.closed_at < end)
    f = {
        "new_leads": count(leads(Lead.created_at >= start, Lead.created_at < end)),
        "calls_made": count(logs(CallLog.direction == "outbound")),
        "calls_answered": count(logs(CallLog.direction == "outbound", CallLog.duration_seconds > 0)),
        "missed_calls": count(logs(CallLog.direction == "missed")),
        "deals_won": count(leads(*won)),
        "revenue": count(db.query(func.sum(Lead.deal_value)).filter(Lead.org_id == org_id, *won)),
        "uncalled_leads": count(leads(
            or_(Lead.pipeline_stage.is_(None), ~Lead.pipeline_stage.in_(TERMINAL_STAGES)),
            Lead.dnd.is_(False), Lead.pipeline_stage.in_(("New", "Assigned")), ~Lead.id.in_(called))),
        "overdue_follow_ups": count(db.query(func.count(FollowUp.id)).filter(
            FollowUp.org_id == org_id, FollowUp.completed_at.is_(None), FollowUp.due_at < now)),
        "open_escalations": count(db.query(func.count(Notification.id)).filter(
            Notification.org_id == org_id, Notification.type.in_(ESCALATION_TYPES), Notification.resolved_at.is_(None))),
        "visits_today": count(db.query(func.count(ClientVisit.id)).filter(
            ClientVisit.org_id == org_id, ClientVisit.status.in_(("scheduled", "confirmed")),
            ClientVisit.scheduled_at >= end, ClientVisit.scheduled_at < end + timedelta(days=1))),
    }
    yesterday = f"Yesterday: {_n(f['new_leads'], 'new lead', 'new leads')}, {_n(f['calls_made'], 'call', 'calls')} " \
                f"({f['calls_answered']} answered), {_n(f['deals_won'], 'deal', 'deals')} won"
    yesterday += f" for {rupees(f['revenue'])}." if f["revenue"] else "."
    todo: List[str] = []
    if f["uncalled_leads"]:
        todo.append(f"{_n(f['uncalled_leads'], 'lead has', 'leads have')} never been called")
    if f["overdue_follow_ups"]:
        todo.append(f"{_n(f['overdue_follow_ups'], 'callback is', 'callbacks are')} overdue")
    if f["visits_today"]:
        todo.append(f"{_n(f['visits_today'], 'visit is', 'visits are')} booked today")
    attention = f"Today: {', '.join(todo)}." if todo else "Nothing is overdue this morning."
    return {"date": start.astimezone(IST).date().isoformat(), "figures": f,
            "yesterday": yesterday, "attention": attention}


def send(db: Session, org_id: str, *, now: Optional[datetime] = None, push=None) -> bool:
    """One digest per org per IST day. False when already sent today, or when
    there is nothing at all to say (a dormant org is not pushed daily)."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    if db.query(Notification.id).filter(
        Notification.org_id == org_id, Notification.type == DIGEST_TYPE, Notification.created_at >= today
    ).first():
        return False
    data = compute(db, org_id, now=now)
    if not any(data["figures"].values()):
        return False
    row = add_notification(db, org_id=org_id, notification_type=DIGEST_TYPE, title="Morning digest",
                           message=f"{data['yesterday']} {data['attention']}", actor_name="LeadPilot")
    row.created_at = now
    db.commit()
    if push is None:
        from app.utils.push_notifications import send_push_to_user as push
    for (user_id,) in db.query(User.id).filter(
        User.org_id == org_id, User.role.in_(("founder", "admin")), User.is_active.is_(True)
    ).all():
        push(db, user_id, title="Morning digest", body=f"{data['yesterday']} {data['attention']}",
             data={"type": DIGEST_TYPE})
    return True
