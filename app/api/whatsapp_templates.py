"""Org WhatsApp template library. Bodies only — the send is a wa.me deep link the human confirms.

PRD P0 §5 R8. A founder writes the messages the team is allowed to use; a
telecaller taps one and WhatsApp opens with it prepared for that lead. The
placeholder resolution and the link itself live in
app/services/whatsapp_share.py; the timeline row lives in
app/services/touchpoints.py. This module is the HTTP surface over both.

THE HONESTY CONSTRAINT (locked decision D4)
-------------------------------------------
This transport has no API acknowledgement, no delivery receipt and no read
receipt. Everything we can truthfully claim is that the telecaller opened
WhatsApp with the message prepared. So: the touchpoint kind is
`whatsapp_shared`, the response field is `shared_at`, the count is a count of
SHARES, and the words "sent" and "delivered" appear nowhere in any response
this module produces. A founder reading "12 sent today" would treat it as a
delivery metric and make decisions on it; it is not one, and a test in
tests/test_whatsapp_templates.py enforces the vocabulary so the next person
editing a string here cannot quietly break the promise.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.api.auth import get_current_user, require_role
from app.database import get_db
from app.models import Lead, User, WhatsappTemplate
from app.schemas_whatsapp import (
    WhatsappShareListResponse,
    WhatsappSharePreview,
    WhatsappShareRequest,
    WhatsappShareResponse,
    WhatsappTemplateCreate,
    WhatsappTemplateListResponse,
    WhatsappTemplateReorderRequest,
    WhatsappTemplateResponse,
    WhatsappTemplateUpdate,
)
from app.services.dnd import refuse_if_dnd
from app.services.touchpoints import (
    KIND_WHATSAPP_SHARED,
    record_touchpoint,
    timeline_payload,
    touchpoints_for_lead,
)
from app.services.whatsapp_share import (
    PLACEHOLDER_PATTERN,
    RESOLVERS,
    ShareContext,
    resolve_body,
    whatsapp_deep_link,
    with_attachment,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/whatsapp-templates", tags=["whatsapp_templates"])

#: Returned with every logged share so the sentence a UI shows next to the
#: count comes from the same place as the count. Deliberately says what we know
#: and what we do not.
TRANSPORT_NOTE = (
    "WhatsApp was opened with this message ready. LeadPilot records the share only — "
    "this link carries no receipt, so nothing here confirms the lead read it."
)

_WRITE_ROLES = ("founder", "admin")


def _placeholders(body: str) -> List[str]:
    """Placeholder names used by a body, in order, de-duplicated."""
    seen: List[str] = []
    for match in PLACEHOLDER_PATTERN.finditer(body or ""):
        name = match.group(1)
        if name not in seen:
            seen.append(name)
    return seen


def _serialize(template: WhatsappTemplate) -> WhatsappTemplateResponse:
    names = _placeholders(template.body)
    return WhatsappTemplateResponse(
        id=template.id,
        name=template.name,
        body=template.body,
        attachment_url=template.attachment_url,
        position=template.position or 0,
        archived=template.archived_at is not None,
        archived_at=template.archived_at,
        created_at=template.created_at,
        updated_at=template.updated_at,
        placeholders=names,
        # Surfaced to the founder writing the template, because the customer
        # will never see it: an unknown placeholder is silently removed from
        # the outgoing message, so without this the typo is invisible.
        unknown_placeholders=[n for n in names if n.lower() not in RESOLVERS],
    )


def _template_or_404(
    db: Session, org_id: str, template_id: str, *, allow_archived: bool = False
) -> WhatsappTemplate:
    template = (
        db.query(WhatsappTemplate)
        .filter(WhatsappTemplate.id == template_id, WhatsappTemplate.org_id == org_id)
        .first()
    )
    if template is None or (template.archived_at is not None and not allow_archived):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Template not found")
    return template


def _lead_or_404(db: Session, current_user: User, lead_id: str) -> Lead:
    """The lead this share is for, addressed by id or contact_key.

    Telecaller scoping is enforced here rather than trusted from the client:
    in an org with strict scoping on, a telecaller must not be able to message
    a colleague's lead by guessing an id.
    """
    from app.services.leads_intel import scoping_active  # local: avoids an import cycle

    lead = (
        db.query(Lead)
        .filter(Lead.org_id == current_user.org_id)
        .filter(or_(Lead.id == lead_id, Lead.contact_key == lead_id))
        .first()
    )
    if lead is None or (scoping_active(current_user) and lead.assigned_to != current_user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Lead not found")
    return lead


def _build_message(
    template: WhatsappTemplate, lead: Lead, current_user: User, override: Optional[str] = None
):
    """Resolve the body for this lead and build the deep link.

    An override (the telecaller edited the text before opening WhatsApp) is
    resolved through the SAME placeholder pass rather than passed through: the
    one thing that must never happen is a literal `{{lead_name}}` reaching a
    customer, and an edited body is exactly where a stray one survives. The
    attachment is not re-appended to an override — the telecaller edited the
    text they were shown, which already carried it.
    """
    ctx = ShareContext(lead=lead, org=getattr(current_user, "organization", None), user=current_user)
    if override is not None and override.strip():
        resolved = resolve_body(override, ctx)
        message = resolved.text
    else:
        resolved = resolve_body(template.body, ctx)
        message = with_attachment(resolved.text, template.attachment_url)
    return message, resolved.unresolved, whatsapp_deep_link(lead.phone, message)


# ---------------------------------------------------------------------------
# Library CRUD
# ---------------------------------------------------------------------------

@router.get("", response_model=WhatsappTemplateListResponse)
def list_templates(
    include_archived: bool = Query(False),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The org's library in sheet order. Readable by every role — the
    telecaller app renders exactly this list, so a founder-only read would
    leave the feature with nothing to show."""
    query = db.query(WhatsappTemplate).filter(WhatsappTemplate.org_id == current_user.org_id)
    if not include_archived:
        query = query.filter(WhatsappTemplate.archived_at.is_(None))
    rows = query.order_by(
        WhatsappTemplate.position.asc(), WhatsappTemplate.created_at.asc()
    ).all()
    return WhatsappTemplateListResponse(
        templates=[_serialize(r) for r in rows], total=len(rows)
    )


