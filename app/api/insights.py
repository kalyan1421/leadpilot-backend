"""Founder-dashboard aggregate routes: the home snapshot, revenue and goal,
the activity feed, lead quality / score distribution / ageing, the two
leakage reports and the insights and report-preview feeds built on them.

Thin over app/services/{insights,reports}.py. Mounted through
app/api/dashboard.py (prefix `/api`, tag `dashboard`) and registered BEFORE
app/api/leads_board.py, whose `/leads/{lead_id}` wildcard would otherwise
swallow the static `/leads/<x>` paths here (registration order, not
specificity, decides overlapping shapes in Starlette).
tests/test_w2_dashboard_services.py pins that order.

Handlers are plain `def` — FastAPI's threadpool, not the event loop (plan
§4.3 "Concurrency model"); the async auth dependency carries the tenant
contextvar in (docs/TENANCY.md).

`days` bounds the score/verdict-derived figures to a trailing window (default
`DEFAULT_WINDOW_DAYS`; `days=0` = all-time). The leakage and ageing reports
take no window: they exist to surface old rows.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.api.auth import require_permission
from app.database import get_db
from app.models import User
from app.services import insights, reports
from app.services.dashboard_common import DEFAULT_WINDOW_DAYS, date_range

router = APIRouter()

_DAYS = Query(
    DEFAULT_WINDOW_DAYS,
    ge=0,
    description="Trailing window, in days, for the score/verdict-derived figures. 0 = unbounded.",
)


def _window(days: int) -> Optional[int]:
    return days or None


@router.get("/dashboard/snapshot", status_code=status.HTTP_200_OK)
def get_dashboard_snapshot(
    start: Optional[str] = None,
    end: Optional[str] = None,
    days: int = _DAYS,
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """`start`/`end` (YYYY-MM-DD, inclusive) scope the new-lead and call
    counts; omit both for today's figures. The pipeline totals alongside them
    are current-state and not range-dependent — `ranged` says which you got."""
    s, e = date_range(start, end)
    return insights.snapshot(db, current_user.org_id, s, e, days=_window(days))


@router.get("/dashboard/revenue", status_code=status.HTTP_200_OK)
def get_dashboard_revenue(
    range_days: int = Query(30, alias="range"),
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Daily revenue series over 1/7/30/90 days plus the month-to-date totals."""
    return insights.revenue(db, current_user.org_id, current_user.organization, range_days)


@router.get("/dashboard/goal", status_code=status.HTTP_200_OK)
def get_dashboard_goal(
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Month-to-date progress against the org's monthly revenue target."""
    return insights.goal(db, current_user.org_id, current_user.organization)


@router.get("/dashboard/activity", status_code=status.HTTP_200_OK)
def get_dashboard_activity(
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """The eight most recent real events — closes, high-score leads, idle
    telecallers with a queue waiting."""
    return insights.activity(db, current_user.org_id)


@router.get("/leads/quality", status_code=status.HTTP_200_OK)
def get_leads_quality(
    days: int = _DAYS,
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Verdict mix, per-source volume and the source × outcome cross-tab."""
    return insights.lead_quality(db, current_user.org_id, days=_window(days))


@router.get("/leads/score-distribution", status_code=status.HTTP_200_OK)
def get_score_distribution(
    days: int = _DAYS,
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Latest BANT score per contact in the PRD's 5 bands, with the close rate
    per band (PRD Layer 3-B.2)."""
    return insights.score_distribution(db, current_user.org_id, days=_window(days))


@router.get("/leads/ageing", status_code=status.HTTP_200_OK)
def get_leads_ageing(
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Open leads bucketed by days-since-last-update, stalest first (PRD
    Layer 3-A.2)."""
    return insights.ageing(db, current_user.org_id)


@router.get("/leads/wastage", status_code=status.HTTP_200_OK)
def get_leads_wastage(
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Leads nobody has ever called, aged past the org's `wastage_days`."""
    return insights.wastage(db, current_user.org_id)


@router.get("/leads/zombie", status_code=status.HTTP_200_OK)
def get_leads_zombie(
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Leads stalled mid-pipeline past the org's `zombie_days`."""
    return insights.zombie(db, current_user.org_id)


@router.get("/insights", status_code=status.HTTP_200_OK)
def get_insights(
    days: int = _DAYS,
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """The rule-based AI Insights feed, each rule against the org's own
    configured threshold."""
    return {"insights": insights.insights(db, current_user.org_id, days=_window(days))}


@router.get("/reports/preview", status_code=status.HTTP_200_OK)
def get_report_preview(
    report_type: str,
    days: int = _DAYS,
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """A read-only preview of one of the four founder reports, assembled from
    the same services the matching dashboard page uses."""
    return reports.preview(db, current_user.org_id, report_type, days=_window(days))
