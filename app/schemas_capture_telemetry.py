"""Pydantic schemas for the call-recording capture telemetry module
(app/api/telemetry.py) — see app/models.py's CaptureTelemetry for why this
table exists."""

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

CaptureOutcome = Literal[
    "found",
    "not_found",
    "permission_denied",
    "permission_blocked",
    "unsupported",
    "error",
]

# "auto" = reported automatically after a call; "diagnostic" = the telecaller
# ran the in-app Recording Check by hand. Aggregates count "auto" only, so a
# support session re-running the check can't distort the real failure rate.
CaptureSource = Literal["auto", "diagnostic"]

# What storage access the app actually obtained. Mirrors StorageAccessLevel in
# call_recording_service.dart — "found nothing" means something different at
# each level, so the aggregate is unreadable without it.
CaptureAccessLevel = Literal["all_files", "media_audio", "legacy", "none"]


class CaptureTelemetryCreate(BaseModel):
    """One capture-attempt report from the telecaller app. Fire-and-forget on
    the client side — deliberately no fields beyond what's needed to break
    failure rate down by device/OEM (no IMEI, no location, no call content)."""

    outcome: CaptureOutcome
    device_manufacturer: Optional[str] = Field(default=None, max_length=100)
    device_model: Optional[str] = Field(default=None, max_length=150)
    os_version: Optional[str] = Field(default=None, max_length=50)
    source: CaptureSource = "auto"
    # Android API level. Optional so an older app build keeps reporting.
    sdk_int: Optional[int] = Field(default=None, ge=1, le=100)
    access_level: Optional[CaptureAccessLevel] = None
    # Folder-probe snapshot from the client. Capped because it is written
    # straight to a JSON column by a fire-and-forget endpoint: a client bug (or
    # a hostile token) must not be able to post an unbounded blob. NO
    # filenames — see the model docstring.
    details: Optional[Dict[str, Any]] = None


class CaptureTelemetryResponse(BaseModel):
    id: str
    outcome: str
    device_manufacturer: Optional[str] = None
    device_model: Optional[str] = None
    os_version: Optional[str] = None
    source: str = "auto"
    sdk_int: Optional[int] = None
    access_level: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class CaptureDiagnosticsRow(BaseModel):
    """One stored report, details included — what a founder/support reads to
    see what a specific failing handset actually observed."""

    id: str
    outcome: str
    source: str
    device_manufacturer: Optional[str] = None
    device_model: Optional[str] = None
    os_version: Optional[str] = None
    sdk_int: Optional[int] = None
    access_level: Optional[str] = None
    details: Optional[Dict[str, Any]] = None
    created_at: datetime

    class Config:
        from_attributes = True


class CaptureDiagnosticsResponse(BaseModel):
    rows: List[CaptureDiagnosticsRow]


class CaptureStatsRow(BaseModel):
    outcome: str
    device_manufacturer: Optional[str] = None
    count: int


class CaptureStatsResponse(BaseModel):
    rows: List[CaptureStatsRow]
    total: int
