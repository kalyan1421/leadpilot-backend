"""Founder-dashboard router aggregator.

This module used to BE the dashboard: ~1800 lines of routes, aggregation and
raw queries. Phase 4 of the architecture plan split it into thin routers over
services, and what is left here is the mount point — `app.main` imports
`router` from this module, and every route keeps its original path, method,
status code and response shape (pinned by
tests/test_w2_dashboard_services.py).

The prefix (`/api`) and the tag (`dashboard`) live here so the sub-routers
stay unaware of where they are mounted.

Registration order is load-bearing. Starlette matches routes in the order they
were added, not by specificity, so `app/api/leads_board.py` — which ends with
the `GET /leads/{lead_id}` wildcard — must be included LAST, after every
static `/leads/<x>` path in the other routers (`/leads/quality`,
`/leads/ageing`, `/leads/archived`, …). Getting this wrong is not a startup
error; it is a wildcard silently swallowing a real endpoint, which is how
`/leads/dedupe` and `/leads/archived` broke once already.

Where the code went
-------------------
- app/api/telecallers.py    → app/services/telecallers.py
- app/api/insights.py       → app/services/insights.py, app/services/reports.py
- app/api/notifications.py  → app/services/notifications.py
- app/api/leads_board.py    → app/services/leads_board.py
- shared vocabulary, timezone and alert-threshold helpers
                            → app/services/dashboard_common.py
"""

from fastapi import APIRouter

from app.api.insights import router as insights_router
from app.api.leads_board import router as leads_board_router
from app.api.notifications import router as notifications_router
from app.api.telecallers import router as telecallers_router

router = APIRouter(prefix="/api", tags=["dashboard"])

router.include_router(telecallers_router)
router.include_router(insights_router)
router.include_router(notifications_router)
# LAST — see the registration-order note above.
router.include_router(leads_board_router)
