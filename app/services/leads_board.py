"""Leads board service — the founder's kanban, stage moves, lead detail, edits,
archive / restore / permanent delete, and the "newest completed analysis per
contact" query every score-bearing dashboard figure is built on.

Owns
----
- `board`, `archived`: paginated listings (`limit`/`offset`/`total`).
- `update_stage`, `update_stage_by_contact`, `set_client_by_contact`,
  `update_details`: the write paths, each committing its own transaction and
  staging the founder notification / telecaller push that goes with it.
- `lead_detail`: the founder-web shape (touchpoints + memory + follow-up +
  duplicates); the mobile shape stays in app.api.calls.
- `delete_lead`, `restore_lead`: archive (default) and permanent delete.
- `LatestAnalyses`: one window-function statement that returns the newest
  completed analysis per lead — replaces the whole-table
  `_latest_scores_by_contact` / `_latest_verdicts_by_contact` loads.
- `contact_key_for(call)`: the grouping key for a call now that
  `audio_calls.lead_id` exists (Phase 3), with the legacy call_id regex only
  for rows the backfill could not match.

Indexes targeted (all lead with `org_id`, the tenant filter)
-------------------------------------------------------------
- `board`/`archived`: `ix_leads_org_pipeline_stage` for the org filter (the
  board has no stage filter yet; the leading column still serves), plus the
  `created_at, id` sort — a heap sort over one org's rows.
- `LatestAnalyses.load`: `ix_audio_calls_org_lead_id` for the org filter and
  the `PARTITION BY lead_id`; `ix_lead_analysis_call_id` (unique) for the join.
- money-per-lead subquery: `ix_client_visits_lead_id` /
  `ix_client_packages_lead_id` via `lead_id IN (page)`.
- `lead_detail`: PK / `uq_leads_org_contact_key` for the lead lookup;
  `uq_memory_bubbles_org_contact_key`; `ix_follow_ups_lead_id`;
  `ix_leads_phone` for duplicates.

Errors: services raise `HTTPException` (404 unknown lead, 400/422 invalid
body) — see app/services/dashboard_common.py for why.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional

from fastapi import HTTPException, status
from sqlalchemy import func, null, or_, select, union_all
from sqlalchemy.orm import Session

from app.database import INCLUDE_ARCHIVED_LEADS
from app.models import (
    AudioCall,
    CallLog,
    ClientPackage,
    ClientVisit,
    Lead,
    LeadAnalysis,
    LeadAssignmentChange,
    LeadStageChange,
    User,
)
from app.services.dashboard_common import KANBAN_STAGES, aware, merge_alert_config
from app.utils.lead_ids import client_display_id, lead_display_id
from app.utils.memory_bubble import contact_key_from_call_id
from app.utils.notifications import add_notification
from app.utils.push_notifications import send_push_to_user

logger = logging.getLogger(__name__)

#: No `limit` means the whole board, which is what the founder web asks for:
#: it sends no pagination params, renders every lead as a kanban card and has
#: no "next page" control. Defaulting to a page size here truncated the board
#: to the OLDEST N leads — silently hiding the newest ones, the only ones a
#: sales pipeline is really about. Pagination is therefore opt-in: pass
#: `limit` to get a page, omit it to get everything.
BOARD_DEFAULT_LIMIT = None
BOARD_MAX_LIMIT = 500

PushFn = Callable[..., Any]


# ---------------------------------------------------------------------------
# Contact identity
# ---------------------------------------------------------------------------

def contact_key_for(call) -> str:
    """The key a call groups under.

    `audio_calls.lead_id` (Phase 3) when it is set — that is a real FK, so two
    leads who happen to share a name no longer share a history. Only for rows
    the backfill migration could not match (NULL `lead_id`) does this fall back
    to the legacy slug regex-parsed out of `call_id`. Callers resolve a lead
    against BOTH its `id` and its `contact_key` (see `LatestAnalyses.for_lead`)
    so the two eras of rows meet.
    """
    return call.lead_id or contact_key_from_call_id(call.call_id)


# ---------------------------------------------------------------------------
# Newest completed analysis per contact
# ---------------------------------------------------------------------------

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class LatestAnalysis:
    call_id: str
    timestamp: Optional[datetime]
    bant_score: Optional[float]
    lead_verdict: Optional[str]

    def _sort_key(self) -> datetime:
        return aware(self.timestamp) or _EPOCH


class LatestAnalyses:
    """The newest `status='completed'` analysis for every contact in one org.

    One statement, not a table scan: `row_number() OVER (PARTITION BY
    audio_calls.lead_id ORDER BY timestamp DESC)` joined to `lead_analysis`,
    keeping `rn = 1`. Ordered by `timestamp` (the call's own time, which
    every read in the product already keys on and which tests backdate) rather
    than `created_at` (ingest time) — the two differ for backfilled and
    re-uploaded recordings. Rows with a NULL `lead_id` — calls the Phase-3
    backfill could not match to a lead — are all returned and grouped here by
    the legacy call_id slug, so nothing that was visible before disappears;
    that set only shrinks as `lead_id` is populated.

    Keys are lead ids for FK-linked calls and contact-key slugs for legacy
    rows; `for_lead` looks up both. Failed / pending / not_relevant analyses
    never take part, so a lead whose newest call failed keeps its last real
    score instead of dropping to nothing.

    # TODO(typed-columns): once lead_analysis carries `bant_total`/`verdict`
    # as real columns, the per-lead SELECT can become a plain
    # DISTINCT ON (lead_id) with no Python grouping at all.
    """

    def __init__(self, by_key: Dict[str, LatestAnalysis]):
        self.by_key = by_key

    @classmethod
    def load(cls, db: Session, org_id: str, *, since: Optional[datetime] = None) -> "LatestAnalyses":
        """`since` bounds the scan to calls at or after that instant.

        The org-wide aggregates pass it (a verdict from last year is not
        "this period's lead quality", and the bound keeps the window function
        off the whole history). `board` and `lead_detail` deliberately do NOT:
        they render one named lead's own latest score, which must not blank
        out because that lead has been quiet — a bounded read there would show
        an empty score column for a real, scored lead.
        """
        rn = (
            func.row_number()
            .over(
                partition_by=AudioCall.lead_id,
                order_by=(AudioCall.timestamp.desc(), AudioCall.call_id.desc()),
            )
            .label("rn")
        )
        ranked = (
            db.query(
                AudioCall.call_id.label("call_id"),
                AudioCall.lead_id.label("lead_id"),
                AudioCall.timestamp.label("timestamp"),
                LeadAnalysis.bant_score.label("bant_score"),
                LeadAnalysis.lead_verdict.label("lead_verdict"),
                rn,
            )
            .join(LeadAnalysis, LeadAnalysis.call_id == AudioCall.call_id)
            .filter(AudioCall.org_id == org_id, LeadAnalysis.status == "completed")
        )
        if since is not None:
            ranked = ranked.filter(AudioCall.timestamp >= since)
        ranked = ranked.subquery("ranked")
        rows = (
            db.query(
                ranked.c.call_id, ranked.c.lead_id, ranked.c.timestamp,
                ranked.c.bant_score, ranked.c.lead_verdict,
            )
            .filter(or_(ranked.c.rn == 1, ranked.c.lead_id.is_(None)))
            .all()
        )
        by_key: Dict[str, LatestAnalysis] = {}
        for call_id, lead_id, ts, bant_score, verdict in rows:
            key = lead_id or contact_key_from_call_id(call_id)
            candidate = LatestAnalysis(call_id, ts, bant_score, verdict)
            current = by_key.get(key)
            if current is None or candidate._sort_key() >= current._sort_key():
                by_key[key] = candidate
        return cls(by_key)

    def for_lead(self, lead_id: Optional[str], contact_key: Optional[str]) -> Optional[LatestAnalysis]:
        """The lead's newest analysis across both keying eras."""
        linked = self.by_key.get(lead_id) if lead_id else None
        legacy = self.by_key.get(contact_key) if contact_key else None
        if linked and legacy:
            return linked if linked._sort_key() >= legacy._sort_key() else legacy
        return linked or legacy

    def score_for(self, lead_id: Optional[str], contact_key: Optional[str]) -> Optional[float]:
        latest = self.for_lead(lead_id, contact_key)
        return latest.bant_score if latest else None

    def verdict_for(self, lead_id: Optional[str], contact_key: Optional[str]) -> Optional[str]:
        latest = self.for_lead(lead_id, contact_key)
        return latest.lead_verdict if latest else None

    def contacts(self) -> Iterable[LatestAnalysis]:
        """One entry per contact — what the org-wide counts (hot leads, verdict
        breakdown, score bands) iterate."""
        return self.by_key.values()

    def items(self) -> Iterable[tuple]:
        """(key, analysis) pairs; the key is a lead id or a legacy slug, which
        is what a caller joining back to `leads` needs to resolve either way."""
        return self.by_key.items()

    def scores(self) -> List[float]:
        return [a.bant_score for a in self.by_key.values() if a.bant_score is not None]

    def __len__(self) -> int:
        return len(self.by_key)


