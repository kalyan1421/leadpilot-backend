"""R13 — tracked brochure sharing.

Founder:
    GET   /api/files                      the library (+ shares / opened counts)
    POST  /api/files                      add a link   {label, kind, url}
    POST  /api/files/upload               upload a PDF or image (multipart: label, kind, file)
    PATCH /api/files/{id}                 {label?, kind?, archived?}

Telecaller (and founder):
    POST  /api/leads/{lead_id}/file-shares     {file_id, message?} -> unique link + wa.me URL
    GET   /api/leads/{lead_id}/file-shares     what was shared with this lead and whether it was opened

Public (the prospect):
    GET   /f/{token}                      counts the open, then serves or redirects to the file
"""

from __future__ import annotations

import html
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.api.auth import get_current_user, require_role
from app.api.whatsapp_templates import _lead_or_404
from app.services.dnd import refuse_if_dnd
from app.config import settings
from app.database import get_db
from app.models import OrgFile, User
from app.services import file_shares as fs
from app.services.whatsapp_share import whatsapp_deep_link
from app.storage import get_storage, resolve

router = APIRouter(prefix="/api", tags=["files"])
public_router = APIRouter(tags=["files-public"])

_founder = require_role("founder", "admin")


def _file_or_404(db: Session, org_id: str, file_id: str) -> OrgFile:
    f = db.query(OrgFile).filter(OrgFile.id == file_id, OrgFile.org_id == org_id).first()
    if f is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="File not found")
    return f


def _clean_label(raw: Any) -> str:
    label = str(raw or "").strip()
    if not label:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="label is required")
    return label[:160]


def _clean_kind(raw: Any) -> str:
    kind = str(raw or "other").strip()
    if kind not in fs.FILE_KINDS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"kind must be one of {', '.join(fs.FILE_KINDS)}")
    return kind


