"""Org-scoped dashboard aggregates for the founder web portal — leads kanban
board and telecaller performance. Every query here filters to the caller's
org_id; nothing is cross-tenant.
"""

import asyncio
import calendar
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.attendance import IST, _today_ist
from app.api.auth import get_current_user, require_role
from app.database import INCLUDE_ARCHIVED_LEADS, get_db
from app.models import Attendance, AudioCall, Lead, LeadAnalysis, LeadStageChange, Notification, Organization, User
from app.utils.lead_intelligence import DEBRIEF_DIMENSIONS, averaged_debrief_dimensions, mmss_to_seconds
from app.utils.lead_ids import lead_display_id
from app.utils.memory_bubble import contact_key_from_call_id
from app.utils.notifications import add_notification
from app.utils.push_notifications import send_push_to_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["dashboard"])

KANBAN_STAGES = [
    "New", "Assigned", "Contacted", "Interested", "Proposal Sent",
    "Negotiation", "Closed Won", "Closed Lost", "Junk",
]

_DIMENSIONS = DEBRIEF_DIMENSIONS

# Built-in alert/status thresholds — used when an org hasn't set its own
# alert_config (settings → Alert Configuration). Keys mirror schemas_auth.AlertConfig.
_ALERT_DEFAULTS = {
    "wastage_days": 3,
    "zombie_days": 7,
    "performance_gap": 15,
    "quality_floor": 40,
    "break_threshold_min": 15,
    "inactive_threshold_min": 45,
    # ~3 months without a visit before a client is due a recall. A starting
    # point for a clinic, tunable per org — hair and skin treatment cycles
    # differ a lot.
    "recall_days": 90,
}


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize a DB-sourced datetime to UTC-aware before it's subtracted
    from `datetime.now(timezone.utc)` anywhere in this file. Postgres'
    DateTime(timezone=True) columns round-trip aware datetimes in
    production, but SQLite (the test DB) silently drops tzinfo — without
    this, every `days_stuck`/`idle_minutes`-style calculation below raises
    `TypeError: can't subtract offset-naive and offset-aware datetimes` the
    moment it hits a naive value, in tests today and for any legacy/migrated
    row missing tz info in the future."""
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Leads board (kanban)
# ---------------------------------------------------------------------------

def _latest_scores_by_contact(db: Session, org_id: str) -> Dict[str, float]:
    """{contact_key: latest bant_score}, newest call per contact wins.

    AudioCall has no contact_key column — it's derived from call_id (see
    contact_key_from_call_id) — so this groups in Python from a single org-
    scoped query rather than joining on a column that doesn't exist.
    """
    rows = (
        db.query(AudioCall.call_id, AudioCall.timestamp, LeadAnalysis.bant_score)
        .join(LeadAnalysis, LeadAnalysis.call_id == AudioCall.call_id)
        .filter(AudioCall.org_id == org_id, LeadAnalysis.status == "completed")
        .order_by(AudioCall.timestamp.asc())
        .all()
    )
    latest: Dict[str, float] = {}
    for call_id, _ts, bant_score in rows:
        if bant_score is not None:
            latest[contact_key_from_call_id(call_id)] = bant_score  # later rows overwrite → newest wins
    return latest


@router.get("/leads/board", status_code=status.HTTP_200_OK)
async def get_leads_board(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    leads = db.query(Lead).filter(Lead.org_id == current_user.org_id).all()
    now = datetime.now(timezone.utc)

    # Visit totals per client, in ONE grouped query rather than per row — the
    # Clients page shows lifetime value and last visit, which is what turns it
    # from a roster into a "who's due a recall?" list.
    from sqlalchemy import func as _func

    from app.models import ClientPackage, ClientVisit

    visit_totals = {
        lead_id: {"lifetime_value": total or 0, "last_visit_at": last}
        for lead_id, total, last in db.query(
            ClientVisit.lead_id,
            _func.sum(ClientVisit.amount),
            _func.max(ClientVisit.visited_at),
        )
        .filter(ClientVisit.org_id == current_user.org_id)
        .group_by(ClientVisit.lead_id)
    }

    # Prepaid packages are money received too, and the client record screen
    # counts them — so this has to as well, or the same customer shows two
    # different lifetime values on two screens. The amount is banked once here
    # and the sessions drawn from it carry no price, so nothing double-counts.
    #
    # A package does NOT touch last_visit_at: buying a block of sessions isn't
    # attending one, and treating it as a visit would silence a recall for a
    # client who paid and then never came in — the most important recall there
    # is.
    for lead_id, package_total in (
        db.query(ClientPackage.lead_id, _func.sum(ClientPackage.amount))
        .filter(ClientPackage.org_id == current_user.org_id)
        .group_by(ClientPackage.lead_id)
    ):
        row = visit_totals.setdefault(lead_id, {"lifetime_value": 0, "last_visit_at": None})
        row["lifetime_value"] += package_total or 0

    alert_config = _alert_config(db, current_user.org_id)
    recall_days = alert_config["recall_days"]
    recall_cutoff = now - timedelta(days=recall_days)

    scores_by_contact = _latest_scores_by_contact(db, current_user.org_id)
    # Not just telecallers: `created_by` can be the founder or an ad_manager,
    # so a telecaller-only map would render the founder's own additions as
    # "Unknown" — the exact question this audit trail exists to answer.
    org_users = {
        u.id: u.name
        for u in db.query(User).filter(User.org_id == current_user.org_id).all()
    }
    telecallers = org_users

    out = []
    for lead in leads:
        # A lead with no scored calls yet simply has no score (not zero, which
        # would misleadingly rank it as a confirmed-bad lead).
        score = scores_by_contact.get(lead.contact_key)
        score = round(score) if score is not None else None

        updated = _aware(lead.updated_at or lead.created_at)
        days_stuck = (now - updated).days if updated else 0

        out.append({
            "id": lead.id,
            "display_id": lead_display_id(current_user.organization.slug, lead.id),
            "name": lead.name or lead.contact_key,
            "phone": lead.phone,
            "reason": lead.reason,
            "source": lead.source,
            "score": score,
            "pipeline_stage": lead.pipeline_stage,
            "deal_value": lead.deal_value,
            "telecaller_name": telecallers.get(lead.assigned_to),
            # The owner's id as well as their name, so a screen can act on the
            # assignment (book a recall into that person's queue) and not just
            # print it.
            "assigned_to": lead.assigned_to,
            "days_stuck": max(0, days_stuck),
            # Who put this lead in the system, as opposed to who owns it.
            # created_by_role comes off the lead (a snapshot taken at creation)
            # rather than the user's role today, so a telecaller since promoted
            # doesn't retroactively turn their old additions into founder
            # additions. None on both = added before provenance was tracked.
            "created_by_name": org_users.get(lead.created_by),
            "created_by_role": lead.created_by_role,
            "created_at": lead.created_at.isoformat() if lead.created_at else None,
            # Customer status, independent of pipeline_stage — a reopened deal
            # is still a client. `is_client` is derived rather than stored so
            # the two can never disagree.
            "is_client": lead.client_since is not None,
            "client_since": lead.client_since.isoformat() if lead.client_since else None,
            # Zero/None rather than omitted, so the Clients page can say "no
            # visits logged yet" instead of rendering a blank cell.
            "lifetime_value": visit_totals.get(lead.id, {}).get("lifetime_value", 0),
            "last_visit_at": (
                visit_totals[lead.id]["last_visit_at"].isoformat()
                if lead.id in visit_totals and visit_totals[lead.id]["last_visit_at"]
                else None
            ),
            # "Has this client gone quiet?" — computed server-side so the rule
            # and its threshold live in ONE place rather than being re-derived
            # by every screen that asks.
            #
            # A client with no visits logged is NOT flagged: that's a
            # record-keeping gap, not a customer who stopped coming, and
            # conflating the two would bury the real recalls.
            "recall_due": bool(
                lead.client_since is not None
                and lead.id in visit_totals
                and visit_totals[lead.id]["last_visit_at"] is not None
                and _aware(visit_totals[lead.id]["last_visit_at"]) < recall_cutoff
            ),
        })

    return {"stages": KANBAN_STAGES, "leads": out, "recall_days": recall_days}



def _client_block(db: Session, lead: Lead) -> Dict[str, Any]:
    """Visit history + totals for a client, inline with lead detail so the
    Client tab needs no second request."""
    from app.api.client_records import _visits_payload

    return _visits_payload(db, lead)


def _set_client_flag(lead: Lead, is_client: bool) -> Lead:
    """Explicitly mark/unmark a lead as a customer.

    Shared by the founder's lead-details edit and the telecaller's by-contact
    endpoint so the two can't drift. Marking is idempotent — re-marking an
    existing client keeps the original `client_since` rather than resetting
    the date they became one.
    """
    if is_client:
        if lead.client_since is None:
            lead.client_since = datetime.now(timezone.utc)
    else:
        lead.client_since = None
    return lead


def _apply_stage_update(lead: Lead, body: Dict[str, Any]) -> Lead:
    """Shared by both the web Kanban (looked up by Lead.id) and the mobile
    pipeline strip (looked up by contact_key, see update_lead_stage_by_contact)
    so Closed Won/discount handling can't drift between the two callers."""
    stage = body.get("stage")
    if stage not in KANBAN_STAGES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"stage must be one of {KANBAN_STAGES}")

    # Pipeline defaults to forward-only: a lead may advance (or drop into the
    # terminal Closed Lost / Junk stages, which sit last) without any extra
    # justification — without SOME guard here, a lead moved to "Assigned"
    # could be clicked straight back to "New", silently undoing real progress
    # with no record of why. A backward move (including reopening a Closed
    # Won/Lost/Junk lead) is still allowed, but only with a non-empty `note`
    # explaining why — the caller (see both endpoints below) persists that
    # note to LeadStageChange regardless of direction, so every move is
    # auditable, but only a backward one is gated on having a reason. A no-op
    # (same stage) is always allowed. Unknown current stages (legacy rows)
    # are treated as "before everything" so they can still be classified.
    current = lead.pipeline_stage
    current_idx = KANBAN_STAGES.index(current) if current in KANBAN_STAGES else -1
    new_idx = KANBAN_STAGES.index(stage)
    if new_idx < current_idx:
        note = (body.get("note") or "").strip()
        if not note:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Moving a lead backward from '{current}' to '{stage}' requires "
                    "a non-empty 'note' explaining why."
                ),
            )

    lead.pipeline_stage = stage

    # Revenue tracking: a lead only counts toward the dashboard's revenue chart
    # while it's actually sitting in Closed Won with a closed_at timestamp — if
    # it's moved back out (reopened), clear closed_at so it stops counting
    # until it's closed again.
    if stage == "Closed Won":
        lead.closed_at = datetime.now(timezone.utc)
        # Winning a deal makes them a customer. Only stamped when it isn't
        # already set, so re-closing a reopened deal keeps the ORIGINAL date
        # they became a client rather than resetting the relationship clock.
        if lead.client_since is None:
            lead.client_since = lead.closed_at
        deal_value = body.get("deal_value")
        if deal_value is not None:
            lead.deal_value = _validated_amount("deal_value", deal_value)
        # Discount/margin tracking (PRD Layer 4-C) — only meaningful alongside
        # a Closed Won deal_value, so both are only ever set on this branch.
        list_price = body.get("list_price")
        if list_price is not None:
            lead.list_price = _validated_amount("list_price", list_price)
        discount_pct = body.get("discount_pct")
        if discount_pct is not None:
            lead.discount_pct = _validated_discount_pct(discount_pct)
    else:
        lead.closed_at = None
        # client_since is deliberately NOT cleared here. Reopening a deal means
        # the deal is back in play, not that the person stopped being a
        # customer — and clearing it would also destroy the original
        # became-a-client date with no way to recover it. Un-marking a client
        # is a separate, explicit action (see set_lead_client / the is_client
        # field on update_lead_details).

    return lead


def _validated_amount(field: str, value: Any) -> int:
    """deal_value/list_price go straight into revenue/margin figures on the
    dashboard — this endpoint takes a raw untyped dict body (no Pydantic
    schema), so `int(value)` on a non-numeric or negative input used to
    raise an uncaught ValueError/TypeError (an unhandled 500) instead of a
    clean 422, and there was no floor stopping a negative amount from
    silently corrupting those figures."""
    try:
        amount = int(value)
    except (TypeError, ValueError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"{field} must be a whole number")
    if amount < 0:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"{field} must not be negative")
    return amount


def _validated_discount_pct(value: Any) -> float:
    try:
        pct = float(value)
    except (TypeError, ValueError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="discount_pct must be a number")
    if not (0 <= pct <= 100):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="discount_pct must be between 0 and 100")
    return pct


def _log_stage_change(
    db: Session,
    lead: Lead,
    current_user: User,
    previous_stage: str,
    note: Optional[str],
) -> None:
    """Records every actual stage transition (skips true no-ops) so the
    pipeline has a full audit trail — not just the backward moves that
    require a note, though those are the ones where it matters most."""
    if previous_stage == lead.pipeline_stage:
        return
    db.add(
        LeadStageChange(
            id=str(uuid.uuid4()),
            org_id=current_user.org_id,
            lead_id=lead.id,
            telecaller_id=current_user.id,
            from_stage=previous_stage,
            to_stage=lead.pipeline_stage,
            note=(note or "").strip() or None,
        )
    )


