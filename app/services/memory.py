"""Per-contact memory bubble and pre-call brief.

Owns:
  * the bubble upsert (`build_and_store_memory`, `rebuild_memory_for_call`,
    `rebuild_and_persist_bubble`) — one place fills the MemoryBubble row from
    the builder's dict, whichever route or task asked for it;
  * `rebuild_memory_job` — body of the `rebuild_memory` Celery task; opens
    its own session and runs as the call's tenant;
  * the pre-call brief cache on the bubble: freshness (`precall_brief_is_fresh`),
    the per-contact in-flight lock + failure cooldown (`schedule_precall_brief`),
    `get_or_build_precall_brief` for request paths (never blocks on the LLM),
    and `precall_brief_job`, the task body.

Memory is built FROM history, so this module imports `leads_intel`; nothing
here is imported by it at module level.
"""

from __future__ import annotations

import logging
import uuid
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, Iterator, Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.db.tenancy import no_tenant, tenant
from app.models import AudioCall, MemoryBubble
from app.services.leads_intel import (
    TERMINAL,
    all_analyses_by_contact,
    assigned_contact_keys,
    contact_key_for,
    gather_contact_calls,
    lead_by_contact_key,
    org_context,
    pending_follow_up_note,
    scoping_active,
)
from app.utils.lead_intelligence import lead_card
from app.utils.memory_bubble import build_memory_bubble
from app.utils.precall_brief import generate_precall_brief
from app.workers import locks
from app.workers.dispatch import enqueue
from app.workers.tasks import build_precall_brief as build_precall_brief_task

logger = logging.getLogger(__name__)

# Per-contact brief locks (Redis SET NX when configured, in-process otherwise).
#   inflight  held while a generation runs; the TTL is only the dead-holder
#             safety net, far above a normal 60-90s run.
#   cooldown  set after a FAILED generation so a standing failure (credits
#             gone, provider down) is not re-fired on every screen open.
BRIEF_INFLIGHT_TTL_SECONDS = 900.0
BRIEF_FAILURE_COOLDOWN_SECONDS = 600.0


@contextmanager
def as_tenant(org_id: Optional[str]) -> Iterator[None]:
    """Run as `org_id`; an org-less legacy row runs with no tenant (which
    TENANCY_STRICT=1 refuses — such rows are backfilled, not served)."""
    if org_id:
        with tenant(org_id):
            yield
    else:
        with no_tenant():
            yield


# ---------------------------------------------------------------------------
# Bubble persistence
# ---------------------------------------------------------------------------

def serialize_bubble(record: MemoryBubble) -> Dict[str, Any]:
    return {
        "contact_key": record.contact_key,
        "total_calls": record.total_calls,
        "last_call_id": record.last_call_id,
        "last_call_at": record.last_call_at.isoformat() if record.last_call_at else None,
        "facts": record.facts or [],
        "cumulative_bant": record.cumulative_bant or {},
        "running_verdict": record.running_verdict,
        "sentiment_trend": record.sentiment_trend,
        "open_objections": record.open_objections or [],
        "pending_commitments": record.pending_commitments or [],
        "next_call_strategy": record.next_call_strategy,
        "headline": record.headline,
        "updated_at": record.updated_at.isoformat() if record.updated_at else None,
    }


def parse_bubble_last_call_at(bubble: Dict[str, Any]) -> Optional[datetime]:
    """The builder emits last_call_at as an ISO string; the column is a DateTime."""
    raw = bubble.get("last_call_at")
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            return None
    return None


def bubble_row(db: Session, org_id: Optional[str], contact_key: str) -> Optional[MemoryBubble]:
    return (
        db.query(MemoryBubble)
        .filter(MemoryBubble.contact_key == contact_key, MemoryBubble.org_id == org_id)
        .first()
    )


def _upsert_bubble(db: Session, contact_key: str, org_id: Optional[str],
                   bubble: Dict[str, Any], n_calls: int) -> MemoryBubble:
    record = bubble_row(db, org_id, contact_key)
    if not record:
        record = MemoryBubble(id=str(uuid.uuid4()), contact_key=contact_key, org_id=org_id)
        db.add(record)
    record.total_calls = bubble.get("total_calls", n_calls)
    record.last_call_id = bubble.get("last_call_id")
    record.last_call_at = parse_bubble_last_call_at(bubble)
    record.facts = bubble.get("facts")
    record.cumulative_bant = bubble.get("cumulative_bant")
    record.running_verdict = bubble.get("running_verdict")
    record.sentiment_trend = bubble.get("sentiment_trend")
    record.open_objections = bubble.get("open_objections")
    record.pending_commitments = bubble.get("pending_commitments")
    record.next_call_strategy = bubble.get("next_call_strategy")
    record.headline = bubble.get("headline")
    db.commit()
    return record


