"""Notification-centre routes. Thin over app/services/notifications.py.

Mounted through app/api/dashboard.py (prefix `/api`, tag `dashboard`).
Handlers are plain `def` — FastAPI's threadpool, not the event loop (plan
§4.3 "Concurrency model"); the async auth dependency carries the tenant
contextvar in (docs/TENANCY.md).
"""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.api.auth import require_permission
from app.database import get_db
from app.models import User
from app.services import notifications
from app.services.notifications import DEFAULT_LIMIT, MAX_LIMIT

router = APIRouter()


@router.get("/notifications", status_code=status.HTTP_200_OK)
def get_notifications(
    unread_only: bool = False,
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Newest first, with the org's unread count for the bell badge."""
    return notifications.listing(db, current_user.org_id, unread_only=unread_only, limit=limit)


@router.patch("/notifications/{notification_id}/read", status_code=status.HTTP_200_OK)
def mark_notification_read(
    notification_id: str,
    current_user: User = Depends(require_permission("dashboard:write")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Idempotent: marking an already-read notification leaves its original
    read_at alone and returns the row unchanged."""
    return notifications.mark_read(db, current_user.org_id, notification_id)


@router.post("/notifications/read-all", status_code=status.HTTP_200_OK)
def mark_all_notifications_read(
    current_user: User = Depends(require_permission("dashboard:write")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Clears the badge in one UPDATE; returns how many rows it touched."""
    return notifications.mark_all_read(db, current_user.org_id)
