"""Per-org do-not-call list. A DND lead stays visible but is never served by the calling queue.

The list is founder/admin only: add a number, list what is suppressed, take a
number off again. A telecaller may only add a lead of their own. The behaviour that matters is in
`app/services/dnd.py` — most of all that marking a number never deletes the
lead or its history, and that a re-enquiry cannot clear the flag.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.auth import get_current_user, require_role
from app.database import get_db
from app.models import User
from app.schemas_ingest import DndEntryCreate
from app.services import dnd as dnd_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/dnd", tags=["dnd"])

_founder = require_role("founder", "admin")


@router.get("", status_code=status.HTTP_200_OK)
def list_dnd(
    current_user: User = Depends(_founder),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """The org's suppression list, newest first. Numbers are shown in the
    normalised form they are matched on, so what a founder reads here is
    literally what a lead is compared against."""
    rows = dnd_service.list_entries(db, current_user.org_id)
    names = {
        u.id: u.name
        for u in db.query(User).filter(
            User.id.in_([r.created_by for r in rows if r.created_by] or [""])
        )
    }
    return {
        "entries": [dnd_service.serialize(r, created_by_name=names.get(r.created_by)) for r in rows],
        "total": len(rows),
    }


@router.post("", status_code=status.HTTP_201_CREATED)
def add_dnd(
    payload: DndEntryCreate,
    current_user: User = Depends(_founder),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Suppress a number. Any lead already holding it is flagged in the same
    transaction — and keeps every call, transcript and score it had."""
    entry, created = dnd_service.add_entry(
        db, current_user.org_id, current_user,
        phone=payload.phone, reason=payload.reason, source=payload.source,
    )
    if entry is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Enter a valid phone number (at least 10 digits).",
        )
    body = dnd_service.serialize(entry, created_by_name=current_user.name)
    # Re-adding is not an error — the number is suppressed either way — but the
    # caller is told which of the two happened.
    body["created"] = created
    return body


@router.post("/lead/{lead_id}", status_code=status.HTTP_201_CREATED)
def add_dnd_for_lead(
    lead_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """A telecaller records that THIS lead asked not to be called. Adding only:
    lifting a suppression stays with the founder."""
    from app.api.whatsapp_templates import _lead_or_404

    lead = _lead_or_404(db, current_user, lead_id)
    entry, created = dnd_service.add_entry(
        db, current_user.org_id, current_user,
        phone=lead.phone or "", reason="Asked not to be called", source="request",
    )
    if entry is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="This lead has no valid phone number.")
    return {**dnd_service.serialize(entry, created_by_name=current_user.name), "created": created}


@router.delete("/{entry_id}", status_code=status.HTTP_200_OK)
def remove_dnd(
    entry_id: str,
    current_user: User = Depends(_founder),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Lift a suppression and make the lead callable again."""
    if not dnd_service.remove_entry(db, current_user.org_id, current_user, entry_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="DND entry not found")
    return {"deleted": True, "id": entry_id}
