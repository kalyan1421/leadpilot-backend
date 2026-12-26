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
    rules shared by POST /api/leads, the bulk importer and every inbound
    adapter. `LeadOrigin` decides what a duplicate number means: a hard 409
    for a human typing one, a logged re-enquiry for a machine delivering one.
  * `log_enquiry` / `enquiry_history` — the provenance trail a captured lead
    carries, and `notify_re_enquiry`, which tells its owner the person came
    back.
  * the org knowledge base dict the analyzer and brief generator ground in.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional

from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import INCLUDE_ARCHIVED_LEADS
from app.models import AudioCall, FollowUp, Lead, LeadAnalysis, LeadEnquiry, Organization, User
# One-directional by construction: app.services.dnd defers its own import of
# this module to call time, so the suppression check can live on the lead
# creation path without the two modules importing each other at start-up.
from app.services import dnd as dnd_service
from app.utils.lead_ids import client_display_id, lead_display_id
from app.utils.lead_intelligence import (
    call_sentiment_label,
    inbox_header,
    lead_card,
    sentiment_score,
    telecaller_score,
)
from app.utils.memory_bubble import contact_key_from_call_id, normalize_phone
from app.utils.notifications import add_notification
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


class LeadOrigin(str, Enum):
    """Who produced this lead: a person typing it, or a machine delivering it.

    This is the whole of decision D1 (PRD_P0_PARITY §0), and it is passed in
    explicitly rather than inferred from the request, because the same
    duplicate number means opposite things depending on the answer. A human
    typing a number that already exists is almost always about to re-add a
    colleague's lead — the 2026-09-03 guard-rail refuses that, and must keep
    refusing it. A webhook delivering the same number is a real person
    enquiring a second time, and refusing it loses the enquiry and teaches the
    sender to retry.

    Sniffing the origin (from the path, an absent user, a header) would put
    that decision one plausible refactor away from silently flipping, on the
    exact code path where a wrong answer is either a lost lead or a lost
    guard-rail.
    """

    MANUAL = "manual"       # a founder or telecaller typing into an app
    CAPTURED = "captured"   # webhook, spreadsheet, ad platform, portal


@dataclass(frozen=True)
class SystemActor:
    """The "who" for a lead nobody in the org created.

    A captured lead has no human author, and borrowing the founder's identity
    would make `created_by` a lie that the provenance columns exist precisely
    to avoid. `id` is None (the column is nullable and honest about it) and the
    role snapshot says `system`, so the board can render "added automatically"
    instead of attributing it to a person.
    """

    id: Optional[str] = None
    role: str = "system"
    name: str = "LeadPilot"


#: Singleton for every unauthenticated capture path.
SYSTEM_ACTOR = SystemActor()


class LeadCreateStatus(str, Enum):
    CREATED = "created"
    RESTORED = "restored"     # an archived lead for this number was revived
    DUPLICATE = "duplicate"   # an active lead already holds this number
    RE_ENQUIRY = "re_enquiry" # captured: an existing lead enquired again (R2)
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
    enquiry: Optional[Any] = None
    #: How many enquiries this lead has now, so a caller can say "3rd enquiry"
    #: without a second query.
    enquiry_count: Optional[int] = None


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


def log_enquiry(
    db: Session,
    lead: Lead,
    *,
    source: Optional[str] = None,
    source_id: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
    ad_click_ids: Optional[Dict[str, str]] = None,
    received_at: Optional[datetime] = None,
    bump: bool = False,
) -> LeadEnquiry:
    """Record one inbound enquiry against a lead, including the first.

    The first one is logged too, not only repeats: R24a's requirement is that a
    captured lead can answer "where did this come from, and when" from stored
    evidence rather than inference, and `Lead.source` is a 50-character label,
    not evidence. The raw body on the enquiry is what makes lawful basis
    answerable a year later.

    Staged, not committed — an enquiry and the lead change that goes with it
    must land in one transaction or neither.
    """
    row = LeadEnquiry(
        id=str(uuid.uuid4()),
        org_id=lead.org_id,
        lead_id=lead.id,
        source_id=source_id,
        # Snapshot rather than a join: the source row can be deleted, and the
        # enquiry still has to say where it came from.
        source=source or lead.source,
        received_at=received_at or datetime.now(timezone.utc),
        payload=payload,
    )
    db.add(row)

    if ad_click_ids:
        # Merge, never replace. A lead that clicked a Meta ad in March and a
        # Google ad in September has two identifiers, and dropping the older
        # one loses the attribution for a conversion that may credit either.
        # Reassigned as a new dict because a plain JSON column does not track
        # in-place mutation.
        merged = dict(lead.ad_click_ids or {})
        merged.update({k: v for k, v in ad_click_ids.items() if v})
        lead.ad_click_ids = merged

    if bump:
        # A lead that just enquired again is not stale, and every recency
        # ordering in the product reads updated_at.
        lead.updated_at = datetime.now(timezone.utc)
    return row


