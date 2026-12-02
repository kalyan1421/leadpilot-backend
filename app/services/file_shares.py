"""R13 — tracked brochure sharing (docs/PRD_P1_DIFFERENTIATORS.md §R13).

A telecaller taps a file; we mint a token for THAT lead, log a `file_shares`
row and a `file_shared` touchpoint, and hand back a wa.me link carrying our
short link. The send is untracked (the human presses send in WhatsApp), but
the open is fully tracked, because the link is ours:

* first real open: stamp it, add a `file_opened` touchpoint, push the
  telecaller who shared it;
* later opens: count them, no push;
* link-preview crawlers (WhatsApp builds a preview the moment the link is
  pasted) are NOT opens, or every share would "open" before it was sent;
* revoked, expired or archived: a neutral page, never a 500, and never the
  raw file URL.
"""

from __future__ import annotations

import logging
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import FileShare, Lead, OrgFile, User
from app.services.touchpoints import KIND_FILE_OPENED, KIND_FILE_SHARED, record_touchpoint

logger = logging.getLogger(__name__)

SHARE_TTL = timedelta(days=90)
FILE_KINDS = ("brochure", "price_list", "location", "video", "other")
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
UPLOAD_TYPES = {
    "pdf": "application/pdf",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
}

# User agents that fetch a link to build a preview, not a person opening it.
_PREVIEW_AGENTS = re.compile(
    r"whatsapp|facebookexternalhit|facebot|telegrambot|slackbot|twitterbot|linkedinbot|"
    r"discordbot|skypeuripreview|googlebot|bingbot|embedly|preview|crawler|spider|bot\b",
    re.IGNORECASE,
)


def is_preview_agent(user_agent: Optional[str]) -> bool:
    return bool(user_agent) and bool(_PREVIEW_AGENTS.search(user_agent))


def new_token() -> str:
    # 16 bytes -> 22 url-safe chars: unguessable, short enough for a message.
    return secrets.token_urlsafe(16)


def file_json(f: OrgFile, stats: Optional[Dict[str, Dict[str, int]]] = None) -> Dict[str, Any]:
    s = (stats or {}).get(f.id, {})
    return {
        "id": f.id,
        "label": f.label,
        "kind": f.kind,
        # Founders see where a link points; uploaded files show as "Uploaded file".
        "source": "upload" if not f.url.startswith(("http://", "https://")) else "link",
        "url": f.url if f.url.startswith(("http://", "https://")) else None,
        "archived": f.archived_at is not None,
        "shares": s.get("shares", 0),
        "opened": s.get("opened", 0),
        "created_at": f.created_at.isoformat() if f.created_at else None,
    }


def file_stats(db: Session, org_id: str) -> Dict[str, Dict[str, int]]:
    out: Dict[str, Dict[str, int]] = {}
    for file_id, shares, opened in (
        db.query(
            FileShare.file_id,
            func.count(FileShare.id),
            func.count(FileShare.first_opened_at),
        )
        .filter(FileShare.org_id == org_id)
        .group_by(FileShare.file_id)
    ):
        out[file_id] = {"shares": shares, "opened": opened}
    return out


def share_json(share: FileShare, f: Optional[OrgFile] = None, names: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    return {
        "id": share.id,
        "file_id": share.file_id,
        "file_label": f.label if f else None,
        "shared_by": (names or {}).get(share.telecaller_id),
        "shared_at": share.shared_at.isoformat(),
        "opened": share.first_opened_at is not None,
        "first_opened_at": share.first_opened_at.isoformat() if share.first_opened_at else None,
        "last_opened_at": share.last_opened_at.isoformat() if share.last_opened_at else None,
        "open_count": share.open_count or 0,
        "revoked": share.revoked_at is not None,
    }


def create_share(db: Session, *, lead: Lead, f: OrgFile, user: User) -> FileShare:
    share = FileShare(
        id=str(uuid.uuid4()),
        org_id=lead.org_id,
        lead_id=lead.id,
        file_id=f.id,
        telecaller_id=user.id,
        token=new_token(),
        shared_at=datetime.now(timezone.utc),
        open_count=0,
    )
    db.add(share)
    record_touchpoint(
        db, org_id=lead.org_id, lead_id=lead.id, kind=KIND_FILE_SHARED, user_id=user.id,
        channel="whatsapp", summary=f"Shared {f.label}",
        extra={"file_id": f.id, "share_id": share.id},
    )
    return share


def shares_for_lead(db: Session, org_id: str, lead_id: str) -> List[Dict[str, Any]]:
    rows = (
        db.query(FileShare, OrgFile)
        .join(OrgFile, OrgFile.id == FileShare.file_id)
        .filter(FileShare.org_id == org_id, FileShare.lead_id == lead_id)
        .order_by(FileShare.shared_at.desc())
        .all()
    )
    ids = {s.telecaller_id for s, _ in rows if s.telecaller_id}
    names = dict(db.query(User.id, User.name).filter(User.id.in_(ids))) if ids else {}
    return [share_json(s, f, names) for s, f in rows]


class ShareUnavailable(Exception):
    """Unknown, revoked, expired or archived: the public page says so neutrally."""


def resolve_share(db: Session, token: str, *, now: Optional[datetime] = None) -> tuple:
    now = now or datetime.now(timezone.utc)
    share = db.query(FileShare).filter(FileShare.token == token).first() if token else None
    if share is None or share.revoked_at is not None:
        raise ShareUnavailable()
    shared_at = share.shared_at if share.shared_at.tzinfo else share.shared_at.replace(tzinfo=timezone.utc)
    if now - shared_at > SHARE_TTL:
        raise ShareUnavailable()
    f = db.get(OrgFile, share.file_id)
    if f is None or f.archived_at is not None:
        raise ShareUnavailable()
    return share, f


def record_open(db: Session, share: FileShare, f: OrgFile, *, user_agent: Optional[str],
                now: Optional[datetime] = None, push=None) -> bool:
    """Count an open. Returns True when this was the FIRST real open."""
    if is_preview_agent(user_agent):
        return False
    now = now or datetime.now(timezone.utc)
    first = share.first_opened_at is None
    share.open_count = (share.open_count or 0) + 1
    share.last_opened_at = now
    if first:
        share.first_opened_at = now
        lead = db.get(Lead, share.lead_id)
        record_touchpoint(
            db, org_id=share.org_id, lead_id=share.lead_id, kind=KIND_FILE_OPENED,
            user_id=share.telecaller_id, channel="link", summary=f"Opened {f.label}",
            extra={"file_id": f.id, "share_id": share.id}, occurred_at=now,
        )
    db.commit()
    if first and share.telecaller_id:
        if push is None:
            from app.utils.push_notifications import send_push_to_user as push
        try:
            name = lead.name if lead else "Your lead"
            push(
                db, share.telecaller_id,
                title=f"{name} opened {f.label}",
                body="Good time to call while it's fresh.",
                data={"type": "file_opened", "lead_id": share.lead_id, "share_id": share.id},
            )
        except Exception:
            logger.exception("file-open push failed share_id=%s", share.id)
    return first