def _notify_stage_change(
    db: Session,
    lead: Lead,
    current_user: User,
    previous_stage: str,
) -> None:
    if lead.pipeline_stage == previous_stage:
        return
    stage_copy = {
        "Interested": ("Lead marked interested", "success"),
        "Closed Won": ("Lead closed won", "success"),
        "Closed Lost": ("Lead marked lost", "danger"),
    }
    title, severity = stage_copy.get(lead.pipeline_stage, ("Lead stage updated", "info"))
    add_notification(
        db,
        org_id=current_user.org_id,
        notification_type="lead_stage_changed",
        title=title,
        message=f"{lead.name or lead.contact_key} moved from {previous_stage} to {lead.pipeline_stage}.",
        severity=severity,
        entity_type="lead",
        entity_id=lead.id,
        actor_name=current_user.name,
    )


@router.patch("/leads/{lead_id}/stage", status_code=status.HTTP_200_OK)
async def update_lead_stage(
    lead_id: str,
    body: Dict[str, Any],
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """Founder/admin only. This route is web-only: the Flutter app addresses
    leads by contact_key and calls update_lead_stage_by_contact below (see
    api_endpoints.dart), so gating by role here costs mobile nothing. On a bare
    get_current_user it was the widest hole in the pipeline — any telecaller
    token could move ANY lead in the org, including someone else's, to
    "Closed Won" with an arbitrary deal_value, and that value feeds the revenue
    dashboard and goal tracker directly. Its sibling PATCH /leads/{id}/details
    was already gated this way for the same reason."""
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.org_id == current_user.org_id).first()
    if lead is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Lead not found")

    previous_stage = lead.pipeline_stage
    lead = _apply_stage_update(lead, body)
    _log_stage_change(db, lead, current_user, previous_stage, body.get("note"))
    _notify_stage_change(db, lead, current_user, previous_stage)
    db.commit()
    # This is the by-Lead.id path only the web Kanban calls (the mobile app
    # only ever knows a lead by contact_key, see update_lead_stage_by_contact
    # below) — so a change here is always founder/admin-driven, and the
    # telecaller who owns the lead should hear about it rather than finding
    # out next time they open the app.
    if (
        current_user.role in ("founder", "admin")
        and lead.assigned_to
        and lead.assigned_to != current_user.id
        and lead.pipeline_stage != previous_stage
    ):
        # messaging.send() is a blocking HTTPS round-trip to Google — called
        # straight from this async handler it parks the whole event loop for
        # every other request in flight. Offloaded like the LLM calls in
        # calls.py.
        await asyncio.to_thread(
            send_push_to_user,
            db, lead.assigned_to,
            title="Lead stage updated",
            body=f"{lead.name or lead.contact_key} moved to {lead.pipeline_stage}",
            data={"type": "stage_changed", "lead_id": lead.id},
        )
    return {
        "id": lead.id,
        "pipeline_stage": lead.pipeline_stage,
        "deal_value": lead.deal_value,
        "list_price": lead.list_price,
        "discount_pct": lead.discount_pct,
    }


