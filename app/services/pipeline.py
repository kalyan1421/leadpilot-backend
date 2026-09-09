"""The recording pipeline: transcribe -> analyse -> mark done -> enqueue
memory (and translation), plus job-row bookkeeping and crash recovery.

`run_pipeline` is the body of the `process_recording` task. It is idempotent
(a completed analysis short-circuits to "done"), holds no DB session across
a provider call, and runs every stage as the call's tenant so TENANCY_STRICT
can be on for workers. `set_job` is the one writer of `processing_jobs` and
opts out of the tenant filter — a job row is a system projection keyed by
call_id, written from contexts (recovery at boot, org-less legacy rows) that
may have no tenant.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, Optional

from app.db.tenancy import INCLUDE_ALL_TENANTS, no_tenant
from app.models import AudioCall, LeadAnalysis, ProcessingJob
from app.services import analysis as analysis_service
from app.services.leads_intel import org_context
from app.services.memory import as_tenant
from app.storage import StorageError, resolve
from app.workers.dispatch import EAGER_CONCURRENCY, enqueue, is_eager
from app.workers.tasks import BRIEF_JOB_PREFIX, MEMORY_JOB_PREFIX, process_recording, rebuild_memory

logger = logging.getLogger(__name__)

# How many recovered pipelines may run at once. Crash recovery used to own an
# executor with this cap; it now simply inherits the dispatcher's, and keeps
# the name so the cap can be asserted from here.
RECOVERY_MAX_CONCURRENT = EAGER_CONCURRENCY

# Broker mode only: a queued/running row younger than the task hard time
# limit (30 min) may be executing on a healthy worker right now — only rows
# older than that can no longer be running anywhere. Eager mode has no
# separate worker, so everything stuck is dead and recovered immediately.
RECOVERY_STALE_AFTER_SECONDS = 2 * 1800

# A remote backend's download has no timeout of its own; a hung Storage
# response becomes a retryable failure instead of a pinned worker.
RESOLVE_TIMEOUT_SECONDS = 60

TRANSIENT_STT_RETRIES = 2


# ---------------------------------------------------------------------------
# Job rows
# ---------------------------------------------------------------------------

def set_job(call_id: str, *, stage: str, status: str, error: Optional[str] = None,
            audio_path: Optional[str] = None, inc_attempt: bool = False,
            org_id: Optional[str] = None, clear_error: bool = False) -> None:
    """Upsert the durable ProcessingJob row. `call_id` is the row key: a real
    call_id for the recording pipeline, or a prefixed synthetic key for the
    memory/brief tasks (app.workers.tasks). `error=None` leaves a previous
    error as is; `clear_error` wipes it. Own short-lived session, so a caller
    whose session is broken can still record its failure."""
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        job = (
            db.query(ProcessingJob)
            .execution_options(**{INCLUDE_ALL_TENANTS: True})
            .filter(ProcessingJob.call_id == call_id)
            .first()
        )
        if not job:
            job = ProcessingJob(id=str(uuid.uuid4()), call_id=call_id, org_id=org_id)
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
    except Exception as e:  # noqa: BLE001 — bookkeeping must never take the pipeline down
        db.rollback()
        logger.warning("ProcessingJob update failed for %s: %s", call_id, e)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------

def _bounded(fn, timeout: float, *args):
    """Run `fn(*args)` on a worker thread and wait at most `timeout`s. Python
    cannot cancel a blocking call: on timeout we stop waiting and the
    orphaned thread finishes (or errors) on its own."""
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(fn, *args).result(timeout=timeout)
    finally:
        pool.shutdown(wait=False)


@contextmanager
def local_audio(audio_ref: str) -> Iterator[str]:
    """`with local_audio(url) as path:` — a local file for the stored object,
    the same contract as `app.storage.resolved_path` (a remote backend's temp
    copy is deleted on exit) with the download bounded by RESOLVE_TIMEOUT_SECONDS."""
    item = resolve(audio_ref)
    path = _bounded(item.resolve_to_path, RESOLVE_TIMEOUT_SECONDS)
    try:
        yield path
    finally:
        if item.storage.is_remote:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.warning("could not remove temp audio download %s: %s", path, e)


# ---------------------------------------------------------------------------
# Stages
# ---------------------------------------------------------------------------

def _load_call(call_id: str) -> Optional[AudioCall]:
    """The call row with its org — the one read that runs before the tenant is
    known, hence opted out of the filter explicitly."""
    from app.database import SessionLocal

    with no_tenant():
        db = SessionLocal()
        try:
            call = (
                db.query(AudioCall)
                .execution_options(**{INCLUDE_ALL_TENANTS: True})
                .filter(AudioCall.call_id == call_id)
                .first()
            )
            if call is not None:
                db.expunge(call)
            return call
        finally:
            db.close()


def _already_analysed(call_id: str) -> bool:
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        return db.query(LeadAnalysis).filter(
            LeadAnalysis.call_id == call_id, LeadAnalysis.status == "completed"
        ).first() is not None
    finally:
        db.close()


def _transcribe_with_retry(path: str, call_id: str) -> Dict[str, Any]:
    """A transient STT failure (5xx surfaces as turns=[] + an error) is retried
    with backoff; a genuinely silent recording returns no error and is not."""
    from app.utils.transcription import transcribe_audio

    result = transcribe_audio(path, language=None)
    for attempt in range(TRANSIENT_STT_RETRIES):
        if result.get("turns") or not result.get("error"):
            break
        logger.warning("Upload %s: transient STT failure (attempt %d): %s — retrying",
                       call_id, attempt + 1, str(result.get("error"))[:120])
        time.sleep(2.0 * (attempt + 1))
        result = transcribe_audio(path, language=None)
    return result


def _transcript_payload(result: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "turns": result.get("turns", []),
        "full_text": result.get("full_text", ""),
        "language": result.get("language", "en"),
        "quality": result.get("quality", "ok"),
        "role_mapping": result.get("role_mapping", "semantic_v1"),
        **({"error": result["error"]} if result.get("error") else {}),
    }


def transcribe_stage(call_id: str, audio_ref: str) -> Optional[Dict[str, Any]]:
    """Resolve the audio, transcribe, persist the transcript. Returns the
    transcript payload, or None after recording the failure on the job row
    (an empty transcript is a transcribe failure: nothing is fake-analysed)."""
    from app.database import SessionLocal

    try:
        with local_audio(audio_ref) as path:
            set_job(call_id, stage="transcribe", status="running", inc_attempt=True)
            result = _transcribe_with_retry(path, call_id)
    except FutureTimeoutError:
        logger.error("Upload %s: Supabase Storage resolution timed out after %ss", call_id, RESOLVE_TIMEOUT_SECONDS)
        set_job(call_id, stage="failed", status="failed", error="Could not resolve audio from Supabase Storage")
        return None
    except StorageError as e:
        logger.error("Upload %s: could not resolve audio %s: %s", call_id, audio_ref, e)
        set_job(call_id, stage="failed", status="failed", error=f"Could not resolve audio: {str(e)[:200]}")
        return None

    payload = _transcript_payload(result)
    db = SessionLocal()
    try:
        call = db.query(AudioCall).filter(AudioCall.call_id == call_id).first()
        if not call:
            logger.error("Upload orchestrator: call %s vanished", call_id)
            return None
        call.transcript = payload
        db.commit()
    finally:
        db.close()

    if not payload["turns"]:
        logger.error("Upload %s: transcription produced 0 turns (error=%s) — skipping analysis",
                     call_id, result.get("error"))
        set_job(call_id, stage="transcribe", status="failed",
                error=f"transcription failed: {result.get('error') or 'no speech was detected in this recording'}")
        return None
    logger.info("Upload %s: transcribed %d turns (lang=%s)", call_id, len(payload["turns"]), result.get("language"))
    return payload


def analyse_stage(call_id: str, org_id: Optional[str], transcript: Dict[str, Any]) -> bool:
    """Prep the row and org context (short session), run the analysis with no
    session held, persist the outcome (short session). True when a real
    analysis was written; on failure the row is `failed` with NULL scores."""
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        analysis_service.ensure_record(db, call_id, org_id)
        org_ctx = org_context(db, org_id)
    finally:
        db.close()

    set_job(call_id, stage="analyse", status="running")
    outcome = analysis_service.run_analysis(transcript, org_ctx, call_id=call_id, org_id=org_id)

    db = SessionLocal()
    try:
        record = analysis_service.ensure_record(db, call_id, org_id)
        analysis_service.write_outcome(db, record, outcome)
        if outcome.ok:
            logger.info("Upload %s: analysed -> %s (bant %s, relevant=%s)", call_id, record.lead_verdict,
                        record.bant_score, outcome.payload.get("is_relevant", True))
    finally:
        db.close()

    if not outcome.ok:
        set_job(call_id, stage="analyse", status="failed", error=f"analysis failed: {outcome.error}"[:500])
        return False
    return True


def persist_analysis(call_id: str, org_id: Optional[str], transcript: Dict[str, Any]) -> bool:
    """`analyse_stage` under the call's tenant — for scripts that re-score a
    call outside the pipeline."""
    with as_tenant(org_id):
        return analyse_stage(call_id, org_id, transcript)


def _enqueue_translation(call_id: str) -> None:
    """The English-translation task lands in parallel (app.workers.tasks_ai);
    until it does the pipeline simply skips it."""
    try:
        from app.workers.tasks_ai import persist_translation
    except ImportError:
        logger.warning("Upload %s: translation task unavailable (app.workers.tasks_ai missing) — skipped", call_id)
        return
    enqueue(persist_translation, call_id)


def run_pipeline(call_id: str, audio_ref: str) -> None:
    """Body of the `process_recording` task: transcribe -> analyse -> done,
    then enqueue the memory rebuild (own task, own row) and translation."""
    call = _load_call(call_id)
    if call is None:
        logger.error("Upload orchestrator: call %s vanished", call_id)
        return
    org_id = call.org_id
    try:
        with as_tenant(org_id):
            if _already_analysed(call_id):
                set_job(call_id, stage="done", status="done")
                return
            transcript = transcribe_stage(call_id, audio_ref)
            if transcript is None:
                return
            if not analyse_stage(call_id, org_id, transcript):
                return
            set_job(call_id, stage="done", status="done", error=None)
            enqueue(rebuild_memory, call_id, org_id)
            _enqueue_translation(call_id)
    except Exception as e:  # noqa: BLE001 — the row must say failed, then the task decides on retries
        logger.error("Upload orchestrator failed for %s: %s", call_id, e, exc_info=True)
        set_job(call_id, stage="failed", status="failed", error=str(e)[:500])


# ---------------------------------------------------------------------------
# Startup crash recovery
# ---------------------------------------------------------------------------

def _is_stale(updated_at: Optional[datetime]) -> bool:
    if is_eager() or updated_at is None:
        return True
    if updated_at.tzinfo is None:  # SQLite hands back naive UTC
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - updated_at).total_seconds() > RECOVERY_STALE_AFTER_SECONDS


def _fail_exhausted(db) -> None:
    exhausted = (
        db.query(ProcessingJob)
        .execution_options(**{INCLUDE_ALL_TENANTS: True})
        .filter(ProcessingJob.status.in_(["queued", "running"]),
                ProcessingJob.attempts >= ProcessingJob.max_attempts)
        .all()
    )
    for job in exhausted:
        logger.warning("Pipeline job %s exhausted retries while stuck at stage=%s — marking failed",
                       job.call_id, job.stage)
        job.stage, job.status = "failed", "failed"
        job.error = (job.error or "") + " [auto-failed: exhausted retries after being killed mid-flight]"
    if exhausted:
        db.commit()


def recover_stuck_jobs() -> int:
    """Re-ENQUEUE every pipeline job left queued/running/failed (under its
    retry cap) by a crash, restart or deploy; returns how many. Runs across
    all orgs (system path). Rows are routed by key prefix: a recording
    pipeline is re-run (idempotent), a memory rebuild re-enqueued, a brief
    marked failed and left for the next lead-detail open to re-schedule."""
    from app.database import SessionLocal

    with no_tenant():
        db = SessionLocal()
        try:
            _fail_exhausted(db)
            stuck = (
                db.query(ProcessingJob)
                .execution_options(**{INCLUDE_ALL_TENANTS: True})
                .filter(ProcessingJob.status.in_(["queued", "running", "failed"]),
                        ProcessingJob.attempts < ProcessingJob.max_attempts)
                .all()
            )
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
            logger.info("Recovering stuck memory rebuild: %s", call_id)
            enqueue(rebuild_memory, call_id, org_id)
            enqueued += 1
        elif key.startswith(BRIEF_JOB_PREFIX):
            logger.info("Brief job %s interrupted — marking failed; re-scheduled on next lead open", key)
            set_job(key, stage="brief", status="failed", error="interrupted by restart")
        elif audio_path:
            logger.info("Recovering stuck pipeline job: %s", key)
            enqueue(process_recording, key, audio_path)
            enqueued += 1
    return enqueued
