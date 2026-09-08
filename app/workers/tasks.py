"""The three pipeline tasks.

Each is a thin wrapper: the orchestration bodies still live in app.api.calls
(`_process_uploaded_recording`, `_rebuild_memory_async`, `_precall_brief_job`)
and are imported lazily inside the task, because calls.py imports this module
to enqueue. Moving those bodies out of the router is Phase 4 (services).

Job rows. `processing_jobs` is the user-visible status projection and is keyed
by `call_id` — one row per recording's pipeline. Memory rebuilds and briefs
had no row at all before Phase 1 (they ran on daemon threads and vanished on
any redeploy). They get their own rows now, under a synthetic key so they
never disturb the recording's own row: a memory rebuild that fails must not
flip a successfully analysed call back to "failed", and the mobile stepper
polls the call's row. The key scheme is

    <call_id>                         the recording pipeline (unchanged)
    memory:<call_id>                  memory-bubble rebuild triggered by that call
    brief:<org_id>:<contact_key>      pre-call brief for a contact

This overloads `call_id`; the right fix is a nullable `kind` + `subject`
column on ProcessingJob (app/models.py — outside this phase's ownership).
`recover_stuck_jobs` routes by prefix.

Retries. `autoretry_for=(Exception,)` covers INFRASTRUCTURE failures only —
the broker delivering to a worker whose DB is unreachable, a bug that
escapes. The orchestration bodies already record their own domain failures
("transcription produced 0 turns", "analyzer returned None") on the job row
and return normally, and those must NOT be retried blindly: each is a paid
provider call, and "no speech detected" does not get better on the third go.
Startup recovery re-dispatches those under `max_attempts`, as before.
"""

import logging
from typing import Optional

from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

MEMORY_JOB_PREFIX = "memory:"
BRIEF_JOB_PREFIX = "brief:"


def memory_job_key(call_id: str) -> str:
    return f"{MEMORY_JOB_PREFIX}{call_id}"


def brief_job_key(org_id: Optional[str], contact_key: str) -> str:
    # `-` for an unscoped org so the key never has an empty segment.
    return f"{BRIEF_JOB_PREFIX}{org_id or '-'}:{contact_key}"


_RETRY = dict(
    autoretry_for=(Exception,),
    retry_backoff=True,        # 1s, 2s, 4s ... between attempts
    retry_backoff_max=600,
    retry_jitter=True,         # spread a thundering herd after a provider outage
)


@celery_app.task(bind=True, name="leadpilot.process_recording", max_retries=3, **_RETRY)
def process_recording(self, call_id: str, audio_path: str) -> None:
    """Transcribe -> analyse -> mark done, then enqueue the memory rebuild.

    Idempotent: `_process_uploaded_recording` short-circuits to "done" when a
    completed LeadAnalysis already exists, so an at-least-once redelivery
    never re-bills STT/LLM for a finished call. Stage transitions on the job
    row are written by the orchestrator itself; this wrapper only records the
    terminal failure when every retry is spent, so the row never shows
    "running" for a task the worker gave up on.
    """
    from app.api import calls

    attempt = self.request.retries + 1
    logger.info("task=process_recording start call_id=%s attempt=%d/%d", call_id, attempt, self.max_retries + 1)
    try:
        calls._process_uploaded_recording(call_id, audio_path)
    except Exception as e:
        logger.error("task=process_recording error call_id=%s attempt=%d: %s", call_id, attempt, e, exc_info=True)
        if self.request.retries >= self.max_retries:
            calls._set_job(call_id, stage="failed", status="failed", error=f"worker: {e}"[:500])
        raise
    logger.info("task=process_recording finish call_id=%s", call_id)


@celery_app.task(bind=True, name="leadpilot.rebuild_memory", max_retries=2, **_RETRY)
def rebuild_memory(self, call_id: str, org_id: Optional[str] = None) -> bool:
    """Rebuild the memory bubble of the contact behind `call_id`.

    Bookkeeping for the contact's FUTURE calls — the recording's own row is
    already "done" by the time this runs, and stays so whatever happens here.
    """
    from app.api import calls

    key = memory_job_key(call_id)
    attempt = self.request.retries + 1
    logger.info("task=rebuild_memory start call_id=%s attempt=%d", call_id, attempt)
    # inc_attempt so startup recovery's `attempts < max_attempts` cap applies
    # to a rebuild that keeps failing (LLM credits gone) the same way it does
    # to the recording pipeline.
    calls._set_job(key, stage="memory", status="running", org_id=org_id, inc_attempt=True)
    try:
        ok = calls._rebuild_memory_async(call_id, org_id)
    except Exception as e:
        logger.error("task=rebuild_memory error call_id=%s: %s", call_id, e, exc_info=True)
        calls._set_job(key, stage="memory", status="failed", error=f"worker: {e}"[:500])
        raise
    if ok:
        calls._set_job(key, stage="memory", status="done", clear_error=True)
        logger.info("task=rebuild_memory finish call_id=%s", call_id)
    else:
        calls._set_job(key, stage="memory", status="failed", error="memory rebuild failed (see logs)")
        logger.warning("task=rebuild_memory failed call_id=%s", call_id)
    return ok


@celery_app.task(bind=True, name="leadpilot.build_precall_brief", max_retries=2, **_RETRY)
def build_precall_brief(
    self,
    org_id: Optional[str],
    contact_key: str,
    display_name: str,
    intent_bucket: Optional[str],
) -> bool:
    """Generate and cache a contact's pre-call brief (one ~60-90s LLM call).

    Lazy and on demand: `_schedule_precall_brief` holds the per-contact
    in-flight lock and failure cooldown (app.workers.locks); the body releases
    them. Not replayed by startup recovery — the next lead-detail open
    re-schedules it if it is still missing.
    """
    from app.api import calls

    key = brief_job_key(org_id, contact_key)
    attempt = self.request.retries + 1
    logger.info("task=build_precall_brief start contact=%s org=%s attempt=%d", contact_key, org_id, attempt)
    calls._set_job(key, stage="brief", status="running", org_id=org_id)
    try:
        ok = calls._precall_brief_job(org_id, contact_key, display_name, intent_bucket)
    except Exception as e:
        logger.error("task=build_precall_brief error contact=%s: %s", contact_key, e, exc_info=True)
        calls._set_job(key, stage="brief", status="failed", error=f"worker: {e}"[:500])
        raise
    if ok:
        calls._set_job(key, stage="brief", status="done", clear_error=True)
        logger.info("task=build_precall_brief finish contact=%s", contact_key)
    else:
        calls._set_job(key, stage="brief", status="failed", error="brief generation failed (see logs)")
        logger.warning("task=build_precall_brief failed contact=%s", contact_key)
    return ok