# ---------------------------------------------------------------------------
# Board
# ---------------------------------------------------------------------------

def _money_by_lead(db: Session, org_id: str, lead_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """{lead_id: {lifetime_value, last_visit_at}} for the leads on this page,
    in ONE grouped statement over `client_visits UNION ALL client_packages`.

    Prepaid packages are money received too, and the client record screen
    counts them — so this has to as well, or the same customer shows two
    different lifetime values on two screens. A package's amount is banked
    once and the sessions drawn from it carry no price, so nothing
    double-counts. A package does NOT touch last_visit_at: buying a block of
    sessions isn't attending one, and treating it as a visit would silence a
    recall for a client who paid and then never came in.
    """
    if not lead_ids:
        return {}
    visits = select(
        ClientVisit.lead_id.label("lead_id"),
        ClientVisit.amount.label("amount"),
        ClientVisit.visited_at.label("visited_at"),
    ).where(
        ClientVisit.org_id == org_id,
        ClientVisit.lead_id.in_(lead_ids),
        # R14 audit: bookings (scheduled/confirmed/no_show/cancelled) hold no
        # money, and a future scheduled_at must never become last_visit_at.
        ClientVisit.status == "attended",
    )
    packages = select(
        ClientPackage.lead_id.label("lead_id"),
        ClientPackage.amount.label("amount"),
        null().label("visited_at"),
    ).where(ClientPackage.org_id == org_id, ClientPackage.lead_id.in_(lead_ids))
    money = union_all(visits, packages).subquery("money")
    return {
        lead_id: {"lifetime_value": total or 0, "last_visit_at": last_visit}
        for lead_id, total, last_visit in db.query(
            money.c.lead_id, func.sum(money.c.amount), func.max(money.c.visited_at)
        ).group_by(money.c.lead_id)
    }


def _user_names(db: Session, org_id: str, user_ids: Iterable[Optional[str]]) -> Dict[str, str]:
    """{id: name} for the org members referenced by a page of leads. Not just
    telecallers: `created_by` can be the founder or an ad_manager, so a
    telecaller-only map would render the founder's own additions as
    "Unknown" — the exact question the audit trail exists to answer."""
    ids = {uid for uid in user_ids if uid}
    if not ids:
        return {}
    return dict(db.query(User.id, User.name).filter(User.org_id == org_id, User.id.in_(ids)))


def _page_total(query, rows: list, *, offset: int, limit: Optional[int]) -> int:
    """`total` for a page without a COUNT when the page itself proves the
    end: a short page (or the only page) is the whole set. An unbounded read
    (`limit is None`) always proves it — there is nothing after it."""
    if limit is None or (len(rows) < limit and (rows or offset == 0)):
        return offset + len(rows)
    return query.order_by(None).count()


def board(db: Session, user: User, *, limit: Optional[int] = BOARD_DEFAULT_LIMIT, offset: int = 0) -> Dict[str, Any]:
    org_id = user.org_id
    org = user.organization  # one lazy load; also serves the display-id prefix and alert config
    org_slug = org.slug if org else None
    now = datetime.now(timezone.utc)

    query = db.query(Lead).filter(Lead.org_id == org_id).order_by(Lead.created_at.asc(), Lead.id.asc())
    page = query.offset(offset)
    leads = (page.limit(limit) if limit is not None else page).all()
    total = _page_total(query, leads, offset=offset, limit=limit)

    money = _money_by_lead(db, org_id, [lead.id for lead in leads])
    recall_days = merge_alert_config(org.alert_config if org else None)["recall_days"]
    recall_cutoff = now - timedelta(days=recall_days)
    latest = LatestAnalyses.load(db, org_id)
    names = _user_names(db, org_id, [*(l.assigned_to for l in leads), *(l.created_by for l in leads)])

    out = []
    for lead in leads:
        # A lead with no scored calls yet simply has no score (not zero, which
        # would misleadingly rank it as a confirmed-bad lead).
        score = latest.score_for(lead.id, lead.contact_key)
        updated = aware(lead.updated_at or lead.created_at)
        days_stuck = (now - updated).days if updated else 0
        row_money = money.get(lead.id)
        last_visit = row_money["last_visit_at"] if row_money else None
        out.append({
            "id": lead.id,
            "display_id": lead_display_id(org, lead),
            "client_display_id": client_display_id(org, lead),
            "name": lead.name or lead.contact_key,
            "phone": lead.phone,
            "reason": lead.reason,
            "source": lead.source,
            "score": round(score) if score is not None else None,
            "pipeline_stage": lead.pipeline_stage,
            "deal_value": lead.deal_value,
            "telecaller_name": names.get(lead.assigned_to),
            # The owner's id as well as their name, so a screen can act on the
            # assignment (book a recall into that person's queue) and not just
            # print it.
            "assigned_to": lead.assigned_to,
            "days_stuck": max(0, days_stuck),
            # Who put this lead in the system, as opposed to who owns it.
            # created_by_role is a snapshot taken at creation, so a telecaller
            # since promoted doesn't retroactively turn their old additions
            # into founder additions. None on both = before provenance.
            "created_by_name": names.get(lead.created_by),
            "created_by_role": lead.created_by_role,
            "created_at": lead.created_at.isoformat() if lead.created_at else None,
            # Customer status, independent of pipeline_stage — a reopened deal
            # is still a client. Derived, not stored, so the two can't disagree.
            "is_client": lead.client_since is not None,
            "client_since": lead.client_since.isoformat() if lead.client_since else None,
            # Zero/None rather than omitted, so the Clients page can say "no
            # visits logged yet" instead of rendering a blank cell.
            "lifetime_value": row_money["lifetime_value"] if row_money else 0,
            "last_visit_at": last_visit.isoformat() if last_visit else None,
            # "Has this client gone quiet?" — computed server-side so the rule
            # and its threshold live in ONE place. A client with no visits
            # logged is NOT flagged: that's a record-keeping gap, not a
            # customer who stopped coming.
            "recall_due": bool(
                lead.client_since is not None and last_visit is not None and aware(last_visit) < recall_cutoff
            ),
        })

    return {"stages": KANBAN_STAGES, "leads": out, "recall_days": recall_days, "total": total}


def archived(db: Session, user: User, *, limit: Optional[int] = BOARD_DEFAULT_LIMIT, offset: int = 0) -> Dict[str, Any]:
    """The archive bin — what `restore_lead` is reachable from."""
    org_id = user.org_id
    org = user.organization
    query = (
        db.query(Lead)
        .execution_options(**{INCLUDE_ARCHIVED_LEADS: True})
        .filter(Lead.org_id == org_id, Lead.deleted_at.isnot(None))
        .order_by(Lead.deleted_at.desc(), Lead.id.asc())
    )
    page = query.offset(offset)
    leads = (page.limit(limit) if limit is not None else page).all()
    total = _page_total(query, leads, offset=offset, limit=limit)
    names = _user_names(
        db, org_id,
        [*(l.assigned_to for l in leads), *(l.created_by for l in leads), *(l.deleted_by for l in leads)],
    )
    return {
        "leads": [
            {
                "id": lead.id,
                "display_id": lead_display_id(org, lead),
                "client_display_id": client_display_id(org, lead),
                "name": lead.name or lead.contact_key,
                "phone": lead.phone,
                "source": lead.source,
                "pipeline_stage": lead.pipeline_stage,
                "deal_value": lead.deal_value,
                "telecaller_name": names.get(lead.assigned_to),
                "created_by_name": names.get(lead.created_by),
                "deleted_by_name": names.get(lead.deleted_by),
                "deleted_at": lead.deleted_at.isoformat() if lead.deleted_at else None,
            }
            for lead in leads
        ],
        "total": total,
    }


# ---------------------------------------------------------------------------
# Stage moves and the client flag
# ---------------------------------------------------------------------------

def validated_amount(field: str, value: Any) -> int:
    """deal_value/list_price go straight into revenue/margin figures on the
    dashboard — the endpoint takes a raw untyped dict body, so `int(value)`
    on a non-numeric or negative input used to raise an uncaught
    ValueError/TypeError (an unhandled 500) instead of a clean 422."""
    try:
        amount = int(value)
    except (TypeError, ValueError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"{field} must be a whole number")
    if amount < 0:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"{field} must not be negative")
    return amount


