"""The Celery application.

Run a worker with:

    celery -A app.workers.celery_app worker -Q default,stt,llm,translate,memory -l info

Configuration is read straight from the environment here rather than from
app.config.Settings: Phase 0 of the architecture plan owns config.py, and
these keys (CELERY_BROKER_URL, REDIS_URL, WORKER_EAGER_CONCURRENCY) should
move there once that lands. Reading them here also keeps this module
importable by the `celery` CLI without pulling in the FastAPI app.

No broker configured => EAGER MODE. `task.apply()`/`.delay()` run the task in
the calling process. That is the dev/test/no-Redis mode: the app keeps working
exactly as it did before Phase 1 (see app.workers.dispatch for how the
202-then-poll upload contract survives it). It is not a production mode — a
job that dies with the process is lost, and nothing is retried across a
restart except by `recover_stuck_jobs()`.
"""

import importlib
import logging
import os

from celery import Celery

logger = logging.getLogger(__name__)


def _broker_url() -> str:
    """CELERY_BROKER_URL wins; REDIS_URL is the one-variable-configures-all
    fallback shared with the rate limiter and the brief locks."""
    return (os.environ.get("CELERY_BROKER_URL") or os.environ.get("REDIS_URL") or "").strip()


BROKER_URL = _broker_url()

# One queue per provider, so an outage or rate-limit at one of them does not
# back up work for the others: a worker can be pointed at `-Q llm,memory`
# while Sarvam is down and keep briefs flowing.
#   stt        Sarvam speech-to-text (process_recording starts with it; the
#              transcribe/analyse split into a chain is a later phase)
#   llm        Gemini/Sarvam reasoning (pre-call brief)
#   memory     memory-bubble rebuild (LLM, but its own queue: it is
#              bookkeeping for FUTURE calls and must never delay a brief)
#   translate  reserved — Phase 5 moves translation into the pipeline; the
#              queue is declared now so the worker command line is stable
TASK_QUEUES = ("default", "stt", "llm", "translate", "memory")

celery_app = Celery("leadpilot", broker=BROKER_URL or None, backend=BROKER_URL or None)

celery_app.conf.update(
    imports=("app.workers.tasks",),
    # At-least-once delivery. The message is acked AFTER the task finishes, and
    # a worker that dies mid-task hands the message back to the broker instead
    # of losing it. Every task is idempotent (they check their own "already
    # done" marker), which is what makes at-least-once safe.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # One message in flight per worker process. Tasks run minutes, not
    # milliseconds; prefetching would hold jobs hostage on a busy process
    # while an idle one waits.
    worker_prefetch_multiplier=1,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    result_expires=86400,
    task_default_queue="default",
    task_routes={
        "leadpilot.process_recording": {"queue": "stt"},
        "leadpilot.build_precall_brief": {"queue": "llm"},
        "leadpilot.rebuild_memory": {"queue": "memory"},
    },
    broker_connection_retry_on_startup=True,
    # A long call is a few minutes of STT plus map-reduce analysis with
    # token-budget escalation; 25 minutes soft / 30 hard is far past anything
    # legitimate and stops a hung provider call from pinning a process forever.
    task_time_limit=1800,
    task_soft_time_limit=1500,
    # Redis has no real "unacked" state: an unacked message is re-delivered
    # after visibility_timeout. It must exceed the longest task (time_limit)
    # or a healthy long task gets a duplicate. 1h is Celery's default, made
    # explicit here because the value is load-bearing.
    broker_transport_options={"visibility_timeout": 3600},
    timezone="UTC",
    enable_utc=True,
    worker_hijack_root_logger=False,
)

if not BROKER_URL:
    celery_app.conf.update(
        task_always_eager=True,
        # A failing eager task must not raise into the HTTP handler or the
        # startup hook that enqueued it — the failure is recorded on the job
        # row by the task itself, same as it would be on a real worker.
        task_eager_propagates=False,
    )


def is_eager() -> bool:
    """True when tasks run in-process (no broker configured)."""
    return bool(celery_app.conf.task_always_eager)


# Task modules landing in parallel branches (AI: translation persistence;
# ops: maintenance sweeps). `imports=` above lists only the module that is
# guaranteed to exist; these are registered when present so a merge in
# either order boots, and a missing one is a logged warning at import time
# rather than a worker that refuses to start.
OPTIONAL_TASK_MODULES = ("app.workers.tasks_ai", "app.workers.tasks_ops")


def register_optional_task_modules() -> tuple:
    """Import every module in OPTIONAL_TASK_MODULES that exists (their
    `@celery_app.task` decorators register on import); returns the names
    that loaded."""
    loaded = []
    for name in OPTIONAL_TASK_MODULES:
        try:
            importlib.import_module(name)
        except ImportError as exc:
            logger.warning("optional task module %s not registered: %s", name, exc)
            continue
        loaded.append(name)
    return tuple(loaded)


register_optional_task_modules()