@router.post("", response_model=WhatsappTemplateResponse, status_code=status.HTTP_201_CREATED)
def create_template(
    payload: WhatsappTemplateCreate,
    current_user: User = Depends(require_role(*_WRITE_ROLES)),
    db: Session = Depends(get_db),
):
    """Add a template. Founder/admin only: the library is what the whole team
    is allowed to say to customers, so it is an org-level decision, not a
    per-telecaller one."""
    if payload.position is None:
        highest = (
            db.query(func.max(WhatsappTemplate.position))
            .filter(WhatsappTemplate.org_id == current_user.org_id)
            .scalar()
        )
        position = (highest or 0) + 1 if highest is not None else 0
    else:
        position = payload.position

    template = WhatsappTemplate(
        id=str(uuid.uuid4()),
        org_id=current_user.org_id,
        name=payload.name.strip(),
        body=payload.body,
        attachment_url=(payload.attachment_url or None),
        position=position,
        created_by=current_user.id,
    )
    db.add(template)
    db.commit()
    db.refresh(template)
    return _serialize(template)


@router.post("/reorder", response_model=WhatsappTemplateListResponse)
def reorder_templates(
    payload: WhatsappTemplateReorderRequest,
    current_user: User = Depends(require_role(*_WRITE_ROLES)),
    db: Session = Depends(get_db),
):
    """Set the sheet order from a full list of ids, first to last.

    Templates the payload omits are pushed after the listed block in their
    existing relative order, rather than left where they were: two templates
    sharing a position would make the sheet order depend on the database's
    tie-break, which is how a "reordered" list silently reverts on the next
    read.
    """
    owned = {
        row.id: row
        for row in db.query(WhatsappTemplate).filter(
            WhatsappTemplate.org_id == current_user.org_id
        )
    }
    unknown = [tid for tid in payload.template_ids if tid not in owned]
    if unknown:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail=f"Unknown template id(s): {', '.join(unknown)}"
        )

    for index, template_id in enumerate(payload.template_ids):
        owned[template_id].position = index

    remaining = [
        row
        for row in sorted(owned.values(), key=lambda r: ((r.position or 0), r.created_at or datetime.min))
        if row.id not in set(payload.template_ids)
    ]
    for offset, row in enumerate(remaining):
        row.position = len(payload.template_ids) + offset

    db.commit()
    rows = (
        db.query(WhatsappTemplate)
        .filter(
            WhatsappTemplate.org_id == current_user.org_id,
            WhatsappTemplate.archived_at.is_(None),
        )
        .order_by(WhatsappTemplate.position.asc(), WhatsappTemplate.created_at.asc())
        .all()
    )
    return WhatsappTemplateListResponse(templates=[_serialize(r) for r in rows], total=len(rows))