def enquiry_count_for(db: Session, lead_id: str) -> int:
    return int(db.query(func.count(LeadEnquiry.id)).filter(LeadEnquiry.lead_id == lead_id).scalar() or 0)


def enquiry_history(db: Session, lead_id: str, *, limit: int = 20) -> List[Dict[str, Any]]:
    """Newest-first "Nth enquiry · source · date" rows for a lead detail screen.

    The stored payload is deliberately NOT returned: it is evidence for the
    org, not something to render to whoever opens the lead, and it can contain
    whatever an external system chose to send.
    """
    rows = (
        db.query(LeadEnquiry)
        .filter(LeadEnquiry.lead_id == lead_id)
        .order_by(LeadEnquiry.received_at.asc())
        .all()
    )
    numbered = [
        {
            "id": row.id,
            "ordinal": index,
            "label": f"{_ordinal(index)} enquiry",
            "source": row.source,
            "received_at": row.received_at.isoformat() if row.received_at else None,
        }
        for index, row in enumerate(rows, start=1)
    ]
    return list(reversed(numbered))[:limit]


def notify_re_enquiry(
    db: Session,
    lead: Lead,
    *,
    enquiry_count: Optional[int] = None,
    source: Optional[str] = None,
    push=None,
) -> None:
    """Tell whoever owns the lead that this person came back.

    A repeat enquiry is the strongest buying signal the product ever sees, and
    it arrives while nobody is looking at the screen — so it is pushed to the
    assigned telecaller. An unassigned lead has no one to push to, so the
    founder is told instead; saying nothing would make the merge behaviour
    (R2) indistinguishable from dropping the enquiry on the floor.

    Commits: the enquiry itself is already durable by the time this runs, and
    a notification row that is not saved before the push goes out is a push
    that points at nothing.
    """
    # Resolved here rather than as a default argument so the sender is one
    # module attribute, replaceable by a test or by a future transport, instead
    # of a function object captured at import time.
    push = push or send_push_to_user
    label = lead.name or lead.contact_key
    ordinal = f"{_ordinal(enquiry_count)} enquiry" if enquiry_count else "New enquiry"
    via = f" via {source}" if source else ""
    add_notification(
        db,
        org_id=lead.org_id,
        notification_type="lead_re_enquiry",
        title="Repeat enquiry",
        message=f"{label} enquired again{via} ({ordinal}).",
        severity="info",
        entity_type="lead",
        entity_id=lead.id,
    )
    db.commit()

    recipients: List[str] = []
    if lead.assigned_to:
        recipients.append(lead.assigned_to)
    else:
        recipients.extend(
            u.id
            for u in db.query(User).filter(
                User.org_id == lead.org_id,
                User.role.in_(("founder", "admin")),
                User.is_active == True,  # noqa: E712
            )
        )
    for user_id in recipients:
        push(
            db, user_id,
            title="Repeat enquiry",
            body=f"{label} enquired again{via}.",
            data={"type": "lead_re_enquiry", "lead_id": lead.id,
                  "contact_key": lead.contact_key or ""},
        )


