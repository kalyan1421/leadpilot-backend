"""Founder/admin-only AI operations endpoints: the live cost/latency page and
the drift check (audit §5.5). Thin by design — every handler is one call into
app.services.ai_metrics, which owns the SQL and is what scripts/ and the
Celery drift task reuse.

Handlers are plain `def`: the DB driver is synchronous, so FastAPI runs them
in its threadpool, and the tenant contextvar set by get_current_user is
copied into that thread (see app/db/tenancy.py). The explicit
`current_user.org_id` argument is the second, independent scope.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.auth import require_role
from app.database import get_db
from app.models import User
from app.services import ai_metrics

router = APIRouter(prefix="/api/admin/ai", tags=["admin-ai"])

_founder_or_admin = require_role("founder", "admin")


@router.get("/cost")
def daily_cost(
    days: int = Query(30, ge=1, le=365, description="trailing window in days"),
    db: Session = Depends(get_db),
    current_user: User = Depends(_founder_or_admin),
):
    """Per day, per stage: generations, ₹ cost, tokens, avg + p95 latency,
    truncation and error rates."""
    return ai_metrics.daily_cost(db, current_user.org_id, days=days)


@router.get("/calls/{call_id}/generations")
def call_generations(
    call_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(_founder_or_admin),
):
    """Every ledger row behind one call, with the cost total. An unknown or
    other-org call_id is simply an empty list — the ledger is a log, not a
    registry, and a call with no generations yet is a legitimate state."""
    return ai_metrics.per_call_cost(db, current_user.org_id, call_id)


@router.get("/projection")
def monthly_projection(
    db: Session = Depends(get_db),
    current_user: User = Depends(_founder_or_admin),
):
    """Last-7-day spend × 30/7, per telecaller, LLM (ledger) + STT (₹45/hr)."""
    return ai_metrics.monthly_projection(db, current_user.org_id)


@router.get("/drift")
def drift(
    db: Session = Depends(get_db),
    current_user: User = Depends(_founder_or_admin),
):
    """This week's verdict mix and mean BANT vs the trailing 8 weeks; the
    same computation the weekly Celery job runs (app/workers/tasks_ops.py)."""
    report = ai_metrics.drift(db, current_user.org_id)
    report["message"] = ai_metrics.drift_message(report)
    return report