@router.get("/shares", response_model=WhatsappShareListResponse)
def list_shares(
    lead_id: str = Query(..., min_length=1),
    include_all_kinds: bool = Query(
        False, description="Return every touchpoint on the lead, not just WhatsApp shares."
    ),
    limit: int = Query(100, ge=1, le=500),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """This lead's share history, newest first — the WhatsApp half of the lead
    timeline.

    Reads through app.services.touchpoints so the founder web console, the
    telecaller app and the lead-detail timeline all see one shape. Every row
    carries `shared_at` and `confirmed: false`: this transport cannot tell us
    the message arrived, and a timeline that renders it as if it could is
    worse than one that omits it.
    """
    lead = _lead_or_404(db, current_user, lead_id)
    rows = touchpoints_for_lead(
        db,
        org_id=current_user.org_id,
        lead_id=lead.id,
        kinds=None if include_all_kinds else [KIND_WHATSAPP_SHARED],
        limit=limit,
    )
    payload = timeline_payload(rows)
    return WhatsappShareListResponse(lead_id=lead.id, shares=payload, total=len(payload))


@router.patch("/{template_id}", response_model=WhatsappTemplateResponse)
def update_template(
    template_id: str,
    payload: WhatsappTemplateUpdate,
    current_user: User = Depends(require_role(*_WRITE_ROLES)),
    db: Session = Depends(get_db),
):
    """Edit, archive or restore one template."""
    template = _template_or_404(db, current_user.org_id, template_id, allow_archived=True)
    if payload.name is not None:
        template.name = payload.name.strip()
    if payload.body is not None:
        template.body = payload.body
    if payload.attachment_url is not None:
        template.attachment_url = payload.attachment_url.strip() or None
    if payload.position is not None:
        template.position = payload.position
    if payload.archived is not None:
        template.archived_at = datetime.now(timezone.utc) if payload.archived else None
    db.commit()
    db.refresh(template)
    return _serialize(template)


@router.delete("/{template_id}", response_model=WhatsappTemplateResponse)
def archive_template(
    template_id: str,
    current_user: User = Depends(require_role(*_WRITE_ROLES)),
    db: Session = Depends(get_db),
):
    """Archive a template (soft). There is no hard delete.

    Every logged share points at the template it used. Deleting the row would
    either orphan those timeline entries or, worse, take the record of what was
    shared with the customer down with it. Restore with
    `PATCH {"archived": false}`.
    """
    template = _template_or_404(db, current_user.org_id, template_id, allow_archived=True)
    if template.archived_at is None:
        template.archived_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(template)
    return _serialize(template)


# ---------------------------------------------------------------------------
# Sharing
# ---------------------------------------------------------------------------

@router.get("/{template_id}/preview", response_model=WhatsappSharePreview)
def preview_share(
    template_id: str,
    lead_id: str = Query(..., min_length=1),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The exact message and link this template produces for this lead.

    Logs nothing. A preview is not a share, and a timeline that counted
    previews would overstate the team's activity — the number must only move
    when a human actually opened WhatsApp.
    """
    template = _template_or_404(db, current_user.org_id, template_id)
    lead = _lead_or_404(db, current_user, lead_id)
    refuse_if_dnd(db, lead)
    message, unresolved, link = _build_message(template, lead, current_user)
    return WhatsappSharePreview(
        template_id=template.id,
        lead_id=lead.id,
        lead_name=lead.name,
        message=message,
        whatsapp_url=link,
        unresolved_placeholders=unresolved,
    )


@router.post("/{template_id}/share", response_model=WhatsappShareResponse, status_code=status.HTTP_201_CREATED)
def share_template(
    template_id: str,
    payload: WhatsappShareRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Build the deep link and log ONE `whatsapp_shared` touchpoint.

    Called at the moment the telecaller taps the template — before WhatsApp
    opens, because that is the last moment this server hears anything at all.
    Logged optimistically and named accordingly: we know the message was
    prepared and handed to WhatsApp, we do not know it left the phone.
    """
    template = _template_or_404(db, current_user.org_id, template_id)
    lead = _lead_or_404(db, current_user, lead_id=payload.lead_id)
    refuse_if_dnd(db, lead)
    message, unresolved, link = _build_message(
        template, lead, current_user, override=payload.message_override
    )

    touchpoint = record_touchpoint(
        db,
        org_id=current_user.org_id,
        lead_id=lead.id,
        kind=KIND_WHATSAPP_SHARED,
        user_id=current_user.id,
        channel="whatsapp",
        summary=template.name,
        template_id=template.id,
        extra={
            # The message as it actually went out, not the template body: a
            # template edited next month must not rewrite the history of what
            # this customer was shown.
            "message": message,
            "unresolved_placeholders": unresolved,
            "phone": lead.phone,
            "optimistic": True,
        },
    )
    db.commit()
    db.refresh(touchpoint)
    if unresolved:
        logger.info(
            "whatsapp.share template_id=%s lead_id=%s unresolved=%s",
            template.id, lead.id, unresolved,
        )
    return WhatsappShareResponse(
        template_id=template.id,
        lead_id=lead.id,
        lead_name=lead.name,
        message=message,
        whatsapp_url=link,
        unresolved_placeholders=unresolved,
        touchpoint_id=touchpoint.id,
        shared_at=touchpoint.occurred_at,
        transport_note=TRANSPORT_NOTE,
    )
