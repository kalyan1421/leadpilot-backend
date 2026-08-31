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

import json
import logging
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.auth import get_current_user, require_role
from app.database import get_db
from app.models import CaptureTelemetry, User
from app.schemas_capture_telemetry import (
    CaptureDiagnosticsResponse,
    CaptureDiagnosticsRow,
    CaptureStatsResponse,
    CaptureStatsRow,
    CaptureTelemetryCreate,
    CaptureTelemetryResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/telemetry", tags=["telemetry"])

# Ceiling on the stored diagnostic snapshot. The client sends a bounded probe
# (one small entry per candidate folder), so anything near this is a client bug
# or a hostile token — and this endpoint writes straight to a JSON column
# without the caller ever seeing an error, which is exactly the shape that
# quietly fills a database. Oversized payloads are replaced by a marker rather
# than rejected: the outcome row itself is still worth keeping.
_MAX_DETAILS_CHARS = 16_000


def clamp_details(details: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Store the snapshot, or a marker saying why it wasn't stored."""
    if details is None:
        return None
    try:
        encoded = json.dumps(details)
    except (TypeError, ValueError):
        return {"error": "details not JSON-serialisable"}
    if len(encoded) > _MAX_DETAILS_CHARS:
        return {"truncated": True, "size_chars": len(encoded)}
    return details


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
        source=payload.source,
        sdk_int=payload.sdk_int,
        access_level=payload.access_level,
        details=clamp_details(payload.details),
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
    case) would consume.

    Counts real post-call attempts only (`source="auto"`). Hand-run Recording
    Checks are excluded: a support session re-running the check on one broken
    handset would otherwise read as a fleet-wide failure spike."""
    grouped = (
        db.query(
            CaptureTelemetry.outcome,
            CaptureTelemetry.device_manufacturer,
            func.count(CaptureTelemetry.id).label("count"),
        )
        .filter(
            CaptureTelemetry.org_id == current_user.org_id,
            CaptureTelemetry.source == "auto",
        )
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


@router.get("/capture-diagnostics", response_model=CaptureDiagnosticsResponse)
async def capture_diagnostics(
    limit: int = Query(default=20, ge=1, le=100),
    manufacturer: Optional[str] = Query(default=None, max_length=100),
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """Most recent capture reports for this org, `details` included.

    capture-stats answers "how often does capture fail" — this answers "why did
    it fail on THAT phone": which folders the device could see, whether they
    held audio, and what storage permission the app actually held at the time.
    Without it, diagnosing an OEM-specific failure means asking a telecaller to
    read paths off their screen over the phone.
    """
    query = db.query(CaptureTelemetry).filter(CaptureTelemetry.org_id == current_user.org_id)
    if manufacturer:
        query = query.filter(CaptureTelemetry.device_manufacturer.ilike(manufacturer))
    rows = query.order_by(CaptureTelemetry.created_at.desc()).limit(limit).all()
    return CaptureDiagnosticsResponse(rows=[CaptureDiagnosticsRow.model_validate(r) for r in rows])
