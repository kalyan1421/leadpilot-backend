"""The Celery beat schedule, and the app object to run beat and workers from.

    celery -A app.workers.beat beat -l info
    celery -A app.workers.beat worker -Q default,stt,llm,translate,memory -l info

Both point at the SAME Celery app as app.workers.celery_app (`app` below is
that object) — this module only adds the schedule and imports the scheduled
tasks so they are registered. Workers started with `-A app.workers.celery_app`
keep working for the pipeline tasks but will reject `leadpilot.weekly_drift_report`
as unknown, because `celery_app.conf.imports` lists only app.workers.tasks;
either start them from here or add "app.workers.tasks_ops" to that tuple.

Times are UTC (celery_app sets timezone="UTC"); the comment on each entry
gives the IST wall-clock time that was actually asked for.
"""

from __future__ import annotations

from celery.schedules import crontab

import app.workers.tasks_ops  # noqa: F401 — registers leadpilot.weekly_drift_report
from app.workers.celery_app import celery_app

BEAT_SCHEDULE = {
    # Monday 03:00 IST == Sunday 21:30 UTC.
    "weekly-drift-report": {
        "task": "leadpilot.weekly_drift_report",
        "schedule": crontab(minute=30, hour=21, day_of_week="sun"),
        "options": {"queue": "default"},
    },
}

# Merge rather than replace: a schedule another module registered first
# survives. Reassigned (not mutated in place) so the default dict on the
# Option is never modified.
_schedule = dict(celery_app.conf.beat_schedule or {})
_schedule.update(BEAT_SCHEDULE)
celery_app.conf.beat_schedule = _schedule

app = celery_app