def validated_discount_pct(value: Any) -> float:
    try:
        pct = float(value)
    except (TypeError, ValueError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="discount_pct must be a number")
    if not (0 <= pct <= 100):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="discount_pct must be between 0 and 100")
    return pct


def apply_stage_update(lead: Lead, body: Dict[str, Any]) -> Lead:
    """Shared by the web Kanban (looked up by Lead.id), the mobile pipeline
    strip (looked up by contact_key) and the client conversion, so Closed Won
    / discount handling can't drift between callers. Pure: mutates the
    instance only, no session needed.

    Pipeline defaults to forward-only: a lead may advance (or drop into the
    terminal Closed Lost / Junk stages, which sit last) without justification.
    A backward move (including reopening a Closed Won/Lost/Junk lead) needs a
    non-empty `note` explaining why — the caller persists that note to
    LeadStageChange regardless of direction, so every move is auditable, but
    only a backward one is gated on having a reason. A no-op (same stage) is
    always allowed. Unknown current stages (legacy rows) are treated as
    "before everything" so they can still be classified.
    """
    stage = body.get("stage")
    if stage not in KANBAN_STAGES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"stage must be one of {KANBAN_STAGES}")

    current = lead.pipeline_stage
    current_idx = KANBAN_STAGES.index(current) if current in KANBAN_STAGES else -1
    if KANBAN_STAGES.index(stage) < current_idx and not (body.get("note") or "").strip():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Moving a lead backward from '{current}' to '{stage}' requires "
                "a non-empty 'note' explaining why."
            ),
        )

    lead.pipeline_stage = stage

    # Revenue tracking: a lead only counts toward the revenue chart while it
    # is actually sitting in Closed Won with a closed_at timestamp — moved
    # back out (reopened), closed_at is cleared so it stops counting until
    # it's closed again.
    if stage == "Closed Won":
        lead.closed_at = datetime.now(timezone.utc)
        # Winning a deal makes them a customer. Only stamped when not already
        # set, so re-closing a reopened deal keeps the ORIGINAL date they
        # became a client rather than resetting the relationship clock.
        if lead.client_since is None:
            lead.client_since = lead.closed_at
        if body.get("deal_value") is not None:
            lead.deal_value = validated_amount("deal_value", body["deal_value"])
        # Discount/margin tracking (PRD Layer 4-C) — only meaningful alongside
        # a Closed Won deal_value, so both are only ever set on this branch.
        if body.get("list_price") is not None:
            lead.list_price = validated_amount("list_price", body["list_price"])
        if body.get("discount_pct") is not None:
            lead.discount_pct = validated_discount_pct(body["discount_pct"])
    else:
        lead.closed_at = None
        # client_since is deliberately NOT cleared: reopening a deal means the
        # deal is back in play, not that the person stopped being a customer.
        # Un-marking a client is a separate, explicit action (set_client_flag).

    return lead


