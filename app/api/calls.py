"""API endpoints for managing audio calls."""

import logging
import os
import re
import tempfile
import asyncio
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import datetime, timedelta
from functools import lru_cache
from dataclasses import dataclass
from enum import Enum
from typing import List, Dict, Any, Optional
from urllib.parse import urlparse
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status, UploadFile, File, Form, BackgroundTasks
from sqlalchemy.orm import Session

from app.database import INCLUDE_ARCHIVED_LEADS, get_db
from app.ratelimit import limiter
from app.models import AudioCall
from app.schemas import AudioCallResponse, AudioCallUpdate, LeadAnalysisUpdate
from app.utils.s3 import s3_manager
from app.utils.push_notifications import send_push_to_user
from app.utils.lead_ids import lead_display_id
from app.config import settings
from app.api.auth import get_current_user as _get_current_user
from app.workers import locks as _locks
from app.workers.dispatch import EAGER_CONCURRENCY, enqueue, is_eager
from app.workers.tasks import (
    BRIEF_JOB_PREFIX,
    MEMORY_JOB_PREFIX,
    brief_job_key,
    build_precall_brief,
    process_recording,
    rebuild_memory,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/calls", tags=["calls"])

# Extensions the OEM dialer folder-scan (call_recording_service.dart) can hand
# us, plus the common container/codec aliases. Anything else is rejected at
# upload time rather than failing silently deep inside transcription.
_ALLOWED_UPLOAD_EXTENSIONS = {
    "mp3", "mpeg", "m4a", "wav", "aac", "ogg", "flac", "amr", "3gp", "mp4",
}

# How an uploaded recording reached us. Anything else the client sends is
# stored as NULL rather than rejected: this is a reporting/analytics label, so
# a client sending an unknown value should still get its call transcribed.
_CAPTURE_SOURCES = {
    "app_call",
    "auto_detected_realtime",
    "auto_detected_backfill",
    "manual_upload",
}

# A real call recording is minutes of compressed audio — a few MB at most.
# 200MB comfortably covers a very long/high-bitrate call with headroom, while
# still bounding how much memory (and later, LLM/storage cost) a single
# upload can force the server to commit; there was previously no cap at all.
_MAX_UPLOAD_BYTES = 200 * 1024 * 1024

# get_audio_file_path (Supabase mode) has no timeout of its own on its
# list+download SDK calls. 60s is generous for even a large recording on a
# slow connection while still turning a hung Storage response into a
# retryable failure instead of an indefinitely blocked pipeline thread.
_SUPABASE_RESOLVE_TIMEOUT_SECONDS = 60

# Crash-recovery used to run stuck jobs on an in-process ThreadPoolExecutor
# capped at 3, so a deploy that caught a batch of uploads mid-flight could not
# fan out dozens of transcribe+analyse pipelines at cold start. Since Phase 1
# recovery only ENQUEUES (see recover_stuck_jobs); how many run at once is the
# worker's concurrency: `celery worker --concurrency=N` with a broker, or the
# bounded eager pool in app.workers.dispatch without one. The name is kept
# because it is still "how many recovered pipelines may run at once" in the
# mode where this process runs them itself.
_RECOVERY_MAX_CONCURRENT = EAGER_CONCURRENCY

# Broker mode only: a job row still queued/running at web-process startup may
# be executing on a perfectly healthy worker right now (the web tier restarted,
# the worker did not) — re-enqueueing it would run the paid pipeline twice.
# Only rows untouched for longer than the task hard time limit (30 min, see
# app.workers.celery_app) can no longer be executing anywhere; those are
# recovered. Eager mode has no separate worker, so everything stuck is dead
# and is recovered immediately, as before.
_RECOVERY_STALE_AFTER_SECONDS = 2 * 1800


# Magic-byte signatures for the formats we can reliably sniff. Extensions not
# listed here (aac, amr, 3gp — no reliable universal signature) are accepted
# on extension alone, same as before this check existed. This only catches
# the "renamed .txt/.jpg to .mp3" case for formats we CAN verify — it is not
# a full audio validator (a corrupt-but-correctly-headered file still passes,
# and is caught later by Sarvam's own job-failure/empty-output paths).
def _looks_like_audio(file_bytes: bytes, ext: str) -> bool:
    head = file_bytes[:16]
    if ext in ("mp3", "mpeg"):
        return head[:3] == b"ID3" or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)
    if ext == "wav":
        return head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    if ext in ("m4a", "mp4", "3gp"):
        return head[4:8] == b"ftyp"
    if ext == "ogg":
        return head[:4] == b"OggS"
    if ext == "flac":
        return head[:4] == b"fLaC"
    return True  # can't reliably sniff this format — extension check already ran


async def _read_upload_capped(file: UploadFile, max_bytes: int = _MAX_UPLOAD_BYTES) -> bytes:
    """Reads an UploadFile in chunks, aborting with a 413 as soon as the cap
    is exceeded — rather than `await file.read()`'s unbounded single
    allocation, which reads the entire body into memory regardless of size
    before there's any chance to reject it."""
    chunks = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"Recording exceeds the {max_bytes // (1024 * 1024)}MB upload limit.",
            )
        chunks.append(chunk)
    return b"".join(chunks)

# Aggregate / cross-call intelligence lives on its own prefixes so it never
# collides with the dynamic /api/calls/{call_id} route.
intel_router = APIRouter(prefix="/api", tags=["intelligence"])


