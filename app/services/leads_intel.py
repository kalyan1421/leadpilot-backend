"""Contact identity, per-contact call history, lead creation and the
deterministic (no-LLM) lead intelligence: inbox cards, lead detail for the
telecaller app, telecaller rolling score.

Owns:
  * `contact_key_for` / `contact_keys_for` — which contact a call belongs to,
    by the `audio_calls.lead_id` FK, falling back to the call_id regex only
    for rows that predate the FK (see the backfill note on `contact_key_for`).
  * `all_analyses_by_contact` / `gather_contact_calls` — the two history
    queries every aggregate (inbox, score rings, memory, dashboard) reads.
    Both are `status`-filtered: a failed analysis carries no scores (Phase 4)
    and must never reach an average.
  * telecaller scoping (`scoping_active`, `assigned_contact_keys`).
  * `find_lead_by_phone`, `create_lead_row` — the one set of lead-creation
    rules shared by POST /api/leads and the bulk importer.
  * the org knowledge base dict the analyzer and brief generator ground in.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional

from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import INCLUDE_ARCHIVED_LEADS
from app.models import AudioCall, FollowUp, Lead, LeadAnalysis, Organization, User
from app.utils.lead_ids import lead_display_id
from app.utils.lead_intelligence import (
    call_sentiment_label,
    inbox_header,
    lead_card,
    sentiment_score,
    telecaller_score,
)
from app.utils.memory_bubble import contact_key_from_call_id, normalize_phone
from app.utils.push_notifications import send_push_to_user

logger = logging.getLogger(__name__)

#: Analyses that count towards scores, cards and trends.
COMPLETED = ("completed",)
#: Analyses that finished processing — shown in history, not all scored.
TERMINAL = ("completed", "not_relevant")


# ---------------------------------------------------------------------------
# Contact identity
# ---------------------------------------------------------------------------

def _leads_by_id(db: Session, lead_ids: Iterable[Optional[str]]) -> Dict[str, Lead]:
    ids = {i for i in lead_ids if i}
    if not ids:
        return {}
    rows = (
        db.query(Lead)
        .execution_options(**{INCLUDE_ARCHIVED_LEADS: True})
        .filter(Lead.id.in_(ids))
        .all()
    )
    return {lead.id: lead for lead in rows}


def contact_key_for(db: Session, call: AudioCall) -> str:
    """The contact a call belongs to: its lead's `contact_key` via the
    `audio_calls.lead_id` FK. Archived leads count — a restored lead must get
    its history back.

    Rows with a NULL `lead_id` predate the FK (or their lead was permanently
    deleted); for those, and only those, the key is regex-parsed from the
    call_id as it was before Phase 3. `scripts/backfill_audio_call_lead_id.py`
    fills `lead_id` for every legacy row it can match; once it reports zero
    unmatched rows the fallback is dead code.
    """
    return contact_keys_for(db, [call])[call.call_id]


def contact_keys_for(db: Session, calls: List[AudioCall]) -> Dict[str, str]:
    """`contact_key_for` for many calls with one lead lookup."""
    leads = _leads_by_id(db, (c.lead_id for c in calls))
    out: Dict[str, str] = {}
    for call in calls:
        lead = leads.get(call.lead_id) if call.lead_id else None
        out[call.call_id] = lead.contact_key if lead else contact_key_from_call_id(call.call_id)
    return out


def lead_for_call(db: Session, call: AudioCall, org_id: Optional[str]) -> Optional[Lead]:
    """The (non-archived) lead behind a call, for display."""
    if call.lead_id:
        lead = db.query(Lead).filter(Lead.id == call.lead_id, Lead.org_id == org_id).first()
        if lead is not None:
            return lead
    key = contact_key_from_call_id(call.call_id)
    return db.query(Lead).filter(Lead.org_id == org_id, Lead.contact_key == key).first()


def lead_by_contact_key(db: Session, org_id: Optional[str], contact_key: str, *,
                        include_archived: bool = False) -> Optional[Lead]:
    query = db.query(Lead)
    if include_archived:
        query = query.execution_options(**{INCLUDE_ARCHIVED_LEADS: True})
    return query.filter(Lead.org_id == org_id, Lead.contact_key == contact_key).first()


# ---------------------------------------------------------------------------
# Telecaller scoping (LEAD_ASSIGNMENT_SPEC P0-2 / P0-4)
# ---------------------------------------------------------------------------

def scoping_active(current_user) -> bool:
    """Whether per-telecaller lead scoping applies to THIS caller: the org
    must have opted in, and the caller must be a telecaller — founder and
    ad_manager keep org-wide visibility by design."""
    return bool(getattr(current_user.organization, "strict_lead_scoping", False)) and (
        current_user.role == "telecaller"
    )


def assigned_contact_keys(db: Session, current_user) -> set:
    """The contact_keys of every lead assigned to this telecaller."""
    return {
        key
        for (key,) in db.query(Lead.contact_key).filter(
            Lead.org_id == current_user.org_id, Lead.assigned_to == current_user.id
        )
    }


# ---------------------------------------------------------------------------
# Org knowledge base
# ---------------------------------------------------------------------------

def org_context(db: Session, org_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """The Organisation Knowledge Base dict the analyzer and brief generator
    ground scoring / relevance-filtering in. None for org-less legacy calls."""
    if not org_id:
        return None
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        return None
    return {
        "name": org.name,
        "industry": org.industry,
        "services": org.services,
        "target_audience": org.target_audience,
        "brand_voice": org.brand_voice,
        "usps": org.usps,
        "website_url": org.website_url,
        "pricing_min": org.pricing_min,
        "pricing_max": org.pricing_max,
        "competitors": org.competitors,
        "languages": org.languages,
    }


def pending_follow_up_note(db: Session, org_id: Optional[str], lead_row) -> Optional[str]:
    """Earliest not-yet-completed follow-up note for this lead, if any."""
    if not lead_row or not org_id:
        return None
    row = (
        db.query(FollowUp)
        .filter(
            FollowUp.org_id == org_id,
            FollowUp.lead_id == lead_row.id,
            FollowUp.completed_at.is_(None),
        )
        .order_by(FollowUp.due_at.asc())
        .first()
    )
    return row.note if row and row.note else None


# ---------------------------------------------------------------------------
# Call history
# ---------------------------------------------------------------------------

def _duration_label(call: AudioCall) -> Optional[str]:
    """"MM:SS" of the last transcript turn ~= call length. Derived, not
    stored — AudioCall has no duration column, and every screen derives it
    the same way so they cannot disagree."""
    turns = (call.transcript or {}).get("turns", []) if isinstance(call.transcript, dict) else []
    return turns[-1].get("timestamp") if turns else None


def _history_row(la: LeadAnalysis, call: AudioCall) -> Dict[str, Any]:
    return {
        "call_id": call.call_id,
        "telecaller_id": call.telecaller_id,
        "timestamp": call.timestamp.isoformat() if call.timestamp else None,
        "status": la.status,
        "bant_score": la.bant_score,
        "lead_verdict": la.lead_verdict,
        "intent_tags": la.intent_tags,
        "next_steps": la.next_steps,
        "next_action": la.next_action,
        "agent_total_score": (la.agent_debrief or {}).get("total_score") if la.agent_debrief else None,
        "sentiment_score": sentiment_score(la.sentiment_arc or []),
        "sentiment_label": call_sentiment_label(la.sentiment_arc or []),
        "capture_source": call.capture_source,
        "has_audio": bool(call.audio_file_url),
        "duration_label": _duration_label(call),
        "call_summary": la.call_summary,
        "key_points": la.key_points,
        "bant_breakdown": la.bant_breakdown,
        "entities": la.entities,
    }


def all_analyses_by_contact(
    db: Session,
    org_id: Optional[str] = None,
    include_statuses: tuple = COMPLETED,
    telecaller_id: Optional[str] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Analysed calls grouped by contact, oldest first.

    `include_statuses` defaults to completed only — scoring, inbox and
    dashboard consumers want irrelevant and failed calls out of aggregates.
    Lead detail passes TERMINAL so a not-relevant call still shows in history.
    `telecaller_id` narrows to one telecaller's own calls (mobile Score tab).
    contact_key is only unique within an org, so every caller scopes to one.
    """
    query = (
        db.query(LeadAnalysis, AudioCall)
        .join(AudioCall, LeadAnalysis.call_id == AudioCall.call_id)
        .filter(LeadAnalysis.status.in_(include_statuses))
    )
    if org_id is not None:
        query = query.filter(AudioCall.org_id == org_id)
    if telecaller_id is not None:
        query = query.filter(AudioCall.telecaller_id == telecaller_id)
    rows = query.order_by(AudioCall.timestamp.asc()).all()
    keys = contact_keys_for(db, [call for _, call in rows])
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for la, call in rows:
        grouped.setdefault(keys[call.call_id], []).append(_history_row(la, call))
    return grouped


