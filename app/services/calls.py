"""Calls: upload, CRUD, audio and transcript access, processing status.

Owns:
  * per-call access (`may_see_call`, `guard_call_access`, `require_call`) —
    a scoped telecaller sees their own calls and calls on their leads; a call
    outside that 404s (never 403: 403 confirms the call exists);
  * `upload_recording` — validate, dedupe by content hash, upsert the lead,
    `get_storage().put(...)` the bytes (no temp file), create the AudioCall
    and ProcessingJob rows, enqueue the pipeline;
  * audio serving through the Storage protocol (dispatch on the row's own URL
    scheme, never on STORAGE_MODE), speaker-role repair, translation;
  * the four-step processing stepper the mobile app polls.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import uuid
from datetime import datetime
from io import BytesIO
from typing import Any, BinaryIO, Dict, Iterator, List, Optional, Tuple

from fastapi import BackgroundTasks, HTTPException, UploadFile, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import INCLUDE_ARCHIVED_LEADS
from app.models import AudioCall, Lead, LeadAnalysis, ProcessingJob
from app.services.leads_intel import (
    assigned_contact_keys,
    contact_key_for,
    lead_for_call,
    pick_telecaller_for_assignment,
    scoping_active,
)
from app.services.pipeline import set_job
from app.storage import (
    AudioNotFound,
    Resolved,
    StorageBackendRemoved,
    StorageError,
    StorageNotConfigured,
    UnsupportedScheme,
    content_type_for,
    detect_audio_format,
    get_storage,
    resolve as resolve_audio,
)
from app.storage.formats import KNOWN_EXTENSIONS, normalize_extension
from app.utils.memory_bubble import normalize_phone, slugify_contact
from app.workers.dispatch import enqueue
from app.workers.tasks import process_recording

logger = logging.getLogger(__name__)

# Extensions the OEM dialer folder-scan can hand us, plus the common
# container/codec aliases. Anything else is rejected at upload time.
ALLOWED_UPLOAD_EXTENSIONS = {
    "mp3", "mpeg", "m4a", "wav", "aac", "ogg", "flac", "amr", "3gp", "mp4",
}

# How an uploaded recording reached us. An unknown value is stored as NULL,
# not rejected: it is an analytics label, and the call must still transcribe.
CAPTURE_SOURCES = {
    "app_call", "auto_detected_realtime", "auto_detected_backfill", "manual_upload",
}

# A real call recording is minutes of compressed audio — a few MB at most.
MAX_UPLOAD_BYTES = 200 * 1024 * 1024

NOT_FOUND = "Call with ID {call_id} not found"


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------

def may_see_call(db: Session, call: AudioCall, current_user) -> bool:
    """My call, or a call on my lead. A lead assigned to me can hold calls
    someone else placed (a founder uploading on my behalf, a reassignment),
    and lead detail lists that whole history — filtering on telecaller_id
    alone would render those rows and then 404 on tap."""
    if not scoping_active(current_user):
        return True
    if call.telecaller_id == current_user.id:
        return True
    return contact_key_for(db, call) in assigned_contact_keys(db, current_user)


def guard_call_access(db: Session, call: Optional[AudioCall], current_user) -> Optional[AudioCall]:
    """404 (never 403) when a telecaller reaches a call outside their own leads."""
    if call is not None and not may_see_call(db, call, current_user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NOT_FOUND.format(call_id=call.call_id))
    return call


def load_call(db: Session, call_id: str, current_user) -> Optional[AudioCall]:
    """The caller's org's call, access-checked; None when absent."""
    call = (
        db.query(AudioCall)
        .filter(AudioCall.call_id == call_id, AudioCall.org_id == current_user.org_id)
        .first()
    )
    return guard_call_access(db, call, current_user)


def require_call(db: Session, call_id: str, current_user, *, detail: Optional[str] = None) -> AudioCall:
    """`load_call`, raising 404 with the endpoint's own wording when absent."""
    call = load_call(db, call_id, current_user)
    if call is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=detail or NOT_FOUND.format(call_id=call_id))
    return call


def _require_may_modify(call: AudioCall, current_user, verb: str) -> None:
    if call.telecaller_id != current_user.id and current_user.role not in ("founder", "admin"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=f"Not authorized to {verb} this call")


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------

