"""Telecaller follow-ups — scheduled call/WhatsApp/email touches on a lead.

Previously this data lived only in the Flutter app's on-device
SharedPreferences (LocalFollowUpStore) with no backend endpoint at all, so the
founder dashboard's "missed follow-up rate" leakage metric had no real source
data. This gives the telecaller app somewhere real to sync to.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.api.auth import get_current_user
from app.database import get_db
from app.models import FollowUp, Lead, User
from app.schemas_follow_up import (
    FollowUpCreate,
    FollowUpListResponse,
    FollowUpResponse,
    FollowUpUpdate,
)
from app.utils.notifications import add_notification
from app.utils.push_notifications import send_push_to_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/follow-ups", tags=["follow-ups"])


@router.get("", response_model=FollowUpListResponse)
def list_follow_ups(
    include_completed: bool = Query(False),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """A telecaller's own follow-ups (org-scoped, and further scoped to the
    caller — founders/managers use org-wide leakage aggregates elsewhere, this
    endpoint is the telecaller's personal queue)."""
    query = db.query(FollowUp).filter(
        FollowUp.org_id == current_user.org_id,
        FollowUp.telecaller_id == current_user.id,
    )
    if not include_completed:
        query = query.filter(FollowUp.completed_at.is_(None))
    rows = query.order_by(FollowUp.due_at.asc()).all()
    return FollowUpListResponse(follow_ups=rows)


@router.post("", response_model=FollowUpResponse, status_code=status.HTTP_201_CREATED)
def create_follow_up(
    payload: FollowUpCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # The telecaller app knows a lead only by its contact_key, the web by its
    # row id. Accept either and always store the row id, which is what every
    # count and join on follow_ups uses.
    lead_id = None
    if payload.lead_id is not None:
        found = (
            db.query(Lead.id)
            .filter(
                or_(Lead.id == payload.lead_id, Lead.contact_key == payload.lead_id),
                Lead.org_id == current_user.org_id,
            )
            .first()
        )
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Lead not found")
        lead_id = found.id

    # Whose queue the task belongs to. Defaults to the caller, which is the only
    # thing the telecaller app ever wants; a founder booking work for the team
    # (e.g. a client recall) may name the owner instead. A telecaller cannot
    # push work onto a colleague.
    owner_id = current_user.id
    if payload.telecaller_id is not None and payload.telecaller_id != current_user.id:
        if current_user.role not in ("founder", "admin"):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, detail="Only a founder can assign a follow-up to someone else"
            )
        assignee = (
            db.query(User)
            .filter(
                User.id == payload.telecaller_id,
                User.org_id == current_user.org_id,
                User.is_active.is_(True),
            )
            .first()
        )
        if assignee is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Telecaller not found")
        owner_id = assignee.id

    # No client-supplied idempotency key exists yet (would need a mobile app
    # change + a new column), so this schedules(lead_id, due_at) request had
    # no way to tell "the identical request, retried after a timeout" apart
    # from "the telecaller really did mean to add a second reminder for the
    # exact same lead at the exact same minute" — a retried request after a
    # timeout where the first one actually succeeded silently duplicated the
    # follow-up, directly polluting the founder dashboard's missed-follow-up
    # leakage metric this module exists to feed. A short window is enough to
    # catch a retry without merging two follow-ups a telecaller deliberately
    # scheduled minutes apart for the same lead.
    recent_duplicate = (
        db.query(FollowUp)
        .filter(
            FollowUp.org_id == current_user.org_id,
            FollowUp.telecaller_id == owner_id,
            FollowUp.lead_id == lead_id,
            FollowUp.due_at == payload.due_at,
            or_(
                FollowUp.created_at >= datetime.now(timezone.utc) - timedelta(seconds=30),
                # The app resends what it scheduled offline, possibly hours
                # after a first attempt whose reply was lost. The same open
                # task for the same lead at the same instant is that resend.
                and_(
                    FollowUp.lead_id.isnot(None),
                    FollowUp.completed_at.is_(None),
                    FollowUp.note == payload.note,
                ),
            ),
        )
        .first()
    )
    if recent_duplicate is not None:
        return recent_duplicate

    record = FollowUp(
        id=str(uuid.uuid4()),
        org_id=current_user.org_id,
        telecaller_id=owner_id,
        lead_id=lead_id,
        note=payload.note,
        due_at=payload.due_at,
    )
    db.add(record)
    lead = db.query(Lead).filter(Lead.id == lead_id).first() if lead_id else None
    add_notification(
        db,
        org_id=current_user.org_id,
        notification_type="follow_up_scheduled",
        title="Follow-up scheduled",
        message=f"{current_user.name} scheduled a follow-up{f' for {lead.name or lead.contact_key}' if lead else ''}.",
        severity="info",
        entity_type="lead" if lead else "telecaller",
        entity_id=lead.id if lead else current_user.id,
        actor_name=current_user.name,
    )
    db.commit()
    db.refresh(record)

    # A task booked for somebody else is only useful if they hear about it.
    # A telecaller scheduling their own follow-up needs no push — they were
    # standing in the app when they made it.
    if owner_id != current_user.id:
        # Blocking HTTPS round-trip to Google; this handler is sync, so it
        # holds a threadpool thread rather than the event loop.
        send_push_to_user(
            db, owner_id,
            title="Follow-up scheduled for you",
            body=(payload.note or "A follow-up was added to your list")
            + (f" — {lead.name or lead.contact_key}" if lead else ""),
            data={"type": "follow_up_scheduled", "lead_id": record.lead_id or ""},
        )
    return record


