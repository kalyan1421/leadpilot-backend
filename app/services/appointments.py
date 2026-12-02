"""R14 — site visit and meeting scheduler (docs/PRD_P1_DIFFERENTIATORS.md).

Bookings live in `client_visits` next to attended visits (decision D6), told
apart by `status`:

    scheduled ──► confirmed ──► attended
        │             │    └──► no_show
        │             └───────► cancelled
        ├──► attended / no_show / cancelled
    attended, no_show, cancelled are final.

Invariants this module enforces, because every money and recall reader
depends on them:

* Only `attended` rows carry an `amount` or service line items. A booking
  holds no money, so it can never inflate lifetime value or spend a package
  session before it happens.
* Every reader that sums money or asks "when were they last in" filters to
  `status == 'attended'` (leads_board._money_by_lead, client_records).
* A booking may be made for a prospect. Marking it attended makes that lead a
  client (sets `client_since` if unset), because they have now been in.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, status
from sqlalchemy import and_, or_, update
from sqlalchemy.orm import Session

from app.models import ClientVisit, Lead, User

logger = logging.getLogger(__name__)

SCHEDULED = "scheduled"
CONFIRMED = "confirmed"
ATTENDED = "attended"
NO_SHOW = "no_show"
CANCELLED = "cancelled"

STATUSES = (SCHEDULED, CONFIRMED, ATTENDED, NO_SHOW, CANCELLED)
OPEN = (SCHEDULED, CONFIRMED)
FINAL = (ATTENDED, NO_SHOW, CANCELLED)

TRANSITIONS: Dict[str, tuple] = {
    SCHEDULED: (CONFIRMED, ATTENDED, NO_SHOW, CANCELLED),
    CONFIRMED: (ATTENDED, NO_SHOW, CANCELLED),
    ATTENDED: (),
    NO_SHOW: (),
    CANCELLED: (),
}

# Reminder windows: (stamp column, how far ahead, sweep tolerance). The beat
# runs every 5 minutes; a booking is reminded once it is inside the window and
# not yet stamped, so a missed beat run still sends (late) rather than never.
REMINDERS = (
    ("reminder_24h_sent_at", timedelta(hours=24)),
    ("reminder_2h_sent_at", timedelta(hours=2)),
)


def _skip_reminders_already_inside(visit: ClientVisit, now: datetime) -> None:
    """A booking made 3 hours out must not get a "tomorrow" reminder. Any
    window the booking already sits inside is marked done at booking time."""
    for column_name, ahead in REMINDERS:
        if visit.scheduled_at - now <= ahead:
            setattr(visit, column_name, now)


def parse_when(raw: Any, field: str) -> datetime:
    if not raw:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"{field} is required")
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"{field} must be an ISO date-time")
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def check_transition(current: str, target: str) -> None:
    if target not in STATUSES:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"status must be one of: {', '.join(STATUSES)}",
        )
    if target == current:
        return
    if target not in TRANSITIONS.get(current, ()):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"A visit that is {current.replace('_', ' ')} can't be changed to {target.replace('_', ' ')}.",
        )


def book(db: Session, lead: Lead, user: User, *, scheduled_at: datetime, notes: Optional[str]) -> ClientVisit:
    """Book a visit. Allowed for prospects as well as clients."""
    if scheduled_at < datetime.now(timezone.utc) - timedelta(minutes=5):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="That time has already passed. To record a visit that happened, log it as attended.",
        )
    visit = ClientVisit(
        id=str(uuid.uuid4()),
        org_id=lead.org_id,
        lead_id=lead.id,
        status=SCHEDULED,
        scheduled_at=scheduled_at,
        visited_at=scheduled_at,
        amount=None,
        notes=(notes or "").strip() or None,
        created_by=user.id,
    )
    _skip_reminders_already_inside(visit, datetime.now(timezone.utc))
    db.add(visit)
    logger.info("appointment.booked lead_id=%s org_id=%s at=%s by=%s", lead.id, lead.org_id, scheduled_at, user.id)
    return visit


def reschedule(visit: ClientVisit, scheduled_at: datetime) -> None:
    if visit.status not in OPEN:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Only an upcoming visit can be rescheduled.")
    visit.scheduled_at = scheduled_at
    visit.visited_at = scheduled_at
    # A new time means the reminders are due again.
    visit.reminder_24h_sent_at = None
    visit.reminder_2h_sent_at = None
    _skip_reminders_already_inside(visit, datetime.now(timezone.utc))


def set_status(visit: ClientVisit, lead: Lead, target: str, *, visited_at: Optional[datetime] = None) -> None:
    """Move a visit along the state machine. Money and line items are applied
    by the caller (client_records) only after this succeeds for ATTENDED."""
    check_transition(visit.status, target)
    if target == visit.status:
        return
    visit.status = target
    if target == ATTENDED:
        visit.visited_at = visited_at or datetime.now(timezone.utc)
        if lead.client_since is None:
            # They have been in: from here on they are a client, which is what
            # makes the visit show up on the Clients page and in recall.
            lead.client_since = visit.visited_at
    elif target in (NO_SHOW, CANCELLED):
        # Neither ever carries money.
        visit.amount = None


def appointment_json(v: ClientVisit, lead: Optional[Lead] = None, names: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    out = {
        "id": v.id,
        "lead_id": v.lead_id,
        "status": v.status,
        "scheduled_at": v.scheduled_at.isoformat() if v.scheduled_at else None,
        "notes": v.notes,
        "booked_by": (names or {}).get(v.created_by),
        "reminder_24h_sent": v.reminder_24h_sent_at is not None,
        "reminder_2h_sent": v.reminder_2h_sent_at is not None,
    }
    if lead is not None:
        out["lead_name"] = lead.name
        out["lead_phone"] = lead.phone
        out["assigned_to"] = lead.assigned_to
        out["is_client"] = lead.client_since is not None
    return out


def list_appointments(
    db: Session,
    user: User,
    *,
    start: Optional[datetime],
    end: Optional[datetime],
    statuses: Optional[List[str]],
    only_mine: bool,
) -> List[Dict[str, Any]]:
    q = (
        db.query(ClientVisit, Lead)
        .join(Lead, Lead.id == ClientVisit.lead_id)
        .filter(ClientVisit.org_id == user.org_id, ClientVisit.scheduled_at.isnot(None))
    )
    if statuses:
        q = q.filter(ClientVisit.status.in_(statuses))
    if start:
        q = q.filter(ClientVisit.scheduled_at >= start)
    if end:
        q = q.filter(ClientVisit.scheduled_at < end)
    if only_mine:
        q = q.filter(or_(Lead.assigned_to == user.id, ClientVisit.created_by == user.id))
    rows = q.order_by(ClientVisit.scheduled_at.asc()).limit(500).all()
    ids = {v.created_by for v, _ in rows if v.created_by}
    names = dict(db.query(User.id, User.name).filter(User.id.in_(ids))) if ids else {}
    return [appointment_json(v, lead, names) for v, lead in rows]


def no_show_rate(db: Session, org_id: str, since: datetime) -> Dict[str, Any]:
    """Reportable no-show figure (acceptance: no_show distinct from cancelled)."""
    rows = (
        db.query(ClientVisit.status)
        .filter(
            ClientVisit.org_id == org_id,
            ClientVisit.scheduled_at.isnot(None),
            ClientVisit.scheduled_at >= since,
            ClientVisit.status.in_((ATTENDED, NO_SHOW, CANCELLED)),
        )
        .all()
    )
    counts = {s: 0 for s in (ATTENDED, NO_SHOW, CANCELLED)}
    for (s,) in rows:
        counts[s] += 1
    held = counts[ATTENDED] + counts[NO_SHOW]
    return {**counts, "no_show_rate": round(counts[NO_SHOW] / held, 3) if held else None}


# ---------------------------------------------------------------------------
# Reminders (beat)
# ---------------------------------------------------------------------------

def send_due_reminders(db: Session, *, now: Optional[datetime] = None, push=None) -> Dict[str, int]:
    """Send T-24h and T-2h reminders, each at most once per booking.

    The row is CLAIMED by an UPDATE ... WHERE stamp IS NULL before the push
    goes out, so two overlapping sweeps can't both send. Cancelling or
    finishing a booking takes it out of OPEN, which stops pending reminders.
    """
    if push is None:
        from app.utils.push_notifications import send_push_to_user as push
    now = now or datetime.now(timezone.utc)
    sent = {"24h": 0, "2h": 0}

    for column_name, ahead in REMINDERS:
        column = getattr(ClientVisit, column_name)
        due = (
            db.query(ClientVisit.id)
            .filter(
                ClientVisit.status.in_(OPEN),
                ClientVisit.scheduled_at.isnot(None),
                ClientVisit.scheduled_at > now,
                ClientVisit.scheduled_at <= now + ahead,
                column.is_(None),
            )
            .limit(200)
            .all()
        )
        for (visit_id,) in due:
            claimed = db.execute(
                update(ClientVisit)
                .where(and_(ClientVisit.id == visit_id, column.is_(None)))
                .values({column_name: now})
            ).rowcount
            db.commit()
            if not claimed:
                continue
            visit = db.get(ClientVisit, visit_id)
            lead = db.get(Lead, visit.lead_id) if visit else None
            if visit is None or lead is None:
                continue
            label = "tomorrow" if column_name == "reminder_24h_sent_at" else "in 2 hours"
            when = visit.scheduled_at.astimezone(timezone(timedelta(hours=5, minutes=30))).strftime("%d %b, %I:%M %p")
            recipients = {uid for uid in (lead.assigned_to, visit.created_by) if uid}
            for uid in recipients:
                try:
                    push(
                        db, uid,
                        title=f"Visit {label}: {lead.name}",
                        body=f"{lead.name} is booked for {when} IST. Call to confirm.",
                        data={"type": "visit_reminder", "lead_id": lead.id, "visit_id": visit.id},
                    )
                except Exception:
                    logger.exception("visit reminder push failed visit_id=%s user_id=%s", visit.id, uid)
            sent["24h" if column_name == "reminder_24h_sent_at" else "2h"] += 1
    return sent
