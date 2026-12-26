"""R6 + R11: the calling queue, which is also "today's call plan".

One deterministic ordering, explained in words on every row:

    due         a callback that is due now, oldest first
    hot         the last analysed call said Hot and nothing is scheduled
    new         never called since it was assigned, newest first
    re_enquiry  asked again after our last call
    revisit     nothing scheduled and quiet for a day, quietest first

What is deliberately NOT served: another telecaller's leads (whatever the
org's scoping setting), do-not-call leads, finished leads, leads whose last
outcome was "wrong number", and leads whose next step is scheduled for later.
Those are counted in `skipped` so the screen can say why a lead is missing.

The rank never reads an AI score. The Hot verdict only picks a bucket, because
scoring is not yet repeatable enough to order people by.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models import AudioCall, CallLog, FollowUp, Lead, LeadEnquiry, MemoryBubble, Organization, User
from app.services import automation_run
from app.services.dashboard_common import TERMINAL_STAGES, aware
from app.services.dispositions import WRONG_NUMBER
from app.utils.memory_bubble import normalize_phone

IST = timezone(timedelta(hours=5, minutes=30))
BUCKETS = ("due", "hot", "new", "re_enquiry", "revisit")
LABELS = {"due": "Callback due", "hot": "Hot", "new": "New", "re_enquiry": "Asked again", "revisit": "No next step"}

HOT_COOLDOWN = timedelta(hours=4)
REVISIT_AFTER = timedelta(hours=24)
HISTORY = timedelta(days=90)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# Commercial calls to Indian numbers are allowed 9 AM to 9 PM.
WINDOW_START_HOUR, WINDOW_END_HOUR = 9, 21


def calling_window(org: Optional[Organization], now: datetime) -> Dict[str, Any]:
    """Advice for the screen, not a lock: a lead who asked for a 9.30 PM call
    may be called. Applies only to orgs whose default country is India; other
    orgs' leads can span time zones we do not know."""
    country = (getattr(org, "default_country_code", None) or "91").strip()
    if country != "91":
        return {"applies": False, "open": True, "label": None}
    hour = now.astimezone(IST).hour
    return {
        "applies": True,
        "open": WINDOW_START_HOUR <= hour < WINDOW_END_HOUR,
        "label": "9 AM to 9 PM IST",
    }


def _last_calls(db: Session, user: User, leads: List[Lead], now: datetime) -> Dict[str, Dict[str, Any]]:
    """{lead_id: {at, disposition}} from the device log and from recordings.
    Matched by lead id or phone: a call made before the lead existed, or from
    the phone's own dialer, still counts."""
    ids = [l.id for l in leads]
    by_phone = {normalize_phone(l.phone): l.id for l in leads if normalize_phone(l.phone)}
    out: Dict[str, Dict[str, Any]] = {}

    def keep(lead_id: Optional[str], at: Optional[datetime], disposition: Optional[str]) -> None:
        at = aware(at)
        if not lead_id or at is None:
            return
        current = out.get(lead_id)
        if current is None or at > current["at"]:
            out[lead_id] = {"at": at, "disposition": disposition or None}

    wanted = set(ids)
    rows = db.query(CallLog.lead_id, CallLog.phone, CallLog.called_at, CallLog.disposition, CallLog.direction).filter(
        CallLog.org_id == user.org_id,
        CallLog.called_at >= now - HISTORY,
        or_(CallLog.lead_id.in_(ids), CallLog.telecaller_id == user.id),
    )
    for lead_id, phone, at, disposition, direction in rows:
        if direction == "missed":
            continue  # they rang us and nobody spoke: that is not a call made
        keep(lead_id if lead_id in wanted else by_phone.get(normalize_phone(phone)), at, disposition)
    for lead_id, at in db.query(AudioCall.lead_id, AudioCall.timestamp).filter(
        AudioCall.org_id == user.org_id, AudioCall.lead_id.in_(ids), AudioCall.timestamp >= now - HISTORY
    ):
        known = out.get(lead_id)
        keep(lead_id, at, known["disposition"] if known else None)
    return out