def gather_contact_calls(contact_key: str, db: Session, org_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every terminal-analysed call of one contact, oldest first, in the shape
    the memory builder and the founder's touchpoint list consume.

    Narrowed in SQL to the contact's lead (`lead_id`) plus legacy rows with no
    lead, which are matched by the call_id regex. `org_id=None` matches only
    other org-less legacy rows — never every org (fail-safe, not fail-open).
    """
    lead = lead_by_contact_key(db, org_id, contact_key, include_archived=True)
    query = (
        db.query(AudioCall, LeadAnalysis)
        .join(LeadAnalysis, LeadAnalysis.call_id == AudioCall.call_id)
        .filter(LeadAnalysis.status.in_(TERMINAL))
    )
    query = query.filter(AudioCall.org_id == org_id) if org_id is not None else query.filter(AudioCall.org_id.is_(None))
    if lead is not None:
        query = query.filter(or_(AudioCall.lead_id == lead.id, AudioCall.lead_id.is_(None)))
    else:
        query = query.filter(AudioCall.lead_id.is_(None))
    rows = query.order_by(AudioCall.timestamp.asc()).all()

    out = []
    for call, la in rows:
        if call.lead_id is None and contact_key_from_call_id(call.call_id) != contact_key:
            continue
        out.append({
            "call_id": call.call_id,
            "timestamp": call.timestamp.isoformat() if call.timestamp else None,
            "has_audio": bool(call.audio_file_url),
            "duration_label": _duration_label(call),
            "capture_source": call.capture_source,
            "telecaller_id": call.telecaller_id,
            "analysis": {
                "status": la.status,
                "relevance_reason": la.relevance_reason,
                "lead_verdict": la.lead_verdict,
                "bant_score": la.bant_score,
                "bant_breakdown": la.bant_breakdown,
                "entities": la.entities,
                "call_summary": la.call_summary,
                "sentiment_label": call_sentiment_label(la.sentiment_arc or []),
            },
        })
    return out


def latest_call_block(calls: List[Dict[str, Any]], db: Session, org_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Newest relevant call with its full analysis, from `gather_contact_calls`
    rows (founder lead detail). Same shape as `latest_call_block_from_history`."""
    relevant = [c for c in calls if c["analysis"]["status"] != "not_relevant"]
    if not relevant:
        return None
    newest = relevant[-1]
    la = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == newest["call_id"]).first()
    summary = newest["analysis"]["call_summary"] or {}
    return {
        "call_id": newest["call_id"],
        "timestamp": newest["timestamp"],
        "has_audio": newest["has_audio"],
        "duration_label": newest["duration_label"],
        "capture_source": newest["capture_source"],
        "score": newest["analysis"]["bant_score"],
        "lead_verdict": newest["analysis"]["lead_verdict"],
        "sentiment_label": newest["analysis"]["sentiment_label"],
        "bant_breakdown": newest["analysis"]["bant_breakdown"],
        "entities": newest["analysis"]["entities"],
        "call_summary": summary,
        "headline": summary.get("headline"),
        "key_points": (la.key_points if la else None) or [],
        "next_steps": (la.next_steps if la else None) or [],
    }


