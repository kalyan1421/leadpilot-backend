"""Device call-log sync — every inbound/outbound/missed call a telecaller's
phone recorded, not just calls placed through this app's own dialer button.

Previously the app only ever knew about calls it placed itself (via its own
Call button), with no direction, duration, or phone stored server-side at
all. This module gives the phone's real call history somewhere to sync to.

It is also where a call's OUTCOME lands (PRD P0 §5 R7): the one-tap
disposition the telecaller picks when the call ends, and the retry that
outcome schedules. The rules themselves live in app/services/dispositions.py —
this module is the transport, so the mobile sheet, an offline sync and a
founder correction all go through one set of rules.
"""

import logging
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.api.auth import get_current_user, require_permission
from app.database import get_db
from app.models import AudioCall, CallLog, Lead, User
from app.services import automation_run
from app.services.automation import IST
from app.services.dashboard_common import aware
from app.services.dispositions import apply_disposition, complete_due_follow_ups
from app.utils.notifications import add_notification
from app.schemas_call_log import (
    CallDispositionRequest,
    CallDispositionResponse,
    CallLogEntryResponse,
    CallLogListResponse,
    CallLogSyncRequest,
    CallLogSyncResponse,
    ScheduledRetryResponse,
)

logger = logging.getLogger(__name__)

# Sibling to /api/calls (not nested under it) so this never collides with
# calls.py's GET /api/calls/{call_id} catch-all — see that file's own comment
# about router-registration-order path collisions for why nesting here would
# be fragile.
router = APIRouter(prefix="/api/call-log", tags=["call-log"])


def _phone_digits(phone: Optional[str]) -> str:
    """Last 10 digits of a phone number, or "" when there aren't any."""
    digits = re.sub(r"\D", "", phone or "")
    return digits[-10:] if len(digits) >= 10 else ""


def _recorded_call_ids(db: Session, rows: List[CallLog], org_id: str) -> Set[str]:
    """Which of this page's linked AudioCalls actually have a recording.

    `has_audio` isn't a CallLog column — it's "the linked AudioCall actually
    has audio". Resolved in ONE extra query over just this page's linked ids
    rather than per row, so a 200-entry page stays two queries total.
    """
    audio_ids = {r.audio_call_id for r in rows if r.audio_call_id}
    if not audio_ids:
        return set()
    return {
        call_id
        for (call_id,) in db.query(AudioCall.call_id).filter(
            AudioCall.call_id.in_(audio_ids),
            AudioCall.org_id == org_id,
            AudioCall.audio_file_url.isnot(None),
            AudioCall.audio_file_url != "",
        )
    }


def _entries(db: Session, rows: List[CallLog], org_id: str) -> List[CallLogEntryResponse]:
    """Serialise a page of call-log rows, dispositions included."""
    with_audio = _recorded_call_ids(db, rows, org_id)
    return [
        CallLogEntryResponse(
            id=r.id,
            phone=r.phone,
            direction=r.direction,
            duration_seconds=r.duration_seconds,
            called_at=r.called_at,
            lead_id=r.lead_id,
            audio_call_id=r.audio_call_id,
            has_audio=r.audio_call_id in with_audio,
            disposition=r.disposition,
            disposition_at=r.disposition_at,
            telecaller_id=r.telecaller_id,
        )
        for r in rows
    ]


def _outcome_automations(db: Session, lead_id: Optional[str], disposition: str, actor: User) -> None:
    if lead_id:
        automation_run.fire(db, db.get(Lead, lead_id), "disposition_logged",
                            event={"disposition": disposition}, actor_id=actor.id)


