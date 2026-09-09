"""Small expiring locks: `SET key NX PX ttl` on Redis, a dict in-process otherwise.

Used for the pre-call brief's "one generation per contact at a time" guard and
its failure cooldown (app.services.memory). Before Phase 1 those were
module-global sets in the calls router — correct for one process, silently
wrong for two (a second web worker or a Celery worker each started their own
duplicate, paid LLM job).

Every key carries a TTL. For an in-flight guard the TTL is only the dead-holder
safety net (a worker killed mid-job never releases), so it should be well above
the job's normal runtime; for a cooldown the TTL IS the cooldown.
"""

import logging
import os
import threading
import time
from typing import Dict, Optional, Protocol

logger = logging.getLogger(__name__)

_NAMESPACE = "leadpilot:lock:"


class Lock(Protocol):
    def acquire(self, key: str, ttl_seconds: float) -> bool:
        """Take `key` for `ttl_seconds` unless someone already holds it."""

    def release(self, key: str) -> None:
        """Drop `key` (no-op if not held)."""

    def is_held(self, key: str) -> bool:
        """True while `key` is held and unexpired."""


class LocalLock:
    """In-process fallback. Same semantics as the Redis one, per process only —
    which is the pre-Phase-1 behaviour, and all that eager mode needs."""

    def __init__(self) -> None:
        self._expiry: Dict[str, float] = {}
        self._mutex = threading.Lock()

    def acquire(self, key: str, ttl_seconds: float) -> bool:
        now = time.monotonic()
        with self._mutex:
            held_until = self._expiry.get(key)
            if held_until is not None and held_until > now:
                return False
            self._expiry[key] = now + ttl_seconds
            return True

    def release(self, key: str) -> None:
        with self._mutex:
            self._expiry.pop(key, None)

    def is_held(self, key: str) -> bool:
        now = time.monotonic()
        with self._mutex:
            held_until = self._expiry.get(key)
            if held_until is None:
                return False
            if held_until <= now:
                del self._expiry[key]
                return False
            return True

    def clear(self) -> None:
        with self._mutex:
            self._expiry.clear()


class RedisLock:
    def __init__(self, url: Optional[str] = None, client=None) -> None:
        if client is None:
            import redis  # optional dependency, only needed when configured

            client = redis.Redis.from_url(url)
        self._redis = client

    @staticmethod
    def _name(key: str) -> str:
        return _NAMESPACE + key

    def acquire(self, key: str, ttl_seconds: float) -> bool:
        # NX = only if absent, PX = millisecond TTL. One atomic round-trip, so
        # two processes racing for the same key cannot both win.
        return bool(self._redis.set(self._name(key), "1", nx=True, px=max(1, int(ttl_seconds * 1000))))

    def release(self, key: str) -> None:
        self._redis.delete(self._name(key))

    def is_held(self, key: str) -> bool:
        return bool(self._redis.exists(self._name(key)))


_instance: Optional[Lock] = None
_instance_mutex = threading.Lock()


def _configured_redis_url() -> str:
    """REDIS_URL is the one-variable-configures-all setting (broker, rate
    limiter, locks). CELERY_BROKER_URL is accepted too, but only when it is
    actually Redis — a non-Redis broker cannot back a SET NX lock."""
    for name in ("REDIS_URL", "CELERY_BROKER_URL"):
        url = (os.environ.get(name) or "").strip()
        if url.startswith(("redis://", "rediss://")):
            return url
    return ""


def get_lock() -> Lock:
    global _instance
    with _instance_mutex:
        if _instance is None:
            url = _configured_redis_url()
            _instance = RedisLock(url) if url else LocalLock()
            logger.info("workers.locks backend=%s", type(_instance).__name__)
        return _instance


def use(lock: Optional[Lock]) -> None:
    """Swap the process-wide lock (tests: `use(LocalLock())`; `use(None)` to
    re-resolve from the environment on next `get_lock()`)."""
    global _instance
    with _instance_mutex:
        _instance = lock
