"""Telecaller routes: the performance list, the Team Health board, the
coaching queue, a single telecaller's detail page and its paginated call log.
Thin — each handler parses its query params and makes one call into
app/services/telecallers.py, which owns the queries.

Mounted through app/api/dashboard.py (prefix `/api`, tag `dashboard`);
tests/test_w2_dashboard_services.py pins every path, method and status.

Handlers are plain `def`: FastAPI runs them in its threadpool so the blocking
psycopg2 work no longer parks the event loop (architecture plan §4.3
"Concurrency model"). The auth dependency stays async — that is what sets the
tenant contextvar, which a threadpool handler inherits (docs/TENANCY.md).

`days` bounds the call-derived aggregates that still have to read a JSON
column in Python; it defaults to `DEFAULT_WINDOW_DAYS` and `days=0` means
"no bound" (the old all-time behaviour). An explicit `start`/`end` wins over
it. It goes away with the typed analysis columns.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.api.auth import require_permission
from app.database import get_db
from app.models import User
from app.services import telecallers
from app.services.dashboard_common import DEFAULT_WINDOW_DAYS, date_range

router = APIRouter()

_DAYS = Query(
    DEFAULT_WINDOW_DAYS,
    ge=0,
    description="Trailing window, in days, for the call-derived figures. 0 = unbounded.",
)


def _window(days: int) -> Optional[int]:
    return days or None


@router.get("/telecallers/performance", status_code=status.HTTP_200_OK)
def get_telecaller_performance(
    start: Optional[str] = None,
    end: Optional[str] = None,
    days: int = _DAYS,
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """`start`/`end` (YYYY-MM-DD, inclusive) scope the call-derived figures to
    that window, same convention as /dashboard/snapshot; omit both for the
    trailing `days` window."""
    s, e = date_range(start, end)
    return telecallers.performance(db, current_user.org_id, start=s, end=e, days=_window(days))


@router.get("/telecallers/status", status_code=status.HTTP_200_OK)
def get_team_status(
    days: int = _DAYS,
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Team Health board — one row per telecaller with a derived
    Active/Break/Inactive/Absent status plus calls/connected/closed/quality/
    revenue, from the same batch metrics as /telecallers/performance."""
    return telecallers.team_status(db, current_user, days=_window(days))


@router.get("/coaching/queue", status_code=status.HTTP_200_OK)
def get_coaching_queue(
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Read-only recommendation queue over the trailing 14 days of scored
    calls. No new table, no session logging — out of scope by plan."""
    return telecallers.coaching_queue(db, current_user.org_id)


@router.get("/telecallers/performance/{telecaller_id}", status_code=status.HTTP_200_OK)
def get_telecaller_performance_detail(
    telecaller_id: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
    days: int = _DAYS,
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """`start`/`end` (YYYY-MM-DD, inclusive) scope calls, best/needs-review and
    the timeline; the live status and the 14-day chart are always current."""
    s, e = date_range(start, end)
    return telecallers.performance_detail(
        db, current_user, telecaller_id, start=s, end=e, days=_window(days)
    )


@router.get("/telecallers/performance/{telecaller_id}/calls", status_code=status.HTTP_200_OK)
def get_telecaller_call_log(
    telecaller_id: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
    skip: int = 0,
    limit: int = 50,
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Paginated call log — the "View all" destination for the detail page's
    Call Log card, whose inline timeline is hard-capped at 20. Unwindowed by
    default: this is the full history, one page at a time."""
    s, e = date_range(start, end)
    return telecallers.call_log(db, current_user.org_id, telecaller_id, start=s, end=e, skip=skip, limit=limit)
