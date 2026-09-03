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