@router.patch("/leads/by-contact/{contact_key}/stage", status_code=status.HTTP_200_OK)
async def update_lead_stage_by_contact(
    contact_key: str,
    body: Dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Mobile-app variant of update_lead_stage: the Flutter app only ever knows
    a lead by contact_key (see AI_HANDOVER's contact_key convention), never the
    Lead.id UUID the web Kanban uses — so it needs its own lookup rather than
    forcing the client to learn a new identifier."""
    lead = (
        db.query(Lead)
        .filter(Lead.contact_key == contact_key, Lead.org_id == current_user.org_id)
        .first()
    )
    if lead is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Lead not found")

    previous_stage = lead.pipeline_stage
    lead = _apply_stage_update(lead, body)
    _log_stage_change(db, lead, current_user, previous_stage, body.get("note"))
    _notify_stage_change(db, lead, current_user, previous_stage)
    db.commit()
    return {
        "contact_key": lead.contact_key,
        "pipeline_stage": lead.pipeline_stage,
        "deal_value": lead.deal_value,
        "list_price": lead.list_price,
        "discount_pct": lead.discount_pct,
    }


@router.patch("/leads/by-contact/{contact_key}/client", status_code=status.HTTP_200_OK)
async def set_lead_client_by_contact(
    contact_key: str,
    body: Dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Mark/unmark a lead as a customer from the mobile app.

    Keyed by contact_key for the same reason update_lead_stage_by_contact is:
    the Flutter app never sees the Lead.id UUID. The founder equivalent is the
    `is_client` field on PATCH /leads/{id}/details — both route through
    _set_client_flag so the two can't drift.

    Per-telecaller scoped (LEAD_ASSIGNMENT_SPEC P0-2/P0-4): with strict scoping
    on, a telecaller must not be able to flip the customer status of a lead
    that isn't theirs just by knowing a contact_key. 404 rather than 403, so
    the response doesn't confirm the lead exists — same as get_lead_detail.
    """
    from app.api.calls import _scoping_active

    if "is_client" not in body or not isinstance(body["is_client"], bool):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="is_client must be true or false")

    lead = (
        db.query(Lead)
        .filter(Lead.contact_key == contact_key, Lead.org_id == current_user.org_id)
        .first()
    )
    if lead is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Lead not found")
    if _scoping_active(current_user) and lead.assigned_to != current_user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Lead not found")

    _set_client_flag(lead, body["is_client"])
    db.commit()
    db.refresh(lead)
    logger.info(
        "lead.client_flag lead_id=%s org_id=%s by_user=%s is_client=%s",
        lead.id, current_user.org_id, current_user.id, lead.client_since is not None,
    )
    return {
        "contact_key": lead.contact_key,
        "is_client": lead.client_since is not None,
        "client_since": lead.client_since.isoformat() if lead.client_since else None,
    }


# ---------------------------------------------------------------------------
# Telecaller performance
# ---------------------------------------------------------------------------

def _compute_telecaller_metrics(
    calls: List[AudioCall],
    analyses: Dict[str, LeadAnalysis],
    assigned_leads: List[Lead],
    compute_trend: bool = True,
) -> Dict[str, Any]:
    """Pure aggregation over already-fetched rows for one telecaller — split out
    from `_telecaller_metrics` so `_telecaller_metrics_batch` can pre-fetch all
    telecallers' rows in a handful of queries and reuse this instead of re-querying
    per telecaller."""
    total_calls = len(calls)
    connected = [c for c in calls if isinstance(c.transcript, dict) and c.transcript.get("turns")]
    connect_pct = round(100 * len(connected) / total_calls, 1) if total_calls else 0.0

    verdicts = [analyses[c.call_id].lead_verdict for c in calls if c.call_id in analyses]
    positive = [v for v in verdicts if v in ("Hot", "Warm")]
    positive_pct = round(100 * len(positive) / len(verdicts), 1) if verdicts else 0.0

    closed_won = [leadrow for leadrow in assigned_leads if leadrow.pipeline_stage == "Closed Won"]
    close_pct = round(100 * len(closed_won) / len(assigned_leads), 1) if assigned_leads else 0.0
    revenue = sum(leadrow.deal_value or 0 for leadrow in closed_won)

    debriefs = [analyses[c.call_id].agent_debrief for c in calls
                if c.call_id in analyses and isinstance(analyses[c.call_id].agent_debrief, dict)]
    # 5 dims * 20pts + punctuality * 10pts = /110 (punctuality is additive, see
    # lead_analyzer.py — doesn't change what the original 5 dims/scale mean).
    # Shared with the Manage Team page via averaged_debrief_dimensions so the
    # same telecaller can't show two different quality numbers.
    dims = averaged_debrief_dimensions(debriefs)
    quality = round(sum(dims.values())) if debriefs else 0

    talk_times = []
    for c in connected:
        turns = c.transcript.get("turns") or []
        if turns:
            secs = mmss_to_seconds(turns[-1].get("timestamp"))
            if secs is not None:
                talk_times.append(secs)
    talk_time_seconds = round(sum(talk_times) / len(talk_times)) if talk_times else 0

    # The trailing-14-vs-previous-14-day trend is relative to *now*, not to any
    # caller-supplied date range — comparing it against an arbitrary custom
    # range would be misleading, so range-scoped callers skip it (trend=None).
    trend = None
    if compute_trend:
        now = datetime.now(timezone.utc)
        cur_start, prev_start = now - timedelta(days=14), now - timedelta(days=28)
        cur_scores, prev_scores = [], []
        for c in calls:
            a = analyses.get(c.call_id)
            if not a or not isinstance(a.agent_debrief, dict):
                continue
            # Normalise before comparing against the tz-aware bounds below.
            # Postgres round-trips these aware, but SQLite (the test DB) and
            # any legacy row without tzinfo come back naive, and comparing the
            # two raises TypeError — the exact reason `_aware` exists.
            ts = _aware(c.timestamp)
            if ts is None:
                continue
            total = a.agent_debrief.get("total_score")
            if not isinstance(total, (int, float)):
                continue
            if ts >= cur_start:
                cur_scores.append(total)
            elif prev_start <= ts < cur_start:
                prev_scores.append(total)
        if cur_scores and prev_scores:
            trend = "up" if (sum(cur_scores) / len(cur_scores)) >= (sum(prev_scores) / len(prev_scores)) else "down"

    return {
        "calls": total_calls,
        "connected": len(connected),
        "connect_pct": connect_pct,
        "positive_pct": positive_pct,
        "closed_won": len(closed_won),
        "close_pct": close_pct,
        "revenue": revenue,
        "talk_time_seconds": talk_time_seconds,
        "quality": quality,
        "trend": trend,
        "dimensions": dims,
    }


def _telecaller_metrics(
    db: Session,
    telecaller_id: str,
    org_id: str,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Single-telecaller path — used by the detail endpoint, where one telecaller's
    worth of queries is the right cost. Bulk callers should use the _batch variant
    below instead of calling this in a loop.

    `start`/`end` (UTC, end exclusive) optionally scope the CALL-derived figures
    (calls, connect/positive %, quality, talk time) to that window, same as the
    dashboard snapshot convention — lead-derived figures (close %, revenue) stay
    current-state/all-time regardless, since a lead's assignment and its close
    can straddle any window and there's no non-arbitrary way to range-scope that
    ratio."""
    calls_query = db.query(AudioCall).filter(AudioCall.telecaller_id == telecaller_id, AudioCall.org_id == org_id)
    if start is not None:
        calls_query = calls_query.filter(AudioCall.timestamp >= start)
    if end is not None:
        calls_query = calls_query.filter(AudioCall.timestamp < end)
    calls = calls_query.all()

    analyses_query = (
        db.query(LeadAnalysis)
        .join(AudioCall, AudioCall.call_id == LeadAnalysis.call_id)
        .filter(AudioCall.telecaller_id == telecaller_id, AudioCall.org_id == org_id,
                LeadAnalysis.status == "completed")
    )
    if start is not None:
        analyses_query = analyses_query.filter(AudioCall.timestamp >= start)
    if end is not None:
        analyses_query = analyses_query.filter(AudioCall.timestamp < end)
    analyses = {a.call_id: a for a in analyses_query.all()}

    assigned_leads = db.query(Lead).filter(Lead.assigned_to == telecaller_id, Lead.org_id == org_id).all()
    return _compute_telecaller_metrics(calls, analyses, assigned_leads, compute_trend=start is None and end is None)


def _telecaller_metrics_batch(
    db: Session,
    telecaller_ids: List[str],
    org_id: str,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
) -> Dict[str, Dict[str, Any]]:
    """Same aggregation as `_telecaller_metrics`, but for many telecallers in 3
    queries total instead of 3 queries per telecaller — `get_telecaller_performance`,
    `_insights`, and the report-preview endpoint were all doing that N+1 in a loop.

    `start`/`end`: see `_telecaller_metrics` — only `get_telecaller_performance`
    (the Performance List page) passes these; every other caller omits them and
    gets the exact same all-time behavior as before."""
    if not telecaller_ids:
        return {}

    calls_query = db.query(AudioCall).filter(AudioCall.telecaller_id.in_(telecaller_ids), AudioCall.org_id == org_id)
    if start is not None:
        calls_query = calls_query.filter(AudioCall.timestamp >= start)
    if end is not None:
        calls_query = calls_query.filter(AudioCall.timestamp < end)
    calls_by_tc: Dict[str, List[AudioCall]] = {tid: [] for tid in telecaller_ids}
    for call in calls_query.all():
        calls_by_tc[call.telecaller_id].append(call)

    analyses_query = (
        db.query(LeadAnalysis)
        .join(AudioCall, AudioCall.call_id == LeadAnalysis.call_id)
        .filter(AudioCall.telecaller_id.in_(telecaller_ids), AudioCall.org_id == org_id,
                LeadAnalysis.status == "completed")
    )
    if start is not None:
        analyses_query = analyses_query.filter(AudioCall.timestamp >= start)
    if end is not None:
        analyses_query = analyses_query.filter(AudioCall.timestamp < end)
    analyses_by_call_id = {a.call_id: a for a in analyses_query.all()}

    leads_by_tc: Dict[str, List[Lead]] = {tid: [] for tid in telecaller_ids}
    for lead in (
        db.query(Lead)
        .filter(Lead.assigned_to.in_(telecaller_ids), Lead.org_id == org_id)
        .all()
    ):
        leads_by_tc[lead.assigned_to].append(lead)

    compute_trend = start is None and end is None
    return {
        tid: _compute_telecaller_metrics(calls_by_tc[tid], analyses_by_call_id, leads_by_tc[tid], compute_trend=compute_trend)
        for tid in telecaller_ids
    }


@router.get("/telecallers/performance", status_code=status.HTTP_200_OK)
async def get_telecaller_performance(
    start: Optional[str] = None,
    end: Optional[str] = None,
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """`start`/`end` (YYYY-MM-DD, inclusive) scope the call-derived figures to
    that window, same convention as /dashboard/snapshot; omit both for all-time."""
    s = _parse_snapshot_date(start, field="start")
    e = _parse_snapshot_date(end, field="end")
    if e is not None:
        e = e + timedelta(days=1)  # inclusive end date -> exclusive next-day bound
    if s is not None and e is not None and e <= s:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="end must be on or after start")

    telecallers = (
        db.query(User)
        .filter(User.org_id == current_user.org_id, User.role == "telecaller")
        .all()
    )

    metrics_by_tc = _telecaller_metrics_batch(db, [tc.id for tc in telecallers], current_user.org_id, start=s, end=e)
    results: List[Dict[str, Any]] = [
        {"id": tc.id, "name": tc.name, **metrics_by_tc[tc.id]} for tc in telecallers
    ]

    def _avg(key: str) -> float:
        vals = [r[key] for r in results]
        return round(sum(vals) / len(vals), 1) if vals else 0.0

    team_average = {
        "calls": round(_avg("calls")),
        "connect_pct": _avg("connect_pct"),
        "positive_pct": _avg("positive_pct"),
        "close_pct": _avg("close_pct"),
        "talk_time_seconds": round(_avg("talk_time_seconds")),
        "quality": round(_avg("quality")),
        "dimensions": {
            dim: round(sum(r["dimensions"][dim] for r in results) / len(results)) if results else 0
            for dim in _DIMENSIONS
        },
    }

    return {"telecallers": results, "team_average": team_average}


# ---------------------------------------------------------------------------
# Team health board (Active/Break/Inactive/Absent) — PRD Layer 1-B
# ---------------------------------------------------------------------------

# PRD's own status thresholds (Section 1-B "Status Definitions"):
# Active = on a call or logged in and making calls
# Break = logged in, no call in the last N min (org-configurable, see _alert_config)
# Inactive = no call in the last M min, or logged out
# Absent = not logged in during working hours


def _telecaller_status(
    now: datetime,
    attendance: Optional[Attendance],
    last_call_at: Optional[datetime],
    break_threshold_min: int = _ALERT_DEFAULTS["break_threshold_min"],
    inactive_threshold_min: int = _ALERT_DEFAULTS["inactive_threshold_min"],
) -> str:
    """Heuristic status derived from existing Attendance + AudioCall timestamps.
    There's no live presence/break-toggle system in this codebase, so this
    approximates the PRD's board rather than building real-time presence
    tracking — a telecaller who's actually on a break but has no stale-call
    signal yet (just checked in, hasn't called) would still read as Active."""
    if attendance is None or attendance.check_in_at is None:
        return "Absent"
    if attendance.check_out_at is not None:
        return "Inactive"

    reference = _aware(last_call_at or attendance.check_in_at)
    minutes_since = (now - reference).total_seconds() / 60
    if minutes_since <= break_threshold_min:
        return "Active"
    if minutes_since <= inactive_threshold_min:
        return "Break"
    return "Inactive"


@router.get("/telecallers/status", status_code=status.HTTP_200_OK)
async def get_team_status(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """Team Health board — one row per telecaller with a derived
    Active/Break/Inactive/Absent status plus today's calls/connected/
    closed/quality/revenue, reusing the same batch metrics as
    /telecallers/performance instead of re-querying."""
    telecallers = (
        db.query(User)
        .filter(User.org_id == current_user.org_id, User.role == "telecaller")
        .all()
    )
    telecaller_ids = [tc.id for tc in telecallers]

    now = datetime.now(timezone.utc)
    # "Today" is bucketed in IST (see attendance.py) — using the UTC calendar
    # date here would miss a just-checked-in telecaller's Attendance row
    # during the ~5.5h window where IST's date is already ahead of UTC's.
    today = _today_ist()
    start_of_today = datetime.combine(today, datetime.min.time(), tzinfo=IST)
    cfg = _alert_config(db, current_user.org_id)

    metrics_by_tc = _telecaller_metrics_batch(db, telecaller_ids, current_user.org_id)

    attendance_by_tc: Dict[str, Attendance] = {
        a.user_id: a
        for a in db.query(Attendance)
        .filter(
            Attendance.org_id == current_user.org_id,
            Attendance.user_id.in_(telecaller_ids),
            Attendance.date == today,
        )
        .all()
    }

    last_call_by_tc: Dict[str, datetime] = {}
    for call in (
        db.query(AudioCall)
        .filter(
            AudioCall.org_id == current_user.org_id,
            AudioCall.telecaller_id.in_(telecaller_ids),
            AudioCall.timestamp >= start_of_today,
        )
        .order_by(AudioCall.timestamp.asc())
        .all()
    ):
        last_call_by_tc[call.telecaller_id] = call.timestamp  # later rows overwrite -> latest wins

    # Today's closes: both the count and the money, from the same rows. They
    # used to disagree — the Performance Matrix's "Deals Closed Today" card was
    # fed by `closed_won`, which is every lead the telecaller has EVER closed,
    # while its rupee note came from here. A team that closed nothing today
    # read as "4 deals · 0" on a page whose subtitle is "how today is going".
    revenue_today_by_tc: Dict[str, int] = {tid: 0 for tid in telecaller_ids}
    closed_today_by_tc: Dict[str, int] = {tid: 0 for tid in telecaller_ids}
    for lead in (
        db.query(Lead)
        .filter(
            Lead.org_id == current_user.org_id,
            Lead.assigned_to.in_(telecaller_ids),
            Lead.pipeline_stage == "Closed Won",
            Lead.closed_at >= start_of_today,
        )
        .all()
    ):
        revenue_today_by_tc[lead.assigned_to] = (
            revenue_today_by_tc.get(lead.assigned_to, 0) + (lead.deal_value or 0)
        )
        closed_today_by_tc[lead.assigned_to] = closed_today_by_tc.get(lead.assigned_to, 0) + 1

    # Currently-open leads sitting with each telecaller — the Performance
    # Matrix's "Leads" column. Terminal stages excluded: a telecaller's
    # working queue, not their all-time assignment count.
    leads_assigned_by_tc: Dict[str, int] = {tid: 0 for tid in telecaller_ids}
    for lead in (
        db.query(Lead)
        .filter(
            Lead.org_id == current_user.org_id,
            Lead.assigned_to.in_(telecaller_ids),
            Lead.pipeline_stage.notin_(["Closed Won", "Closed Lost", "Junk"]),
        )
        .all()
    ):
        leads_assigned_by_tc[lead.assigned_to] = leads_assigned_by_tc.get(lead.assigned_to, 0) + 1

    def _idle_minutes(tc_id: str) -> Optional[int]:
        attendance = attendance_by_tc.get(tc_id)
        if attendance is None or attendance.check_in_at is None or attendance.check_out_at is not None:
            return None  # Absent/Inactive telecallers aren't "idling" — they're not on shift
        reference = _aware(last_call_by_tc.get(tc_id) or attendance.check_in_at)
        return max(0, round((now - reference).total_seconds() / 60))

    results = [
        {
            "id": tc.id,
            "name": tc.name,
            "status": _telecaller_status(
                now,
                attendance_by_tc.get(tc.id),
                last_call_by_tc.get(tc.id),
                cfg["break_threshold_min"],
                cfg["inactive_threshold_min"],
            ),
            "calls": metrics_by_tc.get(tc.id, {}).get("calls", 0),
            "connected": metrics_by_tc.get(tc.id, {}).get("connected", 0),
            # All-time: every lead of theirs currently sitting in Closed Won.
            "closed_won": metrics_by_tc.get(tc.id, {}).get("closed_won", 0),
            # Just today, and paired with revenue_today below off the same rows.
            "closed_today": closed_today_by_tc.get(tc.id, 0),
            "quality": metrics_by_tc.get(tc.id, {}).get("quality", 0),
            "trend": metrics_by_tc.get(tc.id, {}).get("trend"),
            "revenue_today": revenue_today_by_tc.get(tc.id, 0),
            "leads_assigned": leads_assigned_by_tc.get(tc.id, 0),
            "last_call_at": last_call_by_tc[tc.id].isoformat() if tc.id in last_call_by_tc else None,
            "idle_minutes": _idle_minutes(tc.id),
        }
        for tc in telecallers
    ]

    return {"telecallers": results}


# ---------------------------------------------------------------------------
# Coaching & Development recommendation queue (read-only) — PRD Layer 2-D
# ---------------------------------------------------------------------------

# /20 for the 5 original dimensions, /10 for punctuality (see lead_analyzer.py).
_COACHING_THRESHOLDS = {
    "opening": 12, "discovery": 12, "pitch": 12,
    "objection_handling": 12, "closing": 12, "punctuality": 5,
}
_COACHING_LABELS = {
    "opening": "Opening", "discovery": "Discovery", "pitch": "Pitch",
    "objection_handling": "Objection Handling", "closing": "Closing", "punctuality": "Punctuality",
}
_COACHING_ACTIONS = {
    "opening": "Review opening scripts and greeting technique",
    "discovery": "Coach on asking better discovery/qualifying questions",
    "pitch": "Practice pitch delivery and value-proposition framing",
    "objection_handling": "Role-play the team's most common objections",
    "closing": "Review closing techniques and call-to-action phrasing",
    "punctuality": "Work on call pacing — avoid dead air and rambling",
}
_COACHING_WINDOW_DAYS = 14
_COACHING_MIN_CALLS = 3  # below this, a low average isn't a confident signal


@router.get("/coaching/queue", status_code=status.HTTP_200_OK)
async def get_coaching_queue(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """
    Read-only recommendation queue: flags telecallers whose trailing-14-day
    average on any scoring dimension falls below a threshold. Derived entirely
    from existing call/analysis data — no new table, no session-logging or
    before/after tracking (explicitly out of scope for this pass, see plan).
    """
    telecallers = (
        db.query(User)
        .filter(User.org_id == current_user.org_id, User.role == "telecaller")
        .all()
    )
    telecaller_ids = [tc.id for tc in telecallers]
    window_start = datetime.now(timezone.utc) - timedelta(days=_COACHING_WINDOW_DAYS)

    calls_by_tc: Dict[str, List[AudioCall]] = {tid: [] for tid in telecaller_ids}
    for call in (
        db.query(AudioCall)
        .filter(
            AudioCall.telecaller_id.in_(telecaller_ids),
            AudioCall.org_id == current_user.org_id,
            AudioCall.timestamp >= window_start,
        )
        .all()
    ):
        calls_by_tc[call.telecaller_id].append(call)

    analyses_by_call_id = {
        a.call_id: a
        for a in db.query(LeadAnalysis)
        .join(AudioCall, AudioCall.call_id == LeadAnalysis.call_id)
        .filter(
            AudioCall.telecaller_id.in_(telecaller_ids),
            AudioCall.org_id == current_user.org_id,
            AudioCall.timestamp >= window_start,
            LeadAnalysis.status == "completed",
        )
        .all()
    }

    queue: List[Dict[str, Any]] = []
    for tc in telecallers:
        debriefs = [
            analyses_by_call_id[c.call_id].agent_debrief
            for c in calls_by_tc.get(tc.id, [])
            if c.call_id in analyses_by_call_id and isinstance(analyses_by_call_id[c.call_id].agent_debrief, dict)
        ]
        # Telecallers with no scored calls used to be dropped here, which made an
        # otherwise-empty queue read as "the whole team is above threshold" even
        # when someone had a 0/110 (i.e. no reviewed calls at all). Surface these
        # as their own queue items instead of hiding them.
        if len(debriefs) == 0:
            queue.append({
                "telecaller_id": tc.id,
                "telecaller_name": tc.name,
                "issue": f"No scored calls in the last {_COACHING_WINDOW_DAYS} days — nothing to coach on yet",
                "recommended_action": "Check that this telecaller is active and their calls are being recorded and analysed.",
                "priority": "High",
            })
            continue
        if len(debriefs) < _COACHING_MIN_CALLS:
            queue.append({
                "telecaller_id": tc.id,
                "telecaller_name": tc.name,
                "issue": (
                    f"Only {len(debriefs)} scored call(s) in the last {_COACHING_WINDOW_DAYS} days — "
                    "too few to assess dimensions reliably"
                ),
                "recommended_action": "Revisit once there are a few more scored calls this period.",
                "priority": "Low",
            })
            continue

        for dim, threshold in _COACHING_THRESHOLDS.items():
            vals = [d.get(f"{dim}_score") for d in debriefs if isinstance(d.get(f"{dim}_score"), (int, float))]
            if not vals:
                continue
            avg = sum(vals) / len(vals)
            if avg >= threshold:
                continue
            gap_ratio = (threshold - avg) / threshold
            priority = "High" if gap_ratio >= 0.5 else "Medium" if gap_ratio >= 0.25 else "Low"
            max_score = 10 if dim == "punctuality" else 20
            queue.append({
                "telecaller_id": tc.id,
                "telecaller_name": tc.name,
                "issue": (
                    f"{_COACHING_LABELS[dim]} averaging {round(avg, 1)}/{max_score} "
                    f"over the last {_COACHING_WINDOW_DAYS} days ({len(debriefs)} calls)"
                ),
                "recommended_action": _COACHING_ACTIONS[dim],
                "priority": priority,
            })

    priority_rank = {"High": 0, "Medium": 1, "Low": 2}
    queue.sort(key=lambda r: priority_rank[r["priority"]])
    return {"queue": queue}


# ---------------------------------------------------------------------------
# Founder home dashboard snapshot
# ---------------------------------------------------------------------------

def _snapshot(
    db: Session,
    org_id: str,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
) -> Dict[str, Any]:
    today = datetime.now(timezone.utc).date()
    start_of_today = datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc)
    start_of_tomorrow = start_of_today + timedelta(days=1)

    # New-lead and call counts are scoped to the [start, end) window when the
    # caller supplies a date range (the Daily Snapshot date picker); otherwise
    # they fall back to "today". Pipeline totals / hot / conversion below are
    # current-state and not range-dependent.
    win_start = start if start is not None else start_of_today
    win_end = end if end is not None else start_of_tomorrow
    ranged = start is not None or end is not None

    leads_today = (
        db.query(Lead)
        .filter(
            Lead.org_id == org_id,
            Lead.created_at >= win_start,
            Lead.created_at < win_end,
        )
        .count()
    )
    calls_today = (
        db.query(AudioCall)
        .filter(
            AudioCall.org_id == org_id,
            AudioCall.timestamp >= win_start,
            AudioCall.timestamp < win_end,
        )
        .count()
    )

    scores_by_contact = _latest_verdicts_by_contact(db, org_id)
    hot_leads = sum(1 for v in scores_by_contact.values() if v == "Hot")

    total_leads = db.query(Lead).filter(Lead.org_id == org_id).count()
    closed_won = (
        db.query(Lead)
        .filter(Lead.org_id == org_id, Lead.pipeline_stage == "Closed Won")
        .count()
    )
    conversion_rate_pct = round(100 * closed_won / total_leads, 1) if total_leads else 0.0

    return {
        "leads_today": leads_today,
        "calls_today": calls_today,
        "hot_leads": hot_leads,
        "conversion_rate_pct": conversion_rate_pct,
        "total_leads": total_leads,
        "ranged": ranged,
    }


def _parse_snapshot_date(value: Optional[str], *, field: str) -> Optional[datetime]:
    """Parse a YYYY-MM-DD query param to a UTC midnight datetime, or None."""
    if not value:
        return None
    try:
        d = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{field} must be a YYYY-MM-DD date",
        )
    return datetime.combine(d, datetime.min.time(), tzinfo=timezone.utc)


@router.get("/dashboard/snapshot", status_code=status.HTTP_200_OK)
async def get_dashboard_snapshot(
    start: Optional[str] = None,
    end: Optional[str] = None,
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """`start`/`end` (YYYY-MM-DD, inclusive) scope the new-lead and call counts to
    that window; omit both for today's figures."""
    s = _parse_snapshot_date(start, field="start")
    e = _parse_snapshot_date(end, field="end")
    if e is not None:
        e = e + timedelta(days=1)  # inclusive end date -> exclusive next-day bound
    if s is not None and e is not None and e <= s:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="end must be on or after start")
    return _snapshot(db, current_user.org_id, s, e)


# ---------------------------------------------------------------------------
# Revenue — chart + monthly goal
#
# Backed by Lead.deal_value / Lead.closed_at, populated when a lead is moved
# to "Closed Won" on the kanban board (see update_lead_stage above), and by
# Organization.monthly_revenue_target, set from the settings page. An org that
# hasn't set a target gets null target fields rather than a fabricated number.
# ---------------------------------------------------------------------------

_VALID_REVENUE_RANGE_DAYS = {1, 7, 30, 90}


def _closed_leads_between(db: Session, org_id: str, start: datetime, end: datetime) -> List[Lead]:
    return (
        db.query(Lead)
        .filter(
            Lead.org_id == org_id,
            Lead.pipeline_stage == "Closed Won",
            Lead.closed_at.isnot(None),
            Lead.closed_at >= start,
            Lead.closed_at < end,
        )
        .all()
    )


def _utc_date(dt: datetime):
    """dt.date() alone is wrong for a tz-aware datetime unless dt is already in
    UTC — psycopg2 returns timestamptz values in the connection's local
    timezone (IST here), not UTC, so `.date()` can disagree with the UTC
    calendar day used everywhere else in this file (worst around the
    UTC/IST midnight boundary, a ~5.5h window every day)."""
    return dt.astimezone(timezone.utc).date()


def _month_bounds(d) -> tuple:
    start = datetime(d.year, d.month, 1, tzinfo=timezone.utc)
    days_in_month = calendar.monthrange(d.year, d.month)[1]
    end = start + timedelta(days=days_in_month)
    return start, end, days_in_month


def _prev_month_bounds(month_start: datetime) -> tuple:
    prev_last_day = month_start - timedelta(days=1)
    return _month_bounds(prev_last_day)


@router.get("/dashboard/revenue", status_code=status.HTTP_200_OK)
async def get_dashboard_revenue(
    range_days: int = Query(30, alias="range"),
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    if range_days not in _VALID_REVENUE_RANGE_DAYS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"range must be one of {sorted(_VALID_REVENUE_RANGE_DAYS)}",
        )

    org = db.query(Organization).filter(Organization.id == current_user.org_id).first()
    org_id = current_user.org_id
    now = datetime.now(timezone.utc)
    today = now.date()

    month_start, month_end, days_in_month = _month_bounds(today)
    days_elapsed = today.day  # 1-indexed, inclusive of today

    # Daily totals for the full current month — used for MTD, on/off-target
    # day counts, and the previous-month comparison below.
    month_closed = _closed_leads_between(db, org_id, month_start, month_end)
    month_by_day: Dict[str, int] = {}
    for lead in month_closed:
        key = _utc_date(lead.closed_at).isoformat()
        month_by_day[key] = month_by_day.get(key, 0) + (lead.deal_value or 0)
    mtd_total = sum(month_by_day.values())

    target_per_day: Optional[float] = (
        org.monthly_revenue_target / days_in_month if org and org.monthly_revenue_target else None
    )
    on_target_days = off_target_days = None
    if target_per_day is not None:
        on_target_days, off_target_days = 0, 0
        for i in range(days_elapsed):
            day_key = (month_start.date() + timedelta(days=i)).isoformat()
            if month_by_day.get(day_key, 0) >= target_per_day:
                on_target_days += 1
            else:
                off_target_days += 1

    # Previous month, same number of elapsed days — an apples-to-apples
    # comparison for the "+X% vs last mo" figure.
    prev_start, _prev_end, prev_days_in_month = _prev_month_bounds(month_start)
    prev_compare_end = prev_start + timedelta(days=min(days_elapsed, prev_days_in_month))
    prev_partial_total = sum(
        (lead.deal_value or 0) for lead in _closed_leads_between(db, org_id, prev_start, prev_compare_end)
    )
    pct_change_vs_last_month = (
        round(100 * (mtd_total - prev_partial_total) / prev_partial_total, 1) if prev_partial_total > 0 else None
    )

    # Chart series for the selected range (1D/7D/30D/90D) — may span into
    # previous months, so it's queried separately from the month-scoped totals.
    window_start_date = today - timedelta(days=range_days - 1)
    window_start = datetime(window_start_date.year, window_start_date.month, window_start_date.day, tzinfo=timezone.utc)
    window_by_day: Dict[str, int] = dict(month_by_day)
    if window_start < month_start:
        for lead in _closed_leads_between(db, org_id, window_start, month_start):
            key = _utc_date(lead.closed_at).isoformat()
            window_by_day[key] = window_by_day.get(key, 0) + (lead.deal_value or 0)

    series = []
    for i in range(range_days):
        d = window_start_date + timedelta(days=i)
        series.append({"date": d.isoformat(), "day": d.day, "revenue": window_by_day.get(d.isoformat(), 0)})

    best_day = max(series, key=lambda p: p["revenue"]) if series and any(p["revenue"] for p in series) else None
    avg_per_day = round(mtd_total / days_elapsed) if days_elapsed else 0

    return {
        "range_days": range_days,
        "series": series,
        "mtd_total": mtd_total,
        "avg_per_day": avg_per_day,
        "best_day": best_day,
        "pct_change_vs_last_month": pct_change_vs_last_month,
        "target_per_day": round(target_per_day) if target_per_day is not None else None,
        "working_days_elapsed": days_elapsed,
        "days_in_month": days_in_month,
        "on_target_days": on_target_days,
        "off_target_days": off_target_days,
    }


@router.get("/dashboard/goal", status_code=status.HTTP_200_OK)
async def get_dashboard_goal(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    org = db.query(Organization).filter(Organization.id == current_user.org_id).first()
    org_id = current_user.org_id
    now = datetime.now(timezone.utc)
    today = now.date()

    month_start, month_end, days_in_month = _month_bounds(today)
    closed = _closed_leads_between(db, org_id, month_start, month_end)
    mtd_revenue = sum(lead.deal_value or 0 for lead in closed)
    deals_closed = len(closed)
    avg_deal_value = round(mtd_revenue / deals_closed) if deals_closed else None

    days_left = max(0, days_in_month - today.day)
    target = org.monthly_revenue_target if org else None
    pct_of_target = round(100 * mtd_revenue / target, 1) if target else None
    remaining = max(0, target - mtd_revenue) if target else None
    needed_per_day = round(remaining / days_left) if remaining is not None and days_left > 0 else (
        0 if remaining == 0 else None
    )

    return {
        "monthly_target": target,
        "mtd_revenue": mtd_revenue,
        "pct_of_target": pct_of_target,
        "days_left": days_left,
        "needed_per_day": needed_per_day,
        "deals_closed": deals_closed,
        "avg_deal_value": avg_deal_value,
    }


# ---------------------------------------------------------------------------
# Live activity feed — real recent events, no ad-platform-derived events
# (budget/campaign alerts) since Meta/Google Ads integration is out of scope
# per the campaigns page's own deliberate mock-data decision.
# ---------------------------------------------------------------------------

_IDLE_THRESHOLD_MINUTES = 30
_ACTIVE_QUEUE_STAGES = ["New", "Assigned", "Contacted", "Interested", "Proposal Sent", "Negotiation"]


@router.get("/dashboard/activity", status_code=status.HTTP_200_OK)
async def get_dashboard_activity(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    org_id = current_user.org_id
    now = datetime.now(timezone.utc)
    events: List[Dict[str, Any]] = []

    recent_closed = (
        db.query(Lead)
        .filter(Lead.org_id == org_id, Lead.pipeline_stage == "Closed Won", Lead.closed_at.isnot(None))
        .order_by(Lead.closed_at.desc())
        .limit(5)
        .all()
    )
    for lead in recent_closed:
        value = f"₹{lead.deal_value:,}" if lead.deal_value else "value not recorded"
        events.append({
            "id": f"deal-{lead.id}",
            "type": "success",
            "time": lead.closed_at.isoformat(),
            "title": "Deal Closed",
            "detail": f"{lead.name or lead.contact_key} · {value}",
            "cta": "View",
        })

    hot_rows = (
        db.query(AudioCall.call_id, AudioCall.timestamp, LeadAnalysis.bant_score)
        .join(LeadAnalysis, LeadAnalysis.call_id == AudioCall.call_id)
        .filter(
            AudioCall.org_id == org_id,
            LeadAnalysis.status == "completed",
            LeadAnalysis.lead_verdict == "Hot",
        )
        .order_by(AudioCall.timestamp.desc())
        .limit(5)
        .all()
    )
    leads_by_contact = {
        lead.contact_key: lead
        for lead in db.query(Lead).filter(Lead.org_id == org_id).all()
    }
    for call_id, ts, bant_score in hot_rows:
        contact_key = contact_key_from_call_id(call_id)
        lead = leads_by_contact.get(contact_key)
        name = lead.name if lead and lead.name else contact_key
        source = lead.source if lead else None
        events.append({
            "id": f"hot-{call_id}",
            "type": "info",
            "time": ts.isoformat() if ts else now.isoformat(),
            "title": "High-score Lead",
            "detail": f"{source or 'Unknown source'} · {name} · Score {round(bant_score)}",
            "cta": "Assign",
        })

    telecallers = db.query(User).filter(User.org_id == org_id, User.role == "telecaller").all()
    last_call_by_tc: Dict[str, datetime] = {}
    for tc_id, ts in (
        db.query(AudioCall.telecaller_id, AudioCall.timestamp)
        .filter(AudioCall.org_id == org_id, AudioCall.telecaller_id.isnot(None))
        .all()
    ):
        if tc_id not in last_call_by_tc or ts > last_call_by_tc[tc_id]:
            last_call_by_tc[tc_id] = ts
    queue_counts: Dict[str, int] = {}
    for lead in db.query(Lead).filter(Lead.org_id == org_id, Lead.pipeline_stage.in_(_ACTIVE_QUEUE_STAGES)).all():
        if lead.assigned_to:
            queue_counts[lead.assigned_to] = queue_counts.get(lead.assigned_to, 0) + 1
    for tc in telecallers:
        queue = queue_counts.get(tc.id, 0)
        if queue == 0:
            continue
        last_call = _aware(last_call_by_tc.get(tc.id))
        idle_minutes = int((now - last_call).total_seconds() / 60) if last_call else None
        if idle_minutes is not None and idle_minutes < _IDLE_THRESHOLD_MINUTES:
            continue
        idle_label = f"idle {idle_minutes} min" if idle_minutes is not None else "no calls yet"
        events.append({
            "id": f"idle-{tc.id}",
            "type": "warning",
            "time": (last_call or now).isoformat(),
            "title": "Telecaller Idle",
            "detail": f"{tc.name} · {idle_label} · {queue} lead{'s' if queue != 1 else ''} in queue",
            "cta": "Review",
        })

    events.sort(key=lambda e: e["time"], reverse=True)
    return {"events": events[:8]}


# ---------------------------------------------------------------------------
# Founder notification centre — durable event feed for lead and telecaller
# activity. Insights remain a separate, computed feed under AI Insights.
# ---------------------------------------------------------------------------

def _serialize_notification(row: Notification) -> Dict[str, Any]:
    return {
        "id": row.id,
        "type": row.type,
        "title": row.title,
        "message": row.message,
        "severity": row.severity,
        "entity_type": row.entity_type,
        "entity_id": row.entity_id,
        "actor_name": row.actor_name,
        "created_at": _aware(row.created_at).isoformat() if row.created_at else None,
        "read_at": _aware(row.read_at).isoformat() if row.read_at else None,
    }


@router.get("/notifications", status_code=status.HTTP_200_OK)
async def get_notifications(
    unread_only: bool = False,
    limit: int = Query(50, ge=1, le=100),
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    query = db.query(Notification).filter(Notification.org_id == current_user.org_id)
    if unread_only:
        query = query.filter(Notification.read_at.is_(None))
    rows = query.order_by(Notification.created_at.desc()).limit(limit).all()
    unread_count = (
        db.query(Notification)
        .filter(Notification.org_id == current_user.org_id, Notification.read_at.is_(None))
        .count()
    )
    return {"notifications": [_serialize_notification(row) for row in rows], "unread_count": unread_count}


@router.patch("/notifications/{notification_id}/read", status_code=status.HTTP_200_OK)
async def mark_notification_read(
    notification_id: str,
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    row = (
        db.query(Notification)
        .filter(Notification.id == notification_id, Notification.org_id == current_user.org_id)
        .first()
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Notification not found")
    if row.read_at is None:
        row.read_at = datetime.now(timezone.utc)
        db.commit()
    return _serialize_notification(row)


@router.post("/notifications/read-all", status_code=status.HTTP_200_OK)
async def mark_all_notifications_read(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    rows = (
        db.query(Notification)
        .filter(Notification.org_id == current_user.org_id, Notification.read_at.is_(None))
        .all()
    )
    now = datetime.now(timezone.utc)
    for row in rows:
        row.read_at = now
    db.commit()
    return {"marked_read": len(rows)}


# ---------------------------------------------------------------------------
# Lead quality deep-dive
# ---------------------------------------------------------------------------

def _latest_verdicts_by_contact(db: Session, org_id: str) -> Dict[str, str]:
    """{contact_key: latest lead_verdict}, newest call per contact wins.

    Mirrors _latest_scores_by_contact's approach (AudioCall has no contact_key
    column; it's derived from call_id) but tracks lead_verdict instead of
    bant_score.
    """
    rows = (
        db.query(AudioCall.call_id, AudioCall.timestamp, LeadAnalysis.lead_verdict)
        .join(LeadAnalysis, LeadAnalysis.call_id == AudioCall.call_id)
        .filter(AudioCall.org_id == org_id, LeadAnalysis.status == "completed")
        .order_by(AudioCall.timestamp.asc())
        .all()
    )
    latest: Dict[str, str] = {}
    for call_id, _ts, verdict in rows:
        if verdict:
            latest[contact_key_from_call_id(call_id)] = verdict  # later rows overwrite → newest wins
    return latest


def _lead_quality(db: Session, org_id: str) -> Dict[str, Any]:
    verdicts_by_contact = _latest_verdicts_by_contact(db, org_id)
    verdict_breakdown = {"Hot": 0, "Warm": 0, "Cold": 0, "Junk": 0}
    for verdict in verdicts_by_contact.values():
        if verdict in verdict_breakdown:
            verdict_breakdown[verdict] += 1

    leads = db.query(Lead).filter(Lead.org_id == org_id).all()
    source_breakdown: Dict[str, int] = {}
    # Cross-tab source × verdict/close — previously source_breakdown and
    # verdict_breakdown were computed independently, so "junk% per source"
    # couldn't be derived from the response at all.
    by_source: Dict[str, Dict[str, int]] = {}
    for lead in leads:
        source = lead.source or "Unknown"
        source_breakdown[source] = source_breakdown.get(source, 0) + 1
        row = by_source.setdefault(source, {"total": 0, "junk": 0, "positive": 0, "closed_won": 0})
        row["total"] += 1
        verdict = verdicts_by_contact.get(lead.contact_key)
        if verdict == "Junk":
            row["junk"] += 1
        if verdict in ("Hot", "Warm"):
            row["positive"] += 1
        if lead.pipeline_stage == "Closed Won":
            row["closed_won"] += 1

    source_matrix = [
        {
            "source": source,
            "total": row["total"],
            "junk_pct": round(100 * row["junk"] / row["total"], 1) if row["total"] else 0.0,
            "positive_pct": round(100 * row["positive"] / row["total"], 1) if row["total"] else 0.0,
            "close_pct": round(100 * row["closed_won"] / row["total"], 1) if row["total"] else 0.0,
        }
        for source, row in by_source.items()
    ]
    source_matrix.sort(key=lambda r: r["total"], reverse=True)

    scores_by_contact = _latest_scores_by_contact(db, org_id)
    avg_bant_score = (
        round(sum(scores_by_contact.values()) / len(scores_by_contact), 1)
        if scores_by_contact else None
    )

    return {
        "verdict_breakdown": verdict_breakdown,
        "source_breakdown": source_breakdown,
        "source_matrix": source_matrix,
        "avg_bant_score": avg_bant_score,
    }


@router.get("/leads/quality", status_code=status.HTTP_200_OK)
async def get_leads_quality(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    return _lead_quality(db, current_user.org_id)


_SCORE_BANDS = [(81, 100, "81-100"), (61, 80, "61-80"), (41, 60, "41-60"), (21, 40, "21-40"), (0, 20, "0-20")]


@router.get("/leads/score-distribution", status_code=status.HTTP_200_OK)
async def get_score_distribution(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """Buckets each contact's latest BANT score into the PRD's 5 bands, with
    close-rate per band (PRD Layer 3-B.2)."""
    scores_by_contact = _latest_scores_by_contact(db, current_user.org_id)
    leads = db.query(Lead).filter(Lead.org_id == current_user.org_id).all()
    stage_by_contact = {lead.contact_key: lead.pipeline_stage for lead in leads}

    bands = []
    total = len(scores_by_contact)
    for lo, hi, label in _SCORE_BANDS:
        contacts = [ck for ck, score in scores_by_contact.items() if lo <= score <= hi]
        count = len(contacts)
        closed = sum(1 for ck in contacts if stage_by_contact.get(ck) == "Closed Won")
        bands.append({
            "label": label,
            "count": count,
            "pct_of_total": round(100 * count / total, 1) if total else 0.0,
            "close_rate_pct": round(100 * closed / count, 1) if count else 0.0,
        })
    return {"bands": bands}


@router.get("/leads/ageing", status_code=status.HTTP_200_OK)
async def get_leads_ageing(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """Buckets open (non-terminal) leads by days-since-last-update (PRD Layer
    3-A.2) — reuses the same days_stuck computation as /leads/board."""
    leads = (
        db.query(Lead)
        .filter(
            Lead.org_id == current_user.org_id,
            Lead.pipeline_stage.notin_(["Closed Won", "Closed Lost", "Junk"]),
        )
        .all()
    )
    now = datetime.now(timezone.utc)
    summary = {"0-3": 0, "3-7": 0, "7+": 0}
    rows = []
    for lead in leads:
        updated = _aware(lead.updated_at or lead.created_at)
        days = max(0, (now - updated).days) if updated else 0
        bucket = "0-3" if days <= 3 else "3-7" if days <= 7 else "7+"
        summary[bucket] += 1
        rows.append({
            "id": lead.id,
            "name": lead.name or lead.contact_key,
            "source": lead.source,
            "pipeline_stage": lead.pipeline_stage,
            "days_stuck": days,
            "bucket": bucket,
        })
    rows.sort(key=lambda r: r["days_stuck"], reverse=True)
    return {"summary": summary, "leads": rows}


# ---------------------------------------------------------------------------
# Lead wastage — leads with zero calls, aged out
# ---------------------------------------------------------------------------


def _alert_config(db: Session, org_id: str) -> Dict[str, int]:
    """Merge an org's saved alert thresholds over the built-in defaults, keeping
    only sane numeric overrides so a malformed blob can't break the engine."""
    cfg = dict(_ALERT_DEFAULTS)
    org = db.query(Organization).filter(Organization.id == org_id).first()
    raw = org.alert_config if org else None
    if isinstance(raw, dict):
        for key in _ALERT_DEFAULTS:
            val = raw.get(key)
            if isinstance(val, (int, float)) and val >= 0:
                cfg[key] = int(val)
    return cfg


def _wasted_leads(db: Session, org_id: str, threshold_days: int = 3) -> List[Dict[str, Any]]:
    now = datetime.now(timezone.utc)

    called_contact_keys = {
        contact_key_from_call_id(call_id)
        for (call_id,) in db.query(AudioCall.call_id).filter(AudioCall.org_id == org_id).all()
    }

    leads = (
        db.query(Lead)
        .filter(Lead.org_id == org_id, Lead.pipeline_stage.in_(["New", "Assigned"]))
        .all()
    )

    wasted = []
    for lead in leads:
        if lead.contact_key in called_contact_keys:
            continue
        created = _aware(lead.created_at) or now
        days_since_created = (now - created).days
        if days_since_created >= threshold_days:
            wasted.append({
                "id": lead.id,
                "name": lead.name or lead.contact_key,
                "source": lead.source,
                "days_since_created": days_since_created,
                "pipeline_stage": lead.pipeline_stage,
            })

    wasted.sort(key=lambda l: l["days_since_created"], reverse=True)
    return wasted


@router.get("/leads/wastage", status_code=status.HTTP_200_OK)
async def get_leads_wastage(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    cfg = _alert_config(db, current_user.org_id)
    wasted = _wasted_leads(db, current_user.org_id, cfg["wastage_days"])
    # threshold_days mirrors what /api/leads/zombie already returns. Without it
    # the web app had no way to name or highlight against the org's configured
    # wastage_days, and was hardcoding its own unrelated cutoff.
    return {
        "leads": wasted,
        "total_wasted": len(wasted),
        "threshold_days": cfg["wastage_days"],
    }


# ---------------------------------------------------------------------------
# Zombie leads — stalled mid-pipeline
# ---------------------------------------------------------------------------

_ZOMBIE_EXCLUDED_STAGES = ["New", "Closed Won", "Closed Lost", "Junk"]
_ZOMBIE_THRESHOLD_DAYS = 7


def _zombie_leads(db: Session, org_id: str, threshold_days: int = _ZOMBIE_THRESHOLD_DAYS) -> List[Dict[str, Any]]:
    now = datetime.now(timezone.utc)

    leads = (
        db.query(Lead)
        .filter(Lead.org_id == org_id, ~Lead.pipeline_stage.in_(_ZOMBIE_EXCLUDED_STAGES))
        .all()
    )
    telecallers = {
        u.id: u.name
        for u in db.query(User).filter(User.org_id == org_id).all()
    }

    zombies = []
    for lead in leads:
        updated = _aware(lead.updated_at or lead.created_at)
        if updated is None:
            continue
        days_stalled = (now - updated).days
        if days_stalled >= threshold_days:
            zombies.append({
                "id": lead.id,
                "name": lead.name or lead.contact_key,
                "pipeline_stage": lead.pipeline_stage,
                "days_stalled": days_stalled,
                "telecaller_name": telecallers.get(lead.assigned_to),
            })

    zombies.sort(key=lambda l: l["days_stalled"], reverse=True)
    return zombies


@router.get("/leads/zombie", status_code=status.HTTP_200_OK)
async def get_leads_zombie(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    cfg = _alert_config(db, current_user.org_id)
    zombies = _zombie_leads(db, current_user.org_id, cfg["zombie_days"])
    return {"leads": zombies, "threshold_days": cfg["zombie_days"]}


@router.get("/leads/archived", status_code=status.HTTP_200_OK)
async def list_archived_leads(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """The archive bin — what restore_lead is reachable from.

    Registered before `/leads/{lead_id}` in this module so "archived" is not
    swallowed as a lead id by that wildcard route (the same shadowing that
    once broke /leads/dedupe — see get_lead_detail's docstring).
    """
    archived = (
        db.query(Lead)
        .execution_options(**{INCLUDE_ARCHIVED_LEADS: True})
        .filter(Lead.org_id == current_user.org_id, Lead.deleted_at.isnot(None))
        .order_by(Lead.deleted_at.desc())
        .all()
    )
    users = {u.id: u.name for u in db.query(User).filter(User.org_id == current_user.org_id).all()}
    return {
        "leads": [
            {
                "id": lead.id,
                "display_id": lead_display_id(current_user.organization.slug, lead.id),
                "name": lead.name or lead.contact_key,
                "phone": lead.phone,
                "source": lead.source,
                "pipeline_stage": lead.pipeline_stage,
                "deal_value": lead.deal_value,
                "telecaller_name": users.get(lead.assigned_to),
                "created_by_name": users.get(lead.created_by),
                "deleted_by_name": users.get(lead.deleted_by),
                "deleted_at": lead.deleted_at.isoformat() if lead.deleted_at else None,
            }
            for lead in archived
        ]
    }
@router.get("/leads/{lead_id}", status_code=status.HTTP_200_OK)
async def get_lead_detail(
    lead_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Everything the Lead Detail screen needs in one call: the lead itself,
    its full call/touchpoint history with AI scores, the cumulative memory
    bubble (see app/utils/memory_bubble.py), the next scheduled follow-up, and
    same-phone duplicate leads. Aggregation only — no field here is invented;
    a section with nothing behind it (no calls yet, no memory bubble built
    yet, no follow-up scheduled) comes back null/empty rather than faked.

    Also the SOLE route registered at this path shape (`/api/leads/{x}`) —
    calls.py's `get_lead_detail_for_telecaller` used to be a second,
    independent route at the identical shape and was silently shadowed by
    this one (registration order across routers, not path specificity,
    decides overlapping-shape matches in FastAPI/Starlette). Dispatching on
    role here, instead of leaving two competing routes, is what actually
    keeps the mobile app's Lead Detail screen (and `/api/leads/dedupe`,
    which that same wildcard was also swallowing) reachable — see the
    docstring on get_lead_detail_for_telecaller for the full story.
    """
    if current_user.role == "telecaller":
        from app.api.calls import get_lead_detail_for_telecaller

        return await get_lead_detail_for_telecaller(lead_id, db, current_user)

    from app.api.calls import _gather_contact_calls, _latest_call_block, _serialize_bubble
    from app.models import FollowUp, MemoryBubble

    # Accepts either the board's own `id` (a UUID) or a `contact_key` — the
    # mobile app and every other lead-scoped endpoint (e.g.
    # /leads/by-contact/{contact_key}/stage) address a lead by contact_key,
    # and this must stay reachable that way too, not just from the web
    # Kanban board's id-based navigation.
    lead = (
        db.query(Lead)
        .filter(Lead.org_id == current_user.org_id)
        .filter(or_(Lead.id == lead_id, Lead.contact_key == lead_id))
        .first()
    )
    # A call can land (auto-capture/upload) before any formal Lead row exists
    # — same "works even for a lead with no Lead row yet" contract the
    # telecaller endpoint already honors. Without this fallback, a founder
    # opening a contact's detail before a Lead row was ever created 404s even
    # though there's real call history to show.
    contact_key = lead.contact_key if lead else lead_id
    calls = _gather_contact_calls(contact_key, db, current_user.org_id)  # oldest first
    if not lead and not calls:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Lead {lead_id} not found")

    telecaller = (
        db.query(User).filter(User.id == lead.assigned_to).first()
        if lead and lead.assigned_to
        else None
    )
    creator = (
        db.query(User).filter(User.id == lead.created_by).first()
        if lead and lead.created_by
        else None
    )
    touchpoints = [
        {
            "call_id": c["call_id"],
            "timestamp": c["timestamp"],
            "lead_verdict": c["analysis"]["lead_verdict"],
            "score": c["analysis"]["bant_score"],
            # A not-relevant call still shows in the thread, but its score is
            # not a judgement about the lead — the UI says so rather than
            # printing a number the analyser doesn't stand behind.
            "analysis_status": c["analysis"]["status"],
            "relevance_reason": c["analysis"]["relevance_reason"],
            "has_audio": c["has_audio"],
            "duration_label": c["duration_label"],
            # call_summary is the structured {headline, key_moments, objections_raised,
            # commitments_made, overall_tone} object (see CallSummary in lib/api.ts) —
            # the timeline just needs the one-line headline, not the full object.
            "summary": (c["analysis"]["call_summary"] or {}).get("headline"),
            # Real per-call sentiment (positive/neutral/negative), not a score
            # proxy — same field the mobile app's history surfaces.
            "sentiment": c["analysis"]["sentiment_label"],
        }
        for c in reversed(calls)  # newest first, matching the timeline UI
    ]
    # Not-relevant calls are excluded from the trend for the same reason the
    # touchpoint table hides their score: the analyser explicitly does not
    # stand behind it, so plotting it draws a dip in lead quality that never
    # happened. They remain in `touchpoints` — the call still occurred.
    scored_history_calls = [
        c for c in calls
        if c["analysis"]["bant_score"] is not None and c["analysis"]["status"] != "not_relevant"
    ]
    score_history = [
        {"timestamp": c["timestamp"], "score": c["analysis"]["bant_score"]}
        for c in scored_history_calls
    ]
    latest_score = score_history[-1]["score"] if score_history else None

    bubble_row = (
        db.query(MemoryBubble)
        .filter(MemoryBubble.contact_key == contact_key, MemoryBubble.org_id == current_user.org_id)
        .first()
    )
    memory = _serialize_bubble(bubble_row) if bubble_row else None

    follow_up = (
        db.query(FollowUp)
        .filter(FollowUp.lead_id == lead.id, FollowUp.org_id == current_user.org_id, FollowUp.completed_at.is_(None))
        .order_by(FollowUp.due_at.asc())
        .first()
        if lead
        else None
    )

    duplicates = []
    if lead and lead.phone:
        dupes = (
            db.query(Lead)
            .filter(Lead.org_id == current_user.org_id, Lead.phone == lead.phone, Lead.id != lead.id)
            .all()
        )
        duplicates = [{"id": d.id, "name": d.name or d.contact_key, "pipeline_stage": d.pipeline_stage} for d in dupes]

    now = datetime.now(timezone.utc)
    updated = _aware((lead.updated_at or lead.created_at) if lead else None)
    days_stuck = max(0, (now - updated).days) if updated else 0

    return {
        "id": lead.id if lead else None,
        "display_id": lead_display_id(current_user.organization.slug, lead.id if lead else None),
        "name": (lead.name if lead else None) or contact_key.replace("_", " ").title(),
        "phone": lead.phone if lead else None,
        "reason": lead.reason if lead else None,
        "source": lead.source if lead else None,
        "pipeline_stage": lead.pipeline_stage if lead else None,
        "deal_value": lead.deal_value if lead else None,
        "score": latest_score,
        "telecaller_name": telecaller.name if telecaller else None,
        # The Edit modal's Assign-to dropdown needs the id, not just the
        # display name, to preselect the current owner — without it the modal
        # had to offer a "(keep current)" placeholder instead of showing who
        # the lead is actually assigned to.
        "assigned_to": lead.assigned_to if lead else None,
        "days_stuck": days_stuck,
        "created_at": lead.created_at.isoformat() if lead and lead.created_at else None,
        # Lead add-into-system audit: who put this lead in, in what capacity,
        # and when. All three are null for leads created before provenance was
        # tracked, and the UI says so rather than guessing.
        "created_by_name": creator.name if creator else None,
        "created_by_role": lead.created_by_role if lead else None,
        # Customer status — see Lead.client_since. Independent of
        # pipeline_stage, so a reopened deal still reads as a client.
        "is_client": bool(lead and lead.client_since),
        "client_since": lead.client_since.isoformat() if lead and lead.client_since else None,
        # After-sale record: services given and visits attended. Null for a
        # lead who isn't a client, so the Client tab simply doesn't exist for
        # them rather than showing an empty one.
        "client": _client_block(db, lead) if lead and lead.client_since else None,
        "touchpoints": touchpoints,
        # The most recent analysed call, in full, so the screen can show the
        # recording and that call's AI analysis directly under the lead's
        # details without three more round-trips. None when nothing is
        # analysed yet — the section is omitted rather than faked.
        "latest_call": _latest_call_block(calls, db, current_user.org_id),
        "score_history": score_history,
        "memory": memory,
        "follow_up": (
            {"note": follow_up.note, "due_at": follow_up.due_at.isoformat() if follow_up.due_at else None}
            if follow_up
            else None
        ),
        "duplicates": duplicates,
    }


# ---------------------------------------------------------------------------
# Founder lead deletion — archive (default) and permanent
# ---------------------------------------------------------------------------

def _load_lead_including_archived(db: Session, lead_id: str, org_id: str) -> Lead:
    """Fetch a lead by id OR contact_key, archived ones included.

    Every other read in this file goes through the global archive filter
    (app/database.py) and must not see archived leads. These three endpoints
    are the deliberate exception: restore and permanent-delete only ever
    operate on a lead that is already archived, so they'd 404 on their own
    target under the default filter.
    """
    lead = (
        db.query(Lead)
        .execution_options(**{INCLUDE_ARCHIVED_LEADS: True})
        .filter(Lead.org_id == org_id)
        .filter(or_(Lead.id == lead_id, Lead.contact_key == lead_id))
        .first()
    )
    if lead is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Lead {lead_id} not found")
    return lead


@router.delete("/leads/{lead_id}", status_code=status.HTTP_200_OK)
async def delete_lead(
    lead_id: str,
    permanent: bool = Query(
        False,
        description="Physically delete the lead row instead of archiving it. Irreversible.",
    ),
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """Remove a lead from the pipeline. Founder/admin only.

    Two modes, because "delete this lead" means two genuinely different things:

    - **Archive** (default). Sets `deleted_at`/`deleted_by`. The lead vanishes
      from the board, every list, every telecaller's inbox and every dashboard
      aggregate (enforced centrally — see app/database.py), but the row and all
      its history survive and a founder can restore it. This is the right
      default: the common cases are a junk enquiry or a wrong number, and both
      are recoverable mistakes.
    - **Permanent** (`?permanent=true`). Physically deletes the row, plus the
      records that are meaningless without it: its stage-change history and its
      pending follow-ups. Call-log rows are kept with `lead_id` cleared — those
      are activity/attendance records of work a telecaller actually did, and
      erasing them would quietly reduce that telecaller's measured output.

    **Call recordings, transcripts and AI analysis are NOT deleted in either
    mode.** They key off `contact_key`, not `lead_id`, and they're the org's
    record of calls that really happened — feeding attendance, quality scores
    and telecaller performance. Deleting a lead is a pipeline decision, not a
    licence to rewrite call history, so the response says plainly what was kept
    rather than letting the founder assume the recordings went too.
    """
    from app.models import CallLog, FollowUp

    lead = _load_lead_including_archived(db, lead_id, current_user.org_id)
    lead_name = lead.name or lead.contact_key

    if not permanent:
        if lead.deleted_at is not None:
            # Not an error — the caller wanted it gone and it is gone. Saying
            # so beats a 409 that a double-tap or a retry would trigger.
            return {
                "id": lead.id,
                "deleted": True,
                "permanent": False,
                "already_archived": True,
                "message": f"{lead_name} was already archived.",
            }
        lead.deleted_at = datetime.now(timezone.utc)
        lead.deleted_by = current_user.id
        add_notification(
            db,
            org_id=current_user.org_id,
            notification_type="lead_archived",
            title="Lead archived",
            message=f"{lead_name} was archived and removed from the pipeline.",
            severity="warning",
            entity_type="lead",
            entity_id=lead.id,
            actor_name=current_user.name,
        )
        db.commit()
        logger.info(
            "lead.archived id=%s org_id=%s by_user=%s", lead.id, current_user.org_id, current_user.id
        )
        return {
            "id": lead.id,
            "deleted": True,
            "permanent": False,
            "already_archived": False,
            "message": f"{lead_name} was archived. Its call history is unchanged and it can be restored.",
        }

    # Permanent. Logged BEFORE the delete — afterwards there is no row left to
    # identify what was destroyed, and this is the only remaining trace of it.
    logger.warning(
        "lead.permanently_deleted id=%s contact_key=%s name=%r org_id=%s by_user=%s stage=%s deal_value=%s",
        lead.id, lead.contact_key, lead_name, current_user.org_id,
        current_user.id, lead.pipeline_stage, lead.deal_value,
    )
    stage_changes = db.query(LeadStageChange).filter(LeadStageChange.lead_id == lead.id).delete(
        synchronize_session=False
    )
    follow_ups = db.query(FollowUp).filter(FollowUp.lead_id == lead.id).delete(
        synchronize_session=False
    )
    # Kept, not deleted: a call log is a record of work done, and the
    # telecaller's activity numbers are built from it.
    call_logs = (
        db.query(CallLog)
        .filter(CallLog.lead_id == lead.id)
        .update({CallLog.lead_id: None}, synchronize_session=False)
    )
    add_notification(
        db,
        org_id=current_user.org_id,
        notification_type="lead_deleted",
        title="Lead permanently deleted",
        message=f"{lead_name} was permanently deleted. Call recordings for this contact were kept.",
        severity="warning",
        entity_type="lead",
        entity_id=lead.id,
        actor_name=current_user.name,
    )
    db.delete(lead)
    db.commit()
    return {
        "id": lead.id,
        "deleted": True,
        "permanent": True,
        "message": f"{lead_name} was permanently deleted.",
        # Named explicitly so the founder isn't left guessing what a
        # "permanent" delete actually reached.
        "stage_changes_deleted": stage_changes,
        "follow_ups_deleted": follow_ups,
        "call_logs_detached": call_logs,
        "recordings_kept": True,
    }


@router.post("/leads/{lead_id}/restore", status_code=status.HTTP_200_OK)
async def restore_lead(
    lead_id: str,
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """Undo an archive — the reason archiving is the default delete.

    The lead returns at whatever pipeline stage it was archived from; that's
    where the work actually stopped, and resetting it to New would erase real
    progress. If its assigned telecaller has since been deactivated the lead
    comes back unassigned rather than silently owned by someone who can no
    longer log in.
    """
    lead = _load_lead_including_archived(db, lead_id, current_user.org_id)
    if lead.deleted_at is None:
        return {"id": lead.id, "restored": False, "message": "This lead is not archived."}

    lead.deleted_at = None
    lead.deleted_by = None

    owner_gone = False
    if lead.assigned_to:
        owner = (
            db.query(User)
            .filter(User.id == lead.assigned_to, User.is_active == True)  # noqa: E712
            .first()
        )
        if owner is None:
            lead.assigned_to = None
            owner_gone = True

    lead_name = lead.name or lead.contact_key
    add_notification(
        db,
        org_id=current_user.org_id,
        notification_type="lead_restored",
        title="Lead restored",
        message=f"{lead_name} was restored to the pipeline at {lead.pipeline_stage}.",
        severity="info",
        entity_type="lead",
        entity_id=lead.id,
        actor_name=current_user.name,
    )
    db.commit()
    logger.info(
        "lead.restored id=%s org_id=%s by_user=%s owner_cleared=%s",
        lead.id, current_user.org_id, current_user.id, owner_gone,
    )
    return {
        "id": lead.id,
        "restored": True,
        "pipeline_stage": lead.pipeline_stage,
        "assigned_to": lead.assigned_to,
        "message": (
            f"{lead_name} was restored, but its previous telecaller is no longer active — assign it to someone."
            if owner_gone
            else f"{lead_name} was restored at {lead.pipeline_stage}."
        ),
    }


@router.patch("/leads/{lead_id}/details", status_code=status.HTTP_200_OK)
async def update_lead_details(
    lead_id: str,
    body: Dict[str, Any],
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """Edits the lead's own fields — name/phone/reason/source/owner/deal value.
    Deliberately separate from PATCH /leads/{id}/stage, which owns pipeline_stage
    and its audit trail (LeadStageChange) — mixing the two here would let a
    plain field edit slip a stage change through without that trail. Only
    fields actually present in the body are touched (partial update); an
    unknown field is a 422, not a silent no-op.

    Founder/admin only — the mobile app never calls this (its own lead edits
    are a local-only override, never synced here). A plain telecaller token
    used to be able to reassign any lead in the org to themselves, or edit
    deal_value on an already-Closed-Won lead, with zero ownership check and
    zero audit trail (unlike the stage-change path, which logs every move).
    """
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.org_id == current_user.org_id).first()
    if not lead:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Lead {lead_id} not found")

    previous_assigned_to = lead.assigned_to
    requested_assigned_to = body.get("assigned_to") if "assigned_to" in body else previous_assigned_to
    editable = {"name", "phone", "reason", "source", "assigned_to", "deal_value"}
    # When converting to a client, deal_value rides along with the stage move
    # above (Closed Won owns it) — applying it again in the generic loop below
    # would be harmless but redundant, and confusing to read.
    converting = body.get("is_client") is True
    # `is_client` is accepted but handled separately below: it's a boolean the
    # caller sets, while the column behind it (client_since) is a timestamp, so
    # it can't go through the generic setattr loop.
    unknown = set(body.keys()) - editable - {"is_client"}
    if unknown:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Unsupported field(s): {sorted(unknown)}")

    if "is_client" in body:
        if not isinstance(body["is_client"], bool):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="is_client must be true or false")
        _set_client_flag(lead, body["is_client"])

        # Converting someone means the deal is won, so the stage follows —
        # but ONLY forward. Routed through _apply_stage_update rather than
        # assigning pipeline_stage directly, so closed_at, the deal value and
        # the revenue figures stay consistent with every other way a lead
        # reaches Closed Won; and _log_stage_change keeps the audit trail
        # honest about who moved it and why.
        #
        # Un-marking a client deliberately does NOT move the stage back: the
        # deal was still won, and reopening it is a separate, explicit action
        # with its own note requirement.
        if body["is_client"] and lead.pipeline_stage != "Closed Won":
            previous_stage = lead.pipeline_stage
            stage_body: Dict[str, Any] = {"stage": "Closed Won"}
            if body.get("deal_value") is not None:
                stage_body["deal_value"] = body["deal_value"]
            _apply_stage_update(lead, stage_body)
            _log_stage_change(db, lead, current_user, previous_stage, "Marked as a client")
            _notify_stage_change(db, lead, current_user, previous_stage)

    if "assigned_to" in body and body["assigned_to"] is not None:
        owner = (
            db.query(User)
            .filter(User.id == body["assigned_to"], User.org_id == current_user.org_id, User.role == "telecaller")
            .first()
        )
        if owner is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="assigned_to must be a telecaller on this org")

    # deal_value has no dedicated audit table (unlike pipeline_stage's
    # LeadStageChange) — a log line is a lightweight trail for "who changed
    # the revenue number on this lead, and from what", cheap enough not to
    # warrant a schema migration for what should be a rare, founder-only edit.
    if "deal_value" in body and body["deal_value"] != lead.deal_value:
        logger.info(
            "lead.deal_value changed lead_id=%s org_id=%s by_user=%s from=%s to=%s",
            lead.id, current_user.org_id, current_user.id, lead.deal_value, body["deal_value"],
        )

    for field in editable:
        if field in body:
            if field == "deal_value" and converting:
                continue
            setattr(lead, field, body[field])

    if requested_assigned_to != previous_assigned_to:
        assigned_to = db.query(User).filter(User.id == requested_assigned_to).first() if requested_assigned_to else None
        add_notification(
            db,
            org_id=current_user.org_id,
            notification_type="lead_assigned" if assigned_to else "lead_unassigned",
            title="Lead assigned" if assigned_to else "Lead unassigned",
            message=(
                f"{lead.name or lead.contact_key} was assigned to {assigned_to.name}."
                if assigned_to
                else f"{lead.name or lead.contact_key} no longer has a telecaller assigned."
            ),
            severity="info" if assigned_to else "warning",
            entity_type="lead",
            entity_id=lead.id,
            actor_name=current_user.name,
        )
    db.commit()
    db.refresh(lead)
    if requested_assigned_to and requested_assigned_to != previous_assigned_to:
        # Blocking Firebase round-trip — off the event loop (see update_lead_stage).
        await asyncio.to_thread(
            send_push_to_user,
            db, requested_assigned_to,
            title="New lead assigned",
            body=f"{lead.name or lead.contact_key} has been assigned to you",
            data={"type": "lead_assigned", "lead_id": lead.id},
        )
    telecaller = db.query(User).filter(User.id == lead.assigned_to).first() if lead.assigned_to else None
    # NOTE: this is deliberately a SUBSET of the lead-detail payload (no
    # touchpoints/memory/latest_call) — callers merge these fields into what
    # they already hold, or re-fetch. It is not a LeadDetail.
    return {
        "id": lead.id,
        "name": lead.name or lead.contact_key,
        "phone": lead.phone,
        "reason": lead.reason,
        "source": lead.source,
        "pipeline_stage": lead.pipeline_stage,
        "deal_value": lead.deal_value,
        "telecaller_name": telecaller.name if telecaller else None,
        "is_client": lead.client_since is not None,
        "client_since": lead.client_since.isoformat() if lead.client_since else None,
    }


# ---------------------------------------------------------------------------
# Telecaller performance detail (single telecaller)
# ---------------------------------------------------------------------------


def _call_duration_label(call) -> Optional[str]:
    """"MM:SS" of the last transcript turn ~= how long the call ran.

    AudioCall has no duration column, so this is the same derivation
    get_call_header and _gather_contact_calls use — reusing it is what keeps
    every screen quoting the SAME length for a call.
    """
    turns = (call.transcript or {}).get("turns", []) if isinstance(call.transcript, dict) else []
    return turns[-1].get("timestamp") if turns else None


def _leads_by_contact_key(db: Session, org_id: str, call_ids) -> Dict[str, Any]:
    """{contact_key: Lead} for the contacts these calls belong to.

    AudioCall has no lead FK — the link is `contact_key_from_call_id` — so this
    resolves the whole page's calls in ONE query instead of a lookup per row.
    """
    from app.utils.memory_bubble import contact_key_from_call_id

    keys = {contact_key_from_call_id(cid) for cid in call_ids}
    if not keys:
        return {}
    return {
        lead.contact_key: lead
        for lead in db.query(Lead).filter(Lead.org_id == org_id, Lead.contact_key.in_(keys))
    }


def _call_row(call, analysis, leads_by_key: Dict[str, Any]) -> Dict[str, Any]:
    """One call as every list on the Telecaller Detail page renders it.

    Shared by Call Log / Best Calls / Needs Review (one tabbed section in the
    UI) and the paginated call-log page, so a call can't describe itself
    differently depending on which tab you found it in.
    """
    from app.utils.memory_bubble import contact_key_from_call_id

    key = contact_key_from_call_id(call.call_id)
    lead = leads_by_key.get(key)
    debrief = analysis.agent_debrief if analysis and isinstance(analysis.agent_debrief, dict) else {}
    total_score = debrief.get("total_score")
    return {
        "call_id": call.call_id,
        "timestamp": call.timestamp.isoformat() if call.timestamp else None,
        "duration_label": _call_duration_label(call),
        # Who the call was with. Falls back to the contact_key (a phone number
        # in production) rather than "Unknown" when no Lead row exists — a call
        # can land before a lead is formally created.
        "lead_id": lead.id if lead else None,
        "lead_name": (lead.name if lead and lead.name else None) or key.replace("_", " ").title(),
        "phone": (lead.phone if lead else None) or (key if key.isdigit() else None),
        "lead_verdict": analysis.lead_verdict if analysis else None,
        "total_score": total_score if isinstance(total_score, (int, float)) else None,
        "has_audio": bool(call.audio_file_url),
        "capture_source": call.capture_source,
    }


@router.get("/telecallers/performance/{telecaller_id}", status_code=status.HTTP_200_OK)
async def get_telecaller_performance_detail(
    telecaller_id: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """`start`/`end` (YYYY-MM-DD, inclusive) scope calls, best/needs-review, and
    the timeline to that window, same convention as /dashboard/snapshot; omit
    both for all-time (the historical default)."""
    s = _parse_snapshot_date(start, field="start")
    e = _parse_snapshot_date(end, field="end")
    if e is not None:
        e = e + timedelta(days=1)  # inclusive end date -> exclusive next-day bound
    if s is not None and e is not None and e <= s:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="end must be on or after start")

    telecaller = (
        db.query(User)
        .filter(User.id == telecaller_id, User.org_id == current_user.org_id, User.role == "telecaller")
        .first()
    )
    if telecaller is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Telecaller not found")

    # Live status/idle — same rule as /telecallers/status, computed fresh here
    # (today's attendance + today's last call) regardless of the start/end
    # params above, which scope the historical metrics, not "is on shift now".
    now = datetime.now(timezone.utc)
    # "Today" is bucketed in IST (see attendance.py) — using the UTC calendar
    # date here would miss a just-checked-in telecaller's Attendance row
    # during the ~5.5h window where IST's date is already ahead of UTC's.
    today_ist = _today_ist()
    today_start = datetime.combine(today_ist, datetime.min.time(), tzinfo=IST)
    cfg = _alert_config(db, current_user.org_id)
    today_attendance = (
        db.query(Attendance)
        .filter(Attendance.org_id == current_user.org_id, Attendance.user_id == telecaller_id, Attendance.date == today_ist)
        .first()
    )
    today_last_call = (
        db.query(AudioCall)
        .filter(AudioCall.org_id == current_user.org_id, AudioCall.telecaller_id == telecaller_id, AudioCall.timestamp >= today_start)
        .order_by(AudioCall.timestamp.desc())
        .first()
    )
    today_last_call_at = _aware(today_last_call.timestamp if today_last_call else None)
    live_status = _telecaller_status(
        now, today_attendance, today_last_call_at, cfg["break_threshold_min"], cfg["inactive_threshold_min"]
    )
    idle_minutes = None
    if today_attendance is not None and today_attendance.check_in_at is not None and today_attendance.check_out_at is None:
        idle_minutes = max(0, round((now - (today_last_call_at or today_attendance.check_in_at)).total_seconds() / 60))

    metrics = _telecaller_metrics(db, telecaller_id, current_user.org_id, start=s, end=e)

    calls_query = db.query(AudioCall).filter(AudioCall.telecaller_id == telecaller_id, AudioCall.org_id == current_user.org_id)
    if s is not None:
        calls_query = calls_query.filter(AudioCall.timestamp >= s)
    if e is not None:
        calls_query = calls_query.filter(AudioCall.timestamp < e)
    calls = calls_query.all()

    analyses_query = (
        db.query(LeadAnalysis)
        .join(AudioCall, AudioCall.call_id == LeadAnalysis.call_id)
        .filter(AudioCall.telecaller_id == telecaller_id, AudioCall.org_id == current_user.org_id,
                LeadAnalysis.status == "completed")
    )
    if s is not None:
        analyses_query = analyses_query.filter(AudioCall.timestamp >= s)
    if e is not None:
        analyses_query = analyses_query.filter(AudioCall.timestamp < e)
    analyses = {a.call_id: a for a in analyses_query.all()}

    # Resolve every call's lead in one query — the three lists below and the
    # timeline all need the lead's name/number, and a per-row lookup would be
    # an N+1 across the whole page.
    leads_by_key = _leads_by_contact_key(db, current_user.org_id, [c.call_id for c in calls])

    scored_calls = [
        row
        for row in (_call_row(c, analyses.get(c.call_id), leads_by_key) for c in calls)
        if row["total_score"] is not None
    ]

    best_calls = sorted(scored_calls, key=lambda c: c["total_score"], reverse=True)[:5]
    needs_review = sorted(scored_calls, key=lambda c: c["total_score"])[:5]

    timeline_calls = sorted(
        [c for c in calls if c.timestamp is not None],
        key=lambda c: c.timestamp,
        reverse=True,
    )[:20]
    # Same row shape as best/needs-review: these are three TABS over one list
    # in the UI, so a call must describe itself identically in each.
    timeline = [_call_row(c, analyses.get(c.call_id), leads_by_key) for c in timeline_calls]

    # Last 14 real calendar days, zero-filled — the chart's own fixed window,
    # independent of the start/end params above (those scope the summary
    # metrics; this always answers "how did the last two weeks look").
    today = datetime.now(timezone.utc).date()
    window_start_date = today - timedelta(days=13)
    window_start = datetime(window_start_date.year, window_start_date.month, window_start_date.day, tzinfo=timezone.utc)
    recent_calls = (
        db.query(AudioCall)
        .filter(
            AudioCall.telecaller_id == telecaller_id,
            AudioCall.org_id == current_user.org_id,
            AudioCall.timestamp >= window_start,
        )
        .all()
    )
    counts_by_day: Dict[str, int] = {}
    for c in recent_calls:
        if c.timestamp is None:
            continue
        key = _utc_date(c.timestamp).isoformat()
        counts_by_day[key] = counts_by_day.get(key, 0) + 1
    daily_calls = [
        {"date": (window_start_date + timedelta(days=i)).isoformat(), "count": counts_by_day.get((window_start_date + timedelta(days=i)).isoformat(), 0)}
        for i in range(14)
    ]

    # Currently open leads sitting with this telecaller — same terminal-stage
    # exclusion as /telecallers/status's leads_assigned count, but the actual
    # rows here since the detail page lists them, not just counts them.
    open_leads = (
        db.query(Lead)
        .filter(
            Lead.org_id == current_user.org_id,
            Lead.assigned_to == telecaller_id,
            Lead.pipeline_stage.notin_(["Closed Won", "Closed Lost", "Junk"]),
        )
        .all()
    )
    # "Has anyone actually called this lead recently?" is the question this list
    # exists to answer, so each row carries its most recent call. Built from
    # `calls` (already fetched) rather than a query per lead.
    from app.utils.memory_bubble import contact_key_from_call_id

    latest_by_key: Dict[str, Any] = {}
    for c in calls:
        if c.timestamp is None:
            continue
        key = contact_key_from_call_id(c.call_id)
        current = latest_by_key.get(key)
        if current is None or c.timestamp > current.timestamp:
            latest_by_key[key] = c

    now_for_leads = datetime.now(timezone.utc)
    leads_assigned = []
    for l in open_leads:
        last = latest_by_key.get(l.contact_key)
        last_analysis = analyses.get(last.call_id) if last else None
        updated_at = _aware(l.updated_at or l.created_at)
        leads_assigned.append({
            "id": l.id,
            "name": l.name or l.contact_key,
            "pipeline_stage": l.pipeline_stage,
            "deal_value": l.deal_value,
            "phone": l.phone,
            "source": l.source,
            "reason": l.reason,
            "created_at": l.created_at.isoformat() if l.created_at else None,
            "days_stuck": max(0, (now_for_leads - updated_at).days) if updated_at else 0,
            # None when this telecaller has never called them — rendered as
            # "No calls yet", which is the actionable state.
            "last_call": _call_row(last, last_analysis, leads_by_key) if last else None,
        })

    return {
        "id": telecaller.id,
        "name": telecaller.name,
        "status": live_status,
        "idle_minutes": idle_minutes,
        **metrics,
        "best_calls": best_calls,
        "needs_review": needs_review,
        "timeline": timeline,
        "daily_calls": daily_calls,
        "leads_assigned": leads_assigned,
    }


@router.get("/telecallers/performance/{telecaller_id}/calls", status_code=status.HTTP_200_OK)
async def get_telecaller_call_log(
    telecaller_id: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
    skip: int = 0,
    limit: int = 50,
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """Paginated call log for one telecaller — the "View all" destination for
    the Telecaller Detail page's Call Log card, which only shows a handful
    inline (that inline `timeline` above is hard-capped at 20). Same
    start/end (YYYY-MM-DD, inclusive) convention as the detail endpoint
    above; omit both for all-time."""
    s = _parse_snapshot_date(start, field="start")
    e = _parse_snapshot_date(end, field="end")
    if e is not None:
        e = e + timedelta(days=1)
    if s is not None and e is not None and e <= s:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="end must be on or after start")

    telecaller = (
        db.query(User)
        .filter(User.id == telecaller_id, User.org_id == current_user.org_id, User.role == "telecaller")
        .first()
    )
    if telecaller is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Telecaller not found")

    limit = max(1, min(limit, 100))
    skip = max(0, skip)

    calls_query = db.query(AudioCall).filter(
        AudioCall.telecaller_id == telecaller_id, AudioCall.org_id == current_user.org_id
    )
    if s is not None:
        calls_query = calls_query.filter(AudioCall.timestamp >= s)
    if e is not None:
        calls_query = calls_query.filter(AudioCall.timestamp < e)

    total = calls_query.count()
    calls = calls_query.order_by(AudioCall.timestamp.desc()).offset(skip).limit(limit).all()

    call_ids = [c.call_id for c in calls]
    analyses = (
        {
            a.call_id: a
            for a in db.query(LeadAnalysis)
            .filter(LeadAnalysis.call_id.in_(call_ids), LeadAnalysis.status == "completed")
            .all()
        }
        if call_ids
        else {}
    )

    # Same enriched row as the detail page's tabs, so "View all" doesn't drop
    # the lead name / number / duration the founder was just looking at.
    leads_by_key = _leads_by_contact_key(db, current_user.org_id, call_ids)
    items = [_call_row(c, analyses.get(c.call_id), leads_by_key) for c in calls]

    return {"calls": items, "total": total, "skip": skip, "limit": limit}


# ---------------------------------------------------------------------------
# Rule-based insights
# ---------------------------------------------------------------------------

def _insights(db: Session, org_id: str) -> List[Dict[str, str]]:
    insights: List[Dict[str, str]] = []
    cfg = _alert_config(db, org_id)

    wasted = _wasted_leads(db, org_id, cfg["wastage_days"])
    if len(wasted) > 0:
        insights.append({
            "id": uuid.uuid4().hex,
            "category": "wastage",
            "severity": "high" if len(wasted) >= 5 else "medium",
            "title": f"{len(wasted)} leads have gone untouched for {cfg['wastage_days']}+ days",
            "description": (
                f"{len(wasted)} leads are still in New/Assigned with no calls made, "
                f"and have sat for {cfg['wastage_days']} or more days without contact."
            ),
        })

    zombies = _zombie_leads(db, org_id, cfg["zombie_days"])
    if len(zombies) > 0:
        insights.append({
            "id": uuid.uuid4().hex,
            "category": "zombie",
            "severity": "high" if len(zombies) >= 5 else "medium",
            "title": f"{len(zombies)} leads stalled mid-pipeline for {cfg['zombie_days']}+ days",
            "description": (
                f"{len(zombies)} leads have been sitting in an active pipeline stage "
                f"for {cfg['zombie_days']} or more days without progressing."
            ),
        })

    telecallers = (
        db.query(User)
        .filter(User.org_id == org_id, User.role == "telecaller")
        .all()
    )
    if telecallers:
        metrics_by_tc = _telecaller_metrics_batch(db, [tc.id for tc in telecallers], org_id)
        tc_metrics = [
            {"id": tc.id, "name": tc.name, **metrics_by_tc[tc.id]}
            for tc in telecallers
        ]
        team_avg_quality = sum(t["quality"] for t in tc_metrics) / len(tc_metrics)
        for t in tc_metrics:
            if team_avg_quality - t["quality"] > cfg["performance_gap"]:
                gap = round(team_avg_quality - t["quality"])
                insights.append({
                    "id": uuid.uuid4().hex,
                    "category": "performance",
                    "severity": "medium",
                    "title": f"{t['name']}'s quality score is {gap} points below team average",
                    "description": (
                        f"{t['name']} has a quality score of {t['quality']}, compared to the "
                        f"team average of {round(team_avg_quality, 1)}."
                    ),
                })

    quality = _lead_quality(db, org_id)
    if quality["avg_bant_score"] is not None and quality["avg_bant_score"] < cfg["quality_floor"]:
        insights.append({
            "id": uuid.uuid4().hex,
            "category": "quality",
            "severity": "low",
            "title": f"Average lead quality this period is below {cfg['quality_floor']}/100",
            "description": (
                f"The average BANT score across scored leads is {quality['avg_bant_score']}, "
                f"below the healthy threshold of {cfg['quality_floor']}."
            ),
        })

    return insights


@router.get("/insights", status_code=status.HTTP_200_OK)
async def get_insights(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    return {"insights": _insights(db, current_user.org_id)}


# ---------------------------------------------------------------------------
# Report preview
# ---------------------------------------------------------------------------

_REPORT_TYPES = ["weekly_summary", "telecaller_performance", "lead_quality", "leakage"]


async def _telecaller_performance_payload(db: Session, org_id: str) -> Dict[str, Any]:
    telecallers = (
        db.query(User)
        .filter(User.org_id == org_id, User.role == "telecaller")
        .all()
    )

    metrics_by_tc = _telecaller_metrics_batch(db, [tc.id for tc in telecallers], org_id)
    results: List[Dict[str, Any]] = [
        {"id": tc.id, "name": tc.name, **metrics_by_tc[tc.id]} for tc in telecallers
    ]

    def _avg(key: str) -> float:
        vals = [r[key] for r in results]
        return round(sum(vals) / len(vals), 1) if vals else 0.0

    team_average = {
        "calls": round(_avg("calls")),
        "connect_pct": _avg("connect_pct"),
        "positive_pct": _avg("positive_pct"),
        "close_pct": _avg("close_pct"),
        "talk_time_seconds": round(_avg("talk_time_seconds")),
        "quality": round(_avg("quality")),
        "dimensions": {
            dim: round(sum(r["dimensions"][dim] for r in results) / len(results)) if results else 0
            for dim in _DIMENSIONS
        },
    }

    return {"telecallers": results, "team_average": team_average}


@router.get("/reports/preview", status_code=status.HTTP_200_OK)
async def get_report_preview(
    report_type: str,
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    if report_type not in _REPORT_TYPES:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"report_type must be one of {_REPORT_TYPES}",
        )

    org_id = current_user.org_id

    if report_type == "weekly_summary":
        data = _snapshot(db, org_id)
        cfg = _alert_config(db, org_id)
        data["zombie_count"] = len(_zombie_leads(db, org_id, cfg["zombie_days"]))
        data["wastage_count"] = len(_wasted_leads(db, org_id, cfg["wastage_days"]))
    elif report_type == "telecaller_performance":
        data = await _telecaller_performance_payload(db, org_id)
    elif report_type == "lead_quality":
        data = _lead_quality(db, org_id)
    else:  # leakage
        cfg = _alert_config(db, org_id)
        wasted = _wasted_leads(db, org_id, cfg["wastage_days"])
        zombies = _zombie_leads(db, org_id, cfg["zombie_days"])
        data = {
            "wastage_threshold_days": cfg["wastage_days"],
            "zombie_threshold_days": cfg["zombie_days"],
            "wasted_leads": wasted,
            "zombie_leads": zombies,
        }

    return {
        "report_type": report_type,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "data": data,
    }
