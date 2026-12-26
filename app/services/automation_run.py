"""R18: carrying out the founder's automations.

`automation.py` matches rules and decides who owns a lead. This module is what
happens next: something occurred on a lead, so run every enabled rule for that
trigger. Assignment stops at the first match; automations do not, because "tell
me" and "schedule a follow-up" are both wanted for the same event.

Three promises:

* `fire()` never raises, and callers use it AFTER committing their own work, so
  a broken rule cannot undo or block what set it off.
* Every run is written on the lead's timeline with the rule's name, including
  one that did nothing, with the reason. The name is copied, so the history
  survives the rule being edited or deleted.
* No action here raises a trigger, so automations cannot chain or loop.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from sqlalchemy.orm import Session

from app.models import AudioCall, AutomationRule, FollowUp, Lead, LeadAnalysis, LeadTouchpoint, User, WhatsappTemplate
from app.services import automation
from app.services.dashboard_common import alert_config, aware
from app.services.touchpoints import KIND_AUTOMATION, KIND_WHATSAPP_SHARED, record_touchpoint
from app.utils import push_notifications
from app.utils.notifications import add_notification

logger = logging.getLogger(__name__)

NOTIFICATION_TYPE = "automation"
#: A suggestion nobody used goes stale; the conversation has moved on.
OFFER_LIFETIME = timedelta(days=7)
#: Re-scoring last month's recordings must not alert anyone about them.
VERDICT_MAX_AGE = timedelta(days=2)
HISTORY = timedelta(days=30)

_OUTCOMES = {
    "no_answer": "no answer", "busy": "the line was busy", "switched_off": "the phone was switched off",
    "wrong_number": "wrong number", "call_back": "asked for a call back", "connected": "they spoke",
}


def _what_happened(trigger: str, event: Dict[str, Any]) -> str:
    return {
        "lead_created": "New lead",
        "verdict_set": f"{event.get('verdict')} on the last call",
        "stage_changed": f"Moved to {event.get('stage')}",
        "disposition_logged": f"Call outcome: {_OUTCOMES.get(event.get('disposition'), event.get('disposition'))}",
        "re_enquiry": "Enquired again",
        "sla_breached": "Not called in time",
    }[trigger]


def fire(
    db: Session,
    lead: Optional[Lead],
    trigger: str,
    *,
    event: Optional[Dict[str, Any]] = None,
    actor_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> int:
    """Run every matching automation. Returns how many matched. Call after the
    triggering change is committed: each rule here is its own transaction."""
    if lead is None or not lead.org_id:
        return 0
    lead_id, org_id, event = lead.id, lead.org_id, event or {}
    now = now or datetime.now(timezone.utc)
    try:
        rules = [
            r.id for r in db.query(AutomationRule).filter(
                AutomationRule.org_id == org_id, AutomationRule.trigger == trigger,
                AutomationRule.enabled.is_(True),
            ).order_by(AutomationRule.position.asc(), AutomationRule.id.asc())
            if _runs(r) and automation.rule_matches(
                r, source=lead.source, deal_value=lead.deal_value, event=event)
        ]
    except Exception:
        logger.exception("automations: could not read rules org=%s trigger=%s", org_id, trigger)
        db.rollback()
        return 0

    for rule_id in rules:
        try:
            # Re-read per rule: the previous one committed, or rolled back.
            rule, lead = db.get(AutomationRule, rule_id), db.get(Lead, lead_id)
            if rule is None or lead is None:
                continue
            _run(db, rule, lead, trigger, event, actor_id, now)
        except Exception:
            logger.exception("automation failed rule=%s lead=%s", rule_id, lead_id)
            db.rollback()
    return len(rules)


def _runs(rule: AutomationRule) -> bool:
    kind = (rule.action or {}).get("type")
    # Assigning a new lead is `pick_assignee`'s job, inside lead creation.
    return kind in automation.RUNNABLE_ACTIONS or (kind == "assign" and rule.trigger == "sla_breached")


def _run(db, rule, lead, trigger, event, actor_id, now) -> None:
    pushes: List[tuple] = []
    what = _what_happened(trigger, event)
    if not automation.within_working_hours(rule.guards, now):
        done, result = False, "Outside the hours set for it"
    else:
        done, result = _ACTIONS[rule.action["type"]](db, rule, lead, what, actor_id, now, pushes)
    record_touchpoint(
        db, org_id=lead.org_id, lead_id=lead.id, kind=KIND_AUTOMATION, summary=f"{rule.name}: {result}",
        template_id=rule.action.get("template_id"), occurred_at=now,
        extra={"rule_id": rule.id, "rule_name": rule.name, "trigger": trigger, "why": what,
               "action": rule.action["type"], "done": done, "result": result},
    )
    db.commit()
    # After the commit: a push must not point at something that was not saved.
    for user_id, title, body, data in pushes:
        push_notifications.send_push_to_user(db, user_id, title=title, body=body, data=data)


def _label(lead: Lead) -> str:
    return lead.name or lead.phone or "A lead"


def _data(kind: str, lead: Lead) -> Dict[str, str]:
    return {"type": kind, "lead_id": lead.id, "contact_key": lead.contact_key or ""}


def _notify(db, rule, lead, what, actor_id, now, pushes):
    title, body = rule.name, f"{_label(lead)}: {what}."
    if rule.action.get("to") == "owner":
        if not lead.assigned_to:
            return False, "Nobody owns this lead, so there was no one to tell"
        if lead.assigned_to == actor_id:
            return False, "The owner did this themselves, so they were not told"
        pushes.append((lead.assigned_to, title, body, _data("automation", lead)))
        return True, "Told the lead's owner"
    add_notification(
        db, org_id=lead.org_id, notification_type=NOTIFICATION_TYPE, title=title, message=body,
        entity_type="lead", entity_id=lead.id, actor_name="Automation",
    )
    for (user_id,) in db.query(User.id).filter(
        User.org_id == lead.org_id, User.role.in_(("founder", "admin")), User.is_active.is_(True)
    ):
        if user_id != actor_id:
            pushes.append((user_id, title, body, _data("automation", lead)))
    return True, "Told the founders"


def _prepare_whatsapp(db, rule, lead, what, actor_id, now, pushes):
    if lead.dnd:
        return False, "This person asked not to be contacted"
    template = db.query(WhatsappTemplate).filter(
        WhatsappTemplate.id == rule.action.get("template_id"), WhatsappTemplate.org_id == lead.org_id,
        WhatsappTemplate.archived_at.is_(None),
    ).first()
    if template is None:
        return False, "The WhatsApp message was removed. Choose another in Automations"
    if any(o["template_id"] == template.id for o in open_offers(db, lead.org_id, [lead.id], now=now).get(lead.id, [])):
        return False, f'"{template.name}" is already waiting'
    if lead.assigned_to and lead.assigned_to != actor_id:
        pushes.append((lead.assigned_to, "WhatsApp message ready",
                       f'{_label(lead)}: "{template.name}" is ready to share.', _data("whatsapp_ready", lead)))
    return True, f'Prepared "{template.name}" for WhatsApp'


def _schedule_follow_up(db, rule, lead, what, actor_id, now, pushes):
    if lead.dnd:
        return False, "This person asked not to be contacted"
    if not lead.assigned_to:
        return False, "Nobody owns this lead, so there was no one to remind"
    if db.query(FollowUp.id).filter(
        FollowUp.org_id == lead.org_id, FollowUp.lead_id == lead.id, FollowUp.completed_at.is_(None),
    ).first():
        return False, "A follow-up is already scheduled"
    hours = rule.action["in_hours"]
    db.add(FollowUp(
        id=str(uuid4()), org_id=lead.org_id, telecaller_id=lead.assigned_to, lead_id=lead.id,
        note=rule.action.get("note") or what, due_at=now + timedelta(hours=hours),
    ))
    return True, f"Follow-up set for {_in_words(hours)} later"


def _in_words(hours: int) -> str:
    n, unit = (hours // 24, "day") if hours % 24 == 0 else (hours, "hour")
    return f"{n} {unit}{'' if n == 1 else 's'}"


def _reassign(db, rule, lead, what, actor_id, now, pushes):
    if lead.dnd:
        return False, "This person asked not to be contacted"
    if automation.rechurn_count(db, lead.id) >= alert_config(db, lead.org_id)["rechurn_max_cycles"]:
        return False, "Already moved as many times as allowed"
    to = automation._apply_assign_action(
        db, lead.org_id, rule, now=now, exclude={lead.assigned_to} if lead.assigned_to else set())
    if to is None:
        return False, "Nobody else could take it"
    # "rechurn" so it counts towards the same cap as the built-in sweep.
    automation.record_assignment(db, lead, to, reason="rechurn", rule_id=rule.id, now=now)
    pushes.append((to, "New lead assigned to you", f"{_label(lead)} needs a first call.", _data("lead_assigned", lead)))
    name = db.query(User.name).filter(User.id == to).scalar()
    return True, f"Moved to {name}"


_ACTIONS = {
    "notify": _notify,
    "prepare_whatsapp": _prepare_whatsapp,
    "schedule_follow_up": _schedule_follow_up,
    "assign": _reassign,
}


# ---------------------------------------------------------------------------
# Working out that something happened
# ---------------------------------------------------------------------------

def verdict_written(db: Session, record: LeadAnalysis, previous: Optional[str], *, now: Optional[datetime] = None) -> int:
    """Fire `verdict_set` when a fresh call changes what we think of the lead.

    `previous` is the verdict this same call had before. Silent for a re-score
    that changed nothing, for an old call, and when the lead's call before this
    one already said the same: "Hot" twice in a row is not news."""
    try:
        verdict = record.lead_verdict
        if record.status != "completed" or not verdict or verdict == previous:
            return 0
        now = now or datetime.now(timezone.utc)
        call = db.query(AudioCall).filter(AudioCall.call_id == record.call_id).first()
        at = aware(call.timestamp) if call else None
        if call is None or not call.lead_id or at is None or at < now - VERDICT_MAX_AGE:
            return 0
        other = (
            db.query(AudioCall.timestamp, LeadAnalysis.lead_verdict)
            .join(LeadAnalysis, LeadAnalysis.call_id == AudioCall.call_id)
            .filter(AudioCall.org_id == call.org_id, AudioCall.lead_id == call.lead_id,
                    AudioCall.call_id != call.call_id, LeadAnalysis.status == "completed",
                    LeadAnalysis.lead_verdict.isnot(None), AudioCall.timestamp.isnot(None))
            .order_by(AudioCall.timestamp.desc()).first()
        )
        if other and (aware(other[0]) > at or other[1] == verdict):
            return 0
        return fire(db, db.get(Lead, call.lead_id), "verdict_set", event={"verdict": verdict}, now=now)
    except Exception:
        logger.exception("automations: verdict check failed call=%s", getattr(record, "call_id", None))
        db.rollback()
        return 0


# ---------------------------------------------------------------------------
# Reading back
# ---------------------------------------------------------------------------

def open_offers(
    db: Session, org_id: str, lead_ids: List[str], *, now: Optional[datetime] = None
) -> Dict[str, List[Dict[str, Any]]]:
    """{lead_id: messages waiting to be shared, newest first}. An offer closes
    when that message is shared after it was made, when the message is removed
    from the library, or after a week."""
    if not lead_ids:
        return {}
    since = (now or datetime.now(timezone.utc)) - OFFER_LIFETIME
    rows = (
        db.query(LeadTouchpoint, WhatsappTemplate.name)
        .join(WhatsappTemplate, WhatsappTemplate.id == LeadTouchpoint.template_id)
        .filter(
            LeadTouchpoint.org_id == org_id, LeadTouchpoint.lead_id.in_(lead_ids),
            LeadTouchpoint.kind.in_((KIND_AUTOMATION, KIND_WHATSAPP_SHARED)),
            LeadTouchpoint.occurred_at >= since, WhatsappTemplate.archived_at.is_(None),
        )
        .order_by(LeadTouchpoint.occurred_at.desc()).all()
    )
    closed, out = set(), {}
    for row, name in rows:  # newest first, so a share is seen before the offer it answers
        key = (row.lead_id, row.template_id)
        if row.kind == KIND_WHATSAPP_SHARED:
            closed.add(key)
        elif (row.extra or {}).get("done") and key not in closed:
            closed.add(key)
            out.setdefault(row.lead_id, []).append({
                "template_id": row.template_id, "template_name": name,
                "why": row.extra.get("why"), "offered_at": aware(row.occurred_at).isoformat(),
            })
    return out


def recent_runs(db: Session, org_id: str, *, limit: int = 50, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The last runs, and how often each rule worked in the past 30 days."""
    since = (now or datetime.now(timezone.utc)) - HISTORY
    base = db.query(LeadTouchpoint).filter(
        LeadTouchpoint.org_id == org_id, LeadTouchpoint.kind == KIND_AUTOMATION,
        LeadTouchpoint.occurred_at >= since,
    )
    counts: Dict[str, int] = {}
    for (extra,) in base.with_entities(LeadTouchpoint.extra):
        if extra and extra.get("done"):
            counts[extra["rule_id"]] = counts.get(extra["rule_id"], 0) + 1
    rows = (
        base.join(Lead, Lead.id == LeadTouchpoint.lead_id)
        .with_entities(LeadTouchpoint, Lead.name, Lead.phone)
        .order_by(LeadTouchpoint.occurred_at.desc()).limit(limit).all()
    )
    return {
        "counts": counts,
        "runs": [{
            "id": r.id, "at": aware(r.occurred_at).isoformat(), "lead_id": r.lead_id, "lead_name": name or phone,
            **{k: (r.extra or {}).get(k) for k in ("rule_id", "rule_name", "why", "result", "done")},
        } for r, name, phone in rows],
    }


