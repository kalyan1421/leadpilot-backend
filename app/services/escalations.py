"""R5: the list behind the founder's Escalations page.

An escalation is a `Notification` of one of three types. Open means
`resolved_at` is NULL; the sweep closes one when the call happens, a founder
may close one by hand (`resolved_by`). Reading a notification closes nothing.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import CallLog, Lead, Notification, User
from app.services.dashboard_common import aware

TYPES = ("speed_to_lead", "missed_call", "rechurn_capped")


def listing(db: Session, org_id: str, *, state: str = "open", kind: Optional[str] = None,
            telecaller_id: Optional[str] = None, skip: int = 0, limit: int = 50) -> Dict[str, Any]:
    base = db.query(Notification).filter(Notification.org_id == org_id, Notification.type.in_(TYPES))
    open_counts = dict(
        base.filter(Notification.resolved_at.is_(None))
        .with_entities(Notification.type, func.count(Notification.id)).group_by(Notification.type)
    )
    query = base
    if state == "open":
        query = query.filter(Notification.resolved_at.is_(None))
    elif state == "closed":
        query = query.filter(Notification.resolved_at.isnot(None))
    if kind:
        query = query.filter(Notification.type == kind)
    if telecaller_id:
        # The person responsible: the lead's owner, or whoever's phone rang.
        leads = db.query(Lead.id).filter(Lead.org_id == org_id, Lead.assigned_to == telecaller_id)
        logs = db.query(CallLog.id).filter(CallLog.org_id == org_id, CallLog.telecaller_id == telecaller_id)
        query = query.filter(
            Notification.entity_id.in_(leads.scalar_subquery()) | Notification.entity_id.in_(logs.scalar_subquery())
        )
    total = query.count()
    rows = query.order_by(Notification.created_at.desc(), Notification.id.desc()).offset(skip).limit(limit).all()

    entity_ids = [r.entity_id for r in rows if r.entity_id] or [""]
    logs = {c.id: c for c in db.query(CallLog).filter(CallLog.org_id == org_id, CallLog.id.in_(entity_ids))}
    lead_ids = set(entity_ids) | {c.lead_id for c in logs.values() if c.lead_id}
    leads = {l.id: l for l in db.query(Lead).filter(Lead.org_id == org_id, Lead.id.in_(lead_ids))}
    names = dict(db.query(User.id, User.name).filter(User.org_id == org_id))

    items = []
    for row in rows:
        log = logs.get(row.entity_id)
        lead = leads.get(log.lead_id if log else row.entity_id)
        owner = log.telecaller_id if log else (lead.assigned_to if lead else None)
        items.append({
            "id": row.id,
            "type": row.type,
            "title": row.title,
            "message": row.message,
            "severity": row.severity,
            "lead_id": lead.id if lead else None,
            "lead_name": lead.name if lead else None,
            "phone": (lead.phone if lead else None) or (log.phone if log else None),
            "telecaller_id": owner,
            "telecaller_name": names.get(owner),
            "raised_at": aware(row.created_at).isoformat() if row.created_at else None,
            "resolved_at": aware(row.resolved_at).isoformat() if row.resolved_at else None,
            "resolved_by": names.get(row.resolved_by) if row.resolved_by else None,
        })
    return {"escalations": items, "total": total, "skip": skip, "limit": limit,
            "open_counts": {t: open_counts.get(t, 0) for t in TYPES}}


def resolve(db: Session, user: User, escalation_id: str) -> Dict[str, Any]:
    row = (
        db.query(Notification)
        .filter(Notification.id == escalation_id, Notification.org_id == user.org_id, Notification.type.in_(TYPES))
        .first()
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Escalation not found")
    if row.resolved_at is None:
        now = datetime.now(timezone.utc)
        row.resolved_at, row.resolved_by = now, user.id
        row.read_at = row.read_at or now
        db.commit()
    return {"id": row.id, "resolved_at": aware(row.resolved_at).isoformat()}