def _ordinal(n: int) -> str:
    suffix = "th" if 11 <= (n % 100) <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def with_org_country_code(db: Session, org_id: Optional[str], phone: str) -> str:
    """Prefix a bare 10-digit local number with the org's country code.

    Without this a US org's "972-836-8624" from a sheet is read as an Indian
    number: the WhatsApp link dials India, and the same person entered as
    "+1 972 836 8624" becomes a second lead. Numbers that already carry a
    "+" or more than 10 digits are left alone, and so is every org without a
    code set (India, the historical default)."""
    if not phone or phone.startswith("+") or not org_id:
        return phone
    digits = re.sub(r"\D", "", phone)
    if len(digits) != 10:
        return phone
    cc = db.query(Organization.default_country_code).filter(Organization.id == org_id).scalar()
    if not cc or cc == "91":
        return phone
    return f"+{cc}{digits}"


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
    origin: LeadOrigin = LeadOrigin.MANUAL,
    source_id: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
    ad_click_ids: Optional[Dict[str, str]] = None,
    received_at: Optional[datetime] = None,
) -> LeadCreateResult:
    """Create (or revive, or re-enquire) one lead, returning an outcome instead
    of raising so the importer can report per-row statuses.

    Every path that puts a lead in the system goes through here — POST
    /api/leads, the spreadsheet importer and every inbound adapter — because
    dedupe, assignment, provenance, DND suppression and who-to-notify all live
    here and nowhere else. An adapter that wrote a Lead row directly would
    bypass all five silently.

    `assigned_to` must already be validated by the caller; None falls back to
    self-assignment (telecaller actor), then the org's assignment rules, then
    round-robin. `commit=False` lets the
    importer flush many rows in one transaction.

    `origin` decides what a duplicate number means — see `LeadOrigin`. The
    capture-only arguments (`source_id`, `payload`, `ad_click_ids`,
    `received_at`) are the evidence R24a requires and are ignored for manual
    entry, which has no payload to keep.
    """
    name = (name or "").strip()
    if not name:
        return LeadCreateResult(LeadCreateStatus.INVALID, error="Name is required")
    raw_phone = with_org_country_code(db, org_id, (phone or "").strip())
    if not raw_phone:
        return LeadCreateResult(LeadCreateStatus.INVALID, error="Phone number is required")
    contact_key = normalize_phone(raw_phone)
    if len(contact_key) < 10:
        return LeadCreateResult(LeadCreateStatus.INVALID,
                                error="Enter a valid phone number (at least 10 digits).")

    captured = origin is LeadOrigin.CAPTURED

    def _enquiry_for(lead: Lead, *, bump: bool) -> LeadEnquiry:
        return log_enquiry(
            db, lead, source=source, source_id=source_id, payload=payload,
            ad_click_ids=ad_click_ids, received_at=received_at, bump=bump,
        )

    existing = find_lead_by_phone(db, org_id, raw_phone, include_deleted=True)
    if existing is not None and existing.deleted_at is None:
        if not captured:
            return LeadCreateResult(
                LeadCreateStatus.DUPLICATE,
                existing_name=existing.name or "A lead",
                existing_contact_key=existing.contact_key,
                owner_name=_owner_name(db, existing.assigned_to),
            )
        # R2 / decision D1. Nothing about the lead's own state is touched:
        # pipeline_stage, deal_value, closed_at, client_since and dnd all stay
        # exactly as they are. A lead in Negotiation that enquires again is
        # still in Negotiation — a stage move is a human act, and rewinding it
        # from a form submission would make LeadStageChange meaningless. dnd
        # in particular must survive re-capture, or a suppressed number would
        # become callable again just by filling in a web form.
        enquiry = _enquiry_for(existing, bump=True)
        db.commit() if commit else db.flush()
        return LeadCreateResult(
            LeadCreateStatus.RE_ENQUIRY,
            lead=existing,
            contact_key=existing.contact_key,
            existing_name=existing.name or "A lead",
            existing_contact_key=existing.contact_key,
            owner_name=_owner_name(db, existing.assigned_to),
            notify_user_id=existing.assigned_to,
            enquiry=enquiry,
            enquiry_count=enquiry_count_for(db, existing.id),
        )

    rule_id = None
    if assigned_to is None:
        # Imported here: automation imports this module.
        from app.services import automation

        assigned_to = automation.pick_assignee(db, org_id, actor, source=source)
        if getattr(actor, "role", None) != "telecaller":
            rule_id = automation.matching_rule_id(db, org_id, source=source)
    notify = assigned_to if assigned_to and assigned_to != actor.id else None
    # The org's suppression list, applied at creation rather than at call time:
    # a number that asked not to be called must arrive already marked, however
    # it arrives, or the first person to open the lead calls it.
    suppressed = dnd_service.is_dnd(db, org_id, raw_phone)

    if existing is not None:
        lead = _revive_lead(db, existing, actor, name=name, phone=raw_phone, reason=reason,
                            source=source, assigned_to=assigned_to, commit=False)
        if suppressed:
            lead.dnd = True
        if rule_id:
            automation.log_rule_decision(db, lead, rule_id)
        enquiry = _enquiry_for(lead, bump=False) if captured else None
        db.commit() if commit else db.flush()
        return LeadCreateResult(LeadCreateStatus.RESTORED, lead=lead,
                                contact_key=lead.contact_key, notify_user_id=notify,
                                enquiry=enquiry,
                                enquiry_count=enquiry_count_for(db, lead.id) if captured else None)

    lead = Lead(
        id=str(uuid.uuid4()), contact_key=contact_key, name=name, phone=raw_phone,
        reason=reason, source=source, status="new", org_id=org_id, assigned_to=assigned_to,
        created_by=actor.id, created_by_role=actor.role, dnd=suppressed,
    )
    db.add(lead)
    enquiry = _enquiry_for(lead, bump=False) if captured else None
    if rule_id:
        automation.log_rule_decision(db, lead, rule_id)
    try:
        db.commit() if commit else db.flush()
    except IntegrityError as exc:
        db.rollback()
        # Two writes for the same (org_id, contact_key) both passed the
        # pre-check and raced to INSERT; the loser hits uq_leads_org_contact_key.
        clash = db.query(Lead).filter(Lead.contact_key == contact_key, Lead.org_id == org_id).first()
        if clash:
            if captured:
                # Two deliveries of the same enquiry, or two enquiries in the
                # same second. Either way the winner's lead exists, and the
                # loser is a re-enquiry — not an error the sender should retry.
                enquiry = _enquiry_for(clash, bump=True)
                db.commit() if commit else db.flush()
                return LeadCreateResult(
                    LeadCreateStatus.RE_ENQUIRY, lead=clash, contact_key=clash.contact_key,
                    existing_name=clash.name or "A lead", existing_contact_key=clash.contact_key,
                    owner_name=_owner_name(db, clash.assigned_to),
                    notify_user_id=clash.assigned_to, enquiry=enquiry,
                    enquiry_count=enquiry_count_for(db, clash.id),
                )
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
                            notify_user_id=notify, enquiry=enquiry,
                            enquiry_count=enquiry_count_for(db, lead.id) if captured else None)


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
    from app.services import automation_run  # local: avoids an import cycle

    automation_run.fire(db, lead, "lead_created", actor_id=current_user.id)
    return {
        "contact_key": result.contact_key,
        "name": lead.name,
        "status": "new",
        "display_id": lead_display_id(current_user.organization, lead),
        "client_display_id": client_display_id(current_user.organization, lead),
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
        card["lead_id"] = lead.id
        card["dnd"] = bool(lead.dnd)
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
    from app.services import automation_run, memory
    from app.services.touchpoints import timeline_payload, touchpoints_for_lead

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
        # R24a: the call action is disabled on a suppressed lead, so the flag
        # has to reach the app — a lead the server knows not to call but the
        # phone does not is worse than no flag at all.
        "dnd": bool(lead_row and lead_row.dnd),
        "enquiries": enquiry_history(db, lead_row.id) if lead_row else [],
        # The row id, for endpoints that log against the lead (shares, visits).
        "lead_id": lead_row.id if lead_row else None,
        # Not named "touchpoints": that key marks the founder-web shape.
        "activity": timeline_payload(
            touchpoints_for_lead(db, org_id=org_id, lead_id=lead_row.id, limit=20)
        ) if lead_row else [],
        # Messages an automation prepared that nobody has shared yet.
        "suggested_messages": (
            automation_run.open_offers(db, org_id, [lead_row.id]).get(lead_row.id, [])
            if lead_row and not lead_row.dnd else []
        ),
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