def set_client_flag(lead: Lead, is_client: bool) -> Lead:
    """Explicitly mark/unmark a lead as a customer. Idempotent: re-marking an
    existing client keeps the original `client_since`."""
    if is_client:
        if lead.client_since is None:
            lead.client_since = datetime.now(timezone.utc)
    else:
        lead.client_since = None
    return lead


def log_stage_change(db: Session, lead: Lead, actor: User, previous_stage: str, note: Optional[str]) -> None:
    """Records every actual stage transition (skips true no-ops) so the
    pipeline has a full audit trail — not just the backward moves that
    require a note, though those are the ones where it matters most."""
    if previous_stage == lead.pipeline_stage:
        return
    db.add(
        LeadStageChange(
            id=str(uuid.uuid4()),
            org_id=actor.org_id,
            lead_id=lead.id,
            telecaller_id=actor.id,
            from_stage=previous_stage,
            to_stage=lead.pipeline_stage,
            note=(note or "").strip() or None,
        )
    )


def notify_stage_change(db: Session, lead: Lead, actor: User, previous_stage: str) -> None:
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
        org_id=actor.org_id,
        notification_type="lead_stage_changed",
        title=title,
        message=f"{lead.name or lead.contact_key} moved from {previous_stage} to {lead.pipeline_stage}.",
        severity=severity,
        entity_type="lead",
        entity_id=lead.id,
        actor_name=actor.name,
    )


