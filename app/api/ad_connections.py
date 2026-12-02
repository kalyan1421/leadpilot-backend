"""R17 — ad-platform connections and the conversion upload log.

    GET  /api/ad-connections                       both platforms (never returns tokens) + recent uploads
    PUT  /api/ad-connections/{platform}            {enabled?, config?, secret?}  founder/admin
    POST /api/ad-connections/uploads/{id}/retry    re-queue a failed upload now
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.auth import require_permission, require_role
from app.database import get_db
from app.models import AdPlatformConnection, ConversionUpload, User
from app.services import conversions, secret_box

router = APIRouter(prefix="/api/ad-connections", tags=["ad_connections"])

_reader = require_permission("dashboard:read")
_writer = require_role("founder", "admin")

CONFIG_KEYS = {
    "meta": ("dataset_id",),
    "google": ("customer_id", "conversion_action_id", "login_customer_id"),
}
SECRET_KEYS = {
    "meta": ("access_token",),
    "google": ("developer_token", "client_id", "client_secret", "refresh_token"),
}


def _platform(platform: str) -> str:
    if platform not in conversions.PLATFORMS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Unknown platform")
    return platform


@router.get("")
def list_connections(user: User = Depends(_reader), db: Session = Depends(get_db)):
    conns = conversions.connections(db, user.org_id)
    return {
        "connections": [conversions.serialize_connection(conns.get(p), p) for p in conversions.PLATFORMS],
        "uploads": conversions.recent_uploads(db, user.org_id),
        "notes": [
            "Only leads that came from that platform, or carry its click id, are reported.",
            "Phone numbers are sent as SHA-256 hashes, never in clear.",
            "Moving a lead out of Closed Won does not retract a conversion already reported.",
        ],
    }


@router.put("/{platform}")
def save_connection(platform: str, body: Dict[str, Any], user: User = Depends(_writer), db: Session = Depends(get_db)):
    platform = _platform(platform)
    conn = (
        db.query(AdPlatformConnection)
        .filter(AdPlatformConnection.org_id == user.org_id, AdPlatformConnection.platform == platform)
        .first()
    )
    if conn is None:
        conn = AdPlatformConnection(id=str(uuid.uuid4()), org_id=user.org_id, platform=platform, enabled=False, config={})
        db.add(conn)

    if "config" in body:
        raw = body["config"] or {}
        if not isinstance(raw, dict):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="config must be an object")
        conn.config = {k: str(raw[k]).strip() for k in CONFIG_KEYS[platform] if raw.get(k) not in (None, "")}
    if body.get("secret"):
        raw = body["secret"]
        if not isinstance(raw, dict):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="secret must be an object")
        current = {}
        if conn.secret_encrypted:
            try:
                current = json.loads(secret_box.decrypt(conn.secret_encrypted))
            except secret_box.SecretBoxUnavailable:
                current = {}
        merged = {**current, **{k: str(raw[k]).strip() for k in SECRET_KEYS[platform] if raw.get(k)}}
        try:
            conn.secret_encrypted = secret_box.encrypt(json.dumps(merged))
        except secret_box.SecretBoxUnavailable as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Tokens can't be stored safely yet: {exc}. Ask your administrator to set it.",
            )
    if "enabled" in body:
        conn.enabled = bool(body["enabled"])
    conn.updated_by = user.id
    conn.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(conn)
    return conversions.serialize_connection(conn, platform)


@router.post("/uploads/{upload_id}/retry")
def retry_upload(upload_id: str, user: User = Depends(_writer), db: Session = Depends(get_db)):
    row = (
        db.query(ConversionUpload)
        .filter(ConversionUpload.id == upload_id, ConversionUpload.org_id == user.org_id)
        .first()
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Upload not found")
    if row.status not in (conversions.FAILED, conversions.SKIPPED):
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Only a failed or skipped upload can be retried")
    if row.status == conversions.SKIPPED and row.skip_reason not in ("disabled",):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"This upload was skipped ({row.skip_reason}); retrying wouldn't change that.",
        )
    row.status, row.skip_reason, row.attempt_count, row.last_error = conversions.PENDING, None, 0, None
    db.commit()
    return {"id": row.id, "status": row.status}
