"""The automation rule engine — ordered match-then-act rules, and the single
answer to "who should this lead go to?".

WHY THIS EXISTS, and what breaks without it
-------------------------------------------
`leads_intel.pick_telecaller_for_assignment()` already distributes leads
least-loaded round-robin over an org's active telecallers, and it is correct.
What it cannot express is the floor manager's actual policy: *Telugu enquiries
go to Priya; anything from Meta goes to the ads pod; over ₹2L goes to the
senior closer; and nobody who is checked out gets a lead at all.*

This module is that layer, and ONLY that layer. It does not re-implement the
distribution algorithm — `pick_assignee()` falls through to the existing
helper whenever no rule matches, so an org with no rules behaves exactly as it
did before this file existed. That fall-through is the load-bearing part: if a
future edit makes the no-rule path diverge from `leads_intel`, every org that
never opened the rules UI silently changes behaviour.

`pick_assignee()` is deliberately PURE — it reads, decides, and returns an id.
It writes nothing and commits nothing, so it can be called from lead creation,
from the re-churn sweep, or from a test, without any of them having to care
what the others do. `record_assignment()` is the writing half, kept separate
for the same reason.

WHY ONE TABLE FOR ASSIGNMENT AND AUTOMATION
-------------------------------------------
See `AutomationRule`'s docstring: assignment is simply the rule whose trigger
is `lead_created` and whose action is `assign`. This module matches rules and
decides ownership; `app.services.automation_run` carries out every other action
through the same `rule_matches`.
"""

from __future__ import annotations

import logging
import random
import uuid
from datetime import date as date_type
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Attendance, AudioCall, AutomationRule, Lead, LeadAssignmentChange, User, WhatsappTemplate
from app.services.dashboard_common import KANBAN_STAGES, merge_alert_config
from app.services.leads_intel import pick_telecaller_for_assignment

logger = logging.getLogger(__name__)

# Spelled out rather than imported: dispositions pulls in the notification
# stack. A test pins the two together.
DISPOSITIONS = ("no_answer", "busy", "switched_off", "wrong_number", "call_back", "connected")

# Every org today is India-based and `attendance.py` buckets its calendar days
# in IST; a rule that says "09:00–18:00" means IST unless it says otherwise.
DEFAULT_TIMEZONE = "Asia/Kolkata"
IST = timezone(timedelta(hours=5, minutes=30))

# The trigger vocabulary AutomationRule documents. Kept here rather than on the
# model because it is validation, not schema — an unknown trigger must be a
# clean 422 at save time, not a rule that silently never fires.
TRIGGERS = (
    "lead_created",
    "verdict_set",
    "stage_changed",
    "disposition_logged",
    "re_enquiry",
    "sla_breached",
)

# Action type -> the trigger firing that action would itself raise, or None
# when the action raises nothing in this vocabulary. This is the whole of loop
# protection: a rule whose action re-raises its own trigger is an infinite
# loop the first time it matches, and it is cheap to refuse at save time and
# expensive to notice at 3 a.m.
#
# `assign` emits nothing: re-assigning restarts the speed-to-lead clock, which
# is what `sla_breached` watches, but that is the re-churn behaviour R4 wants
# (sla_breached -> assign is the legitimate rule, not a loop) and it is capped
# separately by `rechurn_max_cycles`.
ACTION_EMITS: Dict[str, Optional[str]] = {
    "assign": None,
    "notify": None,
    "prepare_whatsapp": None,
    "schedule_follow_up": None,
    "tag": None,
    "set_stage": "stage_changed",
    "set_verdict": "verdict_set",
    "log_disposition": "disposition_logged",
    "create_lead": "lead_created",
}
ACTION_TYPES = tuple(ACTION_EMITS)

# What `automation_run` can carry out. The other types stay saveable (existing
# rules must keep loading) but the API marks them as not running.
RUNNABLE_ACTIONS = ("notify", "prepare_whatsapp", "schedule_follow_up")

NOTIFY_TARGETS = ("founders", "owner")
MAX_FOLLOW_UP_HOURS = 24 * 30

# The one extra condition each trigger can be narrowed by, and its vocabulary.
EVENT_CONDITIONS: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "verdict_set": ("verdict", ("Hot", "Warm", "Cold", "Junk")),
    "stage_changed": ("stage", tuple(KANBAN_STAGES)),
    "disposition_logged": ("disposition", DISPOSITIONS),
}