def _move_stage(db: Session, lead: Lead, actor: User, body: Dict[str, Any]) -> str:
    """Apply + audit + notify + commit; returns the stage the lead came from."""
    previous_stage = lead.pipeline_stage
    apply_stage_update(lead, body)
    log_stage_change(db, lead, actor, previous_stage, body.get("note"))
    notify_stage_change(db, lead, actor, previous_stage)
    db.commit()
    _stage_automations(db, lead, actor, previous_stage)
    return previous_stage


def _stage_automations(db: Session, lead: Lead, actor: User, previous_stage: str) -> None:
    from app.services import automation_run  # local: avoids an import cycle

    if lead.pipeline_stage != previous_stage:
        automation_run.fire(db, lead, "stage_changed", event={"stage": lead.pipeline_stage}, actor_id=actor.id)


def update_stage(
    db: Session, actor: User, lead_id: str, body: Dict[str, Any], *, push: PushFn = send_push_to_user
) -> Dict[str, Any]:
    """The by-Lead.id path only the web Kanban calls — so a change here is
    always founder/admin-driven, and the telecaller who owns the lead should
    hear about it rather than finding out next time they open the app.
    `push` is the FCM sender; a blocking HTTPS round-trip, which is fine from
    a threadpool handler (the caller is a sync endpoint)."""
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.org_id == actor.org_id).first()
    if lead is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Lead not found")

    previous_stage = _move_stage(db, lead, actor, body)
    if (
        actor.role in ("founder", "admin")
        and lead.assigned_to
        and lead.assigned_to != actor.id
        and lead.pipeline_stage != previous_stage
    ):
        push(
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


def update_stage_by_contact(db: Session, actor: User, contact_key: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Mobile-app variant: the Flutter app only ever knows a lead by
    contact_key, never the Lead.id UUID the web Kanban uses. No push — a
    telecaller changing their own lead's stage shouldn't notify anyone."""
    lead = db.query(Lead).filter(Lead.contact_key == contact_key, Lead.org_id == actor.org_id).first()
    if lead is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Lead not found")
    _move_stage(db, lead, actor, body)
    return {
        "contact_key": lead.contact_key,
        "pipeline_stage": lead.pipeline_stage,
        "deal_value": lead.deal_value,
        "list_price": lead.list_price,
        "discount_pct": lead.discount_pct,
    }


def set_client_by_contact(db: Session, actor: User, contact_key: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Mark/unmark a lead as a customer from the mobile app. Per-telecaller
    scoped (LEAD_ASSIGNMENT_SPEC P0-2/P0-4): with strict scoping on, a
    telecaller must not flip the customer status of a lead that isn't theirs
    just by knowing a contact_key. 404 rather than 403, so the response
    doesn't confirm the lead exists — same as lead_detail."""
    from app.api.calls import _scoping_active

    if "is_client" not in body or not isinstance(body["is_client"], bool):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="is_client must be true or false")

    lead = db.query(Lead).filter(Lead.contact_key == contact_key, Lead.org_id == actor.org_id).first()
    if lead is None or (_scoping_active(actor) and lead.assigned_to != actor.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Lead not found")

    set_client_flag(lead, body["is_client"])
    db.commit()
    db.refresh(lead)
    logger.info(
        "lead.client_flag lead_id=%s org_id=%s by_user=%s is_client=%s",
        lead.id, actor.org_id, actor.id, lead.client_since is not None,
    )
    return {
        "contact_key": lead.contact_key,
        "is_client": lead.client_since is not None,
        "client_since": lead.client_since.isoformat() if lead.client_since else None,
    }


# ---------------------------------------------------------------------------
# Lead detail (founder-web shape)
# ---------------------------------------------------------------------------

def lead_detail(db: Session, user: User, lead_id: str) -> Dict[str, Any]:
    """Everything the founder's Lead Detail screen needs in one call: the lead
    itself, its full call/touchpoint history with AI scores, the cumulative
    memory bubble, the next scheduled follow-up, and same-phone duplicates.
    Aggregation only — a section with nothing behind it comes back
    null/empty rather than faked.

    Accepts either the board's own `id` (a UUID) or a `contact_key` — every
    other lead-scoped endpoint addresses a lead by contact_key and this must
    stay reachable that way too. A call can land (auto-capture/upload) before
    any Lead row exists, so a contact with call history but no row still
    resolves rather than 404ing.
    """
    from app.api.calls import _gather_contact_calls, _latest_call_block, _serialize_bubble
    from app.api.client_records import _visits_payload
    from app.models import FollowUp, MemoryBubble

    org_id = user.org_id
    lead = (
        db.query(Lead)
        .filter(Lead.org_id == org_id)
        .filter(or_(Lead.id == lead_id, Lead.contact_key == lead_id))
        .first()
    )
    contact_key = lead.contact_key if lead else lead_id
    calls = _gather_contact_calls(contact_key, db, org_id)  # oldest first
    if not lead and not calls:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Lead {lead_id} not found")

    # Owner and creator in one lookup instead of one each.
    people: Dict[str, str] = {}
    if lead:
        ids = {uid for uid in (lead.assigned_to, lead.created_by) if uid}
        if ids:
            people = dict(db.query(User.id, User.name).filter(User.org_id == org_id, User.id.in_(ids)))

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
            "summary": (c["analysis"]["call_summary"] or {}).get("headline"),
            "sentiment": c["analysis"]["sentiment_label"],
        }
        for c in reversed(calls)  # newest first, matching the timeline UI
    ]
    # Not-relevant calls are excluded from the trend for the same reason the
    # touchpoint table hides their score: plotting it draws a dip in lead
    # quality that never happened. They remain in `touchpoints`.
    score_history = [
        {"timestamp": c["timestamp"], "score": c["analysis"]["bant_score"]}
        for c in calls
        if c["analysis"]["bant_score"] is not None and c["analysis"]["status"] != "not_relevant"
    ]
    latest_score = score_history[-1]["score"] if score_history else None

    bubble_row = (
        db.query(MemoryBubble)
        .filter(MemoryBubble.contact_key == contact_key, MemoryBubble.org_id == org_id)
        .first()
    )
    follow_up = (
        db.query(FollowUp)
        .filter(FollowUp.lead_id == lead.id, FollowUp.org_id == org_id, FollowUp.completed_at.is_(None))
        .order_by(FollowUp.due_at.asc())
        .first()
        if lead
        else None
    )
    duplicates: List[Dict[str, Any]] = []
    if lead and lead.phone:
        duplicates = [
            {"id": d.id, "name": d.name or d.contact_key, "pipeline_stage": d.pipeline_stage}
            for d in db.query(Lead).filter(Lead.org_id == org_id, Lead.phone == lead.phone, Lead.id != lead.id)
        ]

    now = datetime.now(timezone.utc)
    updated = aware((lead.updated_at or lead.created_at) if lead else None)
    org_slug = user.organization.slug if user.organization else None

    return {
        "id": lead.id if lead else None,
        "display_id": lead_display_id(user.organization, lead),
        "client_display_id": client_display_id(user.organization, lead),
        "name": (lead.name if lead else None) or contact_key.replace("_", " ").title(),
        "phone": lead.phone if lead else None,
        "reason": lead.reason if lead else None,
        "source": lead.source if lead else None,
        "pipeline_stage": lead.pipeline_stage if lead else None,
        "deal_value": lead.deal_value if lead else None,
        "score": latest_score,
        "telecaller_name": people.get(lead.assigned_to) if lead else None,
        # The Edit modal's Assign-to dropdown needs the id, not just the name,
        # to preselect the current owner.
        "assigned_to": lead.assigned_to if lead else None,
        "days_stuck": max(0, (now - updated).days) if updated else 0,
        "created_at": lead.created_at.isoformat() if lead and lead.created_at else None,
        # Who put this lead in, in what capacity. Null for leads created
        # before provenance was tracked, and the UI says so rather than guessing.
        "created_by_name": people.get(lead.created_by) if lead else None,
        "created_by_role": lead.created_by_role if lead else None,
        "is_client": bool(lead and lead.client_since),
        "client_since": lead.client_since.isoformat() if lead and lead.client_since else None,
        # After-sale record. Null for a lead who isn't a client, so the Client
        # tab simply doesn't exist for them rather than showing an empty one.
        "client": _visits_payload(db, lead) if lead and lead.client_since else None,
        "touchpoints": touchpoints,
        # The most recent analysed call, in full, so the screen can show the
        # recording and that call's AI analysis without three more round-trips.
        "latest_call": _latest_call_block(calls, db, org_id),
        "score_history": score_history,
        "memory": _serialize_bubble(bubble_row) if bubble_row else None,
        "follow_up": (
            {"note": follow_up.note, "due_at": follow_up.due_at.isoformat() if follow_up.due_at else None}
            if follow_up
            else None
        ),
        "duplicates": duplicates,
        "activity": _activity(db, org_id, lead, people) if lead else [],
    }


