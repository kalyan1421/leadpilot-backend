"""Per-org do-not-call list, and the `leads.dnd` flag it drives.

Two representations, deliberately, because they answer different questions.
`org_dnd_entries` is the org's suppression list and survives the lead: a number
that asks not to be called must stay suppressed even if the lead is archived,
permanently deleted, or arrives again tomorrow from a different source.
`Lead.dnd` is that answer denormalised onto the row the calling surfaces
already read, so a queue does not have to join a second table to know whether
it may serve a lead.

Both are keyed on `normalize_phone` — the same normalisation `contact_key`
uses. Anything else and a suppression is defeated by formatting: +91 98765
43210 on the list, 09876543210 in the lead, and the call goes out anyway.

Marking DND never deletes anything. Hiding the lead would invite someone to
re-add the same number from another source and call it in good faith, so the
lead stays visible, keeps its history, and is simply not callable.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models import OrgDndEntry
from app.utils.memory_bubble import normalize_phone
from app.utils.notifications import add_notification

logger = logging.getLogger(__name__)


def normalised(phone: Optional[str]) -> str:
    return normalize_phone(phone)


def is_dnd(db: Session, org_id: str, phone: Optional[str]) -> bool:
    """Is this number on the org's list? Asked on every lead creation, so it is
    one indexed lookup on the normalised key and nothing else."""
    key = normalised(phone)
    if not key:
        return False
    return (
        db.query(OrgDndEntry.id)
        .filter(OrgDndEntry.org_id == org_id, OrgDndEntry.phone == key)
        .first()
        is not None
    )


def _lead_for(db: Session, org_id: str, phone: str):
    # Imported inside the call, not at module scope: `leads_intel` asks this
    # module whether a number is suppressed while it creates a lead, so a
    # top-level import here would close the loop. By the time this runs,
    # leads_intel is fully loaded.
    from app.services.leads_intel import find_lead_by_phone

    return find_lead_by_phone(db, org_id, phone, include_deleted=True)


def _apply_flag(db: Session, org_id: str, phone: str, value: bool) -> Optional[str]:
    """Push the list's decision onto the lead row. Returns the lead id it
    touched, for the audit line."""
    lead = _lead_for(db, org_id, phone)
    if lead is None or bool(lead.dnd) == value:
        return lead.id if lead else None
    lead.dnd = value
    return lead.id


def list_entries(db: Session, org_id: str) -> List[OrgDndEntry]:
    return (
        db.query(OrgDndEntry)
        .filter(OrgDndEntry.org_id == org_id)
        .order_by(OrgDndEntry.created_at.desc())
        .all()
    )


def add_entry(
    db: Session,
    org_id: str,
    actor,
    *,
    phone: str,
    reason: Optional[str] = None,
    source: str = "manual",
) -> Tuple[Optional[OrgDndEntry], bool]:
    """`(entry, created)`. Re-adding a number is a no-op rather than an error:
    the caller asked for it to be suppressed, and it is."""
    key = normalised(phone)
    if len(key) < 10:
        return None, False

    existing = (
        db.query(OrgDndEntry)
        .filter(OrgDndEntry.org_id == org_id, OrgDndEntry.phone == key)
        .first()
    )
    if existing is not None:
        _apply_flag(db, org_id, key, True)   # repair a flag someone cleared by hand
        db.commit()
        return existing, False

    entry = OrgDndEntry(
        id=str(uuid.uuid4()),
        org_id=org_id,
        phone=key,
        reason=(reason or "").strip() or None,
        source=source,
        created_by=getattr(actor, "id", None),
    )
    db.add(entry)
    lead_id = _apply_flag(db, org_id, key, True)
    # The notification feed is the durable record of who suppressed what and
    # when — `org_dnd_entries` alone cannot answer that once a row is removed.
    add_notification(
        db,
        org_id=org_id,
        notification_type="dnd_added",
        title="Number added to DND",
        message=f"{key} will not be called{f' — {entry.reason}' if entry.reason else ''}.",
        severity="warning",
        entity_type="lead" if lead_id else "dnd",
        entity_id=lead_id or entry.id,
        actor_name=getattr(actor, "name", None),
    )
    db.commit()
    logger.info("dnd.added org_id=%s phone=%s by_user=%s lead_id=%s",
                org_id, key, getattr(actor, "id", None), lead_id)
    return entry, True


def remove_entry(db: Session, org_id: str, actor, entry_id: str) -> bool:
    """Take a number off the list and make the lead callable again.

    Leaving `Lead.dnd` set after the entry is gone would strand the lead: the
    UI would say "this number is on the do-not-call list" with no list entry to
    remove. The lead and its history are untouched either way.
    """
    entry = (
        db.query(OrgDndEntry)
        .filter(OrgDndEntry.id == entry_id, OrgDndEntry.org_id == org_id)
        .first()
    )
    if entry is None:
        return False

    key = entry.phone
    lead_id = _apply_flag(db, org_id, key, False)
    db.delete(entry)
    add_notification(
        db,
        org_id=org_id,
        notification_type="dnd_removed",
        title="Number removed from DND",
        message=f"{key} can be called again.",
        severity="info",
        entity_type="lead" if lead_id else "dnd",
        entity_id=lead_id or entry_id,
        actor_name=getattr(actor, "name", None),
    )
    db.commit()
    logger.info("dnd.removed org_id=%s phone=%s by_user=%s lead_id=%s",
                org_id, key, getattr(actor, "id", None), lead_id)
    return True


def serialize(entry: OrgDndEntry, *, created_by_name: Optional[str] = None) -> Dict[str, Any]:
    return {
        "id": entry.id,
        "phone": entry.phone,
        "reason": entry.reason,
        "source": entry.source,
        "created_by": entry.created_by,
        "created_by_name": created_by_name,
        "created_at": entry.created_at.isoformat() if entry.created_at else None,
    }


def refuse_if_dnd(db: Session, lead) -> None:
    """409 before any outbound message to a suppressed number. Asks the list as
    well as the flag, in case the flag was cleared by hand."""
    from fastapi import HTTPException

    if lead.dnd or is_dnd(db, lead.org_id, lead.phone):
        raise HTTPException(409, detail="This lead asked not to be contacted, so messages are blocked.")
