"""AI-side pipeline tasks (architecture plan, Phase 5).

    persist_translation(call_id, org_id=None)   queue: translate

Translation moves INTO the pipeline: after a call is analysed, its transcript
is translated once, per turn, concurrently, and stored on
`audio_calls.transcript_en` (app.utils.translation.ensure_transcript_en), so
the Transcript tab's "View English" toggle is a cache hit instead of ~N
serial Mayura round-trips re-billed on every tap.

Idempotent: the stored document carries a fingerprint of the source turns;
a redelivery, a retry, or a second enqueue for the same transcript is a read
and a no-op. There is deliberately NO processing_jobs row: the row scheme
(`<call_id>`, `memory:`, `brief:`) is routed by prefix in startup recovery,
which lives outside this module, and a translation that never ran costs
nothing — the endpoint translates lazily on the first tap.

Runs under `app.db.tenancy.tenant(org_id)`; when the caller does not know
the org it is read from the call row first (a deliberate cross-tenant
lookup, since no tenant exists yet at that point).

Registration: `celery_app.conf.imports` lists app.workers.tasks only; a
worker must also import this module (add "app.workers.tasks_ai" there) or
the task is registered on the web process but unknown to the worker.
"""

from __future__ import annotations

import logging
from typing import Optional

from app.db.tenancy import INCLUDE_ALL_TENANTS, no_tenant, tenant
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

TRANSLATE_QUEUE = "translate"

_RETRY = dict(
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
)


def _org_of_call(db, call_id: str) -> Optional[str]:
    """The call's org, read without a tenant (there is none yet). None when
    the call does not exist OR has no org — the caller tells them apart by
    re-reading the row inside the scope it chose."""
    from app.models import AudioCall

    with no_tenant():
        row = (
            db.query(AudioCall.org_id)
            .filter(AudioCall.call_id == call_id)
            .execution_options(**{INCLUDE_ALL_TENANTS: True})
            .first()
        )
    return row[0] if row else None


def persist_translation_for(db, call_id: str, org_id: Optional[str] = None) -> bool:
    """Body of the task, callable in-process (scripts, tests). True when the
    call now has a stored translation (fresh or already there), False when
    there is no such call or nothing to translate."""
    from app.models import AudioCall
    from app.utils.translation import ensure_transcript_en

    org = org_id or _org_of_call(db, call_id)
    scope = tenant(org) if org else no_tenant()
    with scope:
        query = db.query(AudioCall).filter(AudioCall.call_id == call_id)
        if not org:
            # A legacy row with no org: nothing to scope to, read it as-is.
            query = query.execution_options(**{INCLUDE_ALL_TENANTS: True})
        call = query.first()
        if call is None:
            logger.warning("task=persist_translation call_id=%s not found (org=%s)", call_id, org)
            return False
        doc = ensure_transcript_en(db, call)
    if doc is None:
        logger.info("task=persist_translation call_id=%s has no turns — nothing to translate", call_id)
        return False
    return True


@celery_app.task(bind=True, name="leadpilot.persist_translation", queue=TRANSLATE_QUEUE,
                 max_retries=2, **_RETRY)
def persist_translation(self, call_id: str, org_id: Optional[str] = None) -> bool:
    """Translate a call's transcript once and store it on `transcript_en`."""
    # Resolved at call time: the test suite swaps app.database.SessionLocal
    # for an in-memory engine per test.
    import app.database as app_database

    attempt = self.request.retries + 1
    logger.info("task=persist_translation start call_id=%s attempt=%d", call_id, attempt)
    db = app_database.SessionLocal()
    try:
        ok = persist_translation_for(db, call_id, org_id)
    except Exception as e:
        logger.error("task=persist_translation error call_id=%s: %s", call_id, e, exc_info=True)
        db.rollback()
        raise
    finally:
        db.close()
    logger.info("task=persist_translation finish call_id=%s ok=%s", call_id, ok)
    return ok


__all__ = ["TRANSLATE_QUEUE", "persist_translation", "persist_translation_for"]