_LOGGED_CALL = {"inbound": "Incoming call", "outbound": "Outgoing call", "missed": "Missed call"}
_LOGGED_OUTCOME = {
    "no_answer": "no answer", "busy": "busy", "switched_off": "switched off", "wrong_number": "wrong number",
    "call_back": "asked for a call back", "connected": "spoke",
}


def _activity(db: Session, org_id: str, lead: Lead, people: Dict[str, str], limit: int = 40) -> List[Dict[str, Any]]:
    """Everything on this lead that is not a recorded call (those are
    `touchpoints`): shares, opened files, notes, automations, repeat enquiries
    and calls that left no recording. Newest first."""
    from app.services.leads_intel import enquiry_history
    from app.services.touchpoints import KIND_WHATSAPP_SHARED, touchpoints_for_lead

    rows: List[Dict[str, Any]] = []

    def add(kind: str, summary: Optional[str], at, by: Optional[str] = None) -> None:
        rows.append({"kind": kind, "summary": summary or "", "at": aware(at).isoformat() if at else None, "by": by})

    for t in touchpoints_for_lead(db, org_id=org_id, lead_id=lead.id, limit=limit):
        summary = f"WhatsApp message shared: {t.summary}" if t.kind == KIND_WHATSAPP_SHARED else t.summary
        add(t.kind, summary, t.occurred_at, people.get(t.user_id))
    for c in (
        db.query(CallLog)
        .filter(CallLog.org_id == org_id, CallLog.lead_id == lead.id, CallLog.audio_call_id.is_(None))
        .order_by(CallLog.called_at.desc()).limit(limit)
    ):
        outcome = _LOGGED_OUTCOME.get(c.disposition)
        add("call", f"{_LOGGED_CALL.get(c.direction, 'Call')}{f', {outcome}' if outcome else ''}",
            c.called_at, people.get(c.telecaller_id))
    for e in enquiry_history(db, lead.id):
        via = f" via {e['source']}" if e["source"] else ""
        rows.append({"kind": "enquiry", "summary": e["label"] + via,
                     "at": e["received_at"], "by": None})
    rows.sort(key=lambda r: aware(datetime.fromisoformat(r["at"])) if r["at"] else
              datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return rows[:limit]


# ---------------------------------------------------------------------------
# Edits
# ---------------------------------------------------------------------------

_EDITABLE_FIELDS = {"name", "phone", "reason", "source", "assigned_to", "deal_value"}


def update_details(
    db: Session, actor: User, lead_id: str, body: Dict[str, Any], *, push: PushFn = send_push_to_user
) -> Dict[str, Any]:
    """Edits the lead's own fields — name/phone/reason/source/owner/deal value.
    Deliberately separate from the stage path, which owns pipeline_stage and
    its audit trail — mixing the two would let a plain field edit slip a stage
    change through without that trail. Partial update: only fields present in
    the body are touched; an unknown field is a 422, not a silent no-op.

    `is_client` is accepted but handled apart: it's a boolean the caller sets
    while the column behind it (client_since) is a timestamp. Converting
    someone means the deal is won, so the stage follows — but ONLY forward,
    and through apply_stage_update so closed_at / deal value / revenue stay
    consistent with every other way a lead reaches Closed Won. Un-marking
    deliberately does NOT move the stage back.
    """
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.org_id == actor.org_id).first()
    if not lead:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Lead {lead_id} not found")

    unknown = set(body.keys()) - _EDITABLE_FIELDS - {"is_client"}
    if unknown:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Unsupported field(s): {sorted(unknown)}")

    previous_assigned_to = lead.assigned_to
    requested_assigned_to = body.get("assigned_to") if "assigned_to" in body else previous_assigned_to
    converting = body.get("is_client") is True
    stage_before = lead.pipeline_stage

    if "is_client" in body:
        if not isinstance(body["is_client"], bool):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="is_client must be true or false")
        set_client_flag(lead, body["is_client"])
        if body["is_client"] and lead.pipeline_stage != "Closed Won":
            previous_stage = lead.pipeline_stage
            stage_body: Dict[str, Any] = {"stage": "Closed Won"}
            if body.get("deal_value") is not None:
                stage_body["deal_value"] = body["deal_value"]
            apply_stage_update(lead, stage_body)
            log_stage_change(db, lead, actor, previous_stage, "Marked as a client")
            notify_stage_change(db, lead, actor, previous_stage)

    if body.get("assigned_to") is not None:
        owner = (
            db.query(User)
            .filter(User.id == body["assigned_to"], User.org_id == actor.org_id, User.role == "telecaller")
            .first()
        )
        if owner is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="assigned_to must be a telecaller on this org")

    # deal_value has no dedicated audit table (unlike pipeline_stage) — a log
    # line is a lightweight trail for "who changed the revenue number on this
    # lead, and from what".
    if "deal_value" in body and body["deal_value"] != lead.deal_value:
        logger.info(
            "lead.deal_value changed lead_id=%s org_id=%s by_user=%s from=%s to=%s",
            lead.id, actor.org_id, actor.id, lead.deal_value, body["deal_value"],
        )

    for field in _EDITABLE_FIELDS:
        if field in body:
            # When converting, deal_value rode along with the stage move above
            # (Closed Won owns it).
            if field == "deal_value" and converting:
                continue
            setattr(lead, field, body[field])

    if requested_assigned_to != previous_assigned_to:
        db.add(LeadAssignmentChange(
            id=str(uuid.uuid4()), org_id=lead.org_id, lead_id=lead.id, reason="manual",
            from_user_id=previous_assigned_to, to_user_id=requested_assigned_to or None,
        ))
        assigned_to = (
            db.query(User).filter(User.id == requested_assigned_to, User.org_id == actor.org_id).first()
            if requested_assigned_to
            else None
        )
        add_notification(
            db,
            org_id=actor.org_id,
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
            actor_name=actor.name,
        )
    db.commit()
    _stage_automations(db, lead, actor, stage_before)
    db.refresh(lead)
    if requested_assigned_to and requested_assigned_to != previous_assigned_to:
        push(
            db, requested_assigned_to,
            title="New lead assigned",
            body=f"{lead.name or lead.contact_key} has been assigned to you",
            data={"type": "lead_assigned", "lead_id": lead.id},
        )
    telecaller = (
        db.query(User).filter(User.id == lead.assigned_to, User.org_id == actor.org_id).first()
        if lead.assigned_to
        else None
    )
    # Deliberately a SUBSET of the lead-detail payload (no touchpoints/memory/
    # latest_call) — callers merge these fields or re-fetch. Not a LeadDetail.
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
# Archive / restore / permanent delete
# ---------------------------------------------------------------------------

