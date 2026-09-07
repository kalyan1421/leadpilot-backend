"""Pydantic schemas for the device call-log sync module (app/api/call_log.py)."""

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

CallDirection = Literal["inbound", "outbound", "missed"]


class CallLogSyncItem(BaseModel):
    """One entry as read off the telecaller's device call log."""

    device_call_id: str
    phone: str
    direction: CallDirection
    duration_seconds: int = Field(ge=0, default=0)
    called_at: datetime
    lead_id: Optional[str] = None


class CallLogSyncRequest(BaseModel):
    entries: List[CallLogSyncItem]


class CallLogSyncResponse(BaseModel):
    synced: int


class CallLogEntryResponse(BaseModel):
    id: str
    phone: str
    direction: CallDirection
    duration_seconds: int
    called_at: datetime
    lead_id: Optional[str] = None
    audio_call_id: Optional[str] = None
    # Whether a RECORDING actually exists for this call, as opposed to merely
    # having an audio_call_id. The two differ: a call can be linked to an
    # AudioCall row that carries analysis but no reachable audio, and the
    # mobile call list uses this to show a play affordance only where there is
    # something to play.
    has_audio: bool = False

    class Config:
        from_attributes = True


class CallLogListResponse(BaseModel):
    calls: List[CallLogEntryResponse]
    total: int
