"""R16 — ad spend entry, speed-to-lead and source ROI.

    GET    /api/ad-spend                 spend rows (newest period first) + known sources
    POST   /api/ad-spend                 add a row (founder/admin)
    PATCH  /api/ad-spend/{id}            edit a row; re-stamps who/when
    DELETE /api/ad-spend/{id}
    GET    /api/ad-spend/roi             per-source leads, closes, revenue, spend, CPL, CPC, ROAS
    GET    /api/ad-spend/speed-to-lead   median / p90 minutes to first call, by source and telecaller

Every row is audit-stamped (`entered_by`, `updated_at`): a cost-per-close is
only as trustworthy as the provenance of its denominator.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.auth import require_permission, require_role
from app.database import get_db
from app.models import CampaignSpend, User
from app.services import source_roi

router = APIRouter(prefix="/api/ad-spend", tags=["ad_spend"])

_reader = require_permission("dashboard:read")
_writer = require_role("founder", "admin")

MAX_AMOUNT = 10_000_000_000  # ₹1,000 crore: anything above is a typo


def _parse_date(raw: Any, field: str) -> date:
    try:
        return date.fromisoformat(str(raw)[:10])
    except (TypeError, ValueError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"{field} must be a date (YYYY-MM-DD)")


def _range(start: Optional[str], end: Optional[str]) -> tuple:
    today = datetime.now(timezone.utc).date()
    lo = _parse_date(start, "start") if start else today - timedelta(days=29)
    hi = _parse_date(end, "end") if end else today
    if hi < lo:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="end must be on or after start")
    if (hi - lo).days > 366:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Pick a range of a year or less")
    return lo, hi


def _serialize(row: CampaignSpend, names: Dict[str, str]) -> Dict[str, Any]:
    return {
        "id": row.id,
        "source": row.source,
        "campaign_label": row.campaign_label,
        "period_start": row.period_start.isoformat(),
        "period_end": row.period_end.isoformat(),
        "amount": row.amount,
        "currency": row.currency,
        "entered_by": names.get(row.entered_by),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _names(db: Session, org_id: str) -> Dict[str, str]:
    return dict(db.query(User.id, User.name).filter(User.org_id == org_id))


def _apply(row: CampaignSpend, body: Dict[str, Any], *, creating: bool) -> None:
    if creating or "source" in body:
        src = str(body.get("source") or "").strip()
        if not src:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="source is required")
        row.source = src[:50]
    if "campaign_label" in body:
        row.campaign_label = (str(body["campaign_label"] or "").strip() or None)
    if creating or "period_start" in body:
        row.period_start = _parse_date(body.get("period_start"), "period_start")
    if creating or "period_end" in body:
        row.period_end = _parse_date(body.get("period_end"), "period_end")
    if row.period_end < row.period_start:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="period_end must be on or after period_start")
    if creating or "amount" in body:
        try:
            amount = int(body.get("amount"))
        except (TypeError, ValueError):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="amount must be a whole number of rupees")
        if amount < 0 or amount > MAX_AMOUNT:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="amount is out of range")
        row.amount = amount


@router.get("")
def list_spend(user: User = Depends(_reader), db: Session = Depends(get_db)):
    rows = (
        db.query(CampaignSpend)
        .filter(CampaignSpend.org_id == user.org_id)
        .order_by(CampaignSpend.period_start.desc(), CampaignSpend.created_at.desc())
        .limit(500)
        .all()
    )
    names = _names(db, user.org_id)
    return {
        "spend": [_serialize(r, names) for r in rows],
        "known_sources": source_roi.known_sources(db, user.org_id),
    }


@router.post("", status_code=status.HTTP_201_CREATED)
def create_spend(body: Dict[str, Any], user: User = Depends(_writer), db: Session = Depends(get_db)):
    row = CampaignSpend(id=str(uuid.uuid4()), org_id=user.org_id, currency="INR", entered_by=user.id)
    _apply(row, body, creating=True)
    db.add(row)
    db.commit()
    db.refresh(row)
    return _serialize(row, _names(db, user.org_id))


def _get(db: Session, org_id: str, spend_id: str) -> CampaignSpend:
    row = db.query(CampaignSpend).filter(CampaignSpend.id == spend_id, CampaignSpend.org_id == org_id).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Spend entry not found")
    return row


@router.patch("/{spend_id}")
def update_spend(spend_id: str, body: Dict[str, Any], user: User = Depends(_writer), db: Session = Depends(get_db)):
    row = _get(db, user.org_id, spend_id)
    _apply(row, body, creating=False)
    row.entered_by = user.id  # the audit stamp follows the last editor
    row.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(row)
    return _serialize(row, _names(db, user.org_id))


@router.delete("/{spend_id}")
def delete_spend(spend_id: str, user: User = Depends(_writer), db: Session = Depends(get_db)):
    db.delete(_get(db, user.org_id, spend_id))
    db.commit()
    return {"deleted": spend_id}


@router.get("/roi")
def roi(start: Optional[str] = None, end: Optional[str] = None,
        user: User = Depends(_reader), db: Session = Depends(get_db)):
    lo, hi = _range(start, end)
    return {"start": lo.isoformat(), "end": hi.isoformat(), **source_roi.source_roi(db, user.org_id, lo, hi)}


@router.get("/speed-to-lead")
def speed(start: Optional[str] = None, end: Optional[str] = None,
          user: User = Depends(_reader), db: Session = Depends(get_db)):
    lo, hi = _range(start, end)
    result = source_roi.speed_to_lead(
        db, user.org_id,
        datetime.combine(lo, time.min, tzinfo=timezone.utc),
        datetime.combine(hi + timedelta(days=1), time.min, tzinfo=timezone.utc),
    )
    return {"start": lo.isoformat(), "end": hi.isoformat(), **result}