def latest_call_block_from_history(history_analyses: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Same block as `latest_call_block`, from `all_analyses_by_contact` rows
    (telecaller lead detail). The two must emit the identical shape."""
    relevant = [a for a in history_analyses if a.get("status") != "not_relevant"]
    if not relevant:
        return None
    newest = relevant[-1]
    summary = newest.get("call_summary") or {}
    return {
        "call_id": newest["call_id"],
        "timestamp": newest.get("timestamp"),
        "has_audio": newest.get("has_audio", False),
        "duration_label": newest.get("duration_label"),
        "capture_source": newest.get("capture_source"),
        "score": newest.get("bant_score"),
        "lead_verdict": newest.get("lead_verdict"),
        "sentiment_label": newest.get("sentiment_label"),
        "bant_breakdown": newest.get("bant_breakdown"),
        "entities": newest.get("entities"),
        "call_summary": summary,
        "headline": summary.get("headline") if isinstance(summary, dict) else None,
        "key_points": newest.get("key_points") or [],
        "next_steps": newest.get("next_steps") or [],
    }


# ---------------------------------------------------------------------------
# Lead creation rules (shared by POST /api/leads and the bulk importer)
# ---------------------------------------------------------------------------

def find_lead_by_phone(db: Session, org_id: str, phone: Optional[str], include_deleted: bool = False):
    """Single source of truth for "is this number already a lead in this org?".

    Matches on the normalised number in two passes: an indexed contact_key
    hit, then an org-bounded scan of `Lead.phone` for leads that predate
    phone-primary keys. Archived leads are excluded unless `include_deleted`.
    """
    key = normalize_phone(phone)
    if not key:
        return None
    query = db.query(Lead)
    if include_deleted:
        query = query.execution_options(**{INCLUDE_ARCHIVED_LEADS: True})
    query = query.filter(Lead.org_id == org_id)
    exact = query.filter(Lead.contact_key == key).first()
    if exact is not None:
        return exact
    for lead in query.filter(Lead.phone.isnot(None)).all():
        if normalize_phone(lead.phone) == key:
            return lead
    return None


def pick_telecaller_for_assignment(db: Session, org_id: str) -> Optional[str]:
    """Least-loaded active telecaller in the org (tie: User.id ascending), or
    None when the org has no active telecaller."""
    telecallers = (
        db.query(User)
        .filter(User.org_id == org_id, User.role == "telecaller", User.is_active == True)  # noqa: E712
        .order_by(User.id.asc())
        .all()
    )
    if not telecallers:
        return None
    load_counts = dict(
        db.query(Lead.assigned_to, func.count(Lead.id))
        .filter(Lead.org_id == org_id, Lead.assigned_to.isnot(None))
        .group_by(Lead.assigned_to)
        .all()
    )
    return min(telecallers, key=lambda t: (load_counts.get(t.id, 0), t.id)).id


def default_assignee(db: Session, org_id: str, actor) -> Optional[str]:
    """A telecaller keeps their own lead; anyone else gets round-robin."""
    if getattr(actor, "role", None) == "telecaller":
        return actor.id
    return pick_telecaller_for_assignment(db, org_id)


class LeadCreateStatus(str, Enum):
    CREATED = "created"
    RESTORED = "restored"     # an archived lead for this number was revived
    DUPLICATE = "duplicate"   # an active lead already holds this number
    INVALID = "invalid"       # missing name, or an unusable phone number


@dataclass
class LeadCreateResult:
    status: LeadCreateStatus
    lead: Optional[Any] = None
    contact_key: Optional[str] = None
    error: Optional[str] = None
    existing_name: Optional[str] = None
    existing_contact_key: Optional[str] = None
    owner_name: Optional[str] = None
    notify_user_id: Optional[str] = None


def _owner_name(db: Session, user_id: Optional[str]) -> Optional[str]:
    if not user_id:
        return None
    owner = db.query(User).filter(User.id == user_id).first()
    return owner.name if owner else None


def _revive_lead(db: Session, existing: Lead, actor, *, name, phone, reason, source, assigned_to, commit) -> Lead:
    existing.deleted_at = None
    existing.deleted_by = None
    existing.name = name
    existing.phone = phone
    existing.reason = reason or existing.reason
    existing.source = source or existing.source
    existing.status = "new"
    existing.pipeline_stage = "New"
    existing.assigned_to = assigned_to
    existing.created_by = actor.id
    existing.created_by_role = actor.role
    db.commit() if commit else db.flush()
    return existing


def create_lead_row(
    db: Session,
    org_id: str,
    actor,
    *,
    name: str,
    phone: str,
    reason: Optional[str] = None,
    source: Optional[str] = None,
    assigned_to: Optional[str] = None,
    commit: bool = True,
) -> LeadCreateResult:
    """Create (or revive) one lead, returning an outcome instead of raising so
    the importer can report per-row statuses.

    `assigned_to` must already be validated by the caller; None falls back to
    self-assignment (telecaller actor) or round-robin. `commit=False` lets the
    importer flush many rows in one transaction.
    """
    name = (name or "").strip()
    if not name:
        return LeadCreateResult(LeadCreateStatus.INVALID, error="Name is required")
    raw_phone = (phone or "").strip()
    if not raw_phone:
        return LeadCreateResult(LeadCreateStatus.INVALID, error="Phone number is required")
    contact_key = normalize_phone(raw_phone)
    if len(contact_key) < 10:
        return LeadCreateResult(LeadCreateStatus.INVALID,
                                error="Enter a valid phone number (at least 10 digits).")

    existing = find_lead_by_phone(db, org_id, raw_phone, include_deleted=True)
    if existing is not None and existing.deleted_at is None:
        return LeadCreateResult(
            LeadCreateStatus.DUPLICATE,
            existing_name=existing.name or "A lead",
            existing_contact_key=existing.contact_key,
            owner_name=_owner_name(db, existing.assigned_to),
        )

    if assigned_to is None:
        assigned_to = default_assignee(db, org_id, actor)
    notify = assigned_to if assigned_to and assigned_to != actor.id else None

    if existing is not None:
        lead = _revive_lead(db, existing, actor, name=name, phone=raw_phone, reason=reason,
                            source=source, assigned_to=assigned_to, commit=commit)
        return LeadCreateResult(LeadCreateStatus.RESTORED, lead=lead,
                                contact_key=lead.contact_key, notify_user_id=notify)

    lead = Lead(
        id=str(uuid.uuid4()), contact_key=contact_key, name=name, phone=raw_phone,
        reason=reason, source=source, status="new", org_id=org_id, assigned_to=assigned_to,
        created_by=actor.id, created_by_role=actor.role,
    )
    db.add(lead)
    try:
        db.commit() if commit else db.flush()
    except IntegrityError as exc:
        db.rollback()
        # Two writes for the same (org_id, contact_key) both passed the
        # pre-check and raced to INSERT; the loser hits uq_leads_org_contact_key.
        clash = db.query(Lead).filter(Lead.contact_key == contact_key, Lead.org_id == org_id).first()
        if clash:
            return LeadCreateResult(LeadCreateStatus.DUPLICATE, existing_name=clash.name or "A lead",
                                    existing_contact_key=clash.contact_key)
        logger.error("create_lead IntegrityError (org=%s assigned_to=%s contact_key=%s): %s",
                     org_id, assigned_to, contact_key, getattr(exc, "orig", exc))
        return LeadCreateResult(
            LeadCreateStatus.INVALID,
            error=(
                "Could not save lead due to a data integrity error. Your account may be "
                "out of sync with the database — log out and back in, and if it persists "
                "the org/user records need reseeding."
            ),
        )
    return LeadCreateResult(LeadCreateStatus.CREATED, lead=lead, contact_key=contact_key,
                            notify_user_id=notify)


def _validate_requested_owner(db: Session, current_user, requested_owner: Optional[str]) -> None:
    if not requested_owner:
        return
    if current_user.role == "telecaller":
        raise HTTPException(status_code=403,
                            detail="Only a founder can assign a lead to another telecaller.")
    owner = (
        db.query(User)
        .filter(User.id == requested_owner, User.org_id == current_user.org_id,
                User.role == "telecaller", User.is_active == True)  # noqa: E712
        .first()
    )
    if owner is None:
        raise HTTPException(status_code=422,
                            detail="assigned_to must be an active telecaller on this organisation")


def create_lead(db: Session, current_user, payload: Dict[str, Any]) -> Dict[str, Any]:
    """POST /api/leads: validate the requested owner, apply `create_lead_row`,
    translate its outcome into the HTTP contract (400 / 409 / 201 body)."""
    org_id = current_user.org_id
    requested_owner = (payload.get("assigned_to") or "").strip() or None
    _validate_requested_owner(db, current_user, requested_owner)

    result = create_lead_row(
        db, org_id, current_user,
        name=payload.get("name") or "", phone=payload.get("phone") or "",
        reason=payload.get("reason"), source=payload.get("source"), assigned_to=requested_owner,
    )
    if result.status is LeadCreateStatus.INVALID:
        raise HTTPException(status_code=400, detail=result.error)
    if result.status is LeadCreateStatus.DUPLICATE:
        owner_note = (f" It is assigned to {result.owner_name}." if result.owner_name
                      else " It is currently unassigned.")
        raise HTTPException(
            status_code=409,
            detail=f"{result.existing_name} already exists with this phone number.{owner_note}",
            headers={"X-Lead-Contact-Key": result.existing_contact_key or ""},
        )

    lead = result.lead
    restored = result.status is LeadCreateStatus.RESTORED
    if restored:
        logger.info("lead.restored id=%s org_id=%s by_user=%s assigned_to=%s",
                    lead.id, org_id, current_user.id, lead.assigned_to)
    if result.notify_user_id:
        send_push_to_user(
            db, result.notify_user_id,
            title="New lead assigned", body=f"{lead.name} has been assigned to you",
            data={"type": "lead_assigned", "lead_id": lead.id},
        )
    return {
        "contact_key": result.contact_key,
        "name": lead.name,
        "status": "new",
        "display_id": lead_display_id(current_user.organization.slug, lead.id),
        "created": True,
        "restored": restored,
    }


def dedupe(db: Session, current_user, phone: str) -> Dict[str, Any]:
    """GET /api/leads/dedupe — the early warning; `create_lead` is the wall."""
    existing = find_lead_by_phone(db, current_user.org_id, phone)
    if existing is None:
        return {"duplicate": False}
    return {
        "duplicate": True,
        "contact_key": existing.contact_key,
        "name": existing.name,
        "assigned_to_name": _owner_name(db, existing.assigned_to),
        "created_at": existing.created_at.isoformat() if existing.created_at else None,
    }


# ---------------------------------------------------------------------------
# Inbox, lead detail, telecaller score
# ---------------------------------------------------------------------------

def inbox(db: Session, current_user, bucket: Optional[str] = None) -> Dict[str, Any]:
    """One card per contact + header stats; saved leads first so a 'New' lead
    with no calls still shows, then call-only contacts (legacy/imported)."""
    scoped = scoping_active(current_user)
    org_id = current_user.org_id
    if scoped:
        grouped = all_analyses_by_contact(db, org_id, telecaller_id=current_user.id)
        leads = db.query(Lead).filter(Lead.org_id == org_id, Lead.assigned_to == current_user.id).all()
    else:
        grouped = all_analyses_by_contact(db, org_id)
        leads = db.query(Lead).filter(Lead.org_id == org_id).all()

    by_key: Dict[str, Dict[str, Any]] = {}
    for lead in leads:
        card = lead_card(
            lead.contact_key, grouped.get(lead.contact_key, []), name=lead.name, phone=lead.phone,
            source=lead.source, lead_status=lead.status, created_at=lead.created_at,
        )
        card["is_client"] = lead.client_since is not None
        card["client_since"] = lead.client_since.isoformat() if lead.client_since else None
        by_key[lead.contact_key] = card
    for key, analyses in grouped.items():
        if key not in by_key:
            card = lead_card(key, analyses, name=key.replace("_", " ").title())
            card["is_client"] = False
            card["client_since"] = None
            by_key[key] = card

    cards = sorted(by_key.values(), key=lambda c: c["lead_score"], reverse=True)
    header = inbox_header(cards)
    if bucket:
        cards = [c for c in cards if c["intent_bucket"] == bucket]
    return {"header": header, "leads": cards}


def _history_call_row(a: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "call_id": a["call_id"],
        "timestamp": a["timestamp"],
        "score": a.get("agent_total_score"),
        "bant_score": a.get("bant_score"),
        "lead_verdict": a.get("lead_verdict"),
        "analysis_status": a.get("status"),
        "sentiment": a.get("sentiment_label"),
        "telecaller_id": a.get("telecaller_id"),
        "capture_source": a.get("capture_source"),
        "has_audio": a.get("has_audio", False),
        "duration_label": a.get("duration_label"),
    }


def lead_detail_for_telecaller(contact_key: str, db: Session, current_user) -> Dict[str, Any]:
    """Everything the mobile Lead Detail screen needs in one call: card +
    memory bubble + call history + pre-call brief. Works for a 'New' lead with
    no calls. Under strict scoping another telecaller's lead 404s (never 403).

    Dispatched from dashboard's GET /api/leads/{lead_id} for telecallers (the
    two response contracts share one URL); not a route of its own.
    """
    # Memory depends on history (this module); lead detail composes both, so
    # the import is local to keep the package's dependency order one-way.
    from app.services import memory

    org_id = current_user.org_id
    scoped = scoping_active(current_user)
    history_analyses = all_analyses_by_contact(
        db, org_id, include_statuses=TERMINAL, telecaller_id=current_user.id if scoped else None,
    ).get(contact_key, [])
    lead_row = lead_by_contact_key(db, org_id, contact_key)
    creator = (
        db.query(User).filter(User.id == lead_row.created_by).first()
        if lead_row and lead_row.created_by else None
    )
    if not history_analyses and not lead_row:
        raise HTTPException(status_code=404, detail=f"No lead or calls for contact {contact_key}")
    if scoped and lead_row and lead_row.assigned_to != current_user.id:
        raise HTTPException(status_code=404, detail=f"No lead or calls for contact {contact_key}")

    display_name = (lead_row.name if lead_row else None) or contact_key.replace("_", " ").title()
    card = lead_card(
        contact_key, history_analyses, name=display_name,
        source=lead_row.source if lead_row else None, lead_status=lead_row.status if lead_row else None,
    )
    bubble_row = memory.bubble_row(db, org_id, contact_key)
    brief_result = memory.get_or_build_precall_brief(
        db, org_id, contact_key, bubble_row, lead_row, display_name, card.get("intent_bucket"),
    )
    return {
        **card,
        "phone": lead_row.phone if lead_row else None,
        "reason": lead_row.reason if lead_row else None,
        "status": lead_row.status if lead_row else None,
        "pipeline_stage": lead_row.pipeline_stage if lead_row else None,
        "memory": memory.serialize_bubble(bubble_row) if bubble_row else None,
        "calls": [_history_call_row(a) for a in reversed(history_analyses)],
        "pre_call_brief": brief_result["brief"],
        "pre_call_brief_generated_at": brief_result["generated_at"],
        "pre_call_brief_status": brief_result["status"],
        "created_by_name": creator.name if creator else None,
        "created_by_role": lead_row.created_by_role if lead_row else None,
        "is_client": bool(lead_row and lead_row.client_since),
        "client_since": (
            lead_row.client_since.isoformat() if lead_row and lead_row.client_since else None
        ),
        "latest_call": latest_call_block_from_history(history_analyses),
    }


def telecaller_score_for(db: Session, current_user, *, window_days: int = 7, scope: str = "me") -> Dict[str, Any]:
    """Rolling performance + trend for the Score tab; scope=team is founder/admin only."""
    if scope == "team" and current_user.role not in ("founder", "admin"):
        raise HTTPException(status_code=403, detail="Only a founder/admin can view team-wide scope")
    window_days = max(1, window_days)
    telecaller_id = None if scope == "team" else current_user.id
    grouped = all_analyses_by_contact(db, current_user.org_id, telecaller_id=telecaller_id)
    calls = [a for analyses in grouped.values() for a in analyses]
    return telecaller_score(calls, window_days=window_days)

