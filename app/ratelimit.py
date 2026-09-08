"""Shared rate limiter for the API.

Lives in its own module (not main.py) so route modules like app/api/auth.py can
apply `@limiter.limit(...)` without importing main.py, which would be a circular
import (main.py imports the routers).

Storage defaults to in-memory, which is only a speed-bump: the counters live in
one worker's process, so N workers give an attacker N times the limit, and Render
spins an idle instance down — a brute-forcer just waits out the cold start and
gets a fresh counter. RATELIMIT_STORAGE_URI points the same limiter at a shared
backend (e.g. redis://...) so the limit is real and survives restarts, without a
code change when Redis is provisioned. It falls back to REDIS_URL, so the one
variable that configures the Celery broker and the brief locks (see
app/workers) configures this too.
"""

import os
from typing import Any, Dict

from fastapi import Request
from slowapi import Limiter
from slowapi.util import get_remote_address

from app.config import settings

# Read straight from the environment rather than app.config.Settings: this has
# to be resolved at import time to build the Limiter, and it's infrastructure
# wiring (like the storage URI itself), not an application setting any request
# handler reads. Unset/blank -> slowapi's in-memory default, which keeps local
# dev and the test suite working with no Redis running.
RATELIMIT_STORAGE_URI = (
    os.environ.get("RATELIMIT_STORAGE_URI") or os.environ.get("REDIS_URL") or ""
).strip()


def _client_ip(request: Request) -> str:
    """Real client IP for keying. Behind Render's proxy, request.client.host is
    the proxy address (shared by everyone), so the real client IP has to come
    from X-Forwarded-For. The left-most hop is whatever the ORIGINAL caller
    claims, which they can set to anything — trusting it let a single machine
    spread requests across unlimited fake buckets and bypass the limit
    entirely. Only the right-most `trusted_proxy_hops` entries are actually
    appended by proxies we trust; the client's real IP is the hop just before
    those."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        if hops:
            idx = max(len(hops) - settings.trusted_proxy_hops, 0)
            return hops[idx]
    return get_remote_address(request)


_limiter_kwargs: Dict[str, Any] = {"key_func": _client_ip}
if RATELIMIT_STORAGE_URI:
    _limiter_kwargs["storage_uri"] = RATELIMIT_STORAGE_URI

limiter = Limiter(**_limiter_kwargs)