def _org_calls(db: Session, current_user):
    """The bulk (list/count) surfaces are founder-web; a scoped telecaller
    sees only calls they placed — an aggregate has no single lead to attribute."""
    query = db.query(AudioCall).filter(AudioCall.org_id == current_user.org_id)
    if scoping_active(current_user):
        query = query.filter(AudioCall.telecaller_id == current_user.id)
    return query


def count_calls(db: Session, current_user) -> int:
    return _org_calls(db, current_user).count()


def list_calls(db: Session, current_user, *, skip: int = 0, limit: int = 100) -> List[AudioCall]:
    return _org_calls(db, current_user).order_by(AudioCall.created_at.desc()).offset(skip).limit(limit).all()


def update_call(db: Session, call: AudioCall, current_user, update_data: Dict[str, Any]) -> AudioCall:
    _require_may_modify(call, current_user, "modify")
    for field, value in update_data.items():
        setattr(call, field, value)
    try:
        db.commit()
        db.refresh(call)
    except Exception as e:  # noqa: BLE001 — surfaced as the 500 the client always got
        db.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail=f"Failed to update call: {str(e)}")
    return call


def delete_call(db: Session, call: AudioCall, current_user) -> None:
    _require_may_modify(call, current_user, "delete")
    try:
        db.delete(call)
        db.commit()
    except Exception as e:  # noqa: BLE001
        db.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail=f"Failed to delete call: {str(e)}")


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------

def ingest_external_audio(url: str, call_id: str) -> str:
    """Rows from before object storage hold a plain http(s) URL: fetch it once
    into the configured backend and return the new storage URL."""
    import requests

    try:
        response = requests.get(url, timeout=30)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise StorageError(f"could not fetch external audio {url}: {exc}") from exc
    data = response.content
    ext = detect_audio_format(data[:16])
    return get_storage().put(call_id, data, ext=ext, content_type=content_type_for(ext))


def resolve_call_audio(call: AudioCall, db: Session) -> Resolved:
    """The stored object behind `call.audio_file_url`, dispatched on the URL's
    own scheme; an http(s) row is ingested into storage and repointed."""
    url = call.audio_file_url
    try:
        return resolve_audio(url)
    except StorageBackendRemoved:
        raise
    except UnsupportedScheme:
        if not url.startswith(("http://", "https://")):
            raise
    call.audio_file_url = ingest_external_audio(url, call.call_id)
    db.commit()
    return resolve_audio(call.audio_file_url)


def signed_audio_url(call: AudioCall) -> Optional[str]:
    """Short-lived direct URL (Supabase only), else None — clients fall back
    to GET /{call_id}/audio when it is null."""
    if not call.audio_file_url:
        return None
    try:
        return resolve_audio(call.audio_file_url).signed_url()
    except StorageError:
        return None


def audio_missing_detail(call_id: str, audio: Resolved) -> str:
    if audio.storage.scheme == "local":
        return (
            f"Audio file not found for call {call_id}. This recording was stored on a "
            "machine that ran the backend locally and was never uploaded to shared "
            "storage — it isn't reachable from this server."
        )
    return f"Audio file not found for call {call_id}"


def resolve_audio_for_download(call: AudioCall, db: Session) -> Resolved:
    """`resolve_call_audio` with storage failures mapped to the HTTP contract."""
    call_id = call.call_id
    if not call.audio_file_url:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="No audio file URL available for this call")
    try:
        return resolve_call_audio(call, db)
    except StorageBackendRemoved as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))
    except UnsupportedScheme:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail=f"Unrecognised audio URL for call {call_id}")
    except StorageError as exc:
        logger.error("Error processing audio for call %s: %s", call_id, exc)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail=f"Failed to process audio file: {exc}")


def open_audio_stream(audio: Resolved, call_id: str) -> BinaryIO:
    try:
        return audio.open()
    except AudioNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=audio_missing_detail(call_id, audio))
    except StorageNotConfigured as exc:
        logger.error("Cannot serve Supabase-stored audio for call %s: %s", call_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Audio is stored in Supabase Storage but this server isn't configured to reach it: {exc}",
        )
    except StorageError as exc:
        logger.error("Error serving audio for call %s: %s", call_id, exc)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail=f"Failed to serve audio file: {exc}")


