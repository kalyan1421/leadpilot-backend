"""Operational (non-pipeline) tasks: the weekly drift report.

Separate from app.workers.tasks on purpose — that module is the recording
pipeline (STT -> analysis -> memory -> brief) and is imported by the router
to enqueue. Nothing here is enqueued by a request; it runs from the beat
schedule in app.workers.beat, on the `default` queue (it is one cheap SQL
pass per org, no provider calls).

`celery_app.conf.imports` lists only app.workers.tasks, so a worker started
with `-A app.workers.celery_app` will NOT know this task. Start workers and
beat with `-A app.workers.beat` (which imports this module), or add
"app.workers.tasks_ops" to that tuple — see app/workers/beat.py.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.db.tenancy import no_tenant, tenant
from app.services import ai_metrics
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

DRIFT_NOTIFICATION_TYPE = "ai_drift"


def run_drift_report(db, now: Optional[datetime] = None, notify: bool = True) -> Dict[str, Any]:
    """Compute drift for every org; write one `ai_drift` notification per org
    that drifted. Plain function so scripts and tests can call it with their
    own session; the Celery task below is a thin wrapper.

    Per-org isolation is `tenant(org_id)` around the computation (the ORM
    hook then scopes every select) on top of the explicit org filter inside
    ai_metrics. The org list itself is read with no tenant — Organization
    carries no org_id column, so it is never filtered either way.
    """
    from app.utils.notifications import add_notification

    now = now or ai_metrics.utcnow()
    with no_tenant():
        org_ids = list(ai_metrics.iter_org_ids(db))

    reports: Dict[str, Dict[str, Any]] = {}
    drifted: List[str] = []
    for org_id in org_ids:
        with tenant(org_id):
            report = ai_metrics.drift(db, org_id, now)
            message = ai_metrics.drift_message(report)
            report["message"] = message
            reports[org_id] = report
            if not report["drifted"]:
                continue
            drifted.append(org_id)
            logger.warning(f"ai drift org={org_id}: {message}")
            if notify:
                add_notification(
                    db,
                    org_id=org_id,
                    notification_type=DRIFT_NOTIFICATION_TYPE,
                    title="AI scoring drift detected this week",
                    message=message,
                    severity="warning",
                    entity_type="organization",
                    entity_id=org_id,
                    actor_name="LeadPilot",
                )
                db.commit()

    summary = {"computed_at": now.isoformat(), "orgs": len(org_ids), "drifted": drifted, "reports": reports}
    logger.info(f"weekly drift report: {len(org_ids)} org(s), {len(drifted)} drifted")
    return summary


@celery_app.task(
    bind=True,
    name="leadpilot.weekly_drift_report",
    max_retries=2,
    # Infrastructure failures only (DB unreachable at 03:00): the computation
    # has no domain failure mode and writes nothing until it has an answer.
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
)
def weekly_drift_report(self) -> Dict[str, Any]:
    """Monday-morning drift check for every org (scheduled in app.workers.beat).
    Also runnable by hand: `python scripts/drift_report.py --all`."""
    import app.database as app_database  # resolved at call time: tests swap SessionLocal

    db = app_database.SessionLocal()
    try:
        return run_drift_report(db)
    finally:
        db.close()