@router.patch("/{follow_up_id}", response_model=FollowUpResponse)
def update_follow_up(
    follow_up_id: str,
    payload: FollowUpUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    record = (
        db.query(FollowUp)
        .filter(
            FollowUp.id == follow_up_id,
            FollowUp.org_id == current_user.org_id,
            FollowUp.telecaller_id == current_user.id,
        )
        .first()
    )
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Follow-up not found")

    was_completed = record.completed_at is not None
    if payload.note is not None:
        record.note = payload.note
    if payload.due_at is not None:
        record.due_at = payload.due_at
    if payload.completed is not None:
        record.completed_at = datetime.now(timezone.utc) if payload.completed else None

    if payload.completed is not None and payload.completed != was_completed:
        lead = db.query(Lead).filter(Lead.id == record.lead_id).first() if record.lead_id else None
        add_notification(
            db,
            org_id=current_user.org_id,
            notification_type="follow_up_completed" if payload.completed else "follow_up_reopened",
            title="Follow-up completed" if payload.completed else "Follow-up reopened",
            message=f"{current_user.name} {'completed' if payload.completed else 'reopened'} a follow-up{f' for {lead.name or lead.contact_key}' if lead else ''}.",
            severity="success" if payload.completed else "warning",
            entity_type="lead" if lead else "telecaller",
            entity_id=lead.id if lead else current_user.id,
            actor_name=current_user.name,
        )
    db.commit()
    db.refresh(record)
    return record


@router.delete("/{follow_up_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_follow_up(
    follow_up_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    record = (
        db.query(FollowUp)
        .filter(
            FollowUp.id == follow_up_id,
            FollowUp.org_id == current_user.org_id,
            FollowUp.telecaller_id == current_user.id,
        )
        .first()
    )
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Follow-up not found")
    lead = db.query(Lead).filter(Lead.id == record.lead_id).first() if record.lead_id else None
    add_notification(
        db,
        org_id=current_user.org_id,
        notification_type="follow_up_deleted",
        title="Follow-up removed",
        message=f"{current_user.name} removed a follow-up{f' for {lead.name or lead.contact_key}' if lead else ''}.",
        severity="warning",
        entity_type="lead" if lead else "telecaller",
        entity_id=lead.id if lead else current_user.id,
        actor_name=current_user.name,
    )
    db.delete(record)
    db.commit()