def stream_length(stream) -> Optional[int]:
    if isinstance(stream, BytesIO):
        return len(stream.getbuffer())
    try:
        return os.fstat(stream.fileno()).st_size
    except (OSError, ValueError, AttributeError):
        return None


_RANGE_RE = re.compile(r"\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*$", re.IGNORECASE)


def parse_range(header: Optional[str], size: Optional[int]) -> Optional[Tuple[int, int]]:
    """One `Range: bytes=` span resolved against `size`, as (first, last) inclusive.

    Returns None — meaning "serve the whole object" — when there is no header,
    when the size is unknown, and for anything we deliberately don't implement
    (another unit, a malformed value, or a multi-range request, which RFC 9110
    explicitly allows a server to answer with the full representation).

    Raises 416 for a well-formed range that starts past the end of the object.
    """
    if not header or size is None:
        return None
    match = _RANGE_RE.match(header)
    if not match:
        return None
    first, last = match.group(1), match.group(2)
    if not first and not last:
        return None
    if not first:
        # Suffix form `bytes=-N`: the final N bytes.
        suffix = int(last)
        if suffix <= 0:
            return None
        start, end = max(0, size - suffix), size - 1
    else:
        start = int(first)
        end = size - 1 if not last else min(int(last), size - 1)
    if start >= size or start > end:
        raise HTTPException(
            status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE,
            detail="Requested range not satisfiable",
            headers={"Content-Range": f"bytes */{size}"},
        )
    return start, end


def iter_stream(
    stream,
    chunk_size: int = 64 * 1024,
    *,
    start: int = 0,
    end: Optional[int] = None,
) -> Iterator[bytes]:
    """The object's bytes, or just `[start, end]` inclusive for a 206. Closes
    the stream either way."""
    with stream:
        if start:
            stream.seek(start)
        remaining = None if end is None else end - start + 1
        while True:
            want = chunk_size if remaining is None else min(chunk_size, remaining)
            if want <= 0:
                return
            chunk = stream.read(want)
            if not chunk:
                return
            if remaining is not None:
                remaining -= len(chunk)
            yield chunk


def call_header(db: Session, call: AudioCall, current_user) -> Dict[str, Any]:
    """Minimal who/when/how-long for the Call Analysis title bar."""
    from app.models import User

    lead = lead_for_call(db, call, current_user.org_id)
    telecaller = db.query(User).filter(User.id == call.telecaller_id).first() if call.telecaller_id else None
    turns = (call.transcript or {}).get("turns", []) if isinstance(call.transcript, dict) else []
    return {
        "call_id": call.call_id,
        "lead_id": lead.id if lead else None,
        "lead_name": lead.name if lead and lead.name else contact_key_for(db, call),
        "telecaller_name": telecaller.name if telecaller else None,
        "timestamp": call.timestamp.isoformat() if call.timestamp else None,
        "duration_label": turns[-1].get("timestamp") if turns else None,
        "audio_url": signed_audio_url(call),
    }


# ---------------------------------------------------------------------------
# Transcript
# ---------------------------------------------------------------------------

def ensure_semantic_speaker_roles(call: AudioCall, db: Session) -> Dict[str, Any]:
    """One-time role repair for transcripts stored with the old first-speaker
    rule. Only "first_speaker_fallback_v1" (classification never ran) is
    eligible — a low-confidence semantic pass is not re-run per view."""
    from app.utils.sarvam import ROLE_MAPPING_VERSION, reclassify_transcript_roles

    transcript = dict(call.transcript or {}) if isinstance(call.transcript, dict) else {}
    if str(transcript.get("role_mapping") or "").startswith(ROLE_MAPPING_VERSION):
        return transcript
    turns = transcript.get("turns") or []
    speaker_ids = {t.get("speaker_id") for t in turns if isinstance(t, dict) and t.get("speaker_id") is not None}
    if len(speaker_ids) < 2:
        return transcript
    try:
        transcript["turns"] = reclassify_transcript_roles(turns)
        transcript["role_mapping"] = ROLE_MAPPING_VERSION
        call.transcript = transcript
        db.commit()
    except Exception as exc:  # noqa: BLE001 — a repair failure must not fail the read
        db.rollback()
        logger.warning("Could not repair speaker roles for %s: %s", call.call_id, exc)
    return transcript