@router.post("/sync", response_model=CallLogSyncResponse)
def sync_call_log(
    payload: CallLogSyncRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Upserts device call-log entries, keyed by (telecaller_id, device_call_id)
    so a re-sync (app relaunch, retry) never duplicates a call already known.

    An entry may carry the disposition the telecaller tapped while offline; it
    is applied through the same rules as the live endpoint, and re-syncing an
    already-tagged call is a no-op rather than a second retry.
    """
    if not payload.entries:
        return CallLogSyncResponse(synced=0)

    # Best-effort resolve each phone to a known lead in this org, so tapping a
    # call-log tile can navigate straight to the lead (same as an app-placed
    # call already does).
    # Matched on normalised last-10 digits, not the raw string: the device call
    # log reports whatever the caller dialled ("+91 98765 43210") while the Lead
    # row holds however it was typed in ("9876543210"), so an exact-string
    # `IN (...)` silently failed to link calls that plainly belong to a lead.
    # Same normalisation as calls.py's /leads/dedupe.
    lead_by_phone = {
        digits: row.id
        for row in db.query(Lead.id, Lead.phone).filter(
            Lead.org_id == current_user.org_id, Lead.phone.isnot(None)
        )
        if (digits := _phone_digits(row.phone))
    }
    # entry.lead_id is client-supplied and was previously trusted verbatim
    # with no ownership check — a malformed or malicious client could link a
    # call-log row to an arbitrary lead id from another org. Only accept it
    # when it actually names a lead in the caller's own org; otherwise fall
    # back to the phone-based match like an entry with no lead_id at all.
    claimed_lead_ids = {e.lead_id for e in payload.entries if e.lead_id}
    # The phone names a lead by its contact key, other clients by row id.
    claimed_leads: dict = {}
    if claimed_lead_ids:
        for row in db.query(Lead.id, Lead.contact_key).filter(
            Lead.org_id == current_user.org_id,
            or_(Lead.id.in_(claimed_lead_ids), Lead.contact_key.in_(claimed_lead_ids)),
        ):
            claimed_leads[row.contact_key] = claimed_leads[row.id] = row.id

    # Manual upsert (not a DB-level ON CONFLICT) so this works identically
    # against the SQLite test DB and production Postgres — same convention
    # as the content_hash dedup in calls.py's upload endpoint.
    existing_by_device_id = {
        row.device_call_id: row
        for row in db.query(CallLog).filter(
            CallLog.telecaller_id == current_user.id,
            CallLog.device_call_id.in_([e.device_call_id for e in payload.entries]),
        )
    }

    synced = 0
    new_entries = 0
    linked_entries = 0
    pending_dispositions = []
    newly_answered: List[str] = []
    for entry in payload.entries:
        claimed = claimed_leads.get(entry.lead_id)
        lead_id = claimed or lead_by_phone.get(_phone_digits(entry.phone))
        row = existing_by_device_id.get(entry.device_call_id)
        # First time we learn this call was answered. Only then, so re-syncing
        # an old call cannot close a follow-up somebody has since reopened.
        if entry.duration_seconds > 0 and (row is None or not row.duration_seconds):
            newly_answered.append(entry.device_call_id)
        if row is not None:
            row.duration_seconds = entry.duration_seconds
            row.direction = entry.direction
            row.called_at = entry.called_at
            row.lead_id = lead_id
        else:
            row = CallLog(
                id=str(uuid.uuid4()),
                org_id=current_user.org_id,
                telecaller_id=current_user.id,
                phone=entry.phone,
                direction=entry.direction,
                duration_seconds=entry.duration_seconds,
                called_at=entry.called_at,
                device_call_id=entry.device_call_id,
                lead_id=lead_id,
            )
            db.add(row)
            existing_by_device_id[entry.device_call_id] = row
            new_entries += 1
            if lead_id:
                linked_entries += 1
        if entry.disposition:
            pending_dispositions.append((row, entry))
        synced += 1

    # Dispositions after the rows exist: the retry rules read this lead's
    # disposition history back out of the table (the no-answer ladder), so
    # every row in this batch must be visible to that query first.
    db.flush()
    # The outcome sheet is optional, so an answered call keeps its callback
    # even when no outcome was picked. An unanswered one with no outcome leaves
    # the callback open: nothing has scheduled a retry to replace it.
    for device_call_id in newly_answered:
        complete_due_follow_ups(db, existing_by_device_id[device_call_id])
    recorded = 0
    scheduled = 0
    fresh: List[tuple] = []
    for row, entry in pending_dispositions:
        try:
            outcome = apply_disposition(
                db,
                call_log=row,
                actor=current_user,
                disposition=entry.disposition,
                follow_up_at=entry.follow_up_at,
                note=entry.disposition_note,
            )
        except HTTPException as exc:
            # One malformed entry must not cost the whole batch. The client
            # syncs a queue it collected offline and cannot repair a rejected
            # entry, so a 422 here would strand every good call behind it and
            # loop forever. The call itself is still synced; only its outcome
            # is dropped, and loudly.
            logger.warning(
                "call_log.sync dropped disposition %r on device_call_id=%s: %s",
                entry.disposition, entry.device_call_id, exc.detail,
            )
            continue
        if not outcome.already_recorded:
            recorded += 1
            fresh.append((row.lead_id, entry.disposition))
        if outcome.follow_up_created:
            scheduled += 1

    if new_entries:
        add_notification(
            db,
            org_id=current_user.org_id,
            notification_type="telecaller_call_activity",
            title="Telecaller call activity logged",
            message=(
                f"{current_user.name} logged {new_entries} new call{'s' if new_entries != 1 else ''}"
                f"{f' linked to {linked_entries} lead' + ('s' if linked_entries != 1 else '') if linked_entries else ''}."
            ),
            severity="info",
            entity_type="telecaller",
            entity_id=current_user.id,
            actor_name=current_user.name,
        )
    db.commit()
    for lead_id, disposition in fresh:
        _outcome_automations(db, lead_id, disposition, current_user)
    return CallLogSyncResponse(
        synced=synced, dispositions_recorded=recorded, follow_ups_scheduled=scheduled
    )


@router.get("", response_model=CallLogListResponse)
def list_call_log(
    direction: Optional[str] = Query(None, pattern="^(inbound|outbound|missed)$"),
    disposition: Optional[str] = Query(
        None, pattern="^(no_answer|busy|switched_off|wrong_number|call_back|connected)$"
    ),
    telecaller_id: Optional[str] = Query(
        None, description="Founder/admin only: read another member's call history."
    ),
    start_date: Optional[datetime] = None,
    end_date: Optional[datetime] = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """A telecaller's own call history (org + telecaller scoped, mirroring
    follow-ups) — the dialer-style 'all calls' list, with optional direction,
    disposition and date-range filters.

    A founder/admin may pass `telecaller_id` to read a member's list instead;
    without it the endpoint still means "my calls" for every role, which is
    what the mobile app has always asked it for.
    """
    subject_id = current_user.id
    if telecaller_id and telecaller_id != current_user.id:
        if current_user.role not in ("founder", "admin"):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, detail="Only a founder can read another member's calls"
            )
        member = (
            db.query(User.id)
            .filter(User.id == telecaller_id, User.org_id == current_user.org_id)
            .first()
        )
        if member is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Telecaller not found")
        subject_id = telecaller_id

    filters = [
        CallLog.org_id == current_user.org_id,
        CallLog.telecaller_id == subject_id,
    ]
    if direction:
        filters.append(CallLog.direction == direction)
    if disposition:
        filters.append(CallLog.disposition == disposition)
    if start_date:
        filters.append(CallLog.called_at >= start_date)
    if end_date:
        filters.append(CallLog.called_at <= end_date)

    query = db.query(CallLog).filter(and_(*filters))
    total = query.count()
    rows = query.order_by(CallLog.called_at.desc()).offset(skip).limit(limit).all()
    return CallLogListResponse(calls=_entries(db, rows, current_user.org_id), total=total)


@router.get("/org")
def list_org_call_log(
    telecaller_id: Optional[str] = None,
    outcome: Optional[str] = Query(
        None, pattern="^(no_answer|busy|switched_off|wrong_number|call_back|connected|none)$"),
    start: Optional[date] = None,
    end: Optional[date] = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
):
    """Every phone call with a lead, recorded or not. Dates are India days.

    Calls that match no lead are left out on purpose: the phone's log also
    holds the telecaller's own calls, and those are none of the org's business.
    """
    if current_user.role == "telecaller":
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Only a founder can read the whole team's calls")
    query = (
        db.query(CallLog, Lead.name, Lead.phone, User.name)
        .join(Lead, Lead.id == CallLog.lead_id)
        .outerjoin(User, User.id == CallLog.telecaller_id)
        .filter(CallLog.org_id == current_user.org_id)
    )
    if telecaller_id:
        query = query.filter(CallLog.telecaller_id == telecaller_id)
    if start:
        query = query.filter(CallLog.called_at >= datetime.combine(start, time.min, tzinfo=IST).astimezone(timezone.utc))
    if end:
        query = query.filter(
            CallLog.called_at < datetime.combine(end + timedelta(days=1), time.min, tzinfo=IST).astimezone(timezone.utc))
    counts = {
        value or "none": n
        for value, n in query.with_entities(CallLog.disposition, func.count(CallLog.id)).group_by(CallLog.disposition)
    }
    if outcome:
        query = query.filter(
            CallLog.disposition.is_(None) if outcome == "none" else CallLog.disposition == outcome)
    total = query.count()
    rows = query.order_by(CallLog.called_at.desc(), CallLog.id).offset(skip).limit(limit).all()
    entries = _entries(db, [r[0] for r in rows], current_user.org_id)
    return {
        "total": total,
        "counts": counts,
        "calls": [
            {**entry.model_dump(mode="json"), "called_at": aware(entry.called_at).isoformat(),
             "lead_name": name or phone, "telecaller_name": caller}
            for entry, (_, name, phone, caller) in zip(entries, rows)
        ],
    }


@router.get("/lead/{lead_id}", response_model=CallLogListResponse)
def list_lead_call_log(
    lead_id: str,
    limit: int = Query(100, ge=1, le=500),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Every logged call on one lead, whoever made it — the call half of the
    lead timeline, with each call's outcome.

    Org-wide by design: the founder's question is "what has happened to this
    lead", and a per-telecaller filter would hide the reassignment history that
    makes the answer useful. Telecaller scoping still applies to reaching the
    lead at all (an org with strict scoping on refuses a lead that isn't
    theirs), exactly as the lead-detail endpoints do.
    """
    from app.services.leads_intel import scoping_active  # local: avoids an import cycle

    lead = (
        db.query(Lead)
        .filter(Lead.id == lead_id, Lead.org_id == current_user.org_id)
        .first()
    )
    if lead is None or (scoping_active(current_user) and lead.assigned_to != current_user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Lead not found")

    query = db.query(CallLog).filter(
        CallLog.org_id == current_user.org_id, CallLog.lead_id == lead.id
    )
    total = query.count()
    rows = query.order_by(CallLog.called_at.desc()).limit(limit).all()
    return CallLogListResponse(calls=_entries(db, rows, current_user.org_id), total=total)


@router.post("/{call_log_id}/disposition", response_model=CallDispositionResponse)
def set_disposition(
    call_log_id: str,
    payload: CallDispositionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The call-end sheet's one tap: record the outcome and schedule its retry.

    Idempotent by the stored outcome — tapping the same disposition again (a
    double tap, a retried request) returns the same state and never schedules a
    second reminder. Skipping the sheet entirely is a supported outcome: this
    endpoint simply isn't called, and `disposition` stays NULL.
    """
    row = db.query(CallLog).filter(
        CallLog.id == call_log_id, CallLog.org_id == current_user.org_id
    ).first()
    # A founder correcting a mis-tapped outcome from the web is legitimate; one
    # telecaller tagging another's call is not.
    if row is None or (
        row.telecaller_id != current_user.id and current_user.role not in ("founder", "admin")
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Call not found")

    outcome = apply_disposition(
        db,
        call_log=row,
        actor=current_user,
        disposition=payload.disposition,
        follow_up_at=payload.follow_up_at,
        note=payload.note,
    )
    db.commit()
    if not outcome.already_recorded:
        _outcome_automations(db, row.lead_id, payload.disposition, current_user)
    db.refresh(row)
    follow_up = outcome.follow_up
    return CallDispositionResponse(
        call_log_id=row.id,
        disposition=row.disposition,
        disposition_at=row.disposition_at,
        follow_up=ScheduledRetryResponse.model_validate(follow_up) if follow_up else None,
        follow_up_created=outcome.follow_up_created,
        already_recorded=outcome.already_recorded,
        flagged_for_review=outcome.flagged_for_review,
        excluded_from_scoring=outcome.excluded_from_scoring,
    )
