"""R17 — report closed-won leads back to Meta and Google (PRD_P1 §R17, D7).

Flow (beat, every 5 minutes; see app/workers/tasks_ops.send_conversion_uploads):

1. `enqueue_new(db, org_id)` finds Closed Won leads with a deal value and
   creates ONE `conversion_uploads` row per eligible platform. The row's
   `payload_hash` is derived from (lead, platform) only, so reopening and
   re-closing a lead never creates a second report (unique constraint).
2. `process_due(db, org_id)` sends pending rows, and failed rows whose
   backoff has elapsed, through a platform adapter.

Matching (D7): a captured click id first (`matched_by='click_id'`), otherwise
SHA-256 of normalised phone/email (`matched_by='hashed_contact'`).

Privacy rules this module keeps:
* Phone and email leave the system only as SHA-256 of the normalised value.
  Request bodies never contain them in clear, and nothing here logs them.
* A lead is uploaded to a platform only if it came from that platform (by
  source name) or carries that platform's click id.
* DND leads, and leads with no recorded capture basis, are SKIPPED with the
  reason recorded. A platform switched off is skipped by the queue itself.
* A lead moved out of Closed Won is NOT retracted (neither platform supports
  it cleanly); the founder UI says so.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models import AdPlatformConnection, ConversionUpload, Lead, LeadEnquiry
from app.services import secret_box

logger = logging.getLogger(__name__)

PLATFORMS = ("meta", "google")
META_CLICK_KEYS = ("lead_id", "fbclid")
GOOGLE_CLICK_KEYS = ("gclid", "gbraid", "wbraid")
SOURCE_HINTS = {
    "meta": ("meta", "facebook", "instagram", "fb "),
    "google": ("google", "adwords", "youtube"),
}
# The oldest conversion each platform will accept.
MAX_AGE = {"meta": timedelta(days=7), "google": timedelta(days=90)}
MAX_ATTEMPTS = 6
META_GRAPH_VERSION = "v26.0"
# Google closed uploadClickConversions to new integrations on 15 June 2026.
GOOGLE_INGEST_URL = "https://datamanager.googleapis.com/v1/events:ingest"

PENDING, SENT, FAILED, SKIPPED = "pending", "sent", "failed", "skipped"


# ---------------------------------------------------------------------------
# Hashing
# ---------------------------------------------------------------------------

def normalise_phone_e164(phone: Optional[str], default_cc: str = "91") -> Optional[str]:
    digits = re.sub(r"\D", "", phone or "")
    if not digits:
        return None
    if len(digits) == 10:
        digits = default_cc + digits
    elif len(digits) == 11 and digits.startswith("0"):
        digits = default_cc + digits[1:]
    return digits if 11 <= len(digits) <= 15 else None


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def hashed_contact(lead: Lead) -> Dict[str, str]:
    out: Dict[str, str] = {}
    phone = normalise_phone_e164(lead.phone)
    if phone:
        out["phone"] = sha256(phone)
    email = (getattr(lead, "email", None) or "").strip().lower()
    if email and "@" in email:
        out["email"] = sha256(email)
    return out


# ---------------------------------------------------------------------------
# Eligibility
# ---------------------------------------------------------------------------

def _clicks(lead: Lead) -> Dict[str, str]:
    raw = lead.ad_click_ids or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    return {k: str(v) for k, v in raw.items() if v}


def platform_click(lead: Lead, platform: str) -> Optional[Tuple[str, str]]:
    clicks = _clicks(lead)
    for key in META_CLICK_KEYS if platform == "meta" else GOOGLE_CLICK_KEYS:
        if clicks.get(key):
            return key, clicks[key]
    return None


def from_platform(lead: Lead, platform: str) -> bool:
    src = f"{(lead.source or '').lower()} "
    return any(h in src for h in SOURCE_HINTS[platform])


def has_capture_basis(db: Session, lead: Lead) -> bool:
    """R24a: we can say where this person came from. An inbound enquiry row,
    or a staff member who added them, is a recorded basis."""
    if lead.created_by:
        return True
    return db.query(LeadEnquiry.id).filter(LeadEnquiry.lead_id == lead.id).first() is not None


def payload_hash(lead_id: str, platform: str) -> str:
    # Deliberately NOT including deal value or close time: one lead is one
    # conversion per platform, however many times it is reopened and closed.
    return sha256(f"{lead_id}:{platform}:closed_won")


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------

class UploadError(Exception):
    """A readable reason the platform refused or could not be reached."""


HttpPost = Callable[..., Any]


def _default_post(url: str, **kwargs):
    import requests

    return requests.post(url, timeout=20, **kwargs)


@dataclass
class MetaAdapter:
    """Meta Conversions API, CRM (system_generated) Purchase events."""

    dataset_id: str
    access_token: str
    post: HttpPost = _default_post

    def build(self, lead: Lead, click: Optional[Tuple[str, str]], hashed: Dict[str, str]) -> Dict[str, Any]:
        user_data: Dict[str, Any] = {}
        if click and click[0] == "lead_id":
            user_data["lead_id"] = int(click[1]) if click[1].isdigit() else click[1]
        if click and click[0] == "fbclid":
            created = int((lead.created_at or datetime.now(timezone.utc)).timestamp() * 1000)
            user_data["fbc"] = f"fb.1.{created}.{click[1]}"
        if "phone" in hashed:
            user_data["ph"] = [hashed["phone"]]
        if "email" in hashed:
            user_data["em"] = [hashed["email"]]
        closed = lead.closed_at or datetime.now(timezone.utc)
        return {
            "data": [{
                "event_name": "Purchase",
                "event_time": int(closed.timestamp()),
                "action_source": "system_generated",
                "event_id": f"lp-{lead.id}",
                "user_data": user_data,
                "custom_data": {"currency": "INR", "value": lead.deal_value or 0,
                                "lead_event_source": "LeadPilot", "event_source": "crm"},
            }],
        }

    def send(self, body: Dict[str, Any]) -> None:
        url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{self.dataset_id}/events"
        res = self.post(url, params={"access_token": self.access_token}, json=body)
        if getattr(res, "status_code", 500) >= 300:
            raise UploadError(_meta_error(res))


def _meta_error(res) -> str:
    try:
        err = res.json().get("error", {})
        return f"Meta: {err.get('message') or err}"[:400]
    except Exception:
        return f"Meta returned HTTP {getattr(res, 'status_code', '?')}"


def google_hashed_contact(lead: Lead) -> Dict[str, str]:
    """Google hashes the phone WITH its plus sign; Meta hashes digits only."""
    out = {k: v for k, v in hashed_contact(lead).items() if k != "phone"}
    phone = normalise_phone_e164(lead.phone)
    if phone:
        out["phone"] = sha256(f"+{phone}")
    return out


@dataclass
class GoogleAdapter:
    """Offline conversions through Google's Data Manager API. The stored
    refresh token must carry the `auth/datamanager` scope."""

    customer_id: str
    conversion_action_id: str
    client_id: str
    client_secret: str
    refresh_token: str
    login_customer_id: Optional[str] = None
    post: HttpPost = _default_post

    def build(self, lead: Lead, click: Optional[Tuple[str, str]], hashed: Dict[str, str]) -> Dict[str, Any]:
        account = lambda raw: {"accountType": "GOOGLE_ADS", "accountId": re.sub(r"\D", "", raw)}  # noqa: E731
        destination: Dict[str, Any] = {
            "operatingAccount": account(self.customer_id),
            "productDestinationId": self.conversion_action_id,
        }
        if self.login_customer_id:
            destination["loginAccount"] = account(self.login_customer_id)
        closed = lead.closed_at or datetime.now(timezone.utc)
        closed = closed if closed.tzinfo else closed.replace(tzinfo=timezone.utc)
        event: Dict[str, Any] = {
            "transactionId": f"lp-{lead.id}",
            "eventTimestamp": closed.isoformat(timespec="seconds"),
            "eventSource": "OTHER",
            "conversionValue": float(lead.deal_value or 0),
            "currency": "INR",
        }
        if click:
            event["adIdentifiers"] = {click[0]: click[1]}
        else:
            hashed = google_hashed_contact(lead)
            ids = []
            if "phone" in hashed:
                ids.append({"phoneNumber": hashed["phone"]})
            if "email" in hashed:
                ids.append({"emailAddress": hashed["email"]})
            event["userData"] = {"userIdentifiers": ids}
        return {"destinations": [destination], "events": [event], "encoding": "HEX"}

    def _access_token(self) -> str:
        res = self.post("https://oauth2.googleapis.com/token", data={
            "grant_type": "refresh_token", "client_id": self.client_id,
            "client_secret": self.client_secret, "refresh_token": self.refresh_token,
        })
        if getattr(res, "status_code", 500) >= 300:
            raise UploadError("Google: couldn't refresh the access token; reconnect Google Ads")
        return res.json()["access_token"]

    def send(self, body: Dict[str, Any]) -> None:
        res = self.post(GOOGLE_INGEST_URL, headers={"Authorization": f"Bearer {self._access_token()}"}, json=body)
        if getattr(res, "status_code", 500) >= 300:
            try:
                reason = (res.json().get("error") or {}).get("message")
            except Exception:
                reason = None
            raise UploadError(f"Google: {reason or f'returned HTTP {res.status_code}'}"[:400])


def adapter_for(conn: AdPlatformConnection, post: Optional[HttpPost] = None):
    cfg = conn.config or {}
    secret = json.loads(secret_box.decrypt(conn.secret_encrypted)) if conn.secret_encrypted else {}
    kw = {"post": post} if post else {}
    if conn.platform == "meta":
        if not cfg.get("dataset_id") or not secret.get("access_token"):
            raise UploadError("Meta isn't fully connected: add the dataset (pixel) id and access token")
        return MetaAdapter(dataset_id=str(cfg["dataset_id"]), access_token=secret["access_token"], **kw)
    needed = ("client_id", "client_secret", "refresh_token")
    if not cfg.get("customer_id") or not cfg.get("conversion_action_id") or any(not secret.get(k) for k in needed):
        raise UploadError("Google Ads isn't fully connected: add the customer id, conversion action and API credentials")
    return GoogleAdapter(
        customer_id=str(cfg["customer_id"]), conversion_action_id=str(cfg["conversion_action_id"]),
        login_customer_id=cfg.get("login_customer_id"),
        **{k: secret[k] for k in needed}, **kw,
    )


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------

def connections(db: Session, org_id: str) -> Dict[str, AdPlatformConnection]:
    return {c.platform: c for c in db.query(AdPlatformConnection).filter(AdPlatformConnection.org_id == org_id)}


def enqueue_new(db: Session, org_id: str, *, now: Optional[datetime] = None) -> int:
    """Create upload rows for closed-won leads that have none yet."""
    from app.services.dnd import is_dnd

    now = now or datetime.now(timezone.utc)
    conns = connections(db, org_id)
    if not conns:
        return 0
    oldest = now - max(MAX_AGE.values())
    leads = (
        db.query(Lead)
        .filter(
            Lead.org_id == org_id,
            Lead.pipeline_stage == "Closed Won",
            Lead.deal_value.isnot(None),
            Lead.closed_at.isnot(None),
            Lead.closed_at >= oldest,
        )
        .limit(500)
        .all()
    )
    existing = {
        (lid, p)
        for lid, p in db.query(ConversionUpload.lead_id, ConversionUpload.platform).filter(
            ConversionUpload.org_id == org_id, ConversionUpload.lead_id.in_([l.id for l in leads] or [""])
        )
    }
    created = 0
    for lead in leads:
        for platform, conn in conns.items():
            if (lead.id, platform) in existing:
                continue
            click = platform_click(lead, platform)
            if not click and not from_platform(lead, platform):
                continue  # not this platform's lead: never uploaded, never recorded
            row = ConversionUpload(
                id=str(uuid.uuid4()), org_id=org_id, lead_id=lead.id, platform=platform,
                status=PENDING, attempt_count=0, payload_hash=payload_hash(lead.id, platform),
                matched_by="click_id" if click else "hashed_contact",
            )
            closed = lead.closed_at if lead.closed_at.tzinfo else lead.closed_at.replace(tzinfo=timezone.utc)
            if not conn.enabled:
                row.status, row.skip_reason = SKIPPED, "disabled"
            elif lead.dnd or is_dnd(db, org_id, lead.phone):
                row.status, row.skip_reason = SKIPPED, "dnd"
            elif not has_capture_basis(db, lead):
                row.status, row.skip_reason = SKIPPED, "no_basis"
            elif closed < now - MAX_AGE[platform]:
                row.status, row.skip_reason = SKIPPED, "too_old"
            elif not click and not hashed_contact(lead):
                row.status, row.skip_reason = SKIPPED, "no_identifier"
            db.add(row)
            created += 1
    db.commit()
    return created


def _due(row: ConversionUpload, now: datetime) -> bool:
    if row.status == PENDING:
        return True
    if row.status != FAILED or row.attempt_count >= MAX_ATTEMPTS:
        return False
    last = row.updated_at or row.created_at
    last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
    return now >= last + timedelta(minutes=5 * (2 ** max(0, row.attempt_count - 1)))


def process_due(db: Session, org_id: str, *, now: Optional[datetime] = None,
                post: Optional[HttpPost] = None) -> Dict[str, int]:
    now = now or datetime.now(timezone.utc)
    conns = connections(db, org_id)
    rows = (
        db.query(ConversionUpload)
        .filter(ConversionUpload.org_id == org_id, ConversionUpload.status.in_((PENDING, FAILED)))
        .limit(200)
        .all()
    )
    result = {SENT: 0, FAILED: 0, SKIPPED: 0}
    for row in rows:
        if not _due(row, now):
            continue
        conn = conns.get(row.platform)
        if conn is None or not conn.enabled:
            # The off switch is honoured here, not only in the UI.
            row.status, row.skip_reason = SKIPPED, "disabled"
            result[SKIPPED] += 1
            continue
        lead = db.get(Lead, row.lead_id)
        row.attempt_count += 1
        row.updated_at = now
        try:
            adapter = adapter_for(conn, post)
            click = platform_click(lead, row.platform)
            adapter.send(adapter.build(lead, click, hashed_contact(lead)))
            row.status, row.uploaded_at, row.last_error = SENT, now, None
            result[SENT] += 1
            logger.info("conversion.sent lead_id=%s platform=%s matched_by=%s", lead.id, row.platform, row.matched_by)
        except (UploadError, secret_box.SecretBoxUnavailable) as exc:
            row.status, row.last_error = FAILED, str(exc)
            result[FAILED] += 1
            logger.warning("conversion.failed lead_id=%s platform=%s attempt=%s", row.lead_id, row.platform, row.attempt_count)
        except Exception:
            row.status, row.last_error = FAILED, "Unexpected error while uploading; will retry"
            result[FAILED] += 1
            logger.exception("conversion.error lead_id=%s platform=%s", row.lead_id, row.platform)
    db.commit()
    return result


def serialize_upload(row: ConversionUpload, lead: Optional[Lead]) -> Dict[str, Any]:
    return {
        "id": row.id,
        "lead_id": row.lead_id,
        "lead_name": lead.name if lead else None,
        "deal_value": lead.deal_value if lead else None,
        "platform": row.platform,
        "status": row.status,
        "matched_by": row.matched_by,
        "skip_reason": row.skip_reason,
        "attempt_count": row.attempt_count,
        "last_error": row.last_error,
        "uploaded_at": row.uploaded_at.isoformat() if row.uploaded_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def serialize_connection(conn: Optional[AdPlatformConnection], platform: str) -> Dict[str, Any]:
    return {
        "platform": platform,
        "enabled": bool(conn and conn.enabled),
        "config": (conn.config or {}) if conn else {},
        # Never the token itself: only whether one is stored.
        "has_secret": bool(conn and conn.secret_encrypted),
        "updated_at": conn.updated_at.isoformat() if conn and conn.updated_at else None,
    }


def recent_uploads(db: Session, org_id: str, limit: int = 100) -> List[Dict[str, Any]]:
    rows = (
        db.query(ConversionUpload, Lead)
        .join(Lead, Lead.id == ConversionUpload.lead_id)
        .filter(ConversionUpload.org_id == org_id)
        .order_by(ConversionUpload.created_at.desc())
        .limit(limit)
        .all()
    )
    return [serialize_upload(u, lead) for u, lead in rows]
