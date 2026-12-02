"""Founder CRUD for configured inbound lead sources, plus field mapping and sync health.

Founder/admin only. A source is a credential: whoever holds its token and
secret can create leads in this organisation, so this is not a surface a
telecaller reaches.

The secret is shown exactly once — at create, and again at each rotation —
because only its digest is stored (see `app/services/lead_sources.py` for why,
and for what that does and does not protect). A founder who loses it rotates;
there is no path that can hand it back, deliberately.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.auth import require_role
from app.database import get_db
from app.models import LeadEnquiry, LeadSource, User
from app.schemas_ingest import LeadSourceCreate, LeadSourceUpdate
from app.db.tenancy import tenant
from app.services import google_sheets
from app.services import lead_sources as sources_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/lead-sources", tags=["lead_sources"])

_founder = require_role("founder", "admin")


def _sheet_config(kind: str, config):
    """Canonicalise a Google Sheets config at the edge, so a bad link is a 422
    the founder reads now rather than a `last_error` they find next week."""
    if kind != google_sheets.KIND:
        return config
    try:
        return google_sheets.normalise_config(config)
    except google_sheets.SheetsConfigError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


def _serialize(row: LeadSource, **kwargs) -> Dict[str, Any]:
    body = sources_service.serialize(row, **kwargs)
    if row.kind == google_sheets.KIND:
        # The one thing the founder must do: share the sheet with this address.
        body["service_account_email"] = google_sheets.service_account_email()
        body["sync_cursor"] = row.sync_cursor
    return body


def _get(db: Session, org_id: str, source_id: str) -> LeadSource:
    row = (
        db.query(LeadSource)
        .filter(LeadSource.id == source_id, LeadSource.org_id == org_id)
        .first()
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Lead source not found")
    return row


@router.get("", status_code=status.HTTP_200_OK)
def list_sources(
    current_user: User = Depends(_founder),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Every configured source with its sync health.

    `last_sync_at` and `last_error` are the whole point of the list: a source
    that quietly stopped delivering is the worst failure mode in this feature,
    because it looks exactly like a slow week.
    """
    rows = (
        db.query(LeadSource)
        .filter(LeadSource.org_id == current_user.org_id)
        .order_by(LeadSource.created_at.desc())
        .all()
    )
    # The address to share a sheet with, shown BEFORE any source exists so
    # the connect form can say it up front.
    return {"sources": [_serialize(r) for r in rows],
            "service_account_email": google_sheets.service_account_email()}


@router.post("", status_code=status.HTTP_201_CREATED)
def create_source(
    payload: LeadSourceCreate,
    current_user: User = Depends(_founder),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Create a source and mint its credentials. The plaintext secret is in
    this response and in no other, ever."""
    row, secret = sources_service.build_source(
        current_user.org_id,
        kind=payload.kind,
        label=payload.label,
        enabled=payload.enabled,
        config=_sheet_config(payload.kind, payload.config),
        field_map=payload.field_map,
    )
    db.add(row)
    db.commit()
    logger.info("lead_source.created id=%s org_id=%s kind=%s by_user=%s",
                row.id, row.org_id, row.kind, current_user.id)
    return _serialize(row, secret=secret)


@router.patch("/{source_id}", status_code=status.HTTP_200_OK)
def update_source(
    source_id: str,
    payload: LeadSourceUpdate,
    current_user: User = Depends(_founder),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Rename, re-map, enable or disable. Disabling is the reversible stop —
    it keeps the token, the mapping and the history, so turning a noisy source
    back on later is one toggle rather than a re-integration."""
    row = _get(db, current_user.org_id, source_id)
    # `exclude_unset`, not `exclude_none`: a PATCH that omits `config` must
    # leave it alone, while one that sends `null` means "clear it".
    changes = payload.model_dump(exclude_unset=True)
    if "config" in changes:
        changes["config"] = _sheet_config(row.kind, changes["config"])
        if row.kind == google_sheets.KIND and (row.config or {}).get("spreadsheet_id") != (
            changes["config"] or {}
        ).get("spreadsheet_id"):
            # A different sheet: the old row cursor means nothing there.
            row.sync_cursor = None
    for field, value in changes.items():
        setattr(row, field, value)
    db.commit()
    logger.info("lead_source.updated id=%s org_id=%s fields=%s by_user=%s",
                row.id, row.org_id, sorted(changes), current_user.id)
    return _serialize(row)


@router.post("/{source_id}/rotate-secret", status_code=status.HTTP_200_OK)
def rotate_secret(
    source_id: str,
    current_user: User = Depends(_founder),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Issue a new signing secret. Deliveries signed with the old one start
    failing immediately and are visible in `last_error` — there is no overlap
    window, because a webhook secret that two keys can sign is a secret that
    has not really been rotated."""
    row = _get(db, current_user.org_id, source_id)
    secret = sources_service.new_secret()
    row.secret_hash = sources_service.hash_secret(secret)
    db.commit()
    logger.info("lead_source.secret_rotated id=%s org_id=%s by_user=%s",
                row.id, row.org_id, current_user.id)
    return _serialize(row, secret=secret)


@router.delete("/{source_id}", status_code=status.HTTP_200_OK)
def delete_source(
    source_id: str,
    current_user: User = Depends(_founder),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Delete the configuration. The leads it captured, and the enquiries that
    record how they were obtained, are left exactly where they are — the
    enquiry keeps a snapshot of the source's name for that reason, so removing
    an integration can never erase the evidence of how a person's number was
    obtained."""
    row = _get(db, current_user.org_id, source_id)
    db.query(LeadEnquiry).filter(LeadEnquiry.source_id == row.id).update(
        {LeadEnquiry.source_id: None}, synchronize_session=False
    )
    db.delete(row)
    db.commit()
    logger.info("lead_source.deleted id=%s org_id=%s by_user=%s",
                source_id, current_user.org_id, current_user.id)
    return {"deleted": True, "id": source_id}


@router.post("/preview", status_code=status.HTTP_200_OK)
def preview_sheet(
    payload: Dict[str, Any],
    current_user: User = Depends(_founder),
) -> Dict[str, Any]:
    """Test a Google Sheet before connecting it: tabs, headers, sample rows
    and a suggested column mapping. Saves nothing.
    Body: {"config": {"spreadsheet_url": ..., "sheet_name"?: ..., "header_row"?: 1}}."""
    try:
        return google_sheets.preview(payload.get("config") or {})
    except google_sheets.SheetsConfigError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    except Exception:
        logger.exception("google_sheets.preview_failed org_id=%s", current_user.org_id)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail="Google didn't answer. Try again in a minute.")


@router.post("/{source_id}/sync", status_code=status.HTTP_200_OK)
def sync_now(
    source_id: str,
    current_user: User = Depends(_founder),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Read a Google Sheets source now instead of waiting for the next poll.

    Also the founder's "test connection" button: a sheet that was not shared
    with the service account comes back as `error` with what to fix.
    """
    row = _get(db, current_user.org_id, source_id)
    if row.kind != google_sheets.KIND:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            detail="Only Google Sheets sources can be synced on demand")
    if not row.enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="This lead source is disabled")
    with tenant(row.org_id):
        result = google_sheets.sync_source(db, row)
    return {**result.as_dict(), "source": _serialize(row)}
