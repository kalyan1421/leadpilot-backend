"""Tenant context: which organisation the current unit of work belongs to.

The value lives in a `contextvars.ContextVar`, not a thread-local or a global,
because a request's work is spread across contexts that all need to agree:
the async endpoint itself, a sync endpoint FastAPI runs in its threadpool,
`asyncio.to_thread` offloads, and `BackgroundTasks`. A ContextVar set in the
request's own task is copied into every one of those. A raw
`threading.Thread` is the one thing that does NOT inherit it — such workers
must call `tenant(org_id)` themselves (see docs/TENANCY.md).

It is set in exactly one place — the auth dependencies in app/api/auth.py —
from the authenticated `User` row, never from the JWT's own `org_id` claim, so
a token and a tenant can never disagree. The ORM hook in app/database.py reads
it on every SELECT.

Only the mechanism lives here; the hook that consumes it is next to the
archive hook it extends, in app/database.py.
"""

from __future__ import annotations

import contextvars
import os
from contextlib import contextmanager
from typing import Iterator, Optional, Tuple, Type

# Execution option that switches the tenant filter off for one statement:
#     db.query(Lead).execution_options(**{INCLUDE_ALL_TENANTS: True})
# Same shape as INCLUDE_ARCHIVED_LEADS. For founder/admin cross-org paths and
# for global-uniqueness checks (a user's email is unique across ALL orgs, so
# "does this email exist?" must look past the tenant).
INCLUDE_ALL_TENANTS = "include_all_tenants"

# Env flag. Off: an ORM select on an org-scoped model with no tenant set runs
# unfiltered (logged at DEBUG). On: it raises TenantNotSetError. Off by default
# because today's background workers (raw threads in calls.py) open their own
# sessions without setting a tenant; flip it once they do.
TENANCY_STRICT_ENV = "TENANCY_STRICT"

# Models that carry an org_id but are NOT tenant-filtered, by name (this
# module must not import app.models). `User` is the identity directory: it is
# how a tenant gets ESTABLISHED (login, register, the bearer lookup in
# get_current_user — no tenant exists yet when those run), and its login
# identifiers are unique across ALL orgs, so "does this email/phone already
# exist?" in auth.py and team.py must see other orgs' rows to answer
# correctly. Those checks keep their explicit cross-org semantics; the team
# listing keeps its manual org_id filter. Pulling User under the hook is a
# Phase 4 change: add INCLUDE_ALL_TENANTS to the four clash checks in
# app/api/team.py first, then delete it from this set. A test pins this set
# to exactly {"User"} so widening it is a visible decision.
IDENTITY_BOOTSTRAP_MODELS = frozenset({"User"})

# org ids are String(255) uuids throughout the schema, hence str not int.
current_org_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "current_org_id", default=None
)


class TenantNotSetError(RuntimeError):
    """Raised (strict mode only) when an org-scoped ORM select runs with no tenant."""


def set_current_org(org_id: Optional[str]) -> contextvars.Token:
    return current_org_id.set(org_id)


def reset_current_org(token: contextvars.Token) -> None:
    current_org_id.reset(token)


def get_current_org() -> Optional[str]:
    return current_org_id.get()


@contextmanager
def tenant(org_id: str) -> Iterator[None]:
    """Run a block as `org_id`. For code that opens its own SessionLocal()
    outside a request (workers, scripts) and knows which org it works for."""
    token = set_current_org(org_id)
    try:
        yield
    finally:
        reset_current_org(token)


@contextmanager
def no_tenant() -> Iterator[None]:
    """Run a block with NO tenant, even inside a request or a context copied
    from one. For system paths (startup recovery, cross-org maintenance) so a
    tenant inherited by accident can't silently narrow their reads. Note this
    is "unset", not "opt out": in strict mode an org-scoped select in here
    still raises — use INCLUDE_ALL_TENANTS on the statement to read across
    tenants deliberately."""
    token = set_current_org(None)
    try:
        yield
    finally:
        reset_current_org(token)


def strict_mode() -> bool:
    return os.environ.get(TENANCY_STRICT_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


_org_scoped_cache: Optional[Tuple[Type, ...]] = None
_enforced_cache: Optional[Tuple[Type, ...]] = None


def org_scoped_classes() -> Tuple[Type, ...]:
    """Every mapped class with an `org_id` column, discovered from the mapper
    registry (not hand-listed, so a new org-bearing model is covered the
    moment it is declared). Computed once; the registry is static after
    app.models has been imported."""
    global _org_scoped_cache
    if _org_scoped_cache is None:
        import app.models  # noqa: F401  — populates the registry
        from app.database import Base

        _org_scoped_cache = tuple(
            sorted(
                (m.class_ for m in Base.registry.mappers if "org_id" in m.columns),
                key=lambda cls: cls.__name__,
            )
        )
    return _org_scoped_cache


def tenant_enforced_classes() -> Tuple[Type, ...]:
    """org_scoped_classes() minus IDENTITY_BOOTSTRAP_MODELS: what the hook
    actually filters, raises for in strict mode, and stamps on flush."""
    global _enforced_cache
    if _enforced_cache is None:
        _enforced_cache = tuple(
            cls for cls in org_scoped_classes() if cls.__name__ not in IDENTITY_BOOTSTRAP_MODELS
        )
    return _enforced_cache
