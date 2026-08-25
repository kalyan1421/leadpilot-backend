"""Pydantic schemas for the call-recording capture telemetry module
(app/api/telemetry.py) — see app/models.py's CaptureTelemetry for why this
table exists."""

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

CaptureOutcome = Literal[
    "found",
    "not_found",
    "permission_denied",
    "permission_blocked",
    "unsupported",
    "error",
]


class CaptureTelemetryCreate(BaseModel):
    """One capture-attempt report from the telecaller app. Fire-and-forget on
    the client side — deliberately no fields beyond what's needed to break
    failure rate down by device/OEM (no IMEI, no location, no call content)."""

    outcome: CaptureOutcome
    device_manufacturer: Optional[str] = Field(default=None, max_length=100)
    device_model: Optional[str] = Field(default=None, max_length=150)
    os_version: Optional[str] = Field(default=None, max_length=50)


class CaptureTelemetryResponse(BaseModel):
    id: str
    outcome: str
    device_manufacturer: Optional[str] = None
    device_model: Optional[str] = None
    os_version: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class CaptureStatsRow(BaseModel):
    outcome: str
    device_manufacturer: Optional[str] = None
    count: int


class CaptureStatsResponse(BaseModel):
    rows: List[CaptureStatsRow]
    total: int
