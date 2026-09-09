"""Founder notification centre — the durable event feed for lead and
telecaller activity. (The computed AI Insights feed is a separate thing; it
lives in app/services/insights.py and is not stored.)

Rows are written by the services that cause the event — see
`leads_board.notify_stage_change` — and only read and marked here.

Notifications are org-scoped, not user-scoped: every founder/admin shares one
control room, so read state lives on the notification itself.

Indexes targeted: `ix_notifications_org_id` for the tenant filter and
`ix_notifications_created_at` for the newest-first page.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Notification
from app.services.dashboard_common import aware

DEFAULT_LIMIT = 50
MAX_LIMIT = 100


def serialize(row: Notification) -> Dict[str, Any]:
    return {
        "id": row.id,
        "type": row.type,
        "title": row.title,
        "message": row.message,
        "severity": row.severity,
        "entity_type": row.entity_type,
        "entity_id": row.entity_id,
        "actor_name": row.actor_name,
        "created_at": aware(row.created_at).isoformat() if row.created_at else None,
        "read_at": aware(row.read_at).isoformat() if row.read_at else None,
    }


def listing(db: Session, org_id: str, *, unread_only: bool = False, limit: int = DEFAULT_LIMIT) -> Dict[str, Any]:
    """A page of notifications, newest first, plus the unread badge count —
    which is always the ORG's total, never this page's, so filtering to unread
    or shrinking the page can't change the number on the bell."""
    query = db.query(Notification).filter(Notification.org_id == org_id)
    if unread_only:
        query = query.filter(Notification.read_at.is_(None))
    rows = query.order_by(Notification.created_at.desc()).limit(limit).all()
    unread_count = (
        db.query(func.count(Notification.id))
        .filter(Notification.org_id == org_id, Notification.read_at.is_(None))
        .scalar()
    ) or 0
    return {"notifications": [serialize(row) for row in rows], "unread_count": unread_count}


def mark_read(db: Session, org_id: str, notification_id: str) -> Dict[str, Any]:
    row = (
        db.query(Notification)
        .filter(Notification.id == notification_id, Notification.org_id == org_id)
        .first()
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Notification not found")
    if row.read_at is None:  # idempotent: re-reading must not move the timestamp
        row.read_at = datetime.now(timezone.utc)
        db.commit()
    return serialize(row)


def mark_all_read(db: Session, org_id: str) -> Dict[str, Any]:
    """One UPDATE over the org's unread rows, rather than loading them all to
    set a field on each."""
    marked = (
        db.query(Notification)
        .filter(Notification.org_id == org_id, Notification.read_at.is_(None))
        .update({Notification.read_at: datetime.now(timezone.utc)}, synchronize_session=False)
    )
    db.commit()
    return {"marked_read": marked}
