"""Call-recording capture telemetry — lets the telecaller app report the
outcome of every on-device recording-capture attempt (found / not-found /
permission-denied / etc.), tagged with the reporting device's
manufacturer/model/OS version.

Why this exists: capture works by scanning the phone's own dialer app's
recording folder on-device (see call_recording_service.dart) — there is no
cloud-telephony fallback today. The team had zero production data on how
often that scan fails, or on which device manufacturers, which matters for
prioritizing a cloud-telephony fix. This module is that missing signal.

Deliberately minimal: no PII beyond coarse device identifiers the OS already
exposes (manufacturer/model/OS version) — no IMEI, no location, no call
content — and every attempt is recorded (not just failures), so the outcome
counts have a real denominator.
"""

import logging
import uuid

from fastapi import APIRouter, Depends
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.auth import get_current_user, require_role
from app.database import get_db
from app.models import CaptureTelemetry, User
from app.schemas_capture_telemetry import (
    CaptureStatsResponse,
    CaptureStatsRow,
    CaptureTelemetryCreate,
    CaptureTelemetryResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/telemetry", tags=["telemetry"])


@router.post("/capture-attempt", response_model=CaptureTelemetryResponse, status_code=201)
async def report_capture_attempt(
    payload: CaptureTelemetryCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Records one capture-attempt outcome. Fire-and-forget from the mobile
    side (the client never blocks the capture UX on this, and drops the
    report silently on failure) — so this endpoint stays intentionally cheap:
    a single insert, no side effects, no notifications."""
    row = CaptureTelemetry(
        id=str(uuid.uuid4()),
        org_id=current_user.org_id,
        telecaller_id=current_user.id,
        outcome=payload.outcome,
        device_manufacturer=payload.device_manufacturer,
        device_model=payload.device_model,
        os_version=payload.os_version,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


@router.get("/capture-stats", response_model=CaptureStatsResponse)
async def capture_stats(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """Org-scoped aggregate: capture-attempt counts grouped by outcome and
    device manufacturer, for a founder/admin to eyeball which OEMs are
    failing most often. A full breakdown dashboard is out of scope here —
    this is the raw counts a future UI (or the cloud-telephony business
    case) would consume."""
    grouped = (
        db.query(
            CaptureTelemetry.outcome,
            CaptureTelemetry.device_manufacturer,
            func.count(CaptureTelemetry.id).label("count"),
        )
        .filter(CaptureTelemetry.org_id == current_user.org_id)
        .group_by(CaptureTelemetry.outcome, CaptureTelemetry.device_manufacturer)
        .order_by(func.count(CaptureTelemetry.id).desc())
        .all()
    )
    rows = [
        CaptureStatsRow(outcome=outcome, device_manufacturer=manufacturer, count=count)
        for outcome, manufacturer, count in grouped
    ]
    total = sum(r.count for r in rows)
    return CaptureStatsResponse(rows=rows, total=total)