def translated_transcript(call: AudioCall, db: Session, target: str = "en") -> Dict[str, Any]:
    """The transcript in `target`, detecting the source language."""
    from app.utils.translation import SUPPORTED_LANGS, detect_language, translate_turns

    transcript = ensure_semantic_speaker_roles(call, db)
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
        return {"call_id": call.call_id, "source_lang": source_lang, "target_lang": target,
                "already_in_target": True, "turns": turns}
    return {
        "call_id": call.call_id,
        "source_lang": source_lang,
        "source_lang_name": SUPPORTED_LANGS.get(source_lang, source_lang),
        "target_lang": target,
        "already_in_target": False,
        "turns": translate_turns(turns, source_lang, target),
    }


# ---------------------------------------------------------------------------
# Processing status (the mobile stepper)
# ---------------------------------------------------------------------------

def processing_status(db: Session, call: AudioCall) -> Dict[str, Any]:
    """Upload -> Transcribe -> Analyse -> Done, computed live from what exists."""
    transcript = call.transcript or {}
    has_turns = bool(isinstance(transcript, dict) and transcript.get("turns"))
    transcribe_failed = bool(isinstance(transcript, dict) and transcript.get("error") and not has_turns)
    la = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call.call_id).first()
    analysed = bool(la and la.status in ("completed", "not_relevant"))
    analysing = bool(la and la.status == "processing")
    analyse_failed = bool(la and la.status == "failed")

    def st(done, active=False):
        return "done" if done else ("active" if active else "pending")

    transcribe_status = "failed" if transcribe_failed else st(has_turns, active=not has_turns)
    if not has_turns:
        analyse_status = "pending"
    elif analyse_failed:
        analyse_status = "failed"
    else:
        analyse_status = st(analysed, active=(analysing or not analysed))

    stages = [
        {"key": "upload", "label": "Upload", "status": "done"},
        {"key": "transcribe", "label": "Transcribe", "status": transcribe_status},
        {"key": "analyse", "label": "Analyse", "status": analyse_status},
        {"key": "done", "label": "Done", "status": st(analysed)},
    ]
    done_count = sum(1 for s in stages if s["status"] == "done")
    current = next((s["key"] for s in stages if s["status"] in ("active", "failed")), "done")
    # Shown to people as is. The provider's own error stays in the row and log.
    err = None
    if transcribe_failed:
        err = "The recording could not be transcribed."
    elif analyse_failed:
        err = "The call could not be analysed."
    return {
        "call_id": call.call_id,
        "current_stage": current,
        "percent": round(done_count / len(stages) * 100),
        "failed": transcribe_failed or analyse_failed,
        "error": err,
        "stages": stages,
    }


# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------

def read_upload_capped(file: UploadFile, max_bytes: int = MAX_UPLOAD_BYTES) -> bytes:
    """Read an UploadFile in 1MB chunks, aborting with 413 as soon as the cap
    is exceeded — never buffering an unbounded body first."""
    chunks = []
    total = 0
    while True:
        chunk = file.file.read(1024 * 1024)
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


def looks_like_audio(file_bytes: bytes, ext: str) -> bool:
    """Magic-byte sniff for the formats that have one. Extensions without a
    reliable signature (aac, amr, 3gp) pass on extension alone."""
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
    return True