def build_queue(db: Session, user: User, *, now: Optional[datetime] = None, limit: int = 100) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    skipped = {"do_not_call": 0, "scheduled_later": 0, "called_recently": 0, "wrong_number": 0, "no_phone": 0}
    mine = (
        db.query(Lead)
        .filter(
            Lead.org_id == user.org_id,
            Lead.assigned_to == user.id,
            or_(Lead.pipeline_stage.is_(None), ~Lead.pipeline_stage.in_(TERMINAL_STAGES)),
        )
        .all()
    )
    ids = [l.id for l in mine] or [""]

    due: Dict[str, FollowUp] = {}
    for row in (
        db.query(FollowUp)
        .filter(
            FollowUp.org_id == user.org_id, FollowUp.telecaller_id == user.id,
            FollowUp.completed_at.is_(None), FollowUp.lead_id.in_(ids),
        )
        .order_by(FollowUp.due_at.asc(), FollowUp.id.asc())
    ):
        due.setdefault(row.lead_id, row)
    enquiries = {
        lead_id: (count, aware(latest))
        for lead_id, count, latest in db.query(
            LeadEnquiry.lead_id, func.count(LeadEnquiry.id), func.max(LeadEnquiry.received_at)
        ).filter(LeadEnquiry.lead_id.in_(ids)).group_by(LeadEnquiry.lead_id)
    }
    bubbles = {
        b.contact_key: b
        for b in db.query(MemoryBubble).filter(
            MemoryBubble.org_id == user.org_id, MemoryBubble.contact_key.in_([l.contact_key for l in mine] or [""])
        )
    }
    calls = _last_calls(db, user, mine, now) if mine else {}

    items: List[tuple] = []
    for lead in mine:
        if lead.dnd:
            skipped["do_not_call"] += 1
            continue
        if not (lead.phone or "").strip():
            skipped["no_phone"] += 1
            continue
        call = calls.get(lead.id)
        last_at = call["at"] if call else None
        assigned = aware(lead.assigned_at) or aware(lead.created_at) or _EPOCH
        count, latest_enquiry = enquiries.get(lead.id, (0, None))
        asked_again = count > 1 and latest_enquiry is not None and (last_at is None or latest_enquiry > last_at)
        if call and call["disposition"] == WRONG_NUMBER and not asked_again:
            skipped["wrong_number"] += 1
            continue
        follow_up = due.get(lead.id)
        due_at = aware(follow_up.due_at) if follow_up else None
        bubble = bubbles.get(lead.contact_key)
        verdict = bubble.running_verdict if bubble else None

        if due_at is not None and due_at <= now:
            if last_at is not None and last_at >= due_at and now - last_at < HOT_COOLDOWN:
                skipped["called_recently"] += 1  # rung since it fell due, outcome not tapped
                continue
            bucket, order, detail = "due", due_at.timestamp(), follow_up.note or "You promised a call back"
        elif asked_again:
            bucket, order = "re_enquiry", -latest_enquiry.timestamp()
            detail = f"Enquired {count} times, most recently after your last call" if last_at else f"Enquired {count} times"
        elif due_at is not None:
            skipped["scheduled_later"] += 1
            continue
        elif str(verdict or "").strip().lower() == "hot" and (last_at is None or now - last_at >= HOT_COOLDOWN):
            bucket, order, detail = "hot", (last_at or assigned).timestamp(), "Hot on the last call, with nothing scheduled"
        elif last_at is None or last_at < assigned:
            bucket, order, detail = "new", -assigned.timestamp(), "Not called yet"
        elif now - last_at >= REVISIT_AFTER:
            bucket, order, detail = "revisit", last_at.timestamp(), "No follow-up scheduled since the last call"
        else:
            skipped["called_recently"] += 1
            continue

        items.append((BUCKETS.index(bucket), order, lead.id, {
            "lead_id": lead.id,
            "contact_key": lead.contact_key,
            "name": lead.name,
            "phone": lead.phone,
            "source": lead.source,
            "pipeline_stage": lead.pipeline_stage,
            "is_client": lead.client_since is not None,
            "bucket": bucket,
            "reason": LABELS[bucket],
            "detail": detail,
            "due_at": due_at.isoformat() if due_at else None,
            "follow_up_id": follow_up.id if follow_up else None,
            "last_call_at": last_at.isoformat() if last_at else None,
            "last_outcome": call["disposition"] if call else None,
            "enquiry_count": count,
            "verdict": verdict,
            "headline": bubble.headline if bubble else None,
            "next_step": bubble.next_call_strategy if bubble else None,
        }))

    items.sort(key=lambda t: t[:3])
    offers = automation_run.open_offers(db, user.org_id, [t[2] for t in items[:limit]], now=now)
    for *_, lead_id, item in items[:limit]:
        waiting = offers.get(lead_id)
        item["suggested_message"] = waiting[0] if waiting else None
    counts = {b: 0 for b in BUCKETS}
    for rank, *_ in items:
        counts[BUCKETS[rank]] += 1
    start_of_day = now.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    called_today = (
        db.query(func.count(CallLog.id))
        .filter(
            CallLog.org_id == user.org_id, CallLog.telecaller_id == user.id,
            CallLog.direction == "outbound", CallLog.called_at >= start_of_day,
        )
        .scalar()
    ) or 0
    org = db.get(Organization, user.org_id)
    return {
        "generated_at": now.isoformat(),
        "items": [t[3] for t in items[:limit]],
        "total": len(items),
        "counts": counts,
        "skipped": skipped,
        "called_today": called_today,
        "calling_window": calling_window(org, now),
    }