# `specific`      one named telecaller
# `round_robin`   least-loaded over a named subset (empty subset = whole team)
# `percentage`    weighted draw converging on the declared split
ASSIGN_MODES = ("specific", "round_robin", "percentage")

# Weekday numbers are Python's: Monday = 0 .. Sunday = 6.
ALL_WEEKDAYS = (0, 1, 2, 3, 4, 5, 6)

# The draw behind a percentage split. A module-level RNG rather than a
# `random.choice` call inline so tests can seed it
# (`monkeypatch.setattr(automation, "_rng", random.Random(7))`) and assert the
# convergence deterministically.
_rng = random.Random()


class RuleValidationError(ValueError):
    """A rule that cannot be saved. Carries a human sentence, because every
    raise here becomes a 422 body the founder actually reads."""


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def _norm(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip().lower()
    return text or None


def _match_text(expected: Any, actual: Any) -> bool:
    """One ANDed text condition. A list means "any of". A condition the lead
    cannot answer (attribute is None) does NOT match — a rule for Telugu
    leads must not swallow every lead whose language nobody recorded."""
    actual_norm = _norm(actual)
    if actual_norm is None:
        return False
    if isinstance(expected, (list, tuple, set)):
        return any(_norm(item) == actual_norm for item in expected)
    return _norm(expected) == actual_norm


def _match_value_band(match: Dict[str, Any], deal_value: Optional[int]) -> bool:
    low, high = match.get("value_min"), match.get("value_max")
    if low is None and high is None:
        return True
    if deal_value is None:
        return False  # same reasoning as _match_text: unknown is not a match
    if low is not None and deal_value < low:
        return False
    if high is not None and deal_value > high:
        return False
    return True


def rule_matches(
    rule: AutomationRule,
    *,
    source: Optional[str] = None,
    language: Optional[str] = None,
    service: Optional[str] = None,
    deal_value: Optional[int] = None,
    event: Optional[Dict[str, Any]] = None,
) -> bool:
    """Every condition present on the rule must hold (AND). An empty/absent
    `match` is the catch-all rule, which is legitimate and is why order
    matters — a catch-all in position 0 shadows everything below it."""
    match = rule.match if isinstance(rule.match, dict) else {}
    if not match:
        return True
    facts = [("source", source), ("language", language), ("service", service)]
    facts += [(field, (event or {}).get(field)) for field, _ in EVENT_CONDITIONS.values()]
    for field, actual in facts:
        if field in match and match[field] not in (None, "", []):
            if not _match_text(match[field], actual):
                return False
    return _match_value_band(match, deal_value)


# ---------------------------------------------------------------------------
# Guards: working hours and attendance
# ---------------------------------------------------------------------------

def _zone(name: Optional[str]):
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except Exception:  # unknown tz name, or no tzdata on the host
        logger.warning("automation: unknown timezone %r, falling back to IST", name)
        return IST


def _parse_clock(value: Any, fallback: time) -> time:
    if not value:
        return fallback
    try:
        hour, _, minute = str(value).partition(":")
        return time(int(hour), int(minute or 0))
    except (TypeError, ValueError):
        raise RuleValidationError(f"{value!r} is not a HH:MM time")


def within_working_hours(guards: Optional[Dict[str, Any]], now: Optional[datetime] = None) -> bool:
    """True when `now`, read in the rule's timezone, falls inside its window.

    No window configured = always open (the guard is opt-in). A window whose
    end is before its start wraps midnight, which is how an evening shift is
    expressed and is worth supporting because refusing it would push the
    founder into two rules that cannot both be first-match.
    """
    if not isinstance(guards, dict):
        return True
    window = guards.get("working_hours")
    if not isinstance(window, dict) or not window:
        return True

    now = now or datetime.now(timezone.utc)
    local = now.astimezone(_zone(guards.get("timezone")))

    days = window.get("days")
    if isinstance(days, (list, tuple)) and days:
        if local.weekday() not in {int(d) for d in days}:
            return False

    start = _parse_clock(window.get("start"), time(0, 0))
    end = _parse_clock(window.get("end"), time(23, 59))
    current = local.time()
    if start <= end:
        return start <= current <= end
    return current >= start or current <= end  # wraps midnight


def _today_local(now: datetime, guards: Optional[Dict[str, Any]]) -> date_type:
    """Attendance rows are filed against an IST calendar day (attendance.py),
    so "checked in today" is asked in IST regardless of the rule's own
    timezone — asking it in UTC misses anyone who checked in after 18:30 UTC."""
    return now.astimezone(IST).date()


def eligible_telecaller_ids(
    db: Session,
    org_id: str,
    *,
    require_checked_in: bool = False,
    now: Optional[datetime] = None,
    exclude: Iterable[str] = (),
    limit_to: Optional[Sequence[str]] = None,
) -> List[str]:
    """Who may receive a lead right now, in `User.id` order.

    Always: `role == telecaller` and `is_active`. With `require_checked_in`,
    additionally on shift and not on a break — reusing `telecaller_status()`
    so eligibility and the founder's Team Health board can never disagree
    about who is working. "Active" there means checked in, not checked out,
    and something has happened within `break_threshold_min`; a telecaller the
    board shows as Break/Inactive/Absent is not handed a fresh lead.
    """
    now = now or datetime.now(timezone.utc)
    excluded = {e for e in exclude if e}

    query = (
        db.query(User)
        .filter(User.org_id == org_id, User.role == "telecaller", User.is_active == True)  # noqa: E712
        .order_by(User.id.asc())
    )
    candidates = [u for u in query.all() if u.id not in excluded]
    if limit_to is not None:
        allowed = {uid for uid in limit_to}
        candidates = [u for u in candidates if u.id in allowed]
    if not candidates or not require_checked_in:
        return [u.id for u in candidates]

    # Imported here, not at module scope: app.services.telecallers pulls in the
    # whole dashboard metrics stack, and this module is imported by the lead
    # creation path on every request.
    from app.services.telecallers import telecaller_status

    ids = [u.id for u in candidates]
    today = _today_local(now, None)
    attendance = {
        a.user_id: a
        for a in db.query(Attendance).filter(
            Attendance.org_id == org_id, Attendance.user_id.in_(ids), Attendance.date == today
        )
    }
    start_of_today = datetime.combine(today, datetime.min.time(), tzinfo=IST)
    last_call = dict(
        db.query(AudioCall.telecaller_id, func.max(AudioCall.timestamp))
        .filter(
            AudioCall.org_id == org_id,
            AudioCall.telecaller_id.in_(ids),
            AudioCall.timestamp >= start_of_today,
        )
        .group_by(AudioCall.telecaller_id)
    )
    cfg = _alert_config(db, org_id)
    return [
        uid
        for uid in ids
        if telecaller_status(
            now,
            attendance.get(uid),
            last_call.get(uid),
            cfg["break_threshold_min"],
            cfg["inactive_threshold_min"],
        )
        == "Active"
    ]


def _alert_config(db: Session, org_id: str) -> Dict[str, int]:
    from app.models import Organization

    org = db.query(Organization).filter(Organization.id == org_id).first()
    return merge_alert_config(org.alert_config if org else None)


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

def _least_loaded_among(db: Session, org_id: str, candidate_ids: Sequence[str]) -> Optional[str]:
    """`pick_telecaller_for_assignment()` restricted to a subset.

    The shipped helper takes no subset and lives in a module this feature does
    not own, so the subset case is spelled out here with the SAME rule —
    fewest currently-assigned leads, ties broken by `User.id` ascending. The
    unconstrained path still calls the original helper (see `pick_assignee`)
    so an org with no rules cannot drift away from it.
    """
    if not candidate_ids:
        return None
    load_counts = dict(
        db.query(Lead.assigned_to, func.count(Lead.id))
        .filter(Lead.org_id == org_id, Lead.assigned_to.isnot(None))
        .group_by(Lead.assigned_to)
        .all()
    )
    return min(candidate_ids, key=lambda uid: (load_counts.get(uid, 0), uid))


def _weighted_pick(weights: Sequence[Tuple[str, float]]) -> Optional[str]:
    """One draw from a percentage split, over whoever is actually eligible.

    A counter would converge exactly, but it would need somewhere to remember
    what it last handed out — and `pick_assignee()` is pure, so a caller that
    asks without creating a lead (a preview, a retry, a test) would poison the
    counter or read a stale one. A weighted draw needs no memory, and the
    declared split is what it converges on: that is what "percentage" means.
    """
    total = sum(w for _, w in weights if w > 0)
    if total <= 0:
        return None
    ticket = _rng.random() * total
    running = 0.0
    for user_id, weight in weights:
        if weight <= 0:
            continue
        running += weight
        if ticket < running:
            return user_id
    return weights[-1][0]


def _apply_assign_action(
    db: Session,
    org_id: str,
    rule: AutomationRule,
    *,
    now: datetime,
    exclude: Set[str],
) -> Optional[str]:
    """Run one matched `assign` rule. Returns None when nobody is eligible —
    the lead then enters the pool (R4 retries it), which is the documented
    zero-active-telecaller behaviour extended to "zero ELIGIBLE"."""
    action = rule.action if isinstance(rule.action, dict) else {}
    guards = rule.guards if isinstance(rule.guards, dict) else {}

    if not within_working_hours(guards, now):
        logger.info("automation: rule %s matched but is outside its working hours", rule.id)
        return None

    require_checked_in = bool(guards.get("require_checked_in"))
    mode = action.get("mode") or "round_robin"

    if mode == "specific":
        wanted = action.get("user_id")
        eligible = eligible_telecaller_ids(
            db, org_id, require_checked_in=require_checked_in, now=now,
            exclude=exclude, limit_to=[wanted] if wanted else [],
        )
        return eligible[0] if eligible else None

    if mode == "percentage":
        split = [s for s in (action.get("split") or []) if isinstance(s, dict) and s.get("user_id")]
        eligible = set(eligible_telecaller_ids(
            db, org_id, require_checked_in=require_checked_in, now=now,
            exclude=exclude, limit_to=[s["user_id"] for s in split],
        ))
        # Ineligible members drop out and their share is renormalised over
        # whoever is left, rather than the lead falling into the pool because
        # one of three people went on a break.
        weights = [(s["user_id"], float(s.get("percent") or 0)) for s in split if s["user_id"] in eligible]
        return _weighted_pick(weights)

    subset = action.get("user_ids") or None
    eligible = eligible_telecaller_ids(
        db, org_id, require_checked_in=require_checked_in, now=now,
        exclude=exclude, limit_to=subset,
    )
    return _least_loaded_among(db, org_id, eligible)


def assignment_rules(db: Session, org_id: str) -> List[AutomationRule]:
    """Enabled `lead_created` rules in evaluation order. `position` is
    semantics (first match wins), not presentation, so the ordering is part of
    the behaviour; `id` breaks a tie so the order is total and stable."""
    return (
        db.query(AutomationRule)
        .filter(
            AutomationRule.org_id == org_id,
            AutomationRule.enabled == True,  # noqa: E712
            AutomationRule.trigger == "lead_created",
        )
        .order_by(AutomationRule.position.asc(), AutomationRule.id.asc())
        .all()
    )


def pick_assignee(
    db: Session,
    org_id: str,
    actor,
    *,
    source: Optional[str] = None,
    language: Optional[str] = None,
    service: Optional[str] = None,
    deal_value: Optional[int] = None,
    exclude: Optional[Iterable[str]] = None,
    now: Optional[datetime] = None,
) -> Optional[str]:
    """Who gets this lead — or None, meaning it enters the pool.

    The one entry point. Pure: it reads and returns an id, writes nothing,
    commits nothing, and is safe to call speculatively. Called by
    `leads_intel.create_lead_row()` and by the sweeps.

    Order of decision, and why:

    1. **A telecaller creating their own lead keeps it.** Unchanged from
       `LEAD_ASSIGNMENT_SPEC.md` P0-1 and deliberately ahead of the rules — a
       telecaller who just typed a number in front of the customer must not
       have it routed to a colleague by a rule they cannot see.
    2. **First matching enabled rule wins**, in `position` order.
    3. **No match falls through to today's least-loaded round-robin**, by
       calling the shipped helper rather than re-deriving it.

    `actor` may be None (the re-churn sweep has no human actor).
    `exclude` is the re-churn's "not this person again"; `now` is injectable so
    a working-hours test does not have to wait until Tuesday.
    """
    now = now or datetime.now(timezone.utc)
    excluded: Set[str] = {e for e in (exclude or ()) if e}

    if getattr(actor, "role", None) == "telecaller" and actor.id not in excluded:
        return actor.id

    for rule in assignment_rules(db, org_id):
        if (rule.action or {}).get("type") != "assign":
            continue  # a non-assign automation on lead_created decides nothing here
        if not rule_matches(rule, source=source, language=language, service=service, deal_value=deal_value):
            continue
        return _apply_assign_action(db, org_id, rule, now=now, exclude=excluded)

    if not excluded:
        # The exact pre-existing behaviour, by calling the exact pre-existing
        # code. Do not inline this.
        return pick_telecaller_for_assignment(db, org_id)
    return _least_loaded_among(db, org_id, eligible_telecaller_ids(db, org_id, exclude=excluded))


def matching_rule_id(
    db: Session,
    org_id: str,
    *,
    source: Optional[str] = None,
    language: Optional[str] = None,
    service: Optional[str] = None,
    deal_value: Optional[int] = None,
) -> Optional[str]:
    """Which rule `pick_assignee` would use, for the audit row's `rule_id`.
    Separate so `pick_assignee` can stay a plain id-returning function."""
    for rule in assignment_rules(db, org_id):
        if (rule.action or {}).get("type") != "assign":
            continue
        if rule_matches(rule, source=source, language=language, service=service, deal_value=deal_value):
            return rule.id
    return None


# ---------------------------------------------------------------------------
# Writing an assignment
# ---------------------------------------------------------------------------

def record_assignment(
    db: Session,
    lead: Lead,
    to_user_id: Optional[str],
    *,
    reason: str,
    rule_id: Optional[str] = None,
    note: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Optional[LeadAssignmentChange]:
    """Move ownership and leave a trail. Adds, never commits — the caller owns
    the transaction, so an assignment and the event that caused it are atomic.

    THE ONE PLACE `assigned_at` IS STAMPED. Every SLA answer in the product
    ("how long has this sat unworked?", "should this be re-churned?", "is this
    a speed-to-lead breach?") is measured from this column, so an assignment
    written anywhere else is a lead the sweeps either ignore forever or
    re-churn immediately. Returns None when nothing changed, so a no-op sweep
    does not write a misleading audit row.

    Unassignment (`to_user_id=None`) clears `assigned_at` too: the column means
    "when the CURRENT owner got it", and a pooled lead has no owner. When it
    entered the pool is answered by this row's `created_at`.
    """
    previous = lead.assigned_to
    if previous == to_user_id:
        return None
    now = now or datetime.now(timezone.utc)
    lead.assigned_to = to_user_id
    lead.assigned_at = now if to_user_id else None
    change = LeadAssignmentChange(
        id=str(uuid.uuid4()),
        org_id=lead.org_id,
        lead_id=lead.id,
        from_user_id=previous,
        to_user_id=to_user_id,
        reason=reason,
        rule_id=rule_id,
        note=note,
    )
    db.add(change)
    # Sessions don't autoflush, and `pick_assignee` counts each person's load
    # in the database: without this a sweep hands its whole batch to one person.
    db.flush()
    return change


def log_rule_decision(db: Session, lead: Lead, rule_id: str) -> None:
    """Audit row for a rule applied while CREATING a lead. `to_user_id` is None
    when the rule matched but nobody was eligible: that row is how the pool
    sweep knows this lead is waiting on a rule and must be retried."""
    db.add(LeadAssignmentChange(
        id=str(uuid.uuid4()), org_id=lead.org_id, lead_id=lead.id,
        from_user_id=None, to_user_id=lead.assigned_to, reason="rule", rule_id=rule_id,
    ))


def rechurn_count(db: Session, lead_id: str) -> int:
    """How many times this lead has already been taken off someone for not
    being called. The cap that stops a lead circling the floor forever."""
    return (
        db.query(func.count(LeadAssignmentChange.id))
        .filter(LeadAssignmentChange.lead_id == lead_id, LeadAssignmentChange.reason == "rechurn")
        .scalar()
        or 0
    )


# ---------------------------------------------------------------------------
# Validation (save time)
# ---------------------------------------------------------------------------

def _validated_match(raw: Any, trigger: str) -> Optional[Dict[str, Any]]:
    if raw in (None, {}):
        return None
    if not isinstance(raw, dict):
        raise RuleValidationError("match must be an object")
    allowed = {"source", "language", "service", "value_min", "value_max"}
    event_field, vocabulary = EVENT_CONDITIONS.get(trigger, (None, ()))
    if event_field:
        allowed.add(event_field)
    unknown = set(raw) - allowed
    if unknown:
        raise RuleValidationError(f"unknown match field(s): {', '.join(sorted(unknown))}")
    out: Dict[str, Any] = {}
    for field in ("source", "language", "service"):
        value = raw.get(field)
        if value in (None, "", []):
            continue
        if isinstance(value, (list, tuple)):
            items = [str(v).strip() for v in value if str(v).strip()]
            if items:
                out[field] = items
        else:
            out[field] = str(value).strip()
    if event_field and raw.get(event_field) not in (None, "", []):
        value = raw[event_field]
        items = list(value) if isinstance(value, (list, tuple)) else [value]
        if any(item not in vocabulary for item in items):
            raise RuleValidationError(f"{event_field} must be one of: {', '.join(vocabulary)}")
        out[event_field] = items if isinstance(value, (list, tuple)) else value
    for field in ("value_min", "value_max"):
        value = raw.get(field)
        if value in (None, ""):
            continue
        try:
            out[field] = int(value)
        except (TypeError, ValueError):
            raise RuleValidationError(f"{field} must be a whole number")
        if out[field] < 0:
            raise RuleValidationError(f"{field} cannot be negative")
    if "value_min" in out and "value_max" in out and out["value_max"] < out["value_min"]:
        raise RuleValidationError("value_max must be at least value_min")
    return out or None


def _org_telecaller_ids(db: Session, org_id: str) -> Set[str]:
    return {
        row.id
        for row in db.query(User.id).filter(
            User.org_id == org_id, User.role == "telecaller"
        )
    }


def _validated_automation(db: Session, org_id: str, kind: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    action: Dict[str, Any] = {"type": kind}
    if raw.get("preset"):
        action["preset"] = str(raw["preset"])[:60]
    if kind == "notify":
        action["to"] = raw.get("to") or "founders"
        if action["to"] not in NOTIFY_TARGETS:
            raise RuleValidationError(f"action.to must be one of: {', '.join(NOTIFY_TARGETS)}")
    elif kind == "prepare_whatsapp":
        action["template_id"] = raw.get("template_id")
        if not action["template_id"]:
            raise RuleValidationError("Choose which WhatsApp message to prepare")
        if not db.query(WhatsappTemplate.id).filter(
            WhatsappTemplate.id == action["template_id"], WhatsappTemplate.org_id == org_id,
            WhatsappTemplate.archived_at.is_(None),
        ).first():
            raise RuleValidationError("That WhatsApp message no longer exists. Choose another one")
    else:
        try:
            action["in_hours"] = int(raw.get("in_hours"))
        except (TypeError, ValueError):
            raise RuleValidationError("Say how many hours later to follow up")
        if not 1 <= action["in_hours"] <= MAX_FOLLOW_UP_HOURS:
            raise RuleValidationError(f"Follow up between 1 and {MAX_FOLLOW_UP_HOURS} hours later")
        note = str(raw.get("note") or "").strip()
        if note:
            action["note"] = note[:200]
    return action


def _validated_action(db: Session, org_id: str, raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        raise RuleValidationError("action is required")
    kind = raw.get("type")
    if kind not in ACTION_TYPES:
        raise RuleValidationError(f"action.type must be one of: {', '.join(ACTION_TYPES)}")
    if kind in RUNNABLE_ACTIONS:
        return _validated_automation(db, org_id, kind, raw)
    if kind != "assign":
        return dict(raw)  # stored, never run (see RUNNABLE_ACTIONS)

    mode = raw.get("mode") or "round_robin"
    if mode not in ASSIGN_MODES:
        raise RuleValidationError(f"action.mode must be one of: {', '.join(ASSIGN_MODES)}")
    known = _org_telecaller_ids(db, org_id)
    action: Dict[str, Any] = {"type": "assign", "mode": mode}

    if mode == "specific":
        user_id = raw.get("user_id")
        if not user_id:
            raise RuleValidationError("a specific-telecaller rule needs action.user_id")
        if user_id not in known:
            raise RuleValidationError("action.user_id is not a telecaller in this organisation")
        action["user_id"] = user_id
        return action

    if mode == "round_robin":
        subset = raw.get("user_ids") or []
        if not isinstance(subset, list):
            raise RuleValidationError("action.user_ids must be a list")
        for user_id in subset:
            if user_id not in known:
                raise RuleValidationError("action.user_ids contains someone who is not a telecaller here")
        if subset:
            action["user_ids"] = list(dict.fromkeys(subset))
        return action

    split = raw.get("split")
    if not isinstance(split, list) or not split:
        raise RuleValidationError("a percentage rule needs action.split")
    total = 0.0
    cleaned = []
    seen: Set[str] = set()
    for entry in split:
        if not isinstance(entry, dict) or not entry.get("user_id"):
            raise RuleValidationError("each split entry needs a user_id and a percent")
        user_id = entry["user_id"]
        if user_id not in known:
            raise RuleValidationError("action.split names someone who is not a telecaller here")
        if user_id in seen:
            raise RuleValidationError("action.split names the same telecaller twice")
        seen.add(user_id)
        try:
            percent = float(entry.get("percent"))
        except (TypeError, ValueError):
            raise RuleValidationError("each split percent must be a number")
        if percent <= 0:
            raise RuleValidationError("each split percent must be greater than zero")
        total += percent
        cleaned.append({"user_id": user_id, "percent": percent})
    if abs(total - 100.0) > 0.01:
        # Refused rather than normalised: a split that reads 60/30 on screen
        # but behaves as 67/33 is a support ticket nobody can diagnose.
        raise RuleValidationError(f"split percentages must add up to 100 (got {total:g})")
    action["split"] = cleaned
    return action


def _validated_guards(raw: Any) -> Optional[Dict[str, Any]]:
    if raw in (None, {}):
        return None
    if not isinstance(raw, dict):
        raise RuleValidationError("guards must be an object")
    out: Dict[str, Any] = {}
    if raw.get("require_checked_in"):
        out["require_checked_in"] = True
    tz_name = raw.get("timezone")
    if tz_name:
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(str(tz_name))
        except Exception:
            raise RuleValidationError(f"unknown timezone {tz_name!r}")
        out["timezone"] = str(tz_name)
    window = raw.get("working_hours")
    if isinstance(window, dict) and window:
        start = _parse_clock(window.get("start"), time(0, 0))
        end = _parse_clock(window.get("end"), time(23, 59))
        hours: Dict[str, Any] = {"start": start.strftime("%H:%M"), "end": end.strftime("%H:%M")}
        days = window.get("days")
        if isinstance(days, (list, tuple)) and days:
            try:
                parsed = sorted({int(d) for d in days})
            except (TypeError, ValueError):
                raise RuleValidationError("working_hours.days must be weekday numbers (0=Mon..6=Sun)")
            if any(d not in ALL_WEEKDAYS for d in parsed):
                raise RuleValidationError("working_hours.days must be between 0 (Mon) and 6 (Sun)")
            hours["days"] = parsed
        out["working_hours"] = hours
    return out or None


def validate_rule(
    db: Session,
    org_id: str,
    *,
    trigger: str,
    match: Any,
    action: Any,
    guards: Any,
) -> Dict[str, Any]:
    """Normalise and check one rule, or raise `RuleValidationError`.

    Loop protection is the part worth spelling out: a rule whose ACTION raises
    the very trigger it fires on runs forever the first time it matches, and
    there is no runtime guard that makes that safe — a depth counter would
    only decide how many wasted writes happen before it stops. Refusing it at
    save time is the only place the founder can be told what is wrong while
    they can still fix it.
    """
    if trigger not in TRIGGERS:
        raise RuleValidationError(f"trigger must be one of: {', '.join(TRIGGERS)}")
    clean_action = _validated_action(db, org_id, action)
    emitted = ACTION_EMITS.get(clean_action["type"])
    if emitted is not None and emitted == trigger:
        raise RuleValidationError(
            f"a '{trigger}' rule cannot act by '{clean_action['type']}' — it would trigger itself"
        )
    return {
        "trigger": trigger,
        "match": _validated_match(match, trigger),
        "action": clean_action,
        "guards": _validated_guards(guards),
    }
