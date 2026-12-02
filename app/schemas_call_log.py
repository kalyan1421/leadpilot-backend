"""Pydantic schemas for the device call-log sync module (app/api/call_log.py)."""

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

CallDirection = Literal["inbound", "outbound", "missed"]

# The one-tap outcome vocabulary (PRD P0 §5 R7). Typed as a Literal so an
# unknown outcome is a 422 at the edge rather than a string that reaches the
# column and quietly becomes a category nothing counts. Must stay in step with
# app.services.dispositions.DISPOSITIONS — a test pins the two together.
CallDisposition = Literal[
    "no_answer", "busy", "switched_off", "wrong_number", "call_back", "connected"
]


class CallLogSyncItem(BaseModel):
    """One entry as read off the telecaller's device call log."""

    device_call_id: str
    phone: str
    direction: CallDirection
    duration_seconds: int = Field(ge=0, default=0)
    called_at: datetime
    lead_id: Optional[str] = None
    # Outcome the telecaller tapped when the call ended. Optional in every
    # sense: an untagged call syncs exactly as it always did and leaves the
    # column NULL. Carried on the sync item (not only on the dedicated
    # endpoint) so an outcome tapped with no signal survives the trip.
    disposition: Optional[CallDisposition] = None
    # Only meaningful with disposition="call_back" — the time the lead asked to
    # be called at.
    follow_up_at: Optional[datetime] = None
    disposition_note: Optional[str] = Field(default=None, max_length=500)


class CallLogSyncRequest(BaseModel):
    entries: List[CallLogSyncItem]


class CallLogSyncResponse(BaseModel):
    synced: int
    # Outcomes applied on THIS sync — a re-sync of an already-tagged call
    # reports 0, which is how the client can see its retries were not doubled.
    dispositions_recorded: int = 0
    follow_ups_scheduled: int = 0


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
    # NULL means nobody tagged this call — not "connected", not "unknown
    # outcome". Every reader must render the absence as an absence.
    disposition: Optional[CallDisposition] = None
    disposition_at: Optional[datetime] = None
    telecaller_id: Optional[str] = None

    class Config:
        from_attributes = True


class CallLogListResponse(BaseModel):
    calls: List[CallLogEntryResponse]
    total: int


class CallDispositionRequest(BaseModel):
    """The call-end sheet's one tap."""

    disposition: CallDisposition
    # Required for "call_back" (422 without it), ignored otherwise.
    follow_up_at: Optional[datetime] = None
    note: Optional[str] = Field(default=None, max_length=500)


class ScheduledRetryResponse(BaseModel):
    id: str
    due_at: datetime
    note: Optional[str] = None

    class Config:
        from_attributes = True


class CallDispositionResponse(BaseModel):
    call_log_id: str
    disposition: CallDisposition
    disposition_at: datetime
    # The retry this outcome scheduled, if the outcome schedules one. `null`
    # for "connected" (the analysis pipeline takes over) and "wrong_number"
    # (there is nothing to retry).
    follow_up: Optional[ScheduledRetryResponse] = None
    # False when this tap changed nothing because the same outcome was already
    # recorded — the re-tap case.
    follow_up_created: bool = False
    already_recorded: bool = False
    flagged_for_review: bool = False
    excluded_from_scoring: bool = False
