"""`enqueue()` — the one place that decides HOW a task runs.

    from app.workers.dispatch import enqueue
    enqueue(process_recording, call_id, audio_path, background_tasks=background_tasks)

Broker configured   -> `task.delay(...)`; a Celery worker picks it up.
No broker (eager)   -> the task runs in THIS process, but never inline in the
                       caller. Celery's eager mode would run it synchronously,
                       which turns POST /upload into a request that blocks for
                       the whole transcribe+analyse pipeline, and a lead-detail
                       GET into one that blocks 60-90s on a brief (the mobile
                       client gives up at 20s). So:
                       - a request handler passes its `background_tasks`, and
                         the task runs after the response is sent — the
                         202-then-poll contract holds without Redis;
                       - anything else (a task enqueuing a follow-up task,
                         startup recovery, the brief scheduler) gets a
                         detached daemon thread, capped at EAGER_CONCURRENCY
                         so a batch of recovered jobs cannot fan out
                         unbounded at cold start.

Eager mode is for development and tests. It has no durability: work dies with
the process.
"""

import logging
import os
import threading
import time
from typing import Any, Optional, Set

from app.workers.celery_app import is_eager

logger = logging.getLogger(__name__)

# Eager-mode analogue of `celery worker --concurrency=N`: how many detached
# tasks may run at once in this process. 3 matches the pre-Phase-1 recovery
# executor cap (re-exported as app.services.pipeline.RECOVERY_MAX_CONCURRENT).
# Phase-0 owns config.py; this should move to Settings once that lands.
EAGER_CONCURRENCY = max(1, int(os.environ.get("WORKER_EAGER_CONCURRENCY", "3")))

_slots = threading.BoundedSemaphore(EAGER_CONCURRENCY)
_live: Set[threading.Thread] = set()
_live_mutex = threading.Lock()


def enqueue(task, *args: Any, background_tasks=None, **kwargs: Any):
    """Run `task(*args, **kwargs)` on the broker, or in-process when there is none.

    Returns the AsyncResult in broker mode, None in eager mode (eager work has
    no handle to wait on by design — callers must not wait on it).
    """
    if not is_eager():
        result = task.delay(*args, **kwargs)
        logger.info("enqueue task=%s id=%s args=%s", task.name, result.id, _short(args))
        return result
    if background_tasks is not None:
        background_tasks.add_task(_apply, task, args, kwargs)
        logger.info("enqueue(eager, after-response) task=%s args=%s", task.name, _short(args))
        return None
    _run_detached(task, args, kwargs)
    logger.info("enqueue(eager, detached) task=%s args=%s", task.name, _short(args))
    return None


def _short(args) -> str:
    """Log-friendly args: first positional is the call_id / org_id, enough to grep by."""
    return repr(args[:2]) if args else "()"


def _apply(task, args, kwargs) -> None:
    """Eager execution with the failure made visible. `task_eager_propagates`
    is off (a failing task must not raise into the handler that enqueued it),
    so the exception lives on the EagerResult; surface it in the log here."""
    result = task.apply(args=list(args), kwargs=dict(kwargs))
    if result.failed():
        logger.error("eager task=%s args=%s failed: %r", task.name, _short(args), result.result)


def _run_detached(task, args, kwargs) -> None:
    def _runner():
        try:
            with _slots:
                _apply(task, args, kwargs)
        finally:
            with _live_mutex:
                _live.discard(threading.current_thread())

    # daemon=True on purpose: a dev server reload must not wait out a 90s
    # brief. (ThreadPoolExecutor threads are joined at interpreter exit.)
    thread = threading.Thread(target=_runner, name=f"eager-{task.name}", daemon=True)
    with _live_mutex:
        _live.add(thread)
    thread.start()


def drain_eager(timeout: float = 10.0) -> bool:
    """Wait for detached eager work to finish; True if it all did.

    Tests call this at teardown so no background thread outlives the test's
    database fixture. Useful for a graceful shutdown hook too.
    """
    deadline = time.monotonic() + timeout
    while True:
        with _live_mutex:
            pending = [t for t in _live if t.is_alive()]
        if not pending:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning("drain_eager: %d task(s) still running after %.1fs", len(pending), timeout)
            return False
        pending[0].join(timeout=remaining)
