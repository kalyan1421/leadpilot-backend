"""Database connection and session management."""

from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker

from app.config import settings

# Create database engine
#
# If DATABASE_URL points at Supabase, use the DIRECT connection (port 5432,
# db.<project-ref>.supabase.co) — not the pgbouncer transaction pooler (port 6543,
# aws-0-<region>.pooler.supabase.com). psycopg2 uses server-side prepared statements by
# default, and pgbouncer's transaction-mode pooling doesn't support those reliably, which
# breaks under SQLAlchemy's own connection pooling here. Append ?sslmode=require to the
# connection string too (Supabase enforces TLS on the direct connection).
engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=5,
    max_overflow=10,
    pool_recycle=1800,
    echo=settings.debug
)

# Create session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Base class for models
Base = declarative_base()


def get_db():
    """Get database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Soft-deleted leads are invisible by default
# ---------------------------------------------------------------------------
#
# `Lead.deleted_at` (archive) has to be honoured by EVERY read — the inbox, the
# kanban board, lead detail, CSV export, and the ~30 dashboard aggregates that
# count leads, sum revenue, or compute per-telecaller quality. Adding
# `.filter(Lead.deleted_at.is_(None))` to each of those query sites by hand is
# a filter someone forgets: the first aggregate that misses it makes an
# archived lead reappear as a number on the founder's dashboard with no row
# behind it to explain it, which is worse than not archiving at all.
#
# So the filter is applied centrally instead, via SQLAlchemy's do_orm_execute
# hook: every ORM SELECT touching Lead silently gains the criterion. Query
# sites stay unchanged and cannot opt out by omission — only deliberately, by
# setting the execution option below (used by the founder's restore and
# permanent-delete paths, which must be able to see an archived lead).
#
# Scope notes: this hooks ORM execution, so Core selects and raw SQL are NOT
# covered (none read leads today, and the analytics that do all go through the
# ORM). `is_column_load`/`is_relationship_load` are skipped so a lazy refresh
# of an already-loaded archived row doesn't error out mid-request.

from sqlalchemy import event  # noqa: E402
from sqlalchemy.orm import Session as _Session, with_loader_criteria  # noqa: E402

INCLUDE_ARCHIVED_LEADS = "include_archived_leads"


@event.listens_for(_Session, "do_orm_execute")
def _exclude_archived_leads(execute_state) -> None:
    if not execute_state.is_select:
        return
    if execute_state.is_column_load or execute_state.is_relationship_load:
        return
    if execute_state.execution_options.get(INCLUDE_ARCHIVED_LEADS, False):
        return
    # Imported here, not at module scope: app.models imports Base from this
    # module, so a top-level import would be circular.
    from app.models import Lead

    execute_state.statement = execute_state.statement.options(
        with_loader_criteria(Lead, lambda cls: cls.deleted_at.is_(None), include_aliases=True)
    )


# ---------------------------------------------------------------------------
# Every org-scoped model is invisible outside its tenant
# ---------------------------------------------------------------------------
#
# Tenant isolation used to be ~150 hand-written `.filter(X.org_id == ...)`
# calls across the routers. Three cross-tenant leaks are recorded in comments
# in calls.py, each one a forgotten filter on one new query. That is the same
# failure mode the archive hook above exists to close for `deleted_at`, so it
# gets the same mechanism: every ORM SELECT touching a model that carries an
# `org_id` column gains `org_id == <current tenant>`, centrally, from the
# contextvar the auth dependency sets (app/db/tenancy.py). The manual filters
# stay for now — the two are deliberately redundant until a coverage test has
# proven the hook and the router split can delete them (Phase 4).
#
# The set of models is DISCOVERED from the mapper registry, not listed here,
# so a new model with an `org_id` column is covered the day it is declared.
#
# No tenant set (workers on raw threads, startup recovery, scripts): the
# select runs unfiltered, exactly as today, and is logged at DEBUG. With
# TENANCY_STRICT=1 it raises instead — the switch to flip once every
# background path sets its tenant. `User` is exempt from the hook altogether
# (IDENTITY_BOOTSTRAP_MODELS in tenancy.py explains why): the queries that
# ESTABLISH a tenant run before one exists, and email/phone are unique across
# every org, so the clash checks in team.py have to see other orgs' rows.
#
# Opt-out is per statement and explicit: `execution_options(include_all_tenants=True)`
# — the same shape as INCLUDE_ARCHIVED_LEADS.
#
# Relationship loads are NOT filtered (`propagate_to_loaders=False`, plus the
# same is_relationship_load skip as above). A lazy load follows a foreign key
# from a row the tenant could already see, so it cannot cross tenants; and
# keeping it unfiltered means a legacy child row whose own org_id was never
# stamped (pre-backfill lead_analysis / processing_jobs) stays reachable via
# its parent, as it is today. The manual filters never applied to relationship
# loads either.
#
# The flush listener is the write-side counterpart: a NEW org-scoped row that
# was constructed without an org_id gets the tenant's. `_set_job` in calls.py
# builds `ProcessingJob(id=..., call_id=...)` with no org_id — every
# processing_jobs row is NULL today — and once the pipeline inherits the
# uploader's tenant, a scoped lookup for its own job row would miss it and
# create a duplicate on every stage change. Stamping on flush fixes that at
# the layer that knows the tenant, for every model at once.

import logging as _logging  # noqa: E402

from app.db.tenancy import (  # noqa: E402
    INCLUDE_ALL_TENANTS,
    TenantNotSetError,
    current_org_id,
    strict_mode,
    tenant_enforced_classes,
)

_tenancy_log = _logging.getLogger("app.db.tenancy")


def _tenant_criteria(org_id):
    # A real closure, not a default argument: with_loader_criteria tracks the
    # lambda's closure variables to build its statement-cache key, so a value
    # smuggled in via `lambda cls, org_id=org_id:` would be cached with the
    # first tenant's value and served to the next.
    return lambda cls: cls.org_id == org_id


@event.listens_for(_Session, "do_orm_execute")
def _scope_to_tenant(execute_state) -> None:
    if not execute_state.is_select:
        return
    if execute_state.is_column_load or execute_state.is_relationship_load:
        return
    if execute_state.execution_options.get(INCLUDE_ALL_TENANTS, False):
        return

    scoped = tenant_enforced_classes()
    org_id = current_org_id.get()
    if org_id is None:
        touched = [m.class_.__name__ for m in execute_state.all_mappers if m.class_ in scoped]
        if touched:
            if strict_mode():
                raise TenantNotSetError(
                    f"ORM select on org-scoped model(s) {touched} with no tenant set; "
                    f"wrap the caller in tenant(org_id) or opt out with "
                    f"execution_options({INCLUDE_ALL_TENANTS}=True)"
                )
            _tenancy_log.debug("unscoped select on %s (no tenant set)", touched)
        return

    criteria = _tenant_criteria(org_id)
    execute_state.statement = execute_state.statement.options(
        *[
            with_loader_criteria(cls, criteria, include_aliases=True, propagate_to_loaders=False)
            for cls in scoped
        ]
    )


@event.listens_for(_Session, "before_flush")
def _stamp_tenant_on_new_rows(session, flush_context, instances) -> None:
    org_id = current_org_id.get()
    if org_id is None:
        return
    scoped = tenant_enforced_classes()
    for obj in session.new:
        if isinstance(obj, scoped) and obj.org_id is None:
            obj.org_id = org_id
