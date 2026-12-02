"""Pydantic schemas for the WhatsApp template library (app/api/whatsapp_templates.py).

Naming rule for this whole file: a share is SHARED. On a `wa.me` deep link
nothing acknowledges the message, so no field here may be called `sent_at`,
`delivered`, `status` or anything else implying a receipt we do not have. A
test asserts it.
"""

from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field


class WhatsappTemplateCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    # Bodies support {{lead_name}}-style placeholders; see
    # app.services.whatsapp_share.RESOLVERS for the supported names.
    body: str = Field(min_length=1, max_length=4000)
    attachment_url: Optional[str] = Field(default=None, max_length=2000)
    position: Optional[int] = Field(default=None, ge=0)


class WhatsappTemplateUpdate(BaseModel):
    """Every field optional — an edit only touches what it names."""

    name: Optional[str] = Field(default=None, min_length=1, max_length=160)
    body: Optional[str] = Field(default=None, min_length=1, max_length=4000)
    attachment_url: Optional[str] = Field(default=None, max_length=2000)
    position: Optional[int] = Field(default=None, ge=0)
    # Archive / restore. Archiving hides a template from the telecaller's sheet
    # without deleting it, so the shares already logged against it keep their
    # link to what was actually shared.
    archived: Optional[bool] = None


class WhatsappTemplateResponse(BaseModel):
    id: str
    name: str
    body: str
    attachment_url: Optional[str] = None
    position: int
    archived: bool = False
    archived_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    #: Placeholder names found in the body, so the founder's editor can show
    #: what this template needs and flag one it cannot fill.
    placeholders: List[str] = []
    unknown_placeholders: List[str] = []


class WhatsappTemplateListResponse(BaseModel):
    templates: List[WhatsappTemplateResponse]
    total: int


class WhatsappTemplateReorderRequest(BaseModel):
    """The full ordered list of template ids, first to last."""

    template_ids: List[str] = Field(min_length=1)


class WhatsappShareRequest(BaseModel):
    # Accepts the lead's id or its contact_key — every other lead-scoped
    # endpoint addresses a lead either way and this must stay reachable too.
    lead_id: str = Field(min_length=1)
    #: Optional override for the resolved body (the telecaller edited it before
    #: opening WhatsApp). Stored on the touchpoint so the timeline shows what
    #: was actually shared, not what the template said.
    message_override: Optional[str] = Field(default=None, max_length=4000)


class WhatsappSharePreview(BaseModel):
    """What the telecaller is about to share, before anything is logged."""

    template_id: str
    lead_id: str
    lead_name: Optional[str] = None
    message: str
    whatsapp_url: str
    unresolved_placeholders: List[str] = []


class WhatsappShareResponse(WhatsappSharePreview):
    """A logged share.

    `shared_at` is the honest name: it is when we handed WhatsApp the prepared
    message, not a receipt. `touchpoint_id` is the timeline row.
    """

    touchpoint_id: str
    shared_at: datetime
    transport_note: str


class WhatsappShareListResponse(BaseModel):
    lead_id: str
    shares: List[dict]
    total: int