# ---------------------------------------------------------------------------
# Presets
# ---------------------------------------------------------------------------

def _preset(key, title, trigger, action, match=None, **needs):
    return {"key": key, "title": title, "trigger": trigger, "match": match,
            "action": {**action, "preset": key}, "needs": needs}


#: What the founder switches on. `needs` lists the settings to ask for, with
#: the value to start from. Messages are always "prepare", never "send".
PRESETS: List[Dict[str, Any]] = [
    _preset("hot_alert", "Tell me when a lead turns hot", "verdict_set",
            {"type": "notify", "to": "founders"}, {"verdict": "Hot"}),
    _preset("hot_follow_up", "Follow up with hot leads", "verdict_set",
            {"type": "schedule_follow_up"}, {"verdict": "Hot"}, in_hours=24),
    _preset("welcome_message", "Prepare a welcome message for new leads", "lead_created",
            {"type": "prepare_whatsapp"}, template_id=None),
    _preset("no_answer_message", "Prepare a message when nobody answers", "disposition_logged",
            {"type": "prepare_whatsapp"}, {"disposition": "no_answer"}, template_id=None),
    _preset("interested_message", "Prepare a message for interested leads", "stage_changed",
            {"type": "prepare_whatsapp"}, {"stage": "Interested"}, template_id=None),
    _preset("proposal_follow_up", "Follow up after a proposal", "stage_changed",
            {"type": "schedule_follow_up"}, {"stage": "Proposal Sent"}, in_hours=48),
    _preset("big_win_alert", "Tell me about big wins", "stage_changed",
            {"type": "notify", "to": "founders"}, {"stage": "Closed Won"}, value_min=100000),
    _preset("lost_alert", "Tell me when a lead is lost", "stage_changed",
            {"type": "notify", "to": "founders"}, {"stage": "Closed Lost"}),
    _preset("re_enquiry_alert", "Tell me when someone enquires again", "re_enquiry",
            {"type": "notify", "to": "founders"}),
    _preset("late_call_nudge", "Remind the owner about uncalled leads", "sla_breached",
            {"type": "notify", "to": "owner"}),
]
