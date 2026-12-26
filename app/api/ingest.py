"""Inbound lead capture — the single signed webhook every external source posts to.

One endpoint, one code path, one way in. `POST /api/ingest/{ingest_token}`
resolves the token to a `LeadSource`, verifies the signature against that
source's stored secret digest, maps the body through the source's field map and
hands the result to `create_lead_row()`. Every later adapter (Meta, Sheets,
IndiaMart, the portals) is a translator that ends here, never a second way to
write a lead: dedupe, assignment, provenance, DND and the re-enquiry merge all
live behind that one function, and a source that inserted a Lead row itself
would bypass all of them without anyone noticing until a founder asked why a
lead was never assigned.

Authentication is by signature, not by user. There is no bearer token and so
no tenant when the request arrives — the source establishes it, and everything
after the lookup runs inside `tenant(source.org_id)` so the ORM's org filter
applies exactly as it does on an authenticated request.

Status codes are chosen for the *sender*, which is a machine that retries:
  401  the signature is wrong — a retry with the same key will also be wrong,
       but the sender's operator needs to see the failure, so it is loud.
  403  the source is disabled. Deliberately not 404: the founder turned it off
       and may turn it on again; the integration is not gone.
  400/422  the body could not be read or was missing a name or phone. Stored
       against the source so the founder can see what arrived, and refused so
       a half-populated lead is never created.
  200  created, revived, or merged as a repeat enquiry. A duplicate is a
       success (R2): answering 409 to a webhook teaches it to retry-storm.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.database import get_db
from app.db.tenancy import tenant
from app.models import LeadSource
from app.ratelimit import limiter
from app.services import automation_run
from app.services import lead_sources as sources_service
from app.services.leads_intel import (
    SYSTEM_ACTOR,
    LeadCreateStatus,
    LeadOrigin,
    create_lead_row,
    notify_re_enquiry,
)
from app.utils.push_notifications import send_push_to_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/ingest", tags=["ingest"])

# A lead form is a few hundred bytes; a portal's envelope, a few kilobytes. The
# cap exists because the body is stored verbatim as evidence on an endpoint no
# user authenticates to, and "keep the payload" must not mean "accept a
# megabyte per request, forever".
MAX_BODY_BYTES = 128 * 1024


@router.post("/{ingest_token}", status_code=status.HTTP_200_OK)
# Per source-IP, and generous: a portal pushing a day's backlog is normal,
# while an unauthenticated write path with no ceiling is not.
@limiter.limit("300/minute")
async def ingest_lead(
    request: Request,
    ingest_token: str,
    db: Session = Depends(get_db),
):
    """Accept one inbound lead.

    Async only to read the raw body — the signature covers the exact bytes
    sent, so re-serialising a parsed dict would verify something the sender
    never signed. The database work is handed to the threadpool, like every
    other handler here, rather than blocking the event loop.
    """
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Payload is larger than {MAX_BODY_BYTES // 1024}KB.",
        )
    signature = request.headers.get(sources_service.SIGNATURE_HEADER)
    timestamp = request.headers.get(sources_service.TIMESTAMP_HEADER)
    return await run_in_threadpool(_handle, db, ingest_token, raw, signature, timestamp)


def _handle(
    db: Session,
    ingest_token: str,
    raw: bytes,
    signature: Optional[str],
    timestamp: Optional[str],
) -> Dict[str, Any]:
    source = sources_service.source_for_token(db, ingest_token)
    if source is None:
        # No tenant, no source, nothing to record against — and nothing to
        # reveal either.
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Unknown ingest endpoint")

    with tenant(source.org_id):
        return _ingest_for_source(db, source, raw, signature, timestamp)


def _ingest_for_source(
    db: Session,
    source: LeadSource,
    raw: bytes,
    signature: Optional[str],
    timestamp: Optional[str],
) -> Dict[str, Any]:
    if not source.enabled:
        # Nothing is written: not the lead, not an error. A source someone
        # switched off is doing what it was told, and logging every delivery as
        # a failure would bury the errors that do need fixing.
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="This lead source is disabled")

    ok, reason = sources_service.verify_signature(source.secret_hash, raw, signature, timestamp)
    if not ok:
        # Recorded, because a sender signing with a stale secret looks
        # identical to "business is slow" from the founder's side — but NOT
        # counted as a sync, and the sender is told only that it was rejected.
        sources_service.record_error(db, source, f"Rejected: {reason}")
        logger.warning("ingest.signature_rejected source_id=%s org_id=%s reason=%s",
                       source.id, source.org_id, reason)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid signature")

    try:
        payload = json.loads(raw.decode("utf-8")) if raw.strip() else None
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        sources_service.record_error(db, source, f"Body is not valid JSON: {exc}", raw=raw)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Body is not valid JSON")

    if not isinstance(payload, (dict, list)) or not payload:
        sources_service.record_error(db, source, "Body is not a JSON object", raw=raw)
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            detail="Body must be a JSON object with the lead's fields")

    fields = sources_service.map_payload(payload, source.field_map)
    missing = [f for f in ("name", "phone") if not fields.get(f)]
    if missing:
        # Refused rather than filled in. Naming the phone number as the lead's
        # name would "work" and leave the founder with a board full of leads
        # called 9876543210; the honest failure is the one they can fix, at the
        # source, once.
        seen = ", ".join(sources_service.payload_field_names(payload)) or "(none)"
        sources_service.record_error(
            db, source,
            f"No value mapped for: {', '.join(missing)}. Fields seen in this payload: {seen}",
            raw=raw,
        )
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Payload has no value for: {', '.join(missing)}",
        )

    result = create_lead_row(
        db, source.org_id, SYSTEM_ACTOR,
        name=fields["name"],
        phone=fields["phone"],
        reason=fields.get("reason"),
        # The source's own label is the honest provenance; a `source` column in
        # the payload is the sender's word for it and is kept as the finer one.
        source=fields.get("source") or source.label or source.kind,
        origin=LeadOrigin.CAPTURED,
        source_id=source.id,
        payload=payload,
        ad_click_ids=sources_service.extract_ad_click_ids(payload),
    )

    if result.status is LeadCreateStatus.INVALID:
        sources_service.record_error(db, source, f"Rejected: {result.error}", raw=raw)
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=result.error)

    sources_service.record_sync(db, source)
    lead = result.lead

    if result.status is LeadCreateStatus.RE_ENQUIRY:
        notify_re_enquiry(db, lead, enquiry_count=result.enquiry_count, source=source.label)
    elif result.notify_user_id:
        send_push_to_user(
            db, result.notify_user_id,
            title="New lead assigned",
            body=f"{lead.name} has been assigned to you",
            data={"type": "lead_assigned", "lead_id": lead.id},
        )

    automation_run.fire(
        db, lead, "re_enquiry" if result.status is LeadCreateStatus.RE_ENQUIRY else "lead_created")

    logger.info("ingest.accepted source_id=%s org_id=%s status=%s lead_id=%s",
                source.id, source.org_id, result.status.value, lead.id)
    return {
        "status": result.status.value,
        "lead_id": lead.id,
        "contact_key": result.contact_key,
        "enquiry_count": result.enquiry_count,
        "assigned": bool(lead.assigned_to),
        "dnd": bool(lead.dnd),
    }