def parse_call_date(raw: Optional[str]) -> Optional[datetime]:
    """The app's `call_date` (ISO 8601, e.g. DateTime.toIso8601String())."""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _validate_upload(file_bytes: bytes, filename: Optional[str]) -> str:
    """400 for an empty body, an unsupported extension, or a body that is not
    the format its extension claims. Returns the extension to store under."""
    if not file_bytes:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The uploaded recording is empty.")
    upload_ext = os.path.splitext(filename or "")[1].lstrip(".").lower()
    if upload_ext and upload_ext not in ALLOWED_UPLOAD_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(f"Unsupported recording format '.{upload_ext}'. Expected one "
                    f"of: {', '.join(sorted(ALLOWED_UPLOAD_EXTENSIONS))}."),
        )
    if upload_ext and not looks_like_audio(file_bytes, upload_ext):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"This file doesn't look like a valid .{upload_ext} recording.")
    # Sniffed format wins (an OEM dialer's ".mp3" is often AMR); a format with
    # no signature keeps its declared extension; unknown falls back to mp3.
    sniffed = detect_audio_format(file_bytes[:16], default="")
    if sniffed:
        return sniffed
    return normalize_extension(upload_ext) if upload_ext in KNOWN_EXTENSIONS else "mp3"


def _duplicate_response(existing: AudioCall, db: Session, *, name, phone, source) -> Dict[str, Any]:
    """The response for a re-sent recording, reflecting the original's real status."""
    job = (
        db.query(ProcessingJob)
        .filter(ProcessingJob.call_id == existing.call_id)
        .order_by(ProcessingJob.created_at.desc())
        .first()
    )
    if job and job.status == "done":
        response_status, message = "done", "Duplicate of an already-processed recording."
    elif job and job.status == "failed":
        response_status, message = "failed", "Duplicate of a recording whose processing previously failed."
    else:
        response_status, message = "processing", "Duplicate of a recently-uploaded recording — already being processed."
    return {"call_id": existing.call_id, "status": response_status, "name": name, "phone": phone,
            "source": source, "message": message}


def _existing_by_hash(db: Session, org_id: str, content_hash: str) -> Optional[AudioCall]:
    return (
        db.query(AudioCall)
        .filter(AudioCall.org_id == org_id, AudioCall.content_hash == content_hash)
        .order_by(AudioCall.created_at.desc())
        .first()
    )


def _lead_by_key_including_archived(db: Session, org_id: str, key: str) -> Optional[Lead]:
    # Archived leads are included (unlike everywhere else): the unique
    # constraint still covers an archived row, and a real call just happened
    # with this person — revive it rather than 500.
    return (
        db.query(Lead)
        .execution_options(**{INCLUDE_ARCHIVED_LEADS: True})
        .filter(Lead.contact_key == key, Lead.org_id == org_id)
        .first()
    )


def _upsert_lead_for_upload(db: Session, current_user, slug: str, safe_override: str,
                            *, name, phone, source) -> tuple:
    """The lead this recording belongs to (created, updated or revived), and
    the contact key it was finally attached under. Committed."""
    org_id = current_user.org_id
    lead = _lead_by_key_including_archived(db, org_id, slug)
    # A cached contact_key_override can go stale (lead merged/renamed/deleted):
    # fall back to the phone-based key before creating an orphan.
    if lead is None and safe_override:
        phone_slug = normalize_phone(phone)
        if phone_slug and phone_slug != slug:
            phone_lead = _lead_by_key_including_archived(db, org_id, phone_slug)
            if phone_lead is not None:
                lead, slug = phone_lead, phone_slug

    def assignee():
        return current_user.id if current_user.role == "telecaller" else pick_telecaller_for_assignment(db, org_id)

    if not lead:
        lead = Lead(id=str(uuid.uuid4()), contact_key=slug, name=name, phone=phone, source=source,
                    status="contacted", org_id=org_id, assigned_to=assignee(),
                    created_by=current_user.id, created_by_role=current_user.role)
        db.add(lead)
    else:
        lead.phone = phone or lead.phone
        lead.source = source or lead.source
        lead.status = "contacted"
        lead.org_id = lead.org_id or org_id
        if lead.deleted_at is not None:
            logger.info("lead.revived_by_call id=%s org_id=%s call_by=%s", lead.id, org_id, current_user.id)
            lead.deleted_at = None
            lead.deleted_by = None
        if lead.assigned_to is None:
            lead.assigned_to = assignee()
    try:
        db.commit()
    except IntegrityError:
        # Two near-simultaneous uploads for a brand-new contact both passed
        # the "no existing lead" check; reuse the row that won.
        db.rollback()
        lead = db.query(Lead).filter(Lead.contact_key == slug, Lead.org_id == org_id).first()
        if lead is None:
            raise HTTPException(status_code=500, detail="Could not save lead due to a data integrity error.")
    return lead, slug


