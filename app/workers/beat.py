"""The Celery beat schedule, and the app object to run beat and workers from.

    celery -A app.workers.beat beat -l info
    celery -A app.workers.beat worker -Q default,stt,llm,translate,memory -l info

Both point at the SAME Celery app as app.workers.celery_app (`app` below is
that object) — this module only adds the schedule and imports the scheduled
tasks so they are registered. Workers started with `-A app.workers.celery_app`
also accept the app.workers.tasks_ops tasks: celery_app registers that module
through OPTIONAL_TASK_MODULES. In production, beat runs as its own single
instance: embedded in the web container via RUN_WORKER_IN_WEB=1
(scripts/start.sh runs `worker -B`), or `-B` on one dedicated worker.

Times are UTC (celery_app sets timezone="UTC"); the comment on each entry
gives the IST wall-clock time that was actually asked for.
"""

from __future__ import annotations

from celery.schedules import crontab

import app.workers.tasks_ops  # noqa: F401 — registers leadpilot.weekly_drift_report
from app.config import settings
from app.workers.celery_app import celery_app

# How often the two routing sweeps ask their question. Five minutes is a
# deliberate compromise: the SLA they enforce is measured in tens of minutes,
# so a finer interval buys no accuracy, and a coarser one means a founder
# waits up to that long to hear about a breach. Each run is a handful of
# indexed queries per org against a capped batch.
SWEEP_INTERVAL_MINUTES = 5

BEAT_SCHEDULE = {
    # Monday 03:00 IST == Sunday 21:30 UTC.
    "weekly-drift-report": {
        "task": "leadpilot.weekly_drift_report",
        "schedule": crontab(minute=30, hour=21, day_of_week="sun"),
        "options": {"queue": "default"},
    },
    # R15 — morning digest, 09:00 IST == 03:30 UTC.
    "daily-digest": {
        "task": "leadpilot.daily_digest",
        "schedule": crontab(minute=30, hour=3),
        "options": {"queue": "default"},
    },
    # R4 — take stale leads off owners who never called them.
    #
    # SCHEDULED, BUT INERT until an org opts in: the task itself skips every
    # org whose `alert_config.rechurn_enabled` is 0, which is the default. The
    # entry is registered now rather than later so enabling an org is a config
    # change a founder can make, not a deploy — and so the schedule cannot be
    # forgotten once the data is ready. See run_rechurn_sweep's docstring for
    # why this particular task needs a flag when none of the others do.
    "rechurn-stale-assignments": {
        "task": "leadpilot.rechurn_stale_assignments",
        "schedule": crontab(minute=f"*/{SWEEP_INTERVAL_MINUTES}"),
        "options": {"queue": "default"},
    },
    # R5 — tell the founder about speed-to-lead and unreturned missed calls.
    # Offset by two minutes from the re-churn sweep on purpose: run together,
    # a lead re-churned at minute 0 would be examined by the escalation sweep
    # in the same instant, and the two would race for the same rows.
    "escalation-sweep": {
        "task": "leadpilot.escalation_sweep",
        "schedule": crontab(minute=f"2-59/{SWEEP_INTERVAL_MINUTES}"),
        "options": {"queue": "default"},
    },
    # R14 — T-24h and T-2h visit reminders. Offset from the two routing
    # sweeps; each booking is claimed before its push, so a late or
    # duplicated run sends late, never twice.
    "visit-reminders": {
        "task": "leadpilot.send_visit_reminders",
        "schedule": crontab(minute=f"4-59/{SWEEP_INTERVAL_MINUTES}"),
        "options": {"queue": "default"},
    },
    # R17 — queue and send closed-won conversions to Meta / Google.
    "conversion-uploads": {
        "task": "leadpilot.send_conversion_uploads",
        "schedule": crontab(minute=f"1-59/{SWEEP_INTERVAL_MINUTES}"),
        "options": {"queue": "default"},
    },
    # R1a — pull new rows from every enabled Google Sheets lead source and
    # turn them into leads (+ notifications). A plain interval rather than a
    # crontab so any GOOGLE_SHEETS_POLL_MINUTES works, not just divisors of 60.
    "sync-google-sheets": {
        "task": "leadpilot.sync_google_sheets",
        "schedule": max(1, settings.google_sheets_poll_minutes) * 60.0,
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
