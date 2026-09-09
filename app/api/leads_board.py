"""Leads-board routes: the founder's kanban, stage moves, lead detail, edits,
archive / restore / permanent delete. Thin: each handler validates the
request, resolves the caller and `db`, and makes one call into
app/services/leads_board.py, which owns the queries and transactions.

Mounted through app/api/dashboard.py (prefix `/api`, tag `dashboard`) and
included there LAST: this file ends with the `GET /leads/{lead_id}` wildcard,
and every static `/leads/<x>` route in the other dashboard routers has to be
registered ahead of it (registration order, not specificity, decides
overlapping shapes in Starlette). tests/test_w2_dashboard_services.py pins
that order.

Handlers are plain `def` — FastAPI runs them in its threadpool, so the
synchronous psycopg2 work no longer parks the event loop (architecture plan
§4.3 "Concurrency model"). The auth dependencies stay async: that is what
carries the tenant contextvar into this threadpool (docs/TENANCY.md).
"""

from __future__ import annotations

import inspect
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.auth import get_current_user, require_permission
from app.database import get_db
from app.models import User
from app.services import leads_board
from app.services.leads_board import BOARD_MAX_LIMIT
from app.utils.push_notifications import send_push_to_user

router = APIRouter()


@router.get("/leads/board", status_code=status.HTTP_200_OK)
def get_leads_board(
    limit: Optional[int] = Query(None, ge=1, le=BOARD_MAX_LIMIT),
    offset: int = Query(0, ge=0),
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
):
    """The kanban board, oldest first, with a `total`.

    Pagination is opt-in: omit `limit` and you get every lead, which is what
    the founder web asks for. A default page size here would truncate the
    board to the oldest N and silently hide the newest leads."""
    return leads_board.board(db, current_user, limit=limit, offset=offset)


@router.patch("/leads/{lead_id}/stage", status_code=status.HTTP_200_OK)
def update_lead_stage(
    lead_id: str,
    body: Dict[str, Any],
    current_user: User = Depends(require_permission("dashboard:write")),
    db: Session = Depends(get_db),
):
    """Founder/admin only. Web-only: the Flutter app addresses leads by
    contact_key and calls update_lead_stage_by_contact, so gating by role here
    costs mobile nothing — and on a bare get_current_user this was the widest
    hole in the pipeline (any telecaller token could move ANY lead to Closed
    Won with an arbitrary deal_value, straight into the revenue dashboard).

    `send_push_to_user` is passed by name so a test can patch it on this
    module; the FCM round-trip blocks, which is fine from the threadpool."""
    return leads_board.update_stage(db, current_user, lead_id, body, push=send_push_to_user)


@router.patch("/leads/by-contact/{contact_key}/stage", status_code=status.HTTP_200_OK)
def update_lead_stage_by_contact(
    contact_key: str,
    body: Dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Mobile-app variant of update_lead_stage: the Flutter app only ever knows
    a lead by contact_key, never the Lead.id UUID the web Kanban uses."""
    return leads_board.update_stage_by_contact(db, current_user, contact_key, body)


@router.patch("/leads/by-contact/{contact_key}/client", status_code=status.HTTP_200_OK)
def set_lead_client_by_contact(
    contact_key: str,
    body: Dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Mark/unmark a lead as a customer from the mobile app. The founder
    equivalent is the `is_client` field on PATCH /leads/{id}/details — both
    route through the same service so the two can't drift."""
    return leads_board.set_client_by_contact(db, current_user, contact_key, body)


@router.get("/leads/archived", status_code=status.HTTP_200_OK)
def list_archived_leads(
    limit: Optional[int] = Query(None, ge=1, le=BOARD_MAX_LIMIT),
    offset: int = Query(0, ge=0),
    current_user: User = Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
):
    """The archive bin — what restore_lead is reachable from. Registered
    before `/leads/{lead_id}` so "archived" is not swallowed as a lead id.

    Pagination is opt-in, as on the board: omit `limit` for the whole bin."""
    return leads_board.archived(db, current_user, limit=limit, offset=offset)


@router.get("/leads/{lead_id}", status_code=status.HTTP_200_OK)
async def get_lead_detail(
    lead_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The SOLE route at the `/api/leads/{x}` shape, dispatching on role:
    telecallers get the mobile Lead Detail shape from app.api.calls, founders
    the touchpoints shape from the service. Two routes at this shape used to
    shadow each other by registration order (see get_lead_detail_for_telecaller).

    Stays `async` only because the mobile branch is another router's coroutine
    (accepted as sync too, in case that module drops the `async`); the founder
    branch runs in the threadpool exactly as a `def` handler would, and the
    tenant contextvar reaches it the same way.
    """
    if current_user.role == "telecaller":
        from app.api.calls import get_lead_detail_for_telecaller

        result = get_lead_detail_for_telecaller(lead_id, db, current_user)
        return await result if inspect.isawaitable(result) else result

    return await run_in_threadpool(leads_board.lead_detail, db, current_user, lead_id)


@router.delete("/leads/{lead_id}", status_code=status.HTTP_200_OK)
def delete_lead(
    lead_id: str,
    permanent: bool = Query(
        False,
        description="Physically delete the lead row instead of archiving it. Irreversible.",
    ),
    current_user: User = Depends(require_permission("dashboard:write")),
    db: Session = Depends(get_db),
):
    """Remove a lead from the pipeline. Founder/admin only.

    - **Archive** (default): sets `deleted_at`/`deleted_by`; the lead vanishes
      from every list and aggregate (enforced centrally, app/database.py) but
      the row and its history survive and can be restored.
    - **Permanent** (`?permanent=true`): deletes the row plus its stage history
      and pending follow-ups; call-log rows are kept with `lead_id` cleared.

    Recordings, transcripts and analyses are NOT deleted in either mode — the
    response says so plainly rather than letting the founder assume otherwise.
    """
    return leads_board.delete_lead(db, current_user, lead_id, permanent=permanent)


@router.post("/leads/{lead_id}/restore", status_code=status.HTTP_200_OK)
def restore_lead(
    lead_id: str,
    current_user: User = Depends(require_permission("dashboard:write")),
    db: Session = Depends(get_db),
):
    """Undo an archive: the lead returns at the stage it was archived from,
    unassigned if its telecaller has since been deactivated."""
    return leads_board.restore_lead(db, current_user, lead_id)


@router.patch("/leads/{lead_id}/details", status_code=status.HTTP_200_OK)
def update_lead_details(
    lead_id: str,
    body: Dict[str, Any],
    current_user: User = Depends(require_permission("dashboard:write")),
    db: Session = Depends(get_db),
):
    """Edits the lead's own fields (name/phone/reason/source/owner/deal value)
    and the `is_client` flag. Separate from the stage route, which owns
    pipeline_stage and its audit trail. Founder/admin only — the mobile app
    never calls this."""
    return leads_board.update_details(db, current_user, lead_id, body, push=send_push_to_user)
