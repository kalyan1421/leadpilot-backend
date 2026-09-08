"""Background workers (architecture plan, Phase 1).

The paid, slow work — transcribe + analyse a recording, rebuild a contact's
memory bubble, generate a pre-call brief — runs as Celery tasks on a Redis
broker instead of FastAPI BackgroundTasks and raw daemon threads inside the
web process. `processing_jobs` stays the user-visible status projection.

Modules:
  celery_app  the Celery application + configuration (eager when no broker)
  tasks       the three tasks; each is a thin wrapper around the existing
              orchestration in app.api.calls so the pipeline logic itself
              did not move in this phase
  dispatch    `enqueue()` — the ONE place that decides broker vs. in-process
  locks       SET-NX-EX style locks: Redis when configured, in-process otherwise
"""