def _create_call_row(db: Session, *, call_id, org_id, telecaller_id, lead_id, call_date, audio_url,
                     content_hash, capture_source) -> Optional[AudioCall]:
    """The AudioCall row, or None when the unique content-hash constraint
    caught a race the pre-check could not (the caller returns the winner)."""
    call = AudioCall(
        call_id=call_id, org_id=org_id, telecaller_id=telecaller_id, lead_id=lead_id,
        timestamp=parse_call_date(call_date) or datetime.utcnow(),
        transcript={"turns": []}, audio_file_url=audio_url, content_hash=content_hash,
        capture_source=capture_source if capture_source in CAPTURE_SOURCES else None,
    )
    db.add(call)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return call


def upload_recording(
    db: Session,
    current_user,
    *,
    file_bytes: bytes,
    filename: Optional[str],
    name: Optional[str],
    phone: Optional[str],
    source: Optional[str],
    call_date: Optional[str],
    contact_key_override: Optional[str],
    capture_source: Optional[str],
    background_tasks: Optional[BackgroundTasks] = None,
) -> Dict[str, Any]:
    """POST /api/calls/upload: store the recording, create the call, kick off
    transcribe -> analyse -> memory. Returns at once with a call_id; the app
    polls /{call_id}/processing-status.

    Identical bytes from the same org (at ANY time) return the existing
    call_id instead of a second Lead/AudioCall/ProcessingJob, which is what
    makes the mobile upload outbox's retries safe.
    """
    org_id = current_user.org_id
    ext = _validate_upload(file_bytes, filename)
    content_hash = hashlib.sha256(file_bytes).hexdigest()

    existing = _existing_by_hash(db, org_id, content_hash)
    if existing:
        logger.info("Duplicate upload detected (hash=%s...) — returning existing call %s",
                    content_hash[:12], existing.call_id)
        return _duplicate_response(existing, db, name=name, phone=phone, source=source)

    # contact_key priority: an explicit override (attaching to a known lead)
    # wins; otherwise the normalised PHONE; only then a name slug. The
    # override is client-supplied and flows into call_id, which local storage
    # uses as a path component — strip anything but identifier characters.
    safe_override = re.sub(r"[^a-zA-Z0-9_-]", "", (contact_key_override or "").strip())
    slug = safe_override or normalize_phone(phone) or slugify_contact(name or "lead")
    lead, slug = _upsert_lead_for_upload(db, current_user, slug, safe_override,
                                         name=name, phone=phone, source=source)
    call_id = f"call_{slug}_{uuid.uuid4().hex[:8]}"

    try:
        audio_url = get_storage().put(call_id, file_bytes, ext=ext, content_type=content_type_for(ext))
    except (StorageError, OSError, ValueError) as exc:
        logger.error("Upload %s: could not store audio: %s", call_id, exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to store audio file")

    call = _create_call_row(
        db, call_id=call_id, org_id=org_id, telecaller_id=current_user.id, lead_id=lead.id,
        call_date=call_date, audio_url=audio_url, content_hash=content_hash, capture_source=capture_source,
    )
    if call is None:
        winner = _existing_by_hash(db, org_id, content_hash)
        if winner is None:
            raise HTTPException(status_code=500,
                                detail="Could not save the recording due to a data integrity error.")
        logger.info("Duplicate upload race detected (hash=%s...) — returning existing call %s",
                    content_hash[:12], winner.call_id)
        return {"call_id": winner.call_id, "status": "processing", "name": name, "phone": phone,
                "source": source,
                "message": "Duplicate of a recently-uploaded recording — already being processed."}

    # The durable storage URL is what the pipeline (and crash recovery) works
    # from in every mode — a worker may be a different container.
    set_job(call_id, stage="queued", status="queued", audio_path=audio_url, org_id=org_id)
    enqueue(process_recording, call_id, audio_url, background_tasks=background_tasks)
    return {"call_id": call_id, "status": "processing", "name": name, "phone": phone, "source": source,
            "message": "Recording received. Transcription and AI analysis started."}