def _org_context(db: Session, org_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Builds the Organisation Knowledge Base dict the analyzer grounds scoring/
    relevance-filtering in. Returns None for calls with no org_id yet (Flutter
    doesn't send a bearer token yet, so most calls today still land unscoped)."""
    if not org_id:
        return None
    from app.models import Organization

    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        return None
    return {
        "name": org.name,
        "industry": org.industry,
        "services": org.services,
        "target_audience": org.target_audience,
        "brand_voice": org.brand_voice,
        "usps": org.usps,
        # Previously collected/stored but never forwarded to the analyzer —
        # threaded through so pricing/competitor/language grounding actually
        # reaches scoring and follow-up suggestions.
        "website_url": org.website_url,
        "pricing_min": org.pricing_min,
        "pricing_max": org.pricing_max,
        "competitors": org.competitors,
        "languages": org.languages,
    }


def _pending_follow_up_note(db: Session, org_id: Optional[str], lead_row) -> Optional[str]:
    """Earliest not-yet-completed follow-up note for this lead, if any — folded
    into the pre-call brief so a promised callback reason isn't lost between
    scheduling it and the next call."""
    if not lead_row or not org_id:
        return None
    from app.models import FollowUp

    row = (
        db.query(FollowUp)
        .filter(
            FollowUp.org_id == org_id,
            FollowUp.lead_id == lead_row.id,
            FollowUp.completed_at.is_(None),
        )
        .order_by(FollowUp.due_at.asc())
        .first()
    )
    return row.note if row and row.note else None


# Per-contact brief locks (app.workers.locks: Redis SET NX when configured,
# in-process otherwise). The Pre-Call screen re-fetches lead detail on every
# open/pull-to-refresh, and a generation takes ~60-90s — without the in-flight
# guard each of those fetches would start its own duplicate (paid) LLM job for
# the same contact. Before Phase 1 this was a module-global set: correct for
# one process, and silently a duplicate-job generator for two.
#   inflight  held while a generation runs. The TTL is only the dead-holder
#             safety net (a worker killed mid-job never releases) — far above
#             a normal run so it never expires under a live one.
#   cooldown  set after a FAILED generation. A brief that fails usually fails
#             for a standing reason (LLM credits gone, provider outage) and
#             the screen is opened repeatedly — without a cooldown every open
#             starts another doomed 60-90s job. The TTL is the cooldown.
_BRIEF_INFLIGHT_TTL_SECONDS = 900.0
_BRIEF_FAILURE_COOLDOWN_SECONDS = 600.0


def _brief_lock_key(kind: str, org_id: Optional[str], contact_key: str) -> str:
    return f"brief:{kind}:{org_id or '-'}:{contact_key}"


def _cached_precall_brief(bubble_row) -> Dict[str, Any]:
    """The brief currently stored on the bubble (may be None / stale)."""
    if not bubble_row:
        return {"brief": None, "generated_at": None}
    return {
        "brief": bubble_row.pre_call_brief,
        "generated_at": (
            bubble_row.pre_call_brief_generated_at.isoformat()
            if bubble_row.pre_call_brief_generated_at else None
        ),
    }


def _precall_brief_is_fresh(bubble_row) -> bool:
    """Stale = a call has landed for this contact since the brief was last
    generated (pre_call_brief_total_calls != total_calls) — compared by count
    rather than timestamp so the same commit that writes the brief can't race
    itself via updated_at's onupdate."""
    return bool(
        bubble_row
        and bubble_row.pre_call_brief
        and bubble_row.pre_call_brief_total_calls == bubble_row.total_calls
    )


def _schedule_precall_brief(
    org_id: Optional[str],
    contact_key: str,
    display_name: str,
    intent_bucket: Optional[str],
    force: bool = False,
) -> bool:
    """Enqueue the brief task (app.workers.tasks.build_precall_brief); True if
    this call started a job.

    Generation is a single reasoning call that runs ~60-90s. The mobile client
    times requests out at 20s, so this must NEVER happen inline in lead detail
    — the screen would fail to load instead of just missing its script. With a
    broker the task runs on a worker; without one, on a detached thread (see
    app.workers.dispatch).
    """
    lock = _locks.get_lock()
    cooldown_key = _brief_lock_key("cooldown", org_id, contact_key)
    if force:
        # Explicit user-triggered rebuild — clear any failure cooldown.
        lock.release(cooldown_key)
    elif lock.is_held(cooldown_key):
        return False
    if not lock.acquire(_brief_lock_key("inflight", org_id, contact_key), _BRIEF_INFLIGHT_TTL_SECONDS):
        return False  # a generation for this contact is already running
    enqueue(build_precall_brief, org_id, contact_key, display_name, intent_bucket)
    return True


def _precall_brief_job(
    org_id: Optional[str],
    contact_key: str,
    display_name: str,
    intent_bucket: Optional[str],
) -> bool:
    """Body of the build_precall_brief task; True on success.

    Owns its DB session, and releases the in-flight lock taken by
    `_schedule_precall_brief` — setting the failure cooldown instead when the
    generation did not produce a brief.
    """
    from app.database import SessionLocal
    from app.models import Lead, MemoryBubble

    db = SessionLocal()
    failed = False
    try:
        bubble_row = (
            db.query(MemoryBubble)
            .filter(MemoryBubble.contact_key == contact_key, MemoryBubble.org_id == org_id)
            .first()
        )
        if _precall_brief_is_fresh(bubble_row):
            return True  # another worker already produced it
        lead_row = (
            db.query(Lead)
            .filter(Lead.contact_key == contact_key, Lead.org_id == org_id)
            .first()
        )
        result = _build_precall_brief(db, org_id, contact_key, bubble_row, lead_row,
                                      display_name, intent_bucket)
        failed = result.get("status") != "ready"
    except Exception as e:  # recorded on the job row by the task; must not escape as a retry storm
        logger.error(f"Pre-call brief job failed for {contact_key}: {e}", exc_info=True)
        db.rollback()
        failed = True
    finally:
        db.close()
        lock = _locks.get_lock()
        lock.release(_brief_lock_key("inflight", org_id, contact_key))
        cooldown_key = _brief_lock_key("cooldown", org_id, contact_key)
        if failed:
            lock.acquire(cooldown_key, _BRIEF_FAILURE_COOLDOWN_SECONDS)
        else:
            lock.release(cooldown_key)
    return not failed


def _get_or_build_precall_brief(
    db: Session,
    org_id: Optional[str],
    contact_key: str,
    bubble_row,
    lead_row,
    display_name: str,
    intent_bucket: Optional[str],
    force: bool = False,
) -> Dict[str, Any]:
    """
    Returns {"brief": ..., "generated_at": iso-str-or-None, "status": ...} for a
    request path, WITHOUT blocking on generation.

    On a cache hit (see _precall_brief_is_fresh) the stored brief is returned as
    "ready". Otherwise generation is handed to a background thread and the
    previous brief (or None, on a first open) comes back as "generating" — the
    client re-fetches and gets the fresh one. The mobile app already renders a
    memory-derived fallback script when the brief is missing.
    """
    if _precall_brief_is_fresh(bubble_row):
        return {**_cached_precall_brief(bubble_row), "status": "ready"}

    _schedule_precall_brief(org_id, contact_key, display_name, intent_bucket, force=force)
    return {**_cached_precall_brief(bubble_row), "status": "generating"}


def _build_precall_brief(
    db: Session,
    org_id: Optional[str],
    contact_key: str,
    bubble_row,
    lead_row,
    display_name: str,
    intent_bucket: Optional[str],
) -> Dict[str, Any]:
    """
    Generate the brief and persist it on the contact's memory bubble. SLOW
    (one reasoning-model call) — background callers only.

    Bootstraps a total_calls=0 MemoryBubble row when the lead has no bubble
    yet (brand-new lead, no calls) so a first-call brief still has somewhere
    to live and gets cached rather than regenerated on every screen open.
    The (possibly new) bubble_row is NOT propagated back to the caller —
    callers that need it should re-query, this function owns its own commit.
    """
    from app.models import MemoryBubble
    from app.utils.precall_brief import generate_precall_brief

    current_total = bubble_row.total_calls if bubble_row else 0
    org_context = _org_context(db, org_id)
    memory = _serialize_bubble(bubble_row) if bubble_row else None
    follow_up_note = _pending_follow_up_note(db, org_id, lead_row)

    brief = generate_precall_brief(
        lead_name=display_name,
        intent_bucket=intent_bucket,
        org_context=org_context,
        memory=memory,
        follow_up_note=follow_up_note,
    )
    if not brief:
        return {**_cached_precall_brief(bubble_row), "status": "failed"}

    if not bubble_row:
        import uuid as _uuid
        bubble_row = MemoryBubble(
            id=str(_uuid.uuid4()), contact_key=contact_key, org_id=org_id, total_calls=0,
        )
        db.add(bubble_row)

    now = datetime.utcnow()
    bubble_row.pre_call_brief = brief
    bubble_row.pre_call_brief_generated_at = now
    bubble_row.pre_call_brief_total_calls = current_total
    db.commit()
    return {"brief": brief, "generated_at": now.isoformat(), "status": "ready"}




@router.get("/count")
async def get_calls_count(
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Get total count of calls for the caller's org.

    Org-scoped (see get_inbox pattern) — previously counted across all orgs.

    Args:
        db: Database session

    Returns:
        Total count of calls
    """
    query = db.query(AudioCall).filter(AudioCall.org_id == current_user.org_id)
    if _scoping_active(current_user):
        # Bulk call endpoints are founder-web surfaces (the mobile app never
        # calls this one or the list below), so scoping a telecaller to their
        # own calls closes the org-wide read without changing any shipped
        # screen. Unlike the per-call guard, an aggregate count has no single
        # lead to attribute, so telecaller_id is the whole rule here.
        query = query.filter(AudioCall.telecaller_id == current_user.id)
    return {"total": query.count()}


@router.get("/{call_id}", response_model=AudioCallResponse)
async def get_call(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Get call information by ID.

    Org-scoped (see get_inbox pattern) — previously had no auth or org_id
    filter at all, letting any caller read another org's call by guessing
    call_id.

    Args:
        call_id: Unique identifier for the call
        db: Database session

    Returns:
        Call information
    """
    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Call with ID {call_id} not found"
        )
    return call


@router.get("/{call_id}/audio")
async def download_audio(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Download audio file for a specific call.

    Supports local, Supabase, and S3 storage modes.

    Org-scoped (see get_inbox pattern) — previously had no auth or org_id
    filter, letting any caller download another org's call recording by
    guessing call_id.
    """
    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Call with ID {call_id} not found"
        )
    
    if not call.audio_file_url:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No audio file URL available for this call"
        )
    
    # Dispatch on the audio URL's own scheme, not the server's configured
    # storage_mode. A row can carry a local:// URL even when this server runs
    # in supabase mode (e.g. it was created by someone running the backend
    # locally against the shared prod DB) — gating purely on storage_mode
    # meant those rows 404'd immediately without ever attempting to serve
    # them, showing "Failed to load call audio" for a recording that may
    # still be reachable.
    if call.audio_file_url.startswith("local://") or os.path.exists(call.audio_file_url):
        try:
            from app.utils.local_storage import local_storage_manager

            if call.audio_file_url.startswith("local://"):
                storage_key = local_storage_manager.extract_s3_key_from_url(call.audio_file_url)
                audio_file = local_storage_manager.download_audio_file(storage_key)
                if audio_file:
                    file_extension = call.audio_file_url.split('.')[-1] if '.' in call.audio_file_url else 'mp3'
                    content_type = local_storage_manager._get_content_type(file_extension)
                    return Response(
                        content=audio_file.read(),
                        media_type=content_type,
                        headers={
                            "Content-Disposition": f"attachment; filename={call_id}.{file_extension}",
                            "Cache-Control": "public, max-age=3600"
                        }
                    )

            # Direct file path (legacy rows predating the local:// scheme)
            elif os.path.exists(call.audio_file_url):
                with open(call.audio_file_url, 'rb') as f:
                    audio_data = f.read()

                file_extension = call.audio_file_url.split('.')[-1] if '.' in call.audio_file_url else 'mp3'
                if file_extension == 'mpeg':
                    file_extension = 'mp3'
                content_type = local_storage_manager._get_content_type(file_extension)

                return Response(
                    content=audio_data,
                    media_type=content_type,
                    headers={
                        "Content-Disposition": f"attachment; filename={call_id}.{file_extension}",
                        "Cache-Control": "public, max-age=3600"
                    }
                )

            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=(
                    f"Audio file not found for call {call_id}. This recording was stored on a "
                    "machine that ran the backend locally and was never uploaded to shared "
                    "storage — it isn't reachable from this server."
                )
            )

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error serving local audio for call {call_id}: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to serve audio file: {str(e)}"
            )

    # Supabase Storage
    if call.audio_file_url.startswith("supabase://"):
        try:
            from app.utils.supabase_storage import SupabaseStorageManager

            if isinstance(s3_manager, SupabaseStorageManager):
                supabase_manager = s3_manager
            else:
                # Server isn't configured for supabase mode (e.g. local dev)
                # but this row still points at Supabase Storage — construct
                # a manager on demand rather than 404ing without trying.
                supabase_manager = SupabaseStorageManager()

            storage_key = supabase_manager.extract_s3_key_from_url(call.audio_file_url)
            audio_file = supabase_manager.download_audio_file(storage_key)
            if audio_file:
                file_extension = call.audio_file_url.split('.')[-1] if '.' in call.audio_file_url else 'mp3'
                content_type = supabase_manager._get_content_type(file_extension)
                return Response(
                    content=audio_file.read(),
                    media_type=content_type,
                    headers={
                        "Content-Disposition": f"attachment; filename={call_id}.{file_extension}",
                        "Cache-Control": "public, max-age=3600"
                    }
                )

            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Audio file not found for call {call_id}"
            )

        except HTTPException:
            raise
        except ValueError as e:
            # SupabaseStorageManager() raises this when SUPABASE_URL /
            # SUPABASE_SERVICE_ROLE_KEY aren't configured on this server.
            logger.error(f"Cannot serve Supabase-stored audio for call {call_id}: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Audio is stored in Supabase Storage but this server isn't configured to reach it: {e}"
            )
        except Exception as e:
            logger.error(f"Error serving Supabase-stored audio for call {call_id}: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to serve audio file: {str(e)}"
            )

    # S3 storage mode (original logic)
    # Check if the URL is already an S3 URL
    if call.audio_file_url.startswith(f"https://{s3_manager.bucket_name}.s3.amazonaws.com/"):
        s3_key = s3_manager.extract_s3_key_from_url(call.audio_file_url)
        if s3_key and s3_manager.file_exists(s3_key):
            audio_file = s3_manager.download_audio_file(s3_key)
            if audio_file:
                if '.' in s3_key:
                    file_extension = s3_key.split('.')[-1]
                    content_type = s3_manager._get_content_type(file_extension)
                else:
                    file_extension = 'mp3'
                    content_type = 'audio/mpeg'
                
                audio_data = audio_file.read()
                return Response(
                    content=audio_data,
                    media_type=content_type,
                    headers={
                        "Content-Disposition": f"attachment; filename={call_id}.{file_extension}",
                        "Cache-Control": "public, max-age=3600"
                    }
                )
    
    # Fallback: download from external URL
    try:
        s3_url = s3_manager.download_and_upload_audio(call.audio_file_url, call_id)
        if s3_url:
            call.audio_file_url = s3_url
            db.commit()
            
            s3_key = s3_manager.extract_s3_key_from_url(s3_url)
            detected_extension = s3_key.split(".")[-1] if s3_key and "." in s3_key else "mp3"
            audio_file = s3_manager.download_audio_file(s3_key)
            
            if audio_file:
                content_type = s3_manager._get_content_type(detected_extension)
                return Response(
                    content=audio_file.read(),
                    media_type=content_type,
                    headers={
                        "Content-Disposition": f"attachment; filename={call_id}.{detected_extension}",
                        "Cache-Control": "public, max-age=3600"
                    }
                )
        
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process audio file"
        )
            
    except Exception as e:
        logger.error(f"Error processing audio for call {call_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to process audio file: {str(e)}"
        )


async def _ensure_semantic_speaker_roles(call: AudioCall, db: Session) -> Dict[str, Any]:
    """One-time role repair for transcripts stored with the old first-speaker rule."""
    from app.utils.sarvam import ROLE_MAPPING_VERSION, reclassify_transcript_roles

    transcript = dict(call.transcript or {}) if isinstance(call.transcript, dict) else {}
    # Also matches "semantic_v1_low_confidence" — a shaky-but-real
    # classification already ran; re-running it on every call-detail view
    # isn't free (a real LLM call each time) and isn't guaranteed to answer
    # differently. Only "first_speaker_fallback_v1" (classification never
    # actually ran) is still eligible for this one-time repair.
    if str(transcript.get("role_mapping") or "").startswith(ROLE_MAPPING_VERSION):
        return transcript

    turns = transcript.get("turns") or []
    speaker_ids = {
        turn.get("speaker_id")
        for turn in turns
        if isinstance(turn, dict) and turn.get("speaker_id") is not None
    }
    if len(speaker_ids) < 2:
        return transcript

    try:
        transcript["turns"] = await asyncio.to_thread(reclassify_transcript_roles, turns)
        transcript["role_mapping"] = ROLE_MAPPING_VERSION
        call.transcript = transcript
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning("Could not repair speaker roles for %s: %s", call.call_id, exc)
    return transcript


@router.get("/{call_id}/transcript")
async def get_transcript(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Get transcript JSON for a specific call.

    Org-scoped (see get_inbox pattern) — previously had no auth or org_id
    filter, letting any caller read another org's call transcript by
    guessing call_id.

    Args:
        call_id: Unique identifier for the call
        db: Database session

    Returns:
        Transcript JSON data
    """
    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Call with ID {call_id} not found"
        )

    transcript = await _ensure_semantic_speaker_roles(call, db)
    return {"call_id": call_id, "transcript": transcript}










@router.get("/", response_model=List[AudioCallResponse])
async def list_calls(
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    List calls with pagination.

    Org-scoped (see get_inbox pattern) — previously returned every org's
    calls with no filter at all.

    Args:
        skip: Number of records to skip
        limit: Maximum number of records to return
        db: Database session

    Returns:
        List of call records
    """
    # Order by created_at descending (newest first) and apply pagination
    query = db.query(AudioCall).filter(AudioCall.org_id == current_user.org_id)
    if _scoping_active(current_user):
        # See get_calls_count: founder-web surface, scoped to the caller's own
        # calls rather than the whole org's.
        query = query.filter(AudioCall.telecaller_id == current_user.id)
    calls = (
        query.order_by(AudioCall.created_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    return calls


@router.put("/{call_id}", response_model=AudioCallResponse)
async def update_call(
    call_id: str,
    call_update: AudioCallUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Update an existing call record.

    Org-scoped (see get_inbox pattern) — previously had no auth or org_id
    filter, letting any caller edit another org's call by guessing call_id.

    Args:
        call_id: Unique identifier for the call
        call_update: Updated call information
        db: Database session

    Returns:
        Updated call record
    """
    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Call with ID {call_id} not found"
        )
    if call.telecaller_id != current_user.id and current_user.role not in ("founder", "admin"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Not authorized to modify this call")

    # Update fields if provided
    update_data = call_update.dict(exclude_unset=True)
    for field, value in update_data.items():
        setattr(call, field, value)

    try:
        db.commit()
        db.refresh(call)
        return call
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update call: {str(e)}"
        )


@router.delete("/{call_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_call(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Delete a call record.

    Org-scoped (see get_inbox pattern) — previously had no auth or org_id
    filter, letting any caller delete another org's call by guessing call_id.

    Args:
        call_id: Unique identifier for the call
        db: Database session
    """
    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Call with ID {call_id} not found"
        )
    if call.telecaller_id != current_user.id and current_user.role not in ("founder", "admin"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Not authorized to delete this call")

    try:
        db.delete(call)
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete call: {str(e)}"
        )











# ---------------------------------------------------------------------------
# Lead Analysis endpoints  (BANT, sentiment arc, intent tags, verdict, next action)
# ---------------------------------------------------------------------------

@router.get("/{call_id}/lead-analysis", status_code=status.HTTP_200_OK)
async def get_lead_analysis(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Return stored lead analysis for a call (BANT, verdict, sentiment arc, next action).

    Org-scoped (see get_inbox pattern) — previously had no auth or org_id filter.
    Ownership is checked via the AudioCall row, not LeadAnalysis.org_id directly:
    the upload pipeline's background job doesn't stamp org_id on LeadAnalysis
    (only the manual re-run endpoint does), so a huge share of real analyses
    have org_id=NULL — filtering on that column directly 404'd legitimate
    same-org requests. AudioCall.org_id is always reliable."""
    from app.models import LeadAnalysis
    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(status_code=404, detail=f"No lead analysis found for call {call_id}")
    record = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
    if not record:
        raise HTTPException(status_code=404, detail=f"No lead analysis found for call {call_id}")
    return {
        "call_id": record.call_id,
        "status": record.status,
        "bant_score": record.bant_score,
        "bant_breakdown": record.bant_breakdown,
        "lead_verdict": record.lead_verdict,
        "lead_verdict_reason": record.lead_verdict_reason,
        "relevance_reason": record.relevance_reason,
        "sentiment_arc": record.sentiment_arc,
        "intent_tags": record.intent_tags,
        "entities": record.entities,
        "call_summary": record.call_summary,
        "key_points": record.key_points,
        "next_steps": record.next_steps,
        "next_action": record.next_action,
        "agent_debrief": record.agent_debrief,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "updated_at": record.updated_at.isoformat() if record.updated_at else None,
    }


@router.patch("/{call_id}/lead-analysis", status_code=status.HTTP_200_OK)
async def update_lead_analysis(
    call_id: str,
    update: LeadAnalysisUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Telecaller correction to a call's analysis (key points today). Does NOT
    trigger a memory-bubble rebuild — a manual correction shouldn't get
    silently overwritten or cascade into memory the next time analysis reruns.

    Org-scoped (see get_inbox pattern) — previously had no auth or org_id filter.
    Ownership is checked via AudioCall, not LeadAnalysis.org_id — see the
    matching comment in get_lead_analysis for why.
    """
    from app.models import LeadAnalysis

    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(status_code=404, detail=f"No lead analysis found for call {call_id}")
    record = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
    if not record:
        raise HTTPException(status_code=404, detail=f"No lead analysis found for call {call_id}")

    update_data = update.dict(exclude_unset=True)
    for field, value in update_data.items():
        setattr(record, field, value)

    try:
        db.commit()
        db.refresh(record)
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to update lead analysis: {str(e)}")

    return {
        "call_id": record.call_id,
        "key_points": record.key_points,
        "updated_at": record.updated_at.isoformat() if record.updated_at else None,
    }


@router.post("/{call_id}/lead-analysis", status_code=status.HTTP_200_OK)
# Re-runs the full scoring pass (6 dimensions) over a whole transcript — one of
# the most expensive single LLM calls in the product, and it's a manual "re-run
# analysis" button, not something a healthy client loops. 20/hour leaves plenty
# of room to retry a handful of failed calls while capping what one token can
# burn if it's scripted.
@limiter.limit("20/hour")
async def run_lead_analysis(
    request: Request,
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Run (or re-run) full lead analysis for a call and persist the result.

    Org-scoped (see get_inbox pattern) — previously had no auth or org_id filter,
    letting any caller trigger analysis on (and read the result of) another
    org's call by guessing call_id."""
    import asyncio
    import uuid as _uuid
    from app.models import LeadAnalysis
    from app.utils.lead_analyzer import analyze_call

    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(status_code=404, detail=f"Call {call_id} not found")

    # Upsert record. call_id lookup alone is safe here (not re-filtered by org_id)
    # because `call` above was already fetched scoped to current_user.org_id.
    record = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
    if not record:
        record = LeadAnalysis(id=str(_uuid.uuid4()), call_id=call_id, org_id=current_user.org_id)
        db.add(record)
    elif not record.org_id:
        record.org_id = current_user.org_id
    record.status = "processing"
    db.commit()

    try:
        # Run blocking sync analyzer in thread pool so we don't block the event loop
        transcript = call.transcript or {"turns": []}
        org_context = _org_context(db, call.org_id)
        result = await asyncio.to_thread(analyze_call, transcript, org_context)

        if result is None:
            record.status = "failed"
            record.error = "Analyzer returned None — check logs for API error"
            db.commit()
            raise HTTPException(status_code=500, detail="Lead analysis failed — check server logs")

        record.bant_score = result.get("bant_score")
        record.bant_breakdown = result.get("bant_breakdown")
        record.lead_verdict = result.get("lead_verdict")
        record.lead_verdict_reason = result.get("lead_verdict_reason")
        record.relevance_reason = result.get("relevance_reason")
        record.sentiment_arc = result.get("sentiment_arc")
        record.intent_tags = result.get("intent_tags")
        record.entities = result.get("entities")
        record.call_summary = result.get("call_summary")
        record.key_points = result.get("key_points")
        record.next_steps = result.get("next_steps")
        record.next_action = result.get("next_action")
        record.agent_debrief = result.get("agent_debrief")
        record.status = "completed" if result.get("is_relevant", True) else "not_relevant"
        record.error = None
        db.commit()

        # Rebuild this contact's memory bubble in the background (non-blocking)
        try:
            await _rebuild_memory_for_call(call_id, db)
        except Exception as mem_err:
            logger.warning(f"Memory bubble rebuild skipped for {call_id}: {mem_err}")

        return {"call_id": call_id, "status": "completed", **result}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"run_lead_analysis exception for {call_id}: {e}", exc_info=True)
        record.status = "failed"
        record.error = str(e)
        db.commit()
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# Score tab — one consolidated payload for the Figma Call Detail "Score" screen
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _dimension_status() -> Dict[str, str]:
    """Per-dimension trust status (validated|beta|hidden) from config/score_dimensions.json.
    Gold-set gate: a dimension is 'beta' until gold_set_eval.py shows it clears the bar.
    Path is anchored to the repo (not cwd) and parsed once (cached)."""
    import json
    import os
    try:
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with open(os.path.join(root, "config", "score_dimensions.json"), encoding="utf-8") as f:
            d = json.load(f)
        return {k: v for k, v in d.items() if not k.startswith("_")}
    except Exception:
        return {}


# (removed _contact_score_series — get_call_score now derives the per-call series from the
#  single _all_analyses_by_contact scan, avoiding a second full-table scan per request.)


@router.get("/{call_id}/header", status_code=status.HTTP_200_OK)
async def get_call_header(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Minimal who/when/how-long for the Call Analysis page's title bar —
    deliberately separate from the strict AudioCallResponse schema (GET
    /{call_id}) so this can freely add lead/telecaller names without
    touching a response_model other callers may depend on."""
    from app.models import Lead, User
    from app.utils.memory_bubble import contact_key_from_call_id

    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(status_code=404, detail=f"Call {call_id} not found")

    contact_key = contact_key_from_call_id(call_id)
    lead = db.query(Lead).filter(Lead.org_id == current_user.org_id, Lead.contact_key == contact_key).first()
    telecaller = db.query(User).filter(User.id == call.telecaller_id).first() if call.telecaller_id else None

    turns = (call.transcript or {}).get("turns", []) if isinstance(call.transcript, dict) else []
    last_ts = turns[-1].get("timestamp") if turns else None  # "MM:SS", last turn ~= call length

    return {
        "call_id": call.call_id,
        "lead_id": lead.id if lead else None,
        "lead_name": lead.name if lead and lead.name else contact_key,
        "telecaller_name": telecaller.name if telecaller else None,
        "timestamp": call.timestamp.isoformat() if call.timestamp else None,
        "duration_label": last_ts,
    }


@router.get("/{call_id}/score", status_code=status.HTTP_200_OK)
async def get_call_score(
    call_id: str,
    window_days: int = 7,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Consolidated Score-tab payload — everything the Figma Call Detail "Score"
    screen needs in ONE request, so the frontend never computes a score itself:

      - call_score          : the hero ring (composite of the three per-call rings)
      - rings               : Overall / Telecaller / Lead Quality / Sentiment,
                              each {value, max, trend}  (trend = delta vs previous call)
      - breakdown           : the 5 dimensions, each {score, max, note}
      - sentiment_timeline  : the colored bar segments + a one-line caption

    Requires a completed lead-analysis (run POST .../lead-analysis first).

    Org-scoped (see get_inbox pattern) — previously had no auth dependency at
    all; the call row's own org_id wasn't enough because nothing checked it
    against the caller's identity, so any guessable call_id leaked another
    org's score payload.
    """
    window_days = max(1, window_days)  # 0/negative would silently mean "all time"
    from app.models import LeadAnalysis
    from app.utils.memory_bubble import contact_key_from_call_id
    from app.utils.lead_intelligence import (
        sentiment_score, sentiment_score_or_none, sentiment_timeline, call_score,
        score_trend, telecaller_score, mmss_to_seconds,
    )

    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(status_code=404, detail=f"Call {call_id} not found")

    la = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
    # "not_relevant" is a terminal state alongside "completed" (see get_lead_detail's
    # include_statuses docstring above, and get_processing_status) — the analyzer still
    # populates bant_score/agent_debrief/sentiment_arc for a not-relevant call (see
    # run_lead_analysis, which sets these fields before branching on is_relevant), so
    # the Score tab has real data to show even when the call wasn't a qualifying lead.
    # "failed" is included alongside completed/not_relevant: the pipeline now
    # persists a fully-shaped all-zero debrief on analysis failure (see
    # _process_uploaded_recording), so the Score tab can render all 6 dimensions
    # greyed at 0 with an error banner instead of 404-ing on a blank tab.
    if not la or la.status not in ("completed", "not_relevant", "failed"):
        raise HTTPException(
            status_code=404,
            detail=f"No completed analysis for call {call_id}. "
                   f"Run POST /api/calls/{call_id}/lead-analysis first.",
        )

    debrief = la.agent_debrief or {}
    overall = debrief.get("total_score")
    lead_quality = round(la.bant_score) if isinstance(la.bant_score, (int, float)) else None

    # Sentiment ring + timeline. The timeline uses the real transcript clock
    # (turn 'MM:SS' timestamps) when available, else even spacing.
    arc = la.sentiment_arc or []
    transcript = call.transcript or {}
    turns = transcript.get("turns", []) if isinstance(transcript, dict) else []
    turn_seconds: Dict[int, int] = {}
    for i, t in enumerate(turns, 1):
        sec = mmss_to_seconds(t.get("timestamp"))
        if sec is not None:
            turn_seconds[i] = sec
    sentiment = sentiment_score(arc)
    timeline = sentiment_timeline(arc, turn_seconds=turn_seconds or None)

    # A call with NO sentiment signal (every sentiment chunk failed — seen live,
    # 1 run in 3) must not have that counted as a sentiment of 0/100 in the
    # composite: 0 is the worst possible score, so an analysis FAILURE was
    # dragging the hero number down exactly like a furious prospect would.
    # call_score renormalises over the components it is actually given.
    hero = call_score(overall, lead_quality, sentiment_score_or_none(arc))

    # ONE grouped scan powers BOTH the telecaller rolling score and this contact's
    # previous-call trend (avoids a second full-table scan per /score request).
    # Org-scoped via the already-fetched (and now auth-checked) call's own org_id.
    grouped = _all_analyses_by_contact(db, call.org_id)
    all_calls = [a for analyses in grouped.values() for a in analyses]
    # The telecaller ring is THIS call's telecaller's rolling score, not the whole
    # org's — filter the shared scan by telecaller_id (carried on each grouped row)
    # so no second query is needed. Falls back to org-wide only for legacy calls
    # with no telecaller_id stamped.
    tele_calls = (
        [a for a in all_calls if a.get("telecaller_id") == call.telecaller_id]
        if call.telecaller_id else all_calls
    )
    tele = telecaller_score(tele_calls, window_days=window_days)

    contact_key = contact_key_from_call_id(call_id)
    series = [
        {"call_id": a["call_id"], "overall": a.get("agent_total_score"),
         "lead_quality": round(a["bant_score"]) if isinstance(a.get("bant_score"), (int, float)) else None,
         "sentiment": a.get("sentiment_score")}
        for a in grouped.get(contact_key, [])
    ]
    prev: Optional[Dict[str, Any]] = None
    for idx, row in enumerate(series):
        if row["call_id"] == call_id:
            prev = series[idx - 1] if idx > 0 else None
            break

    DIMS = [
        ("opening", "Opening", 20),
        ("discovery", "Discovery", 20),
        ("pitch", "Pitch", 20),
        ("objection_handling", "Objection Handling", 20),
        ("closing", "Closing", 20),
        # Additive dimension (see lead_analyzer.py) — smaller scale to match the
        # PRD's smaller weight; doesn't change what the existing 5 dims mean.
        ("punctuality", "Punctuality", 10),
    ]
    statuses = _dimension_status()  # validated | beta | hidden  (gold-set gate)
    breakdown = [
        {
            "key": key,
            "label": label,
            "score": debrief.get(f"{key}_score") or 0,
            "max": max_score,
            "note": debrief.get(f"{key}_note") or "",
            "evidence": debrief.get(f"{key}_evidence") or [],  # [{turn,t,speaker,text}] — auditable quote
            "status": statuses.get(key, "beta"),
        }
        for key, label, max_score in DIMS
        if statuses.get(key, "beta") != "hidden"
    ]

    return {
        "call_id": call_id,
        "call_score": hero,
        "rings": {
            "overall": {
                "value": overall or 0, "max": 100,
                "trend": score_trend(overall, prev["overall"]) if prev else None,
            },
            "telecaller": {
                "value": round(tele.get("telecaller_score") or 0), "max": 100,  # int, like the other rings
                "trend": (round(tele["trend"]) if tele.get("trend") is not None else None),
            },
            "lead_quality": {
                "value": lead_quality or 0, "max": 100,
                "trend": score_trend(lead_quality, prev["lead_quality"]) if prev else None,
            },
            "sentiment": {
                "value": sentiment, "max": 100,
                "trend": score_trend(sentiment, prev["sentiment"]) if prev else None,
            },
        },
        "verdict": la.lead_verdict,
        "relevance_reason": la.relevance_reason,
        "transcript_quality": (transcript.get("quality") if isinstance(transcript, dict) else None) or "ok",
        "breakdown": breakdown,
        "script_compliance": debrief.get("script_compliance") or [],
        "strengths": debrief.get("strengths") or [],
        "improvements": debrief.get("improvements") or [],
        "sentiment_timeline": timeline,
        # 'failed' here means the numbers are the zeroed placeholder (analysis
        # errored) — the app renders the greyed bars plus a retry banner.
        "analysis_status": la.status,
        "analysis_error": la.error,
    }


@router.post("/{call_id}/chat", status_code=status.HTTP_200_OK)
# Every question here is a billed LLM completion with the full transcript as
# context, and unlike the other endpoints it's free-form — the natural attack is
# to loop it. 30/hour is well above what reading through a call actually takes
# (a person asks a few questions, not one every two minutes) while making a
# scripted drain useless.
@limiter.limit("30/hour")
async def chat_with_call(
    request: Request,
    call_id: str,
    payload: Dict[str, Any],
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    "Chat with this call" — free-form Q&A grounded in one call's transcript +
    AI analysis. Body: {"question": str}. No new provider integration: reuses
    sarvam_chat (app/utils/sarvam.py) with a context block built from data
    already stored, same as the rest of this file's AI calls.

    Org-scoped (see get_inbox pattern).
    """
    from app.models import LeadAnalysis
    from app.utils.sarvam import sarvam_chat

    question = (payload.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=422, detail="question is required")

    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(status_code=404, detail=f"Call {call_id} not found")

    transcript = call.transcript or {}
    turns = transcript.get("turns", []) if isinstance(transcript, dict) else []
    if not turns:
        raise HTTPException(status_code=404, detail="No transcript available for this call yet")

    transcript_text = "\n".join(
        f"Turn {i} [{t.get('role', 'USER')} @ {t.get('timestamp', '?')}]: {t.get('content', '')}"
        for i, t in enumerate(turns, 1)
    )

    la = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
    analysis_text = "No AI analysis available for this call yet."
    if la and la.status in ("completed", "not_relevant"):
        summary = la.call_summary or {}
        debrief = la.agent_debrief or {}
        analysis_text = (
            f"Verdict: {la.lead_verdict or 'unknown'}\n"
            f"Summary: {summary.get('headline', '')}\n"
            f"Key points: {', '.join(la.key_points or [])}\n"
            f"Objections raised: {', '.join(summary.get('objections_raised') or [])}\n"
            f"Telecaller strengths: {', '.join(debrief.get('strengths') or [])}\n"
            f"Telecaller improvements: {', '.join(debrief.get('improvements') or [])}"
        )

    system_prompt = (
        "You are answering questions about ONE specific sales call for a telecalling team. "
        "Answer ONLY from the transcript and analysis provided below — if the answer isn't "
        "in there, say so plainly rather than guessing. Keep answers concise (2-4 sentences "
        "unless the question needs a list).\n\n"
        f"TRANSCRIPT:\n{transcript_text}\n\nAI ANALYSIS:\n{analysis_text}"
    )

    answer = await asyncio.to_thread(
        sarvam_chat, [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": question},
        ],
    )
    return {"call_id": call_id, "question": question, "answer": answer}


# ---------------------------------------------------------------------------
# Memory Bubble endpoints  (per-contact cumulative memory — the moat)
# ---------------------------------------------------------------------------

def _gather_contact_calls(contact_key: str, db: Session, org_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    Collect every call belonging to a contact, oldest first, with its lead_analysis.

    TODAY: groups by name-slug derived from call_id (no phone field in dataset).
    BACKEND: replace with `WHERE lead.phone = contact_key` join.

    org_id: when given, scopes to AudioCall.org_id so contact_key collisions
    across orgs (contact_key is only unique WITHIN an org — see
    uq_memory_bubbles_org_contact_key) don't merge two different orgs' calls
    into one contact's history. Optional because not every caller has an
    authenticated org_id yet (mirrors _all_analyses_by_contact's org_id param).
    """
    from app.models import LeadAnalysis
    from app.utils.lead_intelligence import call_sentiment_label
    from app.utils.memory_bubble import contact_key_from_call_id

    # Single join instead of N+1 (full AudioCall scan + per-call LeadAnalysis lookup).
    # "not_relevant" counts as a terminal, analysed state alongside "completed"
    # (same set used by the Score tab, inbox and dashboard — see get_lead_detail's
    # include_statuses and get_processing_status). Excluding it meant a contact
    # whose in-org calls were all judged off-topic had an *empty* history, so the
    # rebuild endpoint 404'd even though real analysed calls existed.
    query = (
        db.query(AudioCall, LeadAnalysis)
        .join(LeadAnalysis, LeadAnalysis.call_id == AudioCall.call_id)
        .filter(LeadAnalysis.status.in_(("completed", "not_relevant")))
    )
    if org_id is not None:
        query = query.filter(AudioCall.org_id == org_id)
    else:
        # Fail-safe, not fail-open: an unknown org_id must only ever match
        # other org-less legacy rows, never skip the filter entirely — doing
        # that used to merge every org's calls sharing a contact_key into one
        # memory bubble (a cross-tenant data leak).
        query = query.filter(AudioCall.org_id.is_(None))
    rows = query.order_by(AudioCall.timestamp.asc()).all()
    out = []
    for c, la in rows:
        if contact_key_from_call_id(c.call_id) != contact_key:
            continue
        # "MM:SS" of the last transcript turn ~= how long the call ran. Derived
        # the same way get_call_header does it, because AudioCall has no
        # duration column — there is no more honest number available, and
        # inventing one here would make the two screens disagree.
        turns = (c.transcript or {}).get("turns", []) if isinstance(c.transcript, dict) else []
        duration_label = turns[-1].get("timestamp") if turns else None

        out.append({
            "call_id": c.call_id,
            "timestamp": c.timestamp.isoformat() if c.timestamp else None,
            # Whether there is actually a recording to play. The lead-detail
            # and call-detail screens use this to show a player only where one
            # exists, instead of offering playback that 404s — a row can carry
            # analysis with no reachable audio (see the local:// note in
            # download_audio).
            "has_audio": bool(c.audio_file_url),
            "duration_label": duration_label,
            "capture_source": c.capture_source,
            "telecaller_id": c.telecaller_id,
            "analysis": {
                # "completed" | "not_relevant". The gatherer deliberately
                # includes not-relevant calls — they genuinely happened and
                # belong in the history — but they are explicitly NOT meant to
                # contribute to scoring, so callers must be able to tell the
                # two apart instead of rendering a not-relevant call's score as
                # though the AI stood behind it.
                "status": la.status,
                "relevance_reason": la.relevance_reason,
                "lead_verdict": la.lead_verdict,
                "bant_score": la.bant_score,
                "bant_breakdown": la.bant_breakdown,
                "entities": la.entities,
                "call_summary": la.call_summary,
                # positive/neutral/negative/None — every caller of this shared
                # helper (founder web's touchpoints, the mobile-only path)
                # should see the same real per-call sentiment.
                "sentiment_label": call_sentiment_label(la.sentiment_arc or []),
            },
        })
    return out


def _latest_call_block(
    calls: List[Dict[str, Any]], db: Session, org_id: Optional[str]
) -> Optional[Dict[str, Any]]:
    """The newest analysed call for a contact, with its FULL analysis — what
    the Lead Detail screens render directly under the lead's own details
    (recording + "what the AI heard on the last call").

    Returned inline with lead detail so that screen is one round-trip instead
    of three (detail -> pick newest call -> fetch its analysis -> fetch its
    score). `calls` is `_gather_contact_calls` output, which is oldest-first,
    so the newest is simply the last element.

    Returns None when the contact has no analysed call yet. The UI omits the
    whole section in that case rather than rendering an empty player — same
    contract lead detail already honours for a missing memory bubble or
    follow-up.
    """
    from app.models import LeadAnalysis

    # Skip calls the analyser marked not relevant. This section shows what the
    # AI heard — headline, key points, objections — and for a wrong-number call
    # there is nothing meaningful to show; surfacing it as "the latest call"
    # would also bury the last real conversation. It still appears in the
    # touchpoint history, which is where "this call happened" belongs.
    relevant = [c for c in calls if c["analysis"]["status"] != "not_relevant"]
    if not relevant:
        return None

    newest = relevant[-1]
    # _gather_contact_calls carries the common fields; key_points/next_steps/
    # agent_debrief are only needed for this one call, so they're fetched here
    # rather than loaded for every call in the history.
    la = (
        db.query(LeadAnalysis)
        .filter(LeadAnalysis.call_id == newest["call_id"])
        .first()
    )
    summary = newest["analysis"]["call_summary"] or {}

    return {
        "call_id": newest["call_id"],
        "timestamp": newest["timestamp"],
        "has_audio": newest["has_audio"],
        "duration_label": newest["duration_label"],
        "capture_source": newest["capture_source"],
        "score": newest["analysis"]["bant_score"],
        "lead_verdict": newest["analysis"]["lead_verdict"],
        "sentiment_label": newest["analysis"]["sentiment_label"],
        "bant_breakdown": newest["analysis"]["bant_breakdown"],
        "entities": newest["analysis"]["entities"],
        # The structured summary object, passed through whole — the timeline
        # above only takes its `headline`, but this section shows the key
        # moments, objections and commitments too.
        "call_summary": summary,
        "headline": summary.get("headline"),
        "key_points": (la.key_points if la else None) or [],
        "next_steps": (la.next_steps if la else None) or [],
    }


def _latest_call_block_from_history(
    history_analyses: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Same block as _latest_call_block, built from _all_analyses_by_contact
    rows instead of _gather_contact_calls rows.

    Two builders exist because the founder and mobile lead-detail endpoints
    read call history through different helpers (the mobile one applies
    per-telecaller scoping and a wider status filter). They deliberately emit
    the IDENTICAL shape so the two Lead Detail screens can't drift into
    showing different things about the same call — that shape is the contract,
    and the tests assert both against it.

    `history_analyses` is oldest-first, so the newest is the last element.
    """
    # Same not-relevant skip as _latest_call_block — the two surfaces must
    # agree on which call is "the latest".
    relevant = [a for a in history_analyses if a.get("status") != "not_relevant"]
    if not relevant:
        return None

    newest = relevant[-1]
    summary = newest.get("call_summary") or {}

    return {
        "call_id": newest["call_id"],
        "timestamp": newest.get("timestamp"),
        "has_audio": newest.get("has_audio", False),
        "duration_label": newest.get("duration_label"),
        "capture_source": newest.get("capture_source"),
        "score": newest.get("bant_score"),
        "lead_verdict": newest.get("lead_verdict"),
        "sentiment_label": newest.get("sentiment_label"),
        "bant_breakdown": newest.get("bant_breakdown"),
        "entities": newest.get("entities"),
        "call_summary": summary,
        "headline": summary.get("headline") if isinstance(summary, dict) else None,
        "key_points": newest.get("key_points") or [],
        "next_steps": newest.get("next_steps") or [],
    }


async def _rebuild_memory_for_call(call_id: str, db: Session) -> Optional[Dict[str, Any]]:
    """Rebuild the memory bubble for whichever contact this call belongs to.

    org_id is derived from the call's own AudioCall.org_id (there's no
    request/current_user context in this internal helper — it's invoked from
    the lead-analysis pipeline, not directly from a request handler).
    """
    import asyncio
    import uuid as _uuid
    from app.models import MemoryBubble
    from app.utils.memory_bubble import build_memory_bubble, contact_key_from_call_id

    call = db.query(AudioCall).filter(AudioCall.call_id == call_id).first()
    org_id = call.org_id if call else None

    contact_key = contact_key_from_call_id(call_id)
    calls = _gather_contact_calls(contact_key, db, org_id)
    if not calls:
        return None

    bubble = await asyncio.to_thread(build_memory_bubble, contact_key, calls)
    if not bubble:
        return None

    record = (
        db.query(MemoryBubble)
        .filter(MemoryBubble.contact_key == contact_key, MemoryBubble.org_id == org_id)
        .first()
    )
    if not record:
        record = MemoryBubble(id=str(_uuid.uuid4()), contact_key=contact_key, org_id=org_id)
        db.add(record)

    record.total_calls = bubble.get("total_calls", len(calls))
    record.last_call_id = bubble.get("last_call_id")
    record.last_call_at = _parse_bubble_last_call_at(bubble)
    record.facts = bubble.get("facts")
    record.cumulative_bant = bubble.get("cumulative_bant")
    record.running_verdict = bubble.get("running_verdict")
    record.sentiment_trend = bubble.get("sentiment_trend")
    record.open_objections = bubble.get("open_objections")
    record.pending_commitments = bubble.get("pending_commitments")
    record.next_call_strategy = bubble.get("next_call_strategy")
    record.headline = bubble.get("headline")
    db.commit()
    return bubble


def _parse_bubble_last_call_at(bubble: Dict[str, Any]) -> Optional[datetime]:
    """The builder emits last_call_at as an ISO string (AudioCall.timestamp
    .isoformat()), but MemoryBubble.last_call_at is a DateTime column — parse
    it back so the field actually persists instead of silently staying NULL."""
    raw = bubble.get("last_call_at")
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            return None
    return None


def _serialize_bubble(record) -> Dict[str, Any]:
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


@intel_router.get("/memory/{contact_key}", status_code=status.HTTP_200_OK)
async def get_memory_bubble(
    contact_key: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Return the stored memory bubble for a contact (phone number in production).

    Auth required (see get_inbox pattern) — org_id unconditionally scopes the
    lookup so a memory bubble can never be read across org boundaries. This
    route has no live caller in the Flutter or web apps today, so hardening it
    carries no client-breakage risk.
    """
    from app.models import MemoryBubble
    # Addressed by contact_key, not call_id, so _guard_call_access never sees
    # it — this route needs its own check or it stays a side door onto the
    # richest single artefact about someone else's lead. 404, not 403, for the
    # same reason as everywhere else: 403 confirms the contact exists.
    if _scoping_active(current_user) and contact_key not in _assigned_contact_keys(db, current_user):
        raise HTTPException(status_code=404, detail=f"No memory bubble for contact {contact_key}")
    record = (
        db.query(MemoryBubble)
        .filter(MemoryBubble.contact_key == contact_key, MemoryBubble.org_id == current_user.org_id)
        .first()
    )
    if not record:
        raise HTTPException(status_code=404, detail=f"No memory bubble for contact {contact_key}")
    return _serialize_bubble(record)


@router.get("/{call_id}/memory", status_code=status.HTTP_200_OK)
async def get_memory_bubble_for_call(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Return a contact's memory bubble addressed by one of their call_ids, so a
    caller that only knows a call_id (e.g. the founder dashboard's Call Detail
    page) doesn't have to re-derive the contact_key slug itself.

    Org-scoped via the call's own AudioCall row (see get_lead_analysis for why
    ownership is checked through AudioCall, not the bubble's org_id).
    """
    from app.models import MemoryBubble
    from app.utils.memory_bubble import contact_key_from_call_id

    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(status_code=404, detail=f"Call {call_id} not found")

    contact_key = contact_key_from_call_id(call_id)
    record = (
        db.query(MemoryBubble)
        .filter(MemoryBubble.contact_key == contact_key, MemoryBubble.org_id == current_user.org_id)
        .first()
    )
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"No memory bubble for contact {contact_key}",
        )
    return _serialize_bubble(record)


async def _rebuild_and_persist_bubble(contact_key: str, org_id: Optional[str], db: Session) -> Dict[str, Any]:
    """Shared core for the two rebuild routes (contact-keyed and call-keyed):
    gather the contact's analysed calls, rebuild the bubble, upsert it, and
    return the serialized record. Raises 404 when there's nothing to build."""
    import asyncio
    import uuid as _uuid
    from app.models import MemoryBubble
    from app.utils.memory_bubble import build_memory_bubble

    calls = _gather_contact_calls(contact_key, db, org_id)
    if not calls:
        raise HTTPException(status_code=404, detail=f"No analysed calls found for contact {contact_key}")

    bubble = await asyncio.to_thread(build_memory_bubble, contact_key, calls)
    if not bubble:
        raise HTTPException(status_code=500, detail="Memory bubble build failed — check server logs")

    record = (
        db.query(MemoryBubble)
        .filter(MemoryBubble.contact_key == contact_key, MemoryBubble.org_id == org_id)
        .first()
    )
    if not record:
        record = MemoryBubble(id=str(_uuid.uuid4()), contact_key=contact_key, org_id=org_id)
        db.add(record)
    record.total_calls = bubble.get("total_calls", len(calls))
    record.last_call_id = bubble.get("last_call_id")
    record.last_call_at = _parse_bubble_last_call_at(bubble)
    record.facts = bubble.get("facts")
    record.cumulative_bant = bubble.get("cumulative_bant")
    record.running_verdict = bubble.get("running_verdict")
    record.sentiment_trend = bubble.get("sentiment_trend")
    record.open_objections = bubble.get("open_objections")
    record.pending_commitments = bubble.get("pending_commitments")
    record.next_call_strategy = bubble.get("next_call_strategy")
    record.headline = bubble.get("headline")
    db.commit()
    return _serialize_bubble(record)


@router.post("/{call_id}/memory/rebuild", status_code=status.HTTP_200_OK)
# Rebuilding a bubble re-summarises every call for that contact, so its cost
# scales with contact history — the priciest per-request LLM job here for a
# long-running lead. Same manual-button usage as lead-analysis, same 20/hour.
@limiter.limit("20/hour")
async def rebuild_memory_bubble_for_call(
    request: Request,
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Rebuild a contact's memory bubble addressed by one of their call_ids —
    the call-keyed twin of GET /{call_id}/memory, so the founder dashboard's
    Call Detail page can trigger a rebuild without knowing the contact_key.

    Org-scoped via the call's own AudioCall row (see get_memory_bubble_for_call).
    """
    from app.utils.memory_bubble import contact_key_from_call_id

    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(status_code=404, detail=f"Call {call_id} not found")
    contact_key = contact_key_from_call_id(call_id)
    return await _rebuild_and_persist_bubble(contact_key, current_user.org_id, db)


@intel_router.post("/memory/{contact_key}/rebuild", status_code=status.HTTP_200_OK)
async def rebuild_memory_bubble(
    contact_key: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Force-rebuild a contact's memory bubble from all their analysed calls.

    Auth required (see get_inbox pattern) — org_id unconditionally scopes both
    the call-gathering and the bubble upsert.

    Also contact-addressed, so it needs the same explicit lead-ownership check
    as get_memory_bubble — otherwise a telecaller could not only read but
    regenerate (at real LLM cost) the bubble for a teammate's lead.
    """
    if _scoping_active(current_user) and contact_key not in _assigned_contact_keys(db, current_user):
        raise HTTPException(status_code=404, detail=f"No memory bubble for contact {contact_key}")
    return await _rebuild_and_persist_bubble(contact_key, current_user.org_id, db)


# ---------------------------------------------------------------------------
# Inbox + Telecaller intelligence (deterministic, no LLM)
# ---------------------------------------------------------------------------

def _all_analyses_by_contact(
    db: Session,
    org_id: Optional[str] = None,
    include_statuses: tuple = ("completed",),
    telecaller_id: Optional[str] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Group lead_analysis rows by contact, oldest first.

    org_id: when given, scopes the underlying query to that org only (via
    AudioCall.org_id — AudioCall carries org_id directly, no join to Lead
    needed). Left optional (default None = unscoped) because get_call_score
    still calls this unscoped (it has no auth dependency — the call row itself
    pins it to a single org/contact, see get_call_score's own docstring).
    get_inbox, get_lead_detail, and get_telecaller_score now all require auth
    and pass current_user.org_id.

    include_statuses: defaults to ("completed",) only — scoring/inbox/dashboard
    consumers want irrelevant calls excluded from aggregates. get_lead_detail
    passes ("completed", "not_relevant") instead: a call the AI analyzer
    scored as not lead-relevant (wrong number, no real conversation, etc.)
    still genuinely happened and was fully processed — it must still show up
    in that lead's call history, just without contributing to scoring. Before
    this, such a call vanished from history entirely with no error shown to
    the telecaller, who'd only see it in the upload sheet's one-time preview.

    Since contact_key is only unique WITHIN an org (see
    uq_leads_org_contact_key on Lead), grouping by contact_key alone COULD
    merge two different orgs' calls under one key if this function were ever
    called across multiple orgs in a loop — but it isn't; each call scopes to
    at most one org_id (or none), so the grouping dict built here is always
    safe.
    """
    from app.models import LeadAnalysis
    from app.utils.memory_bubble import contact_key_from_call_id
    from app.utils.lead_intelligence import call_sentiment_label, sentiment_score

    query = (
        db.query(LeadAnalysis, AudioCall)
        .join(AudioCall, LeadAnalysis.call_id == AudioCall.call_id)
        .filter(LeadAnalysis.status.in_(include_statuses))
    )
    if org_id is not None:
        query = query.filter(AudioCall.org_id == org_id)
    # telecaller_id: scope to ONE telecaller's own calls. Used by the mobile
    # Score tab so a telecaller sees their OWN rolling performance, not the whole
    # org's (the founder dashboard already slices per-telecaller; this makes the
    # mobile side consistent). Each grouped row also carries telecaller_id so a
    # caller that wants the org-wide grouping can still filter in Python without
    # a second query (see get_call_score's telecaller ring).
    if telecaller_id is not None:
        query = query.filter(AudioCall.telecaller_id == telecaller_id)
    rows = query.order_by(AudioCall.timestamp.asc()).all()
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for la, call in rows:
        key = contact_key_from_call_id(call.call_id)
        grouped.setdefault(key, []).append({
            "call_id": call.call_id,
            "telecaller_id": call.telecaller_id,
            "timestamp": call.timestamp.isoformat() if call.timestamp else None,
            "status": la.status,
            "bant_score": la.bant_score,
            "lead_verdict": la.lead_verdict,
            "intent_tags": la.intent_tags,
            "next_steps": la.next_steps,
            "next_action": la.next_action,
            "agent_total_score": (la.agent_debrief or {}).get("total_score") if la.agent_debrief else None,
            "sentiment_score": sentiment_score(la.sentiment_arc or []),  # for the per-call trend
            "sentiment_label": call_sentiment_label(la.sentiment_arc or []),  # positive/neutral/negative/None
            "capture_source": call.capture_source,
            # Whether a recording actually exists for this call, so the mobile
            # call history can show a play button only where there's something
            # to play rather than offering playback that 404s.
            "has_audio": bool(call.audio_file_url),
            # "MM:SS" of the last transcript turn ~= call length. Derived, not
            # stored — AudioCall has no duration column, and this is the same
            # derivation get_call_header and _gather_contact_calls use, so the
            # screens can't disagree about how long a call was.
            "duration_label": (
                (call.transcript or {}).get("turns", [])[-1].get("timestamp")
                if isinstance(call.transcript, dict) and (call.transcript or {}).get("turns")
                else None
            ),
            "call_summary": la.call_summary,
            "key_points": la.key_points,
            "bant_breakdown": la.bant_breakdown,
            "entities": la.entities,
        })
    return grouped


def _scoping_active(current_user) -> bool:
    """Whether per-telecaller lead scoping applies to THIS caller.

    Both halves matter: the org must have opted in (LEAD_ASSIGNMENT_SPEC P0-4,
    so one client's rollout can't break another's), and the caller must be a
    telecaller — founder and ad_manager keep org-wide visibility by design.
    """
    return bool(getattr(current_user.organization, "strict_lead_scoping", False)) and (
        current_user.role == "telecaller"
    )


def _assigned_contact_keys(db: Session, current_user) -> set:
    """The contact_keys of every lead assigned to this telecaller."""
    from app.models import Lead

    return {
        key
        for (key,) in db.query(Lead.contact_key).filter(
            Lead.org_id == current_user.org_id, Lead.assigned_to == current_user.id
        )
    }


def _may_see_call(db: Session, call, current_user) -> bool:
    """
    Closes LEAD_ASSIGNMENT_SPEC's P0.5 gap: scoping `get_inbox` and lead detail
    shut the two loudest doors, but every per-call endpoint here
    (`/{call_id}`, `/audio`, `/transcript`, `/lead-analysis`, `/score`,
    `/memory`, `/processing-status`, `/chat`, …) still filtered by org_id
    alone, so a telecaller who knew or guessed a call_id could read a
    teammate's lead's recording and full AI analysis.

    Ownership is deliberately NOT just `AudioCall.telecaller_id == me`. A lead
    assigned to me can hold calls someone else placed or uploaded — a founder
    uploading a recording on my behalf, or a lead reassigned to me mid-cycle —
    and the mobile Lead Detail screen lists that whole history via
    _gather_contact_calls, which is contact-scoped, not telecaller-scoped.
    Filtering on telecaller_id alone would render those rows and then 404 on
    tap. So: my call, or a call on my lead.
    """
    if not _scoping_active(current_user):
        return True
    if call.telecaller_id == current_user.id:
        return True
    from app.utils.memory_bubble import contact_key_from_call_id

    return contact_key_from_call_id(call.call_id) in _assigned_contact_keys(db, current_user)


def _guard_call_access(db: Session, call, current_user):
    """404 (never 403) when a telecaller reaches a call outside their own leads.

    404 for the same reason lead detail returns one: 403 confirms the call
    exists, which is itself the information being withheld.
    """
    if call is not None and not _may_see_call(db, call, current_user):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Call with ID {call.call_id} not found",
        )
    return call


def find_lead_by_phone(db: Session, org_id: str, phone: Optional[str], include_deleted: bool = False):
    """
    The single source of truth for "is this phone number already a lead in this
    org?" — used by both the dedupe probe and the hard duplicate rejection in
    create_lead, so the warning the telecaller sees while typing and the error
    they get on save can never disagree.

    Matching is on the normalised number, not the raw string: +91 98765 43210,
    098765 43210 and 9876543210 are one person. Two passes, because leads
    created before phone-primary contact_keys existed are keyed by a name slug
    and only carry the number in `Lead.phone`:

      1. contact_key == normalise(phone)  — indexed, catches every modern lead.
      2. a scan of the org's leads whose `phone` normalises to the same key.

    Pass 2 is an org-bounded table scan. That is acceptable at a sales-floor's
    lead volume and is what the pre-existing dedupe endpoint already did; the
    alternative (a normalised-phone column + index) is a migration this feature
    doesn't need. Returns the Lead or None.

    Soft-deleted leads are excluded by default — an archived lead must not
    block its number from being added again — but `include_deleted=True` lets
    create_lead find and revive the archived row instead of spawning a second
    one for the same person.
    """
    from app.models import Lead
    from app.utils.memory_bubble import normalize_phone

    key = normalize_phone(phone)
    if not key:
        return None

    # Archived leads are filtered out globally (see app/database.py), so
    # include_deleted is an explicit opt-back-in rather than an extra filter.
    query = db.query(Lead)
    if include_deleted:
        query = query.execution_options(**{INCLUDE_ARCHIVED_LEADS: True})
    query = query.filter(Lead.org_id == org_id)

    exact = query.filter(Lead.contact_key == key).first()
    if exact is not None:
        return exact

    for lead in query.filter(Lead.phone.isnot(None)).all():
        if normalize_phone(lead.phone) == key:
            return lead
    return None


def _pick_telecaller_for_assignment(db: Session, org_id: str) -> Optional[str]:
    """
    Round-robin lead assignment (LEAD_ASSIGNMENT_SPEC P0-1), implemented as
    least-loaded selection: picks the active telecaller in this org with the
    fewest currently-assigned leads, tie-broken by User.id ascending for
    determinism. This self-corrects if telecallers are added/removed/
    deactivated, unlike a persisted "next up" cursor which can drift out of
    sync.

    Returns None if the org has zero active telecallers — callers should
    leave Lead.assigned_to as NULL in that case (visible to founder/ad_manager
    only until a telecaller becomes active).
    """
    from app.models import User, Lead
    from sqlalchemy import func

    telecallers = (
        db.query(User)
        .filter(User.org_id == org_id, User.role == "telecaller", User.is_active == True)  # noqa: E712
        .order_by(User.id.asc())
        .all()
    )
    if not telecallers:
        return None
    load_counts = dict(
        db.query(Lead.assigned_to, func.count(Lead.id))
        .filter(Lead.org_id == org_id, Lead.assigned_to.isnot(None))
        .group_by(Lead.assigned_to)
        .all()
    )
    return min(telecallers, key=lambda t: (load_counts.get(t.id, 0), t.id)).id


@intel_router.get("/inbox", status_code=status.HTTP_200_OK)
async def get_inbox(
    bucket: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Lead inbox: one card per contact with score, intent bucket, tags + header stats.
    Optional ?bucket=high_intent|new|follow_up|cold filter (the Figma chips).

    Org-scoped: a telecaller only ever sees their own org's leads (previously
    this queried across all orgs — a cross-tenant data leak).

    Per-telecaller scoped (LEAD_ASSIGNMENT_SPEC P0-2), gated behind the
    per-org strict_lead_scoping rollout flag (P0-4): when the org has opted
    in AND the caller is a telecaller, only leads assigned to them (plus
    call-only entries attributed to their own AudioCall.telecaller_id) are
    returned. Founder/ad_manager, and telecallers in orgs that haven't opted
    in yet, keep today's org-wide visibility.
    """
    from app.models import Lead
    from app.utils.lead_intelligence import lead_card, inbox_header

    scoped = _scoping_active(current_user)

    if scoped:
        grouped = _all_analyses_by_contact(db, current_user.org_id, telecaller_id=current_user.id)
        leads = (
            db.query(Lead)
            .filter(Lead.org_id == current_user.org_id, Lead.assigned_to == current_user.id)
            .all()
        )
    else:
        grouped = _all_analyses_by_contact(db, current_user.org_id)
        leads = db.query(Lead).filter(Lead.org_id == current_user.org_id).all()

    by_key: Dict[str, Dict[str, Any]] = {}

    # 1. Saved leads first — so a 'New' lead with no calls still shows up.
    for L in leads:
        analyses = grouped.get(L.contact_key, [])
        by_key[L.contact_key] = lead_card(
            L.contact_key, analyses, name=L.name, phone=L.phone, source=L.source,
            lead_status=L.status, created_at=L.created_at,
        )
        # Customer status, merged onto the card rather than passed through
        # lead_card() — that helper is a pure scoring/presentation function
        # shared with paths that have no Lead row at all (step 2 below), so it
        # has no business knowing about client_since.
        by_key[L.contact_key]["is_client"] = L.client_since is not None
        by_key[L.contact_key]["client_since"] = (
            L.client_since.isoformat() if L.client_since else None
        )
    # 2. Calls that have no Lead row (legacy / imported demo data).
    for key, analyses in grouped.items():
        if key not in by_key:
            by_key[key] = lead_card(key, analyses, name=key.replace("_", " ").title())
            # No Lead row means no client_since to read — say "not a client"
            # explicitly so every card carries the same keys and the app never
            # has to branch on a missing field.
            by_key[key]["is_client"] = False
            by_key[key]["client_since"] = None

    cards = sorted(by_key.values(), key=lambda c: c["lead_score"], reverse=True)
    header = inbox_header(cards)
    if bucket:
        cards = [c for c in cards if c["intent_bucket"] == bucket]
    return {"header": header, "leads": cards}


@router.get("/{call_id}/processing-status", status_code=status.HTTP_200_OK)
async def get_processing_status(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Unified processing stepper state (Figma: Upload -> Transcribe -> Analyse -> Done).

    Computed live from what actually exists in the DB, so the mobile app can poll
    this one endpoint to render the 4-step progress bar after a recording upload.

    Org-scoped (see get_inbox pattern) — previously had no auth or org_id filter.
    """
    from app.models import LeadAnalysis

    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(status_code=404, detail=f"Call {call_id} not found")

    transcript = call.transcript or {}
    has_turns = bool(isinstance(transcript, dict) and transcript.get("turns"))
    transcribe_failed = bool(isinstance(transcript, dict) and transcript.get("error") and not has_turns)
    la = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
    # "not_relevant" is a terminal state alongside "completed" (see get_lead_detail's
    # include_statuses docstring above) — a call the AI analyzer decided wasn't
    # lead-relevant still finished processing. Without this, such calls never
    # reached "done" here and the app polled until its 5-minute client timeout.
    analysed = bool(la and la.status in ("completed", "not_relevant"))
    analysing = bool(la and la.status == "processing")
    analyse_failed = bool(la and la.status == "failed")

    def st(done, active=False):
        return "done" if done else ("active" if active else "pending")

    # Transcribe stage: done if turns exist, failed if transcription errored, else active.
    transcribe_status = "failed" if transcribe_failed else st(has_turns, active=not has_turns)
    # Analyse can only progress once transcription succeeded.
    if not has_turns:
        analyse_status = "pending"
    elif analyse_failed:
        analyse_status = "failed"
    else:
        analyse_status = st(analysed, active=(analysing or not analysed))

    stages = [
        {"key": "upload",     "label": "Upload",     "status": "done"},
        {"key": "transcribe", "label": "Transcribe", "status": transcribe_status},
        {"key": "analyse",    "label": "Analyse",    "status": analyse_status},
        {"key": "done",       "label": "Done",       "status": st(analysed)},
    ]
    done_count = sum(1 for s in stages if s["status"] == "done")
    failed = transcribe_failed or analyse_failed
    current = next((s["key"] for s in stages if s["status"] in ("active", "failed")), "done")
    err = None
    if transcribe_failed:
        err = f"Transcription failed: {transcript.get('error')}"
    elif analyse_failed:
        err = la.error

    return {
        "call_id": call_id,
        "current_stage": current,
        "percent": round(done_count / len(stages) * 100),
        "failed": failed,
        "error": err,
        "stages": stages,
    }


@router.get("/{call_id}/transcript/translate", status_code=status.HTTP_200_OK)
# Cheaper per call than the analysis endpoints (translation, not reasoning) but
# billed all the same, and it's wired to a UI toggle that isn't cached — a user
# flipping "View English" on and off re-bills each time. 60/hour absorbs normal
# toggling across a review session without leaving the loop open.
@limiter.limit("60/hour")
async def get_translated_transcript(
    request: Request,
    call_id: str,
    target: str = "en",
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Return the transcript translated to `target` (default English) — powers the
    Transcript tab "View English" toggle. Detects source language automatically.

    Org-scoped (see get_inbox pattern) — previously had no auth or org_id filter.
    """
    import asyncio
    from app.utils.translation import translate_turns, detect_language, SUPPORTED_LANGS

    call = _guard_call_access(
        db,
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first(),
        current_user,
    )
    if not call:
        raise HTTPException(status_code=404, detail=f"Call {call_id} not found")

    transcript = await _ensure_semantic_speaker_roles(call, db)
    turns = transcript.get("turns", []) if isinstance(transcript, dict) else []
    if not turns:
        raise HTTPException(status_code=404, detail="No transcript turns to translate")

    sample = " ".join(t.get("content", "") for t in turns[:5])
    stored_language = (transcript.get("language") or "").split("-")[0].lower()
    source_lang = (
        stored_language
        if stored_language in SUPPORTED_LANGS and stored_language != "unknown"
        else detect_language(sample)
    )

    if source_lang == target:
        return {"call_id": call_id, "source_lang": source_lang, "target_lang": target,
                "already_in_target": True, "turns": turns}

    translated = await asyncio.to_thread(translate_turns, turns, source_lang, target)
    return {
        "call_id": call_id,
        "source_lang": source_lang,
        "source_lang_name": SUPPORTED_LANGS.get(source_lang, source_lang),
        "target_lang": target,
        "already_in_target": False,
        "turns": translated,
    }


@intel_router.get("/leads/dedupe", status_code=status.HTTP_200_OK)
async def dedupe_lead(
    phone: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Duplicate check for the Add Outbound Lead screen ("already in your leads").
    Registered BEFORE /leads/{contact_key} so 'dedupe' is not captured as a
    contact key.

    This is only the early WARNING — create_lead below rejects the duplicate
    outright, so a telecaller who ignores or never sees this banner (offline,
    a race with a teammate saving the same number) still cannot create a second
    row. Both paths call find_lead_by_phone, so they can never disagree.

    Auth required (see get_inbox pattern) — org_id unconditionally scopes the
    match. There is no evidence anywhere in this codebase that cross-org phone
    matching here was an intentional fraud/spam-detection feature (no such
    comment, docstring, or product doc found) — this was the same
    org-unscoped-by-oversight bug as Lead/MemoryBubble, so it's scoped like
    every other fixed endpoint rather than left alone.
    """
    from app.models import User

    existing = find_lead_by_phone(db, current_user.org_id, phone)
    if existing is None:
        return {"duplicate": False}

    owner = (
        db.query(User).filter(User.id == existing.assigned_to).first()
        if existing.assigned_to
        else None
    )
    return {
        "duplicate": True,
        "contact_key": existing.contact_key,
        "name": existing.name,
        # Who already owns it: without this the warning says "already in your
        # leads" to a telecaller who, under strict scoping, cannot open it —
        # a dead end. Naming the owner turns it into "call Priya", and stays
        # inside the org the caller already belongs to.
        "assigned_to_name": owner.name if owner else None,
        "created_at": existing.created_at.isoformat() if existing.created_at else None,
    }



# ---------------------------------------------------------------------------
# Shared lead-creation core
# ---------------------------------------------------------------------------
#
# Extracted so POST /api/leads (one lead, from a form) and the bulk importer
# (hundreds of rows, from a spreadsheet) apply the SAME rules: phone
# normalisation and the 10-digit floor, the duplicate check, archived-lead
# revival, assignment, and provenance stamping. Two copies of this would drift
# on the first change, and the failure mode is silent — an import quietly
# creating duplicates the single-lead path would have rejected.
#
# It returns an outcome instead of raising, because the importer needs to
# report per-row statuses rather than abort on the first bad row.
# `create_lead` translates those outcomes into the HTTP errors it has always
# returned.


class LeadCreateStatus(str, Enum):
    CREATED = "created"
    RESTORED = "restored"     # an archived lead for this number was revived
    DUPLICATE = "duplicate"   # an active lead already holds this number
    INVALID = "invalid"       # missing name, or an unusable phone number


@dataclass
class LeadCreateResult:
    status: LeadCreateStatus
    lead: Optional[Any] = None
    contact_key: Optional[str] = None
    error: Optional[str] = None
    # On DUPLICATE, who already holds the number — the caller decides whether
    # to surface it (the form does; the importer shows it in the review grid).
    existing_name: Optional[str] = None
    existing_contact_key: Optional[str] = None
    owner_name: Optional[str] = None
    # Set when this row caused a lead to be assigned to someone other than the
    # actor, so the caller can notify — ONE push per telecaller for an import,
    # rather than one per lead.
    notify_user_id: Optional[str] = None


def _create_lead_row(
    db: Session,
    org_id: str,
    actor,
    *,
    name: str,
    phone: str,
    reason: Optional[str] = None,
    source: Optional[str] = None,
    assigned_to: Optional[str] = None,
    commit: bool = True,
) -> LeadCreateResult:
    """Create (or revive) one lead. See the module note above.

    `assigned_to` must already be validated by the caller — this does not
    re-check that the id is an active telecaller in the org, because the
    importer validates it once for a whole batch instead of per row. Pass None
    to fall back to self-assignment (telecaller actor) or round-robin.

    `commit=False` lets the importer flush many rows inside one transaction;
    it still flushes so a duplicate inside the SAME file is caught by the
    unique constraint rather than slipping through the pre-check.
    """
    import uuid as _uuid

    from sqlalchemy.exc import IntegrityError

    from app.models import Lead, User
    from app.utils.memory_bubble import normalize_phone

    name = (name or "").strip()
    if not name:
        return LeadCreateResult(LeadCreateStatus.INVALID, error="Name is required")

    raw_phone = (phone or "").strip()
    if not raw_phone:
        return LeadCreateResult(LeadCreateStatus.INVALID, error="Phone number is required")
    contact_key = normalize_phone(raw_phone)
    if len(contact_key) < 10:
        return LeadCreateResult(
            LeadCreateStatus.INVALID,
            error="Enter a valid phone number (at least 10 digits).",
        )

    existing = find_lead_by_phone(db, org_id, raw_phone, include_deleted=True)
    if existing is not None and existing.deleted_at is None:
        owner = (
            db.query(User).filter(User.id == existing.assigned_to).first()
            if existing.assigned_to
            else None
        )
        return LeadCreateResult(
            LeadCreateStatus.DUPLICATE,
            existing_name=existing.name or "A lead",
            existing_contact_key=existing.contact_key,
            owner_name=owner.name if owner else None,
        )

    if assigned_to is None:
        assigned_to = (
            actor.id
            if getattr(actor, "role", None) == "telecaller"
            else _pick_telecaller_for_assignment(db, org_id)
        )

    notify = assigned_to if assigned_to and assigned_to != actor.id else None

    if existing is not None:
        # Archived lead for this number — revive it rather than insert a
        # duplicate, so every call, transcript and memory bubble already keyed
        # to its contact_key stays attached to the person.
        existing.deleted_at = None
        existing.deleted_by = None
        existing.name = name
        existing.phone = raw_phone
        existing.reason = reason or existing.reason
        existing.source = source or existing.source
        existing.status = "new"
        existing.pipeline_stage = "New"
        existing.assigned_to = assigned_to
        existing.created_by = actor.id
        existing.created_by_role = actor.role
        if commit:
            db.commit()
        else:
            db.flush()
        return LeadCreateResult(
            LeadCreateStatus.RESTORED,
            lead=existing,
            contact_key=existing.contact_key,
            notify_user_id=notify,
        )

    lead = Lead(
        id=str(_uuid.uuid4()),
        contact_key=contact_key,
        name=name,
        phone=raw_phone,
        reason=reason,
        source=source,
        status="new",
        org_id=org_id,
        assigned_to=assigned_to,
        created_by=actor.id,
        created_by_role=actor.role,
    )
    db.add(lead)
    try:
        if commit:
            db.commit()
        else:
            db.flush()
    except IntegrityError as exc:
        db.rollback()
        # Two writes for the same (org_id, contact_key) can both pass the
        # pre-check above and race to INSERT; the loser hits
        # uq_leads_org_contact_key. Inside an import this also catches the same
        # number appearing twice in one file.
        clash = (
            db.query(Lead)
            .filter(Lead.contact_key == contact_key, Lead.org_id == org_id)
            .first()
        )
        if clash:
            return LeadCreateResult(
                LeadCreateStatus.DUPLICATE,
                existing_name=clash.name or "A lead",
                existing_contact_key=clash.contact_key,
            )
        logger.error(
            "create_lead IntegrityError (org=%s assigned_to=%s contact_key=%s): %s",
            org_id, assigned_to, contact_key, getattr(exc, "orig", exc),
        )
        return LeadCreateResult(
            LeadCreateStatus.INVALID,
            error=(
                "Could not save lead due to a data integrity error. Your account may be "
                "out of sync with the database — log out and back in, and if it persists "
                "the org/user records need reseeding."
            ),
        )

    return LeadCreateResult(
        LeadCreateStatus.CREATED,
        lead=lead,
        contact_key=contact_key,
        notify_user_id=notify,
    )


@intel_router.post("/leads", status_code=status.HTTP_201_CREATED)
async def create_lead(
    payload: Dict[str, Any],
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Create a lead (the 'Save Lead' action). Appears in the inbox immediately as
    'New'.

    The rules live in `_create_lead_row` — phone is REQUIRED and is the lead's
    identity, a number already in the org is REJECTED with 409 rather than
    silently merged, and an ARCHIVED lead for that number is revived in place
    so its call history isn't stranded. This endpoint's job is to validate the
    requested owner, then translate that helper's outcome into HTTP.

    Auth required — org_id and provenance are always stamped from the caller's
    own identity, never from the payload.
    """
    from app.models import User

    org_id = current_user.org_id

    # LEAD_ASSIGNMENT_SPEC P0-1: a telecaller creating a lead remains its
    # owner. A founder/ad_manager creating one on behalf of the team must NOT
    # become its telecaller owner; they may name one explicitly (the founder
    # web "Add Lead" form's Assign-to dropdown), and round-robin is the
    # fallback when they don't.
    requested_owner = (payload.get("assigned_to") or "").strip() or None
    if requested_owner and current_user.role == "telecaller":
        # A telecaller handing their own lead to a teammate is a reassignment,
        # which is a founder action (PATCH /leads/{id}/details). Ignoring the
        # field silently would look like it worked.
        raise HTTPException(status_code=403, detail="Only a founder can assign a lead to another telecaller.")
    if requested_owner:
        owner = (
            db.query(User)
            .filter(
                User.id == requested_owner,
                User.org_id == org_id,
                User.role == "telecaller",
                User.is_active == True,  # noqa: E712
            )
            .first()
        )
        if owner is None:
            raise HTTPException(
                status_code=422,
                detail="assigned_to must be an active telecaller on this organisation",
            )

    result = _create_lead_row(
        db, org_id, current_user,
        name=payload.get("name") or "",
        phone=payload.get("phone") or "",
        reason=payload.get("reason"),
        source=payload.get("source"),
        assigned_to=requested_owner,
    )

    if result.status is LeadCreateStatus.INVALID:
        raise HTTPException(status_code=400, detail=result.error)

    if result.status is LeadCreateStatus.DUPLICATE:
        owner_note = (
            f" It is assigned to {result.owner_name}."
            if result.owner_name
            else " It is currently unassigned."
        )
        raise HTTPException(
            status_code=409,
            detail=f"{result.existing_name} already exists with this phone number.{owner_note}",
            headers={"X-Lead-Contact-Key": result.existing_contact_key or ""},
        )

    lead = result.lead
    restored = result.status is LeadCreateStatus.RESTORED
    if restored:
        logger.info(
            "lead.restored id=%s org_id=%s by_user=%s assigned_to=%s",
            lead.id, org_id, current_user.id, lead.assigned_to,
        )
    if result.notify_user_id:
        # messaging.send() is a blocking HTTPS round-trip to Google — called
        # straight from this async handler it parks the whole event loop for
        # every other request in flight. Same to_thread offload the LLM calls
        # in this file already use.
        await asyncio.to_thread(
            send_push_to_user,
            db, result.notify_user_id,
            title="New lead assigned",
            body=f"{lead.name} has been assigned to you",
            data={"type": "lead_assigned", "lead_id": lead.id},
        )
    return {
        "contact_key": result.contact_key,
        "name": lead.name,
        "status": "new",
        "display_id": lead_display_id(current_user.organization.slug, lead.id),
        "created": True,
        "restored": restored,
    }


async def get_lead_detail_for_telecaller(
    contact_key: str,
    db: Session,
    current_user,
):
    """
    Everything the mobile Lead Detail screen needs in one call:
    card summary + memory bubble + call history. Works even for a 'New' lead
    that has no calls yet.

    NOT a directly-routed endpoint — dispatched from dashboard.py's
    `GET /api/leads/{lead_id}`, which is the sole route registered at this
    path shape (see the comment there for why). This function's own
    `@intel_router.get("/leads/{contact_key}")` used to be a SEPARATE route
    at the identical path shape (`/api/leads/{single-segment}`); FastAPI/
    Starlette resolves overlapping path shapes by registration order, and
    since dashboard_router is included before calls.py's intel_router (see
    main.py), that dashboard endpoint silently shadowed this one in
    production — the mobile app's entire Lead Detail screen (and
    `/api/leads/dedupe`, matched by the same wildcard) 404'd. Confirmed live
    via TestClient before this fix. Merging into one dispatching handler,
    keyed on `current_user.role`, is the only way to keep both response
    contracts (this one's mobile shape, dashboard's founder-web shape) alive
    on the one URL both existing, already-released clients call.

    Auth required (see get_inbox pattern) — org_id unconditionally scopes the
    lookup, closing the cross-org contact_key-collision risk that existed
    while this endpoint had an optional-auth fallback. Both the Flutter app
    (HttpApiClient, real login flow) and the web app (authedRequest) already
    call this only when authenticated.

    Per-telecaller scoped (LEAD_ASSIGNMENT_SPEC P0-2), gated behind the
    per-org strict_lead_scoping rollout flag (P0-4) — same "scoped" check as
    get_inbox. When scoped, a lead assigned to a different telecaller 404s
    (not 403) so the response doesn't confirm the lead exists under someone
    else's ownership.
    """
    from app.models import MemoryBubble, Lead, User
    from app.utils.lead_intelligence import lead_card

    org_id = current_user.org_id
    scoped = _scoping_active(current_user)
    # Card summary (lead score/verdict/tags) AND call history both include
    # not_relevant calls now: the analyzer scores every dimension on its own
    # merits even for off-topic calls (a genuine wrong number simply scores low
    # on lead quality rather than being blanked), so those scores are real and
    # should count toward the lead's headline — not be dropped as noise. One
    # query serves both. (This widening is scoped to this endpoint; inbox,
    # dashboard and the scoring rings keep _all_analyses_by_contact's
    # "completed"-only default.)
    history_analyses = _all_analyses_by_contact(
        db, org_id, include_statuses=("completed", "not_relevant"),
        telecaller_id=current_user.id if scoped else None,
    ).get(contact_key, [])
    analyses = history_analyses
    lead_row = (
        db.query(Lead)
        .filter(Lead.contact_key == contact_key, Lead.org_id == org_id)
        .first()
    )
    creator = (
        db.query(User).filter(User.id == lead_row.created_by).first()
        if lead_row and lead_row.created_by
        else None
    )

    if not history_analyses and not lead_row:
        raise HTTPException(status_code=404, detail=f"No lead or calls for contact {contact_key}")

    if scoped and lead_row and lead_row.assigned_to != current_user.id:
        # Don't leak that the lead exists under a different owner — same
        # message/status as the genuine not-found case above.
        raise HTTPException(status_code=404, detail=f"No lead or calls for contact {contact_key}")

    display_name = (lead_row.name if lead_row else None) or contact_key.replace("_", " ").title()
    card = lead_card(
        contact_key, analyses,
        name=display_name,
        source=lead_row.source if lead_row else None,
        lead_status=lead_row.status if lead_row else None,
    )

    bubble_row = (
        db.query(MemoryBubble)
        .filter(MemoryBubble.contact_key == contact_key, MemoryBubble.org_id == org_id)
        .first()
    )
    memory = _serialize_bubble(bubble_row) if bubble_row else None

    # Pre-Call screen brief (opening line / key points / script steps /
    # objection responses / dynamic checklist) — cached on the bubble, only
    # regenerated when a new call has landed since it was last built.
    brief_result = _get_or_build_precall_brief(
        db, org_id, contact_key, bubble_row, lead_row, display_name, card.get("intent_bucket"),
    )

    calls = [
        {
            "call_id": a["call_id"],
            "timestamp": a["timestamp"],
            "score": a.get("agent_total_score"),
            "bant_score": a.get("bant_score"),
            "lead_verdict": a.get("lead_verdict"),
            "analysis_status": a.get("status"),
            # Real per-call sentiment (positive/neutral/negative), not a score
            # proxy — see call_sentiment_label. None for a call with no
            # sentiment signal yet (not yet analyzed, or analysis failed).
            "sentiment": a.get("sentiment_label"),
            # Who placed/uploaded this call. The mobile app uses this to decide
            # which backend calls to surface in *its* "My Calls" log — only the
            # signed-in telecaller's own calls, so merely opening a lead that
            # has someone else's (or an imported) call never adds a phantom.
            "telecaller_id": a.get("telecaller_id"),
            # "auto_detected_*" when the call was picked up without the
            # telecaller going through the app's Call button — the app badges
            # those so a call that appeared on its own is explainable.
            "capture_source": a.get("capture_source"),
            # Recording availability + length, so the app's call history can
            # offer playback only where a recording actually exists.
            "has_audio": a.get("has_audio", False),
            "duration_label": a.get("duration_label"),
        }
        for a in reversed(history_analyses)
    ]
    return {
        **card,
        "phone": lead_row.phone if lead_row else None,
        "reason": lead_row.reason if lead_row else None,
        "status": lead_row.status if lead_row else None,
        # Authoritative kanban stage so the mobile app can READ BACK a stage moved
        # on the web dashboard / another device, not just push its own local one.
        "pipeline_stage": lead_row.pipeline_stage if lead_row else None,
        "memory": memory,
        "calls": calls,
        "pre_call_brief": brief_result["brief"],
        "pre_call_brief_generated_at": brief_result["generated_at"],
        # "ready" | "generating" — a client that wants the brief the moment it
        # lands can re-fetch this endpoint while it says "generating" instead of
        # holding a request open for the ~60-90s the reasoning call takes.
        "pre_call_brief_status": brief_result["status"],
        # Who added this lead. Mostly the telecaller themselves, but when a
        # founder adds one and assigns it out, the person picking up the phone
        # should be able to see where it came from rather than find an
        # unexplained new lead in their list. Null for leads created before
        # provenance was tracked — the app renders nothing rather than guessing.
        "created_by_name": creator.name if creator else None,
        "created_by_role": lead_row.created_by_role if lead_row else None,
        # Customer status — see Lead.client_since. Independent of
        # pipeline_stage, so a reopened deal still reads as a client.
        "is_client": bool(lead_row and lead_row.client_since),
        "client_since": (
            lead_row.client_since.isoformat() if lead_row and lead_row.client_since else None
        ),
        # Newest analysed call in full, so the app's Lead Detail screen can
        # show the recording and that call's AI analysis inline without
        # another round-trip. None when nothing is analysed yet.
        "latest_call": _latest_call_block_from_history(history_analyses),
    }


@intel_router.post("/leads/{contact_key}/pre-call-brief/rebuild", status_code=status.HTTP_200_OK)
async def rebuild_precall_brief(
    contact_key: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Force-regenerate the pre-call brief for a contact — mirrors
    /api/memory/{contact_key}/rebuild for when a telecaller wants a fresh
    script without waiting for a new call to land.

    Per-telecaller scoped the same way as get_lead_detail — without this, any
    telecaller in the org could rebuild (and read back) another telecaller's
    brief just by knowing/guessing a contact_key, even with strict_lead_scoping
    enabled — a cross-telecaller data leak plus an unwanted paid LLM
    regeneration overwriting the real owner's cached brief.
    """
    from app.models import Lead, MemoryBubble
    from app.utils.lead_intelligence import lead_card

    org_id = current_user.org_id
    scoped = _scoping_active(current_user)
    lead_row = (
        db.query(Lead)
        .filter(Lead.contact_key == contact_key, Lead.org_id == org_id)
        .first()
    )
    if scoped and lead_row and lead_row.assigned_to != current_user.id:
        raise HTTPException(status_code=404, detail=f"No lead or calls for contact {contact_key}")
    bubble_row = (
        db.query(MemoryBubble)
        .filter(MemoryBubble.contact_key == contact_key, MemoryBubble.org_id == org_id)
        .first()
    )
    if not lead_row and not bubble_row:
        raise HTTPException(status_code=404, detail=f"No lead or calls for contact {contact_key}")

    history_analyses = _all_analyses_by_contact(
        db, org_id, include_statuses=("completed", "not_relevant"),
        telecaller_id=current_user.id if scoped else None,
    ).get(contact_key, [])
    display_name = (lead_row.name if lead_row else None) or contact_key.replace("_", " ").title()
    intent_bucket = lead_card(contact_key, history_analyses, name=display_name).get("intent_bucket")

    # Invalidate the cache so the brief is regenerated regardless of whether
    # total_calls actually changed. Clearing the SNAPSHOT rather than the brief
    # itself: generation is async now, so nulling pre_call_brief would leave the
    # telecaller staring at an empty script for the ~60-90s it takes to rebuild.
    if bubble_row:
        bubble_row.pre_call_brief_total_calls = None
        db.commit()

    brief_result = _get_or_build_precall_brief(
        db, org_id, contact_key, bubble_row, lead_row, display_name, intent_bucket,
        force=True,
    )
    return {
        "contact_key": contact_key,
        # The brief in hand (the previous one while the rebuild runs) — poll
        # GET /api/leads/{contact_key} until pre_call_brief_status is "ready".
        "pre_call_brief": brief_result["brief"],
        "pre_call_brief_generated_at": brief_result["generated_at"],
        "pre_call_brief_status": brief_result["status"],
    }


# ---------------------------------------------------------------------------
# Outbound recording upload  ->  transcribe -> analyse -> memory  (AI pipeline)
# ---------------------------------------------------------------------------

def _build_and_store_memory(contact_key: str, db: Session, org_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Synchronous memory build + upsert (used by the background orchestrator).

    org_id is passed in by the caller (derived from the triggering call's own
    AudioCall.org_id) since this internal helper has no request/current_user
    context of its own.
    """
    import uuid as _uuid
    from app.models import MemoryBubble
    from app.utils.memory_bubble import build_memory_bubble

    calls = _gather_contact_calls(contact_key, db, org_id)
    if not calls:
        return None
    bubble = build_memory_bubble(contact_key, calls)
    if not bubble:
        return None
    rec = (
        db.query(MemoryBubble)
        .filter(MemoryBubble.contact_key == contact_key, MemoryBubble.org_id == org_id)
        .first()
    )
    if not rec:
        rec = MemoryBubble(id=str(_uuid.uuid4()), contact_key=contact_key, org_id=org_id)
        db.add(rec)
    rec.total_calls = bubble.get("total_calls", len(calls))
    rec.last_call_id = bubble.get("last_call_id")
    rec.last_call_at = _parse_bubble_last_call_at(bubble)
    rec.facts = bubble.get("facts")
    rec.cumulative_bant = bubble.get("cumulative_bant")
    rec.running_verdict = bubble.get("running_verdict")
    rec.sentiment_trend = bubble.get("sentiment_trend")
    rec.open_objections = bubble.get("open_objections")
    rec.pending_commitments = bubble.get("pending_commitments")
    rec.next_call_strategy = bubble.get("next_call_strategy")
    rec.headline = bubble.get("headline")
    db.commit()
    return bubble


def _rebuild_memory_async(call_id: str, org_id: Optional[str]) -> bool:
    """Body of the rebuild_memory task: rebuild the contact's memory bubble on
    its own DB session. True when the bubble is up to date (built, or nothing
    to build), False when the build failed.

    Runs after the orchestrator has already marked the call "done" — the
    request session it used is closed by then, so this opens a fresh one.
    """
    from app.database import SessionLocal
    from app.utils.memory_bubble import contact_key_from_call_id

    contact_key = contact_key_from_call_id(call_id)
    mem_db = SessionLocal()
    try:
        # _build_and_store_memory returns None both for "no analysed calls to
        # summarise" (nothing to do — not a failure worth retrying) and for
        # "the LLM build failed" (is). Tell them apart up front.
        if not _gather_contact_calls(contact_key, mem_db, org_id):
            logger.info(f"Upload {call_id}: memory rebuild skipped — no analysed calls for {contact_key}")
            return True
        bubble = _build_and_store_memory(contact_key, mem_db, org_id)
        if bubble is None:
            logger.warning(f"Upload {call_id}: memory rebuild produced no bubble for {contact_key}")
            return False
        return True
    except Exception as e:
        logger.warning(f"Upload {call_id}: memory rebuild failed: {e}", exc_info=True)
        mem_db.rollback()
        return False
    finally:
        mem_db.close()


def _set_job(call_id: str, *, stage: str, status: str,
             error: Optional[str] = None, audio_path: Optional[str] = None, inc_attempt: bool = False,
             org_id: Optional[str] = None, clear_error: bool = False):
    """Upsert the durable ProcessingJob row — crash-safe pipeline state (see startup recovery).

    `call_id` is the row key: a real call_id for the recording pipeline, or a
    prefixed synthetic key for the memory/brief tasks (see app.workers.tasks).
    `clear_error` wipes a previous attempt's error on success (`error=None`
    means "leave as is", which is what every existing caller relies on).

    Opens and closes its own short-lived session rather than taking a caller's
    `db` — callers used to have to keep one session open for their entire
    pipeline run just so this could piggyback on it (see
    `_process_uploaded_recording`'s docstring for why that mattered), and a
    caller whose own session was left in a bad state by an earlier exception
    could make this call fail right when it's most needed (recording the
    failure).
    """
    import uuid as _uuid
    from app.database import SessionLocal
    from app.models import ProcessingJob
    db = SessionLocal()
    try:
        job = db.query(ProcessingJob).filter(ProcessingJob.call_id == call_id).first()
        if not job:
            job = ProcessingJob(id=str(_uuid.uuid4()), call_id=call_id)
            db.add(job)
        job.stage, job.status = stage, status
        if audio_path:
            job.audio_path = audio_path
        if org_id and not job.org_id:
            job.org_id = org_id
        if clear_error:
            job.error = None
        elif error is not None:
            job.error = error
        if inc_attempt:
            job.attempts = (job.attempts or 0) + 1
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"ProcessingJob update failed for {call_id}: {e}")
    finally:
        db.close()


def _process_uploaded_recording(call_id: str, audio_path: str):
    """
    Body of the process_recording task (app.workers.tasks):
      Transcribe -> save transcript -> run lead analysis -> mark done.
    Memory-bubble rebuild is enqueued as its own task (see
    `_rebuild_memory_async`) rather than run inline — it's bookkeeping for
    future calls with this contact, not something this call's own
    transcript/analysis (what the mobile app is polling for) waits on.
    The mobile app polls /processing-status to render the stepper meanwhile.

    Opens a fresh, SHORT-LIVED db session around each DB touchpoint rather
    than one session for the whole function. Transcription and analysis are
    both network-bound calls to Sarvam/Gemini that can each take from seconds
    to several minutes (map-reduce + token-budget-escalation retries on a
    long call) — holding a session open across that idle time used to tie up
    one of a 15-connection pool (`pool_size=5, max_overflow=10`, see
    `app/database.py`) for the entire pipeline run, so a burst of uploads
    finishing around the same time could starve ordinary request-scoped
    sessions (dashboard reads, other telecallers' uploads) of a connection.
    """
    import uuid as _uuid
    from app.database import SessionLocal
    from app.models import LeadAnalysis
    from app.utils.transcription import transcribe_audio
    from app.utils.lead_analyzer import analyze_call

    try:
        # ---- Stage 0: idempotency + load what the rest of the function needs
        # as plain locals, then close. `org_id` is read once here and reused
        # throughout — it can't change for an existing call.
        db = SessionLocal()
        try:
            # Idempotency: recovery may re-dispatch a job left 'running' by a crash. If the
            # call was already analysed, don't redo the paid transcribe+analysis.
            if db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id,
                                             LeadAnalysis.status == "completed").first():
                _set_job(call_id, stage="done", status="done")
                return
            call = db.query(AudioCall).filter(AudioCall.call_id == call_id).first()
            if not call:
                logger.error(f"Upload orchestrator: call {call_id} vanished")
                return
            org_id = call.org_id
        finally:
            db.close()

        # Supabase-stored audio: the job row holds the durable `supabase://` reference (not a
        # temp path, which wouldn't survive a crash/restart), so resolve a fresh local copy here
        # on every invocation — covers both the first run and any later crash-recovery re-dispatch.
        # No DB session held for this network round-trip.
        local_audio_path = audio_path
        # Set only when local_audio_path is a freshly-downloaded scratch copy
        # (never the durable local-storage path) — see get_audio_file_path's
        # own docstring: "Callers own cleanup of the returned temp file." This
        # was never followed, so every crash-recovery re-resolution of a
        # `supabase://` reference (and every ordinary run in Supabase storage
        # mode) leaked one more temp file — worst for a job that keeps
        # failing and retrying, since it leaks on every attempt.
        is_temp_download = False
        if audio_path and audio_path.startswith("supabase://"):
            from app.utils.s3 import get_storage_manager
            # get_audio_file_path is a blocking Supabase SDK call (list +
            # download) with no timeout of its own — a hung/slow Storage
            # response used to block this whole background thread (and, via
            # the DB-session-lifetime fix above, would otherwise have blocked
            # nothing extra now, but still held up this call's own progress)
            # indefinitely instead of failing into a retryable state. Bound it
            # with a worker thread instead: Python can't forcibly cancel a
            # blocking call, so on timeout we just stop waiting for it — the
            # orphaned thread finishes (or errors) on its own in the background.
            resolver = ThreadPoolExecutor(max_workers=1)
            try:
                local_audio_path = resolver.submit(
                    get_storage_manager().get_audio_file_path, call_id
                ).result(timeout=_SUPABASE_RESOLVE_TIMEOUT_SECONDS)
            except FutureTimeoutError:
                logger.error(
                    f"Upload {call_id}: Supabase Storage resolution timed out after "
                    f"{_SUPABASE_RESOLVE_TIMEOUT_SECONDS}s"
                )
                local_audio_path = None
            finally:
                resolver.shutdown(wait=False)
            is_temp_download = bool(local_audio_path)
            if not local_audio_path:
                logger.error(f"Upload {call_id}: could not resolve audio from Supabase Storage")
                _set_job(call_id, stage="failed", status="failed",
                         error="Could not resolve audio from Supabase Storage")
                return

        _set_job(call_id, stage="transcribe", status="running", inc_attempt=True)

        try:
            # ---- 1. Transcribe (auto-detect language so Sarvam swap-in works later) ----
            # Retry a transient STT failure (Sarvam 5xx surfaces as turns=[] + an error
            # string) a couple times with backoff before giving up — a network blip
            # shouldn't cost the whole recording its analysis. A genuinely silent/empty
            # recording returns no error, so it isn't needlessly retried.
            # No DB session held across this — it's the slow, network-bound part.
            import time as _time
            result = transcribe_audio(local_audio_path, language=None)
            for _attempt in range(2):
                if result.get("turns") or not result.get("error"):
                    break
                logger.warning(f"Upload {call_id}: transient STT failure "
                               f"(attempt {_attempt + 1}): {str(result.get('error'))[:120]} — retrying")
                _time.sleep(2.0 * (_attempt + 1))
                result = transcribe_audio(local_audio_path, language=None)
        finally:
            if is_temp_download and local_audio_path:
                try:
                    os.unlink(local_audio_path)
                except OSError as e:
                    logger.warning(f"Upload {call_id}: could not remove temp audio download: {e}")

        turns = result.get("turns", [])
        transcript_payload = {
            "turns": turns,
            "full_text": result.get("full_text", ""),
            "language": result.get("language", "en"),
            "quality": result.get("quality", "ok"),   # preserve STT quality flag (ok|low|failed)
            "role_mapping": result.get("role_mapping", "semantic_v1"),
            **({"error": result["error"]} if result.get("error") else {}),
        }

        # ---- Persist the transcript, short session ----
        db = SessionLocal()
        try:
            call = db.query(AudioCall).filter(AudioCall.call_id == call_id).first()
            if not call:
                logger.error(f"Upload orchestrator: call {call_id} vanished")
                return
            call.transcript = transcript_payload
            db.commit()
        finally:
            db.close()

        # Guard: if transcription produced nothing, stop here — don't fake-analyse
        # an empty transcript into a misleading "Junk". The stepper will show the
        # transcribe stage as failed.
        if not turns:
            logger.error(f"Upload {call_id}: transcription produced 0 turns "
                         f"(error={result.get('error')}) — skipping analysis")
            _set_job(call_id, stage="transcribe", status="failed",
                     error=f"transcription failed: {result.get('error') or 'no speech was detected in this recording'}")
            return
        logger.info(f"Upload {call_id}: transcribed {len(turns)} turns (lang={result.get('language')})")

        # ---- 2. Prep the LeadAnalysis row + load org context, short session ----
        db = SessionLocal()
        try:
            rec = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
            if not rec:
                rec = LeadAnalysis(id=str(_uuid.uuid4()), call_id=call_id, org_id=org_id)
                db.add(rec)
            elif not rec.org_id:
                rec.org_id = org_id
            rec.status = "processing"
            db.commit()
            org_context = _org_context(db, org_id)
        finally:
            db.close()

        _set_job(call_id, stage="analyse", status="running")

        # No DB session held across analysis — map-reduce LLM calls that can
        # each take from seconds to several minutes on a long/escalating call.
        analysis = analyze_call(transcript_payload, org_context)
        analysis_failed = not analysis
        if analysis_failed:
            # Persist a fully-shaped, all-zero analysis (not NULL fields) so the
            # Score tab still renders all 6 dimensions greyed at 0 with an error
            # banner, instead of 404-ing or showing a blank screen. Status stays
            # 'failed' + error set, and startup recovery can still retry it.
            from app.utils.lead_analyzer import empty_analysis
            analysis = empty_analysis("Automatic analysis failed — tap retry to re-run")
            logger.error(f"Upload {call_id}: analysis failed — persisting zeroed debrief")

        # ---- Persist the analysis, short session ----
        db = SessionLocal()
        try:
            rec = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
            if not rec:
                rec = LeadAnalysis(id=str(_uuid.uuid4()), call_id=call_id, org_id=org_id)
                db.add(rec)
            rec.bant_score = analysis.get("bant_score")
            rec.bant_breakdown = analysis.get("bant_breakdown")
            rec.lead_verdict = analysis.get("lead_verdict")
            rec.lead_verdict_reason = analysis.get("lead_verdict_reason")
            rec.relevance_reason = analysis.get("relevance_reason")
            rec.sentiment_arc = analysis.get("sentiment_arc")
            rec.intent_tags = analysis.get("intent_tags")
            rec.entities = analysis.get("entities")
            rec.call_summary = analysis.get("call_summary")
            rec.key_points = analysis.get("key_points")
            rec.next_steps = analysis.get("next_steps")
            rec.next_action = analysis.get("next_action")
            rec.agent_debrief = analysis.get("agent_debrief")
            if analysis_failed:
                # Fields above are the zeroed placeholder — keep the row terminal-with-data
                # so /score renders greyed bars, but flag it failed so the app shows retry
                # and startup recovery can re-attempt it (idempotent guard at top re-runs it).
                rec.status = "failed"
                rec.error = "Automatic analysis failed"
                db.commit()
                analyse_failed_committed = True
            else:
                rec.status = "completed" if analysis.get("is_relevant", True) else "not_relevant"
                rec.error = None
                db.commit()
                logger.info(f"Upload {call_id}: analysed -> {rec.lead_verdict} (bant {rec.bant_score}, "
                            f"relevant={analysis.get('is_relevant', True)})")
                analyse_failed_committed = False
        finally:
            db.close()

        if analyse_failed_committed:
            # analyze_call swallows the provider exception and returns None; the real
            # cause (e.g. an LLM 429 / depleted credits) is in the server log at
            # ERROR level. Point future debugging there instead of a bare "None".
            _set_job(call_id, stage="analyse", status="failed",
                     error="Analyzer returned None (see logs: reasoning-provider call failed)")
            return

        # ---- 3. Mark done now — the client's poll loop already treats analysis
        # completion (LeadAnalysis.status), not a "memory"/"done" job stage, as
        # terminal, so the transcript/analysis are usable immediately. The memory
        # bubble rebuild below is bookkeeping for *future* calls with this contact,
        # not something this call's own analysis waits on — enqueue it as its own
        # task (own queue, own job row) so it doesn't hold this worker slot (and
        # this call's perceived latency) for the extra 60-90s an LLM-based
        # rebuild can take.
        _set_job(call_id, stage="done", status="done", error=None)
        enqueue(rebuild_memory, call_id, org_id)

    except Exception as e:
        logger.error(f"Upload orchestrator failed for {call_id}: {e}", exc_info=True)
        _set_job(call_id, stage="failed", status="failed", error=str(e)[:500])


def recover_stuck_jobs() -> int:
    """
    Startup crash-recovery: re-ENQUEUE any pipeline job left in queued/running by a
    crash/restart/deploy (under its retry cap). Returns how many were enqueued.

    Nothing runs inline here any more — each job goes back through
    `enqueue()` (a Celery worker with a broker, the bounded eager pool
    without one), so this returns immediately and how many recovered
    pipelines run at once is the worker's concurrency. Rows are routed by
    key prefix (see app.workers.tasks): a recording pipeline is re-run through
    process_recording (idempotent — completed work is never redone); a memory
    rebuild through rebuild_memory; a brief is lazy/on-demand, so a row
    interrupted mid-generation is marked failed and left for the next
    lead-detail open to re-schedule.

    In broker mode only rows stale for longer than the task hard time limit
    are touched (see _RECOVERY_STALE_AFTER_SECONDS): a fresher "running" row
    may be executing on a worker that did not restart.

    If a restart/reload kills a job mid-flight (e.g. `uvicorn --reload` picking
    up a file edit during active local development) with no chance to run its
    own except/finally cleanup, the row is left frozen at
    stage=transcribe/status=running. Once `attempts` hits `max_attempts` this
    function stops retrying it (by design, to cap retries) but previously never
    gave it a terminal status either — it just sat at "running" indefinitely,
    looking like a permanent hang. The block below closes that gap by
    explicitly failing exhausted jobs first.
    """
    from datetime import timezone
    from app.database import SessionLocal
    from app.models import ProcessingJob

    def _is_stale(updated_at: Optional[datetime]) -> bool:
        if is_eager() or updated_at is None:
            return True
        if updated_at.tzinfo is None:  # SQLite hands back naive UTC
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - updated_at
        return age.total_seconds() > _RECOVERY_STALE_AFTER_SECONDS

    db = SessionLocal()
    try:
        exhausted = db.query(ProcessingJob).filter(
            ProcessingJob.status.in_(["queued", "running"]),
            ProcessingJob.attempts >= ProcessingJob.max_attempts,
        ).all()
        for job in exhausted:
            logger.warning(f"Pipeline job {job.call_id} exhausted retries while stuck "
                            f"at stage={job.stage} — marking failed instead of leaving it 'running' forever")
            job.stage, job.status = "failed", "failed"
            job.error = (job.error or "") + " [auto-failed: exhausted retries after being killed mid-flight]"
        if exhausted:
            db.commit()

        # Include 'failed' (under the retry cap) so a transient failure is retried on restart,
        # not stranded forever. The orchestrator is idempotent, so completed work is never redone.
        stuck = db.query(ProcessingJob).filter(
            ProcessingJob.status.in_(["queued", "running", "failed"]),
            ProcessingJob.attempts < ProcessingJob.max_attempts,
        ).all()
        # A "failed" row is by definition not executing anywhere; only
        # queued/running rows need the staleness check in broker mode.
        jobs = [
            (j.call_id, j.audio_path, j.org_id)
            for j in stuck
            if j.status == "failed" or _is_stale(j.updated_at)
        ]
    finally:
        db.close()

    enqueued = 0
    for key, audio_path, org_id in jobs:
        if key.startswith(MEMORY_JOB_PREFIX):
            call_id = key[len(MEMORY_JOB_PREFIX):]
            logger.info(f"Recovering stuck memory rebuild: {call_id}")
            enqueue(rebuild_memory, call_id, org_id)
            enqueued += 1
        elif key.startswith(BRIEF_JOB_PREFIX):
            logger.info(f"Brief job {key} interrupted — marking failed; re-scheduled on next lead open")
            _set_job(key, stage="brief", status="failed", error="interrupted by restart")
        elif audio_path:
            logger.info(f"Recovering stuck pipeline job: {key}")
            enqueue(process_recording, key, audio_path)
            enqueued += 1
    return enqueued


def _parse_call_date(raw: Optional[str]) -> Optional[datetime]:
    """Parses the app's `call_date` (ISO 8601, e.g. from DateTime.toIso8601String())."""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


@router.post("/upload", status_code=status.HTTP_202_ACCEPTED)
# Deliberately the most generous limit here even though it triggers the single
# biggest cost line (Sarvam STT, ~Rs.45/hr of audio): this is the app's core
# loop, and a telecaller genuinely uploads one recording per call all day. The
# limiter keys on client IP, so a whole office behind one NAT shares this
# bucket — 200/hour has to cover the whole floor's shift, not one handset.
# It still stops an unattended script from feeding the transcriber non-stop.
@limiter.limit("200/hour")
async def upload_recording(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    phone: Optional[str] = Form(None),
    source: Optional[str] = Form(None),
    call_date: Optional[str] = Form(None),
    contact_key_override: Optional[str] = Form(None),
    capture_source: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Outbound flow: upload a previous call recording. We store it, create the call
    record, and kick off transcribe -> analyse -> memory in the background.
    Returns immediately with a call_id; the app polls /{call_id}/processing-status.

    BACKEND: pair this with your Lead row — pass `phone` as the contact key and
    link the returned call_id to the lead.

    Auth required (see get_inbox pattern) — previously optional with a comment
    saying "the Flutter app doesn't send one yet"; confirmed this session that
    it always does now, so this closes the last spot where a call could land
    with org_id=None (invisible to the org's own inbox/dashboards).

    Duplicate-upload guard: hashes the uploaded bytes and, if an identical
    recording from the same org already landed (at ANY time), returns that
    existing call_id instead of creating a second Lead/AudioCall/ProcessingJob.
    Real audio recordings are never byte-identical, so an identical hash always
    means the same file re-sent — this makes the mobile upload OUTBOX safe: a
    retry hours or a day later (after the app was offline) still dedupes instead
    of double-creating the call. Previously the guard only covered a 10-minute
    window, so a delayed retry produced a duplicate.
    """
    import hashlib
    import uuid as _uuid
    from app.models import Lead, ProcessingJob
    from sqlalchemy.exc import IntegrityError
    from app.utils.s3 import get_storage_manager
    from app.utils.memory_bubble import slugify_contact, normalize_phone

    manager = get_storage_manager()

    org_id = current_user.org_id
    telecaller_id = current_user.id

    file_bytes = await _read_upload_capped(file)

    # A 0-byte upload (client crash mid-write, a picker returning an empty
    # file) used to sail through: it hashes and stores fine, then fails only
    # deep inside transcription — and every SUBSEQUENT 0-byte upload from the
    # same org silently "deduplicates" against it via content_hash forever
    # (sha256(b"") is a fixed, well-known digest), permanently masking a
    # client-side recording bug instead of ever surfacing an error again.
    if not file_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The uploaded recording is empty.",
        )

    # Reject an unsupported format up front instead of letting it run the full
    # storage -> transcription pipeline only to die deep inside as an opaque
    # "failed" status with no actionable message for the telecaller.
    upload_ext = os.path.splitext(file.filename or "")[1].lstrip(".").lower()
    if upload_ext and upload_ext not in _ALLOWED_UPLOAD_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Unsupported recording format '.{upload_ext}'. Expected one "
                f"of: {', '.join(sorted(_ALLOWED_UPLOAD_EXTENSIONS))}."
            ),
        )

    # A file with an audio extension but a body that isn't actually that
    # format (e.g. a screenshot renamed to "recording.mp3") used to sail
    # through the extension check above and fail only deep inside the
    # transcription job, minutes later.
    if upload_ext and not _looks_like_audio(file_bytes, upload_ext):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"This file doesn't look like a valid .{upload_ext} recording.",
        )

    content_hash = hashlib.sha256(file_bytes).hexdigest()

    existing = (
        db.query(AudioCall)
        .filter(
            AudioCall.org_id == org_id,
            AudioCall.content_hash == content_hash,
        )
        .order_by(AudioCall.created_at.desc())
        .first()
    )
    if existing:
        logger.info(f"Duplicate upload detected (hash={content_hash[:12]}...) — "
                     f"returning existing call {existing.call_id} instead of re-processing")
        existing_job = (
            db.query(ProcessingJob)
            .filter(ProcessingJob.call_id == existing.call_id)
            .order_by(ProcessingJob.created_at.desc())
            .first()
        )
        if existing_job and existing_job.status == "done":
            response_status, message = "done", "Duplicate of an already-processed recording."
        elif existing_job and existing_job.status == "failed":
            response_status, message = "failed", "Duplicate of a recording whose processing previously failed."
        else:
            response_status, message = "processing", "Duplicate of a recently-uploaded recording — already being processed."
        return {
            "call_id": existing.call_id,
            "status": response_status,
            "name": name,
            "phone": phone,
            "source": source,
            "message": message,
        }

    # Build a stable, readable call_id (mirrors import_audio convention). When
    # uploading to an EXISTING lead, the app sends that lead's real
    # contact_key as contact_key_override — using it verbatim (instead of
    # re-deriving from `name`) is what makes the uploaded call attach to that
    # lead's history. Falling back to slugify_contact(name) here silently
    # attached the call to a different (often brand-new) Lead row whenever
    # the display name didn't slugify back to the original contact_key —
    # e.g. after a local name edit — which is why the recording never showed
    # up in the lead's history.
    # contact_key priority: an explicit override (attaching to a known lead) wins;
    # otherwise the normalised PHONE is the canonical key (stable across name edits
    # and same-name collisions); only when neither exists do we fall back to a name
    # slug. This is what lets an auto-captured call that now sends `phone` group
    # correctly with the lead's other calls and its memory bubble.
    # contact_key_override is client-supplied and flows straight into call_id,
    # which local storage later uses as a filesystem path component — strip
    # anything but safe identifier characters so a value like "../../etc" can't
    # escape the intended storage directory (path traversal).
    safe_override = re.sub(r"[^a-zA-Z0-9_-]", "", (contact_key_override or "").strip())
    slug = safe_override or normalize_phone(phone) or slugify_contact(name or "lead")
    call_id = f"call_{slug}_{_uuid.uuid4().hex[:8]}"

    # Upsert a Lead row so this contact shows in the inbox with its details.
    # Org-scoped: contact_key is only unique per-org (see uq_leads_org_contact_key),
    # so an unscoped lookup here could match — or fail to match — another org's lead.
    # Archived leads are included in this lookup (unlike everywhere else — see
    # app/database.py). The (org_id, contact_key) unique constraint still
    # covers an archived row, so skipping it here would take the INSERT branch
    # below, hit that constraint, and fail the upload with a 500 for a contact
    # the founder merely archived. Reviving it is also the right outcome on its
    # own terms: a real call just happened with this person.
    lead = (
        db.query(Lead)
        .execution_options(**{INCLUDE_ARCHIVED_LEADS: True})
        .filter(Lead.contact_key == slug, Lead.org_id == org_id)
        .first()
    )
    # A cached contact_key_override can go stale (the lead was merged, renamed,
    # or deleted since the client last fetched it). Blindly creating a new Lead
    # under that stale key would spawn an orphan disconnected from the
    # contact's real history — the exact "call never shows up" symptom this
    # override exists to prevent. Fall back to the phone-based lookup before
    # giving up and creating a new lead.
    if lead is None and safe_override:
        phone_slug = normalize_phone(phone)
        if phone_slug and phone_slug != slug:
            phone_lead = (
                db.query(Lead)
                .execution_options(**{INCLUDE_ARCHIVED_LEADS: True})
                .filter(Lead.contact_key == phone_slug, Lead.org_id == org_id)
                .first()
            )
            if phone_lead is not None:
                lead = phone_lead
                slug = phone_slug
    # LEAD_ASSIGNMENT_SPEC P0-1: a telecaller uploading a call remains the
    # lead's owner (self-assignment, as today). A founder/ad_manager (or any
    # future role) uploading on behalf of the team must NOT become the
    # telecaller owner — round-robin assign instead. Assignment is sticky: an
    # already-assigned lead's owner is never overwritten by this logic — only
    # used to fill in an assignment that's still NULL. (Note: AudioCall.telecaller_id
    # below is a different field — "who placed/uploaded this call" — and always
    # stamps current_user.id regardless of role.)
    if not lead:
        assigned_to = (
            telecaller_id
            if current_user.role == "telecaller"
            else _pick_telecaller_for_assignment(db, org_id)
        )
        lead = Lead(id=str(_uuid.uuid4()), contact_key=slug, name=name, phone=phone,
                    source=source, status="contacted", org_id=org_id, assigned_to=assigned_to,
                    # Provenance: an auto-captured recording is how most leads
                    # actually enter the system, so "added by" has to be
                    # answerable here too, not only on the Save Lead form.
                    created_by=current_user.id, created_by_role=current_user.role)
        db.add(lead)
    else:
        lead.phone = phone or lead.phone
        lead.source = source or lead.source
        lead.status = "contacted"
        lead.org_id = lead.org_id or org_id
        if lead.deleted_at is not None:
            # Archived, but a call just happened with this person — bring the
            # lead back rather than log the call against something invisible.
            # Provenance is left untouched: whoever originally added the lead
            # still added it; an inbound call isn't an "add" event.
            logger.info(
                "lead.revived_by_call id=%s org_id=%s call_by=%s",
                lead.id, org_id, current_user.id,
            )
            lead.deleted_at = None
            lead.deleted_by = None
        if lead.assigned_to is None:
            lead.assigned_to = (
                telecaller_id
                if current_user.role == "telecaller"
                else _pick_telecaller_for_assignment(db, org_id)
            )
    try:
        db.commit()
    except IntegrityError:
        # Two near-simultaneous uploads for a brand-new contact (double-tap,
        # or an outbox retry racing a slow first attempt) can both pass the
        # "no existing lead" check above and both try to INSERT for the same
        # (org_id, contact_key) — unlike create_lead, which already handles
        # this exact race, this commit was unguarded and the loser's
        # IntegrityError propagated as a bare 500. Re-query and reuse the
        # row that won instead, same as create_lead.
        db.rollback()
        lead = db.query(Lead).filter(Lead.contact_key == slug, Lead.org_id == org_id).first()
        if lead is None:
            raise HTTPException(status_code=500, detail="Could not save lead due to a data integrity error.")

    # Persist the upload to a temp file, then into local storage.
    # (file_bytes was already read above, into the hash — write that same
    # buffer here rather than re-reading the UploadFile stream, which would
    # come back empty the second time.)
    # The temp file exists only to hand the bytes to the storage manager; it
    # is unlinked in the `finally` below. It used to be left behind on every
    # upload (audit finding #10) because the Supabase branch pointed the
    # pipeline at it. The pipeline is now given the DURABLE reference in
    # every mode — a Celery worker is a different process (on Render, a
    # different container) and cannot see this file at all.
    suffix = os.path.splitext(file.filename or "")[1] or ".mp3"
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    try:
        tmp.write(file_bytes)
        tmp.close()
        audio_url = manager.save_audio_file(tmp.name, call_id)
        if not audio_url:
            raise HTTPException(status_code=500, detail="Failed to store audio file")

        # Create the call record up front (transcript fills in via background task)
        call = AudioCall(
            call_id=call_id,
            org_id=org_id,
            telecaller_id=telecaller_id,
            timestamp=_parse_call_date(call_date) or datetime.utcnow(),
            transcript={"turns": []},
            audio_file_url=audio_url,
            content_hash=content_hash,
            capture_source=(
                capture_source if capture_source in _CAPTURE_SOURCES else None
            ),
        )
        db.add(call)
        try:
            db.commit()
        except IntegrityError:
            # Two near-simultaneous uploads of the identical file both passed the
            # "no existing hash" check above and both reached this INSERT — the
            # `uq_audio_calls_org_content_hash` constraint catches what that
            # check's own race window couldn't. Same shape as the Lead race
            # handled just above: rollback, re-query the row that won, and
            # return its call_id instead of dispatching a second paid
            # transcribe+analyse pipeline run for the same recording. (The
            # audio bytes this request already wrote to storage under the
            # losing call_id are an orphaned object now — a minor storage-cost
            # cleanup, not a correctness issue.)
            db.rollback()
            winner = (
                db.query(AudioCall)
                .filter(AudioCall.org_id == org_id, AudioCall.content_hash == content_hash)
                .order_by(AudioCall.created_at.desc())
                .first()
            )
            if winner is None:
                raise HTTPException(
                    status_code=500,
                    detail="Could not save the recording due to a data integrity error.",
                )
            logger.info(f"Duplicate upload race detected (hash={content_hash[:12]}...) — "
                        f"returning existing call {winner.call_id} instead of re-processing")
            return {
                "call_id": winner.call_id,
                "status": "processing",
                "name": name,
                "phone": phone,
                "source": source,
                "message": "Duplicate of a recently-uploaded recording — already being processed.",
            }

        # The audio reference the pipeline (and crash recovery) works from.
        # Supabase: the durable `supabase://` URL — _process_uploaded_recording
        # downloads a fresh local copy on every invocation and cleans it up.
        # Local storage: the on-disk copy the storage manager just wrote.
        # (STORAGE_MODE=local therefore only works with an in-process worker or
        # a volume shared with the worker container.)
        if settings.storage_mode == "supabase":
            pipeline_path = audio_url
        else:
            pipeline_path = manager.get_audio_file_path(call_id) or audio_url
        _set_job(call_id, stage="queued", status="queued", audio_path=pipeline_path, org_id=org_id)
        enqueue(process_recording, call_id, pipeline_path, background_tasks=background_tasks)

        return {
            "call_id": call_id,
            "status": "processing",
            "name": name,
            "phone": phone,
            "source": source,
            "message": "Recording received. Transcription and AI analysis started.",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Upload failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        try:
            os.unlink(tmp.name)
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning(f"Upload {call_id}: could not remove temp upload file {tmp.name}: {e}")


@intel_router.get("/telecaller/score", status_code=status.HTTP_200_OK)
async def get_telecaller_score(
    window_days: int = 7,
    scope: str = "me",
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """
    Telecaller rolling performance + trend (the Score tab numbers).

    scope: "me" (default) = ONLY the caller's own calls, so a telecaller sees
    their own performance rather than the whole org's blended numbers. "team" =
    the org-wide aggregate (previous behaviour) for a founder/lead comparison.
    Calls now carry telecaller_id (stamped on upload), so this is a real
    per-agent slice — resolving the long-standing "filter by agent_id once calls
    carry an agent" TODO.

    Auth required (see get_inbox pattern) — org-scoped via current_user.org_id.
    """
    from app.utils.lead_intelligence import telecaller_score

    if scope == "team" and current_user.role not in ("founder", "admin"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Only a founder/admin can view team-wide scope")
    window_days = max(1, window_days)  # 0/negative would silently mean "all time"
    telecaller_id = None if scope == "team" else current_user.id
    grouped = _all_analyses_by_contact(db, current_user.org_id, telecaller_id=telecaller_id)
    calls: List[Dict[str, Any]] = []
    for analyses in grouped.values():
        calls.extend(analyses)
    return telecaller_score(calls, window_days=window_days)


@intel_router.post("/translate", status_code=status.HTTP_200_OK)
async def translate_texts(payload: Dict[str, Any], current_user=Depends(_get_current_user)):
    """
    Translate a batch of UI strings → powers the Score / AI-Summary "View English" toggle.
    Body: {"texts": ["...", ...], "target": "en"}. Returns {"texts": [...]} index-aligned.

    Auth required — this fans out to the paid Sarvam translation API, so an
    unauthenticated version of this endpoint was an open cost-abuse/DoS vector.
    """
    from app.utils.translation import translate_strings
    texts = payload.get("texts") or []
    target = payload.get("target") or "en"
    if not isinstance(texts, list) or not texts:
        return {"texts": []}
    if len(texts) > 200:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Too many texts in one request (max 200)")
    translated = await asyncio.to_thread(translate_strings, [str(t) for t in texts], target)
    return {"texts": translated}