def build_and_store_memory(contact_key: str, db: Session, org_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Synchronous build + upsert (one LLM call). None when the contact has no
    analysed calls OR the build failed — `rebuild_memory_job` tells the two apart."""
    calls = gather_contact_calls(contact_key, db, org_id)
    if not calls:
        return None
    bubble = build_memory_bubble(contact_key, calls, org_id=org_id)
    if not bubble:
        return None
    _upsert_bubble(db, contact_key, org_id, bubble, len(calls))
    return bubble


def rebuild_memory_for_call(call_id: str, db: Session) -> Optional[Dict[str, Any]]:
    """Rebuild the bubble of whichever contact `call_id` belongs to (org from
    the call row — there is no request context here)."""
    call = db.query(AudioCall).filter(AudioCall.call_id == call_id).first()
    if call is None:
        return None
    return build_and_store_memory(contact_key_for(db, call), db, call.org_id)


def rebuild_and_persist_bubble(contact_key: str, org_id: Optional[str], db: Session) -> Dict[str, Any]:
    """Shared core of the two rebuild routes: 404 when there is nothing to
    build, 500 when the build failed, else the serialized record."""
    calls = gather_contact_calls(contact_key, db, org_id)
    if not calls:
        raise HTTPException(status_code=404, detail=f"No analysed calls found for contact {contact_key}")
    bubble = build_memory_bubble(contact_key, calls, org_id=org_id)
    if not bubble:
        raise HTTPException(status_code=500, detail="Memory bubble build failed — check server logs")
    return serialize_bubble(_upsert_bubble(db, contact_key, org_id, bubble, len(calls)))


def rebuild_memory_job(call_id: str, org_id: Optional[str]) -> bool:
    """Body of the `rebuild_memory` task. Owns its session, runs as the org.
    True when the bubble is up to date (built, or nothing to build)."""
    from app.database import SessionLocal

    with as_tenant(org_id):
        db = SessionLocal()
        try:
            call = db.query(AudioCall).filter(AudioCall.call_id == call_id).first()
            if call is None:
                logger.info("Upload %s: memory rebuild skipped — call not found", call_id)
                return True
            contact_key = contact_key_for(db, call)
            if not gather_contact_calls(contact_key, db, org_id):
                logger.info("Upload %s: memory rebuild skipped — no analysed calls for %s", call_id, contact_key)
                return True
            if build_and_store_memory(contact_key, db, org_id) is None:
                logger.warning("Upload %s: memory rebuild produced no bubble for %s", call_id, contact_key)
                return False
            return True
        except Exception as e:  # noqa: BLE001 — recorded on the job row by the task
            logger.warning("Upload %s: memory rebuild failed: %s", call_id, e, exc_info=True)
            db.rollback()
            return False
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Bubble reads (routes)
# ---------------------------------------------------------------------------

def _guard_contact(db: Session, current_user, contact_key: str) -> None:
    """Contact-addressed routes are not covered by the per-call guard: 404
    (never 403) when a scoped telecaller reaches someone else's contact."""
    if scoping_active(current_user) and contact_key not in assigned_contact_keys(db, current_user):
        raise HTTPException(status_code=404, detail=f"No memory bubble for contact {contact_key}")


def get_memory_bubble(db: Session, current_user, contact_key: str) -> Dict[str, Any]:
    _guard_contact(db, current_user, contact_key)
    record = bubble_row(db, current_user.org_id, contact_key)
    if not record:
        raise HTTPException(status_code=404, detail=f"No memory bubble for contact {contact_key}")
    return serialize_bubble(record)


def rebuild_memory_bubble(db: Session, current_user, contact_key: str) -> Dict[str, Any]:
    _guard_contact(db, current_user, contact_key)
    return rebuild_and_persist_bubble(contact_key, current_user.org_id, db)


def memory_bubble_for_call(db: Session, call: AudioCall, current_user) -> Dict[str, Any]:
    contact_key = contact_key_for(db, call)
    record = bubble_row(db, current_user.org_id, contact_key)
    if not record:
        raise HTTPException(status_code=404, detail=f"No memory bubble for contact {contact_key}")
    return serialize_bubble(record)


def rebuild_memory_bubble_for_call(db: Session, call: AudioCall, current_user) -> Dict[str, Any]:
    return rebuild_and_persist_bubble(contact_key_for(db, call), current_user.org_id, db)


# ---------------------------------------------------------------------------
# Pre-call brief
# ---------------------------------------------------------------------------

def brief_lock_key(kind: str, org_id: Optional[str], contact_key: str) -> str:
    return f"brief:{kind}:{org_id or '-'}:{contact_key}"


def cached_precall_brief(bubble: Optional[MemoryBubble]) -> Dict[str, Any]:
    """The brief currently stored on the bubble (may be None / stale)."""
    if not bubble:
        return {"brief": None, "generated_at": None}
    return {
        "brief": bubble.pre_call_brief,
        "generated_at": (
            bubble.pre_call_brief_generated_at.isoformat() if bubble.pre_call_brief_generated_at else None
        ),
    }


def precall_brief_is_fresh(bubble: Optional[MemoryBubble]) -> bool:
    """Stale = a call landed since the brief was built (compared by call
    count, not timestamp, so a commit cannot race its own updated_at)."""
    return bool(bubble and bubble.pre_call_brief and bubble.pre_call_brief_total_calls == bubble.total_calls)


def schedule_precall_brief(
    org_id: Optional[str], contact_key: str, display_name: str, intent_bucket: Optional[str],
    force: bool = False,
) -> bool:
    """Enqueue the brief task; True if this call started a job.

    Generation runs ~60-90s and the mobile client times out at 20s, so this
    must NEVER happen inline. The in-flight lock stops every Pre-Call screen
    open from starting its own paid duplicate; the cooldown stops a standing
    failure from being retried per open (`force` clears it).
    """
    lock = locks.get_lock()
    cooldown_key = brief_lock_key("cooldown", org_id, contact_key)
    if force:
        lock.release(cooldown_key)
    elif lock.is_held(cooldown_key):
        return False
    if not lock.acquire(brief_lock_key("inflight", org_id, contact_key), BRIEF_INFLIGHT_TTL_SECONDS):
        return False
    enqueue(build_precall_brief_task, org_id, contact_key, display_name, intent_bucket)
    return True


def get_or_build_precall_brief(
    db: Session, org_id: Optional[str], contact_key: str, bubble: Optional[MemoryBubble], lead_row,
    display_name: str, intent_bucket: Optional[str], force: bool = False,
) -> Dict[str, Any]:
    """{"brief", "generated_at", "status": ready|generating} for a request
    path, WITHOUT blocking on generation: a fresh brief is served from the
    bubble; otherwise a job is scheduled and the previous brief (or None)
    comes back as "generating" for the client to re-fetch."""
    if precall_brief_is_fresh(bubble):
        return {**cached_precall_brief(bubble), "status": "ready"}
    schedule_precall_brief(org_id, contact_key, display_name, intent_bucket, force=force)
    return {**cached_precall_brief(bubble), "status": "generating"}


def recent_activity_text(db: Session, org_id: Optional[str], lead_row) -> Optional[str]:
    """What happened with this lead between calls, for the brief: "Opened Hair
    brochure (24 Dec)". Shares are worded as shares, never as deliveries."""
    if not lead_row or not org_id:
        return None
    from app.services.touchpoints import HUMAN_KINDS, KIND_FILE_OPENED, KIND_FILE_SHARED, touchpoints_for_lead

    lines = []
    for row in touchpoints_for_lead(db, org_id=org_id, lead_id=lead_row.id, kinds=HUMAN_KINDS, limit=6):
        summary = (row.summary or "").strip()
        if not summary:
            continue
        if row.kind not in (KIND_FILE_OPENED, KIND_FILE_SHARED):
            summary = f"WhatsApp message prepared: {summary}" if row.kind == "whatsapp_shared" else f"Note: {summary}"
        lines.append(f"{summary} ({row.occurred_at.strftime('%d %b')})")
    return "; ".join(lines) or None


def build_precall_brief(
    db: Session, org_id: Optional[str], contact_key: str, bubble: Optional[MemoryBubble], lead_row,
    display_name: str, intent_bucket: Optional[str],
) -> Dict[str, Any]:
    """Generate the brief and cache it on the bubble. SLOW (one reasoning
    call) — task bodies only. Bootstraps a total_calls=0 bubble for a lead
    with no calls yet so a first-call brief has somewhere to live."""
    current_total = bubble.total_calls if bubble else 0
    brief = generate_precall_brief(
        lead_name=display_name,
        intent_bucket=intent_bucket,
        org_context=org_context(db, org_id),
        memory=serialize_bubble(bubble) if bubble else None,
        follow_up_note=pending_follow_up_note(db, org_id, lead_row),
        recent_activity=recent_activity_text(db, org_id, lead_row),
        org_id=org_id,
    )
    if not brief:
        return {**cached_precall_brief(bubble), "status": "failed"}
    if not bubble:
        bubble = MemoryBubble(id=str(uuid.uuid4()), contact_key=contact_key, org_id=org_id, total_calls=0)
        db.add(bubble)
    now = datetime.utcnow()
    bubble.pre_call_brief = brief
    bubble.pre_call_brief_generated_at = now
    bubble.pre_call_brief_total_calls = current_total
    db.commit()
    return {"brief": brief, "generated_at": now.isoformat(), "status": "ready"}


def precall_brief_job(org_id: Optional[str], contact_key: str, display_name: str,
                      intent_bucket: Optional[str]) -> bool:
    """Body of the `build_precall_brief` task; True on success. Owns its
    session, runs as the org, and releases the in-flight lock taken by
    `schedule_precall_brief` — setting the failure cooldown instead when no
    brief was produced."""
    from app.database import SessionLocal

    failed = False
    with as_tenant(org_id):
        db = SessionLocal()
        try:
            bubble = bubble_row(db, org_id, contact_key)
            if precall_brief_is_fresh(bubble):
                return True  # another worker already produced it
            lead_row = lead_by_contact_key(db, org_id, contact_key)
            result = build_precall_brief(db, org_id, contact_key, bubble, lead_row, display_name, intent_bucket)
            failed = result.get("status") != "ready"
        except Exception as e:  # noqa: BLE001 — recorded on the job row by the task
            logger.error("Pre-call brief job failed for %s: %s", contact_key, e, exc_info=True)
            db.rollback()
            failed = True
        finally:
            db.close()
            lock = locks.get_lock()
            lock.release(brief_lock_key("inflight", org_id, contact_key))
            cooldown_key = brief_lock_key("cooldown", org_id, contact_key)
            if failed:
                lock.acquire(cooldown_key, BRIEF_FAILURE_COOLDOWN_SECONDS)
            else:
                lock.release(cooldown_key)
    return not failed


def rebuild_precall_brief(db: Session, current_user, contact_key: str) -> Dict[str, Any]:
    """POST /api/leads/{contact_key}/pre-call-brief/rebuild: invalidate the
    cached snapshot and schedule a forced regeneration; the previous brief
    stays in hand while it runs. Scoped like lead detail."""
    org_id = current_user.org_id
    scoped = scoping_active(current_user)
    lead_row = lead_by_contact_key(db, org_id, contact_key)
    if scoped and lead_row and lead_row.assigned_to != current_user.id:
        raise HTTPException(status_code=404, detail=f"No lead or calls for contact {contact_key}")
    bubble = bubble_row(db, org_id, contact_key)
    if not lead_row and not bubble:
        raise HTTPException(status_code=404, detail=f"No lead or calls for contact {contact_key}")

    history_analyses = all_analyses_by_contact(
        db, org_id, include_statuses=TERMINAL, telecaller_id=current_user.id if scoped else None,
    ).get(contact_key, [])
    display_name = (lead_row.name if lead_row else None) or contact_key.replace("_", " ").title()
    intent_bucket = lead_card(contact_key, history_analyses, name=display_name).get("intent_bucket")

    if bubble:
        bubble.pre_call_brief_total_calls = None
        db.commit()
    brief_result = get_or_build_precall_brief(
        db, org_id, contact_key, bubble, lead_row, display_name, intent_bucket, force=True,
    )
    return {
        "contact_key": contact_key,
        "pre_call_brief": brief_result["brief"],
        "pre_call_brief_generated_at": brief_result["generated_at"],
        "pre_call_brief_status": brief_result["status"],
    }