def _load_lead_including_archived(db: Session, lead_id: str, org_id: str) -> Lead:
    """Fetch a lead by id OR contact_key, archived ones included. Every other
    read goes through the global archive filter (app/database.py); restore and
    permanent-delete only ever operate on a lead that is already archived, so
    they'd 404 on their own target under the default filter."""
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


def delete_lead(db: Session, actor: User, lead_id: str, *, permanent: bool) -> Dict[str, Any]:
    """Archive (default) sets `deleted_at`/`deleted_by`: the lead vanishes from
    every list and aggregate (enforced centrally) but the row and its history
    survive. Permanent physically deletes the row plus the records that are
    meaningless without it (stage and owner history, enquiries, activity, file
    links, pending follow-ups); call-log rows
    are kept with `lead_id` cleared — they're records of work a telecaller
    actually did. Recordings, transcripts and analyses are NOT deleted in
    either mode: they're the org's record of calls that really happened."""
    from app.models import ConversionUpload, FileShare, FollowUp, LeadEnquiry, LeadTouchpoint

    lead = _load_lead_including_archived(db, lead_id, actor.org_id)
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
        lead.deleted_by = actor.id
        add_notification(
            db,
            org_id=actor.org_id,
            notification_type="lead_archived",
            title="Lead archived",
            message=f"{lead_name} was archived and removed from the pipeline.",
            severity="warning",
            entity_type="lead",
            entity_id=lead.id,
            actor_name=actor.name,
        )
        db.commit()
        logger.info("lead.archived id=%s org_id=%s by_user=%s", lead.id, actor.org_id, actor.id)
        return {
            "id": lead.id,
            "deleted": True,
            "permanent": False,
            "already_archived": False,
            "message": f"{lead_name} was archived. Its call history is unchanged and it can be restored.",
        }

    # Visits and packages hold what the client paid. Refuse rather than erase
    # the money along with the lead.
    if any(db.query(m.id).filter(m.lead_id == lead.id).first() for m in (ClientVisit, ClientPackage)):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"{lead_name} has visits or payments recorded, so it can't be permanently deleted. Archive it instead.",
        )

    # Permanent. Logged BEFORE the delete — afterwards there is no row left to
    # identify what was destroyed, and this is the only remaining trace of it.
    logger.warning(
        "lead.permanently_deleted id=%s contact_key=%s name=%r org_id=%s by_user=%s stage=%s deal_value=%s",
        lead.id, lead.contact_key, lead_name, actor.org_id, actor.id, lead.pipeline_stage, lead.deal_value,
    )
    stage_changes = db.query(LeadStageChange).filter(LeadStageChange.lead_id == lead.id).delete(
        synchronize_session=False
    )
    follow_ups = db.query(FollowUp).filter(FollowUp.lead_id == lead.id).delete(synchronize_session=False)
    for model in (LeadAssignmentChange, LeadTouchpoint, LeadEnquiry, FileShare, ConversionUpload):
        db.query(model).filter(model.lead_id == lead.id).delete(synchronize_session=False)
    call_logs = (
        db.query(CallLog)
        .filter(CallLog.lead_id == lead.id)
        .update({CallLog.lead_id: None}, synchronize_session=False)
    )
    add_notification(
        db,
        org_id=actor.org_id,
        notification_type="lead_deleted",
        title="Lead permanently deleted",
        message=f"{lead_name} was permanently deleted. Call recordings for this contact were kept.",
        severity="warning",
        entity_type="lead",
        entity_id=lead.id,
        actor_name=actor.name,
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


def restore_lead(db: Session, actor: User, lead_id: str) -> Dict[str, Any]:
    """Undo an archive. The lead returns at whatever stage it was archived
    from — that's where the work stopped. If its assigned telecaller has since
    been deactivated it comes back unassigned rather than silently owned by
    someone who can no longer log in."""
    lead = _load_lead_including_archived(db, lead_id, actor.org_id)
    if lead.deleted_at is None:
        return {"id": lead.id, "restored": False, "message": "This lead is not archived."}

    lead.deleted_at = None
    lead.deleted_by = None

    owner_gone = False
    if lead.assigned_to:
        owner = (
            db.query(User)
            .filter(User.id == lead.assigned_to, User.org_id == actor.org_id, User.is_active == True)  # noqa: E712
            .first()
        )
        if owner is None:
            lead.assigned_to = None
            owner_gone = True

    lead_name = lead.name or lead.contact_key
    add_notification(
        db,
        org_id=actor.org_id,
        notification_type="lead_restored",
        title="Lead restored",
        message=f"{lead_name} was restored to the pipeline at {lead.pipeline_stage}.",
        severity="info",
        entity_type="lead",
        entity_id=lead.id,
        actor_name=actor.name,
    )
    db.commit()
    logger.info(
        "lead.restored id=%s org_id=%s by_user=%s owner_cleared=%s", lead.id, actor.org_id, actor.id, owner_gone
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