@router.get("/files")
def list_files(include_archived: bool = False, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Telecallers only ever see the active set; founders may ask for archived."""
    q = db.query(OrgFile).filter(OrgFile.org_id == user.org_id)
    if not include_archived or user.role == "telecaller":
        q = q.filter(OrgFile.archived_at.is_(None))
    rows = q.order_by(OrgFile.created_at.desc()).all()
    stats = fs.file_stats(db, user.org_id) if user.role != "telecaller" else None
    return {"files": [fs.file_json(f, stats) for f in rows], "kinds": list(fs.FILE_KINDS)}


@router.post("/files", status_code=status.HTTP_201_CREATED)
def add_link(body: Dict[str, Any], user: User = Depends(_founder), db: Session = Depends(get_db)):
    url = str(body.get("url") or "").strip()
    if not url.startswith("https://"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="url must start with https://")
    f = OrgFile(id=str(uuid.uuid4()), org_id=user.org_id, label=_clean_label(body.get("label")),
                kind=_clean_kind(body.get("kind")), url=url[:2000], created_by=user.id)
    db.add(f)
    db.commit()
    db.refresh(f)
    return fs.file_json(f)


@router.post("/files/upload", status_code=status.HTTP_201_CREATED)
async def upload_file(
    label: str = Form(...),
    kind: str = Form("brochure"),
    file: UploadFile = File(...),
    user: User = Depends(_founder),
    db: Session = Depends(get_db),
):
    ext = (file.filename or "").rsplit(".", 1)[-1].lower() if "." in (file.filename or "") else ""
    if ext not in fs.UPLOAD_TYPES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Upload a PDF, JPG, PNG or WEBP file")
    data = await file.read(fs.MAX_UPLOAD_BYTES + 1)
    if len(data) > fs.MAX_UPLOAD_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Files must be 15 MB or smaller")
    if not data:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="That file is empty")
    file_id = str(uuid.uuid4())
    # Stored through the same Storage protocol as recordings, under its own key.
    stored = get_storage().put(f"orgfile-{file_id}", data, ext=ext, content_type=fs.UPLOAD_TYPES[ext])
    f = OrgFile(id=file_id, org_id=user.org_id, label=_clean_label(label), kind=_clean_kind(kind),
                url=stored, created_by=user.id)
    db.add(f)
    db.commit()
    db.refresh(f)
    return fs.file_json(f)


@router.patch("/files/{file_id}")
def update_file(file_id: str, body: Dict[str, Any], user: User = Depends(_founder), db: Session = Depends(get_db)):
    f = _file_or_404(db, user.org_id, file_id)
    if "label" in body:
        f.label = _clean_label(body["label"])
    if "kind" in body:
        f.kind = _clean_kind(body["kind"])
    if "archived" in body:
        # Archiving also turns off every link already sent for this file.
        f.archived_at = datetime.now(timezone.utc) if body["archived"] else None
    db.commit()
    db.refresh(f)
    return fs.file_json(f, fs.file_stats(db, user.org_id))


def _public_base(request: Request) -> str:
    return (settings.public_base_url or str(request.base_url)).rstrip("/")


@router.post("/leads/{lead_id}/file-shares", status_code=status.HTTP_201_CREATED)
def share_file(lead_id: str, body: Dict[str, Any], request: Request,
               user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    lead = _lead_or_404(db, user, lead_id)
    refuse_if_dnd(db, lead)
    f = _file_or_404(db, user.org_id, str(body.get("file_id") or ""))
    if f.archived_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="That file has been archived")
    share = fs.create_share(db, lead=lead, f=f, user=user)
    link = f"{_public_base(request)}/f/{share.token}"
    first = (lead.name or "").split(" ")[0] or "there"
    message = str(body.get("message") or "").strip() or f"Hi {first}, here is our {f.label}: {link}"
    if link not in message:
        message = f"{message}\n{link}"
    wa = whatsapp_deep_link(lead.phone, message)
    db.commit()
    return {"share": fs.share_json(share, f), "link": link, "message": message, "whatsapp_url": wa}


@router.get("/leads/{lead_id}/file-shares")
def list_lead_shares(lead_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    lead = _lead_or_404(db, user, lead_id)
    return {"shares": fs.shares_for_lead(db, user.org_id, lead.id)}


_NEUTRAL = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Link unavailable</title><style>body{{font:16px/1.5 system-ui,sans-serif;color:#1a1815;background:#faf8f5;
display:grid;place-items:center;min-height:100vh;margin:0;padding:24px}}main{{max-width:28rem;text-align:center}}</style></head>
<body><main><h1 style="font-size:20px">{title}</h1><p>{body}</p></main></body></html>"""


def _neutral(title: str, body: str, code: int) -> HTMLResponse:
    return HTMLResponse(_NEUTRAL.format(title=html.escape(title), body=html.escape(body)), status_code=code)


@public_router.get("/f/{token}", include_in_schema=False)
def open_shared_file(token: str, request: Request, db: Session = Depends(get_db)):
    try:
        share, f = fs.resolve_share(db, token)
    except fs.ShareUnavailable:
        return _neutral("This link isn't available", "It may have expired. Please ask the person who sent it for a new one.", 410)
    try:
        fs.record_open(db, share, f, user_agent=request.headers.get("user-agent"))
    except Exception:
        # Counting must never stop the prospect from seeing the file.
        db.rollback()
    if f.url.startswith(("http://", "https://")):
        return RedirectResponse(f.url, status_code=302)
    try:
        stored = resolve(f.url)
        signed: Optional[str] = stored.signed_url(600) if stored.storage.is_remote else None
        if signed:
            return RedirectResponse(signed, status_code=302)
        ext = stored.ext
        return StreamingResponse(stored.open(), media_type=fs.UPLOAD_TYPES.get(ext, "application/octet-stream"),
                                 headers={"Content-Disposition": f'inline; filename="{f.label[:60]}.{ext}"'})
    except Exception:
        return _neutral("This file isn't available right now", "Please try again in a little while.", 503)
