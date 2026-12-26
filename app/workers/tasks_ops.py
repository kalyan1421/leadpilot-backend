"""Operational (non-pipeline) tasks: the weekly drift report.

Separate from app.workers.tasks on purpose — that module is the recording
pipeline (STT -> analysis -> memory -> brief) and is imported by the router
to enqueue. Nothing here is enqueued by a request; it runs from the beat
schedule in app.workers.beat, on the `default` queue (it is one cheap SQL
pass per org, no provider calls).

`celery_app.conf.imports` lists only app.workers.tasks, so a worker started
with `-A app.workers.celery_app` will NOT know this task. Start workers and
beat with `-A app.workers.beat` (which imports this module), or add
"app.workers.tasks_ops" to that tuple — see app/workers/beat.py.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.db.tenancy import no_tenant, tenant
from app.services import ai_metrics
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

DRIFT_NOTIFICATION_TYPE = "ai_drift"


def run_drift_report(db, now: Optional[datetime] = None, notify: bool = True) -> Dict[str, Any]:
    """Compute drift for every org; write one `ai_drift` notification per org
    that drifted. Plain function so scripts and tests can call it with their
    own session; the Celery task below is a thin wrapper.

    Per-org isolation is `tenant(org_id)` around the computation (the ORM
    hook then scopes every select) on top of the explicit org filter inside
    ai_metrics. The org list itself is read with no tenant — Organization
    carries no org_id column, so it is never filtered either way.
    """
    from app.utils.notifications import add_notification

    now = now or ai_metrics.utcnow()
    with no_tenant():
        org_ids = list(ai_metrics.iter_org_ids(db))

    reports: Dict[str, Dict[str, Any]] = {}
    drifted: List[str] = []
    for org_id in org_ids:
        with tenant(org_id):
            report = ai_metrics.drift(db, org_id, now)
            message = ai_metrics.drift_message(report)
            report["message"] = message
            reports[org_id] = report
            if not report["drifted"]:
                continue
            drifted.append(org_id)
            logger.warning(f"ai drift org={org_id}: {message}")
            if notify:
                add_notification(
                    db,
                    org_id=org_id,
                    notification_type=DRIFT_NOTIFICATION_TYPE,
                    title="AI scoring drift detected this week",
                    message=message,
                    severity="warning",
                    entity_type="organization",
                    entity_id=org_id,
                    actor_name="LeadPilot",
                )
                db.commit()

    summary = {"computed_at": now.isoformat(), "orgs": len(org_ids), "drifted": drifted, "reports": reports}
    logger.info(f"weekly drift report: {len(org_ids)} org(s), {len(drifted)} drifted")
    return summary


@celery_app.task(
    bind=True,
    name="leadpilot.weekly_drift_report",
    max_retries=2,
    # Infrastructure failures only (DB unreachable at 03:00): the computation
    # has no domain failure mode and writes nothing until it has an answer.
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
)
def weekly_drift_report(self) -> Dict[str, Any]:
    """Monday-morning drift check for every org (scheduled in app.workers.beat).
    Also runnable by hand: `python scripts/drift_report.py --all`."""
    import app.database as app_database  # resolved at call time: tests swap SessionLocal

    db = app_database.SessionLocal()
    try:
        return run_drift_report(db)
    finally:
        db.close()


# ===========================================================================
# R4 — lead pool and re-churn  ·  R5 — escalations
# ===========================================================================
#
# Two beat sweeps that read the same question from opposite ends: "has this
# lead been called yet?"
#
#   * The RE-CHURN sweep acts on it — an assigned lead that nobody called
#     inside the org's `first_call_sla_minutes` is taken off its owner and
#     given to someone else. It CHANGES OWNERSHIP, which is why it is the one
#     thing here behind a per-org flag (`rechurn_enabled`, default 0).
#   * The ESCALATION sweep reports on it — the founder is told, once, and told
#     again only if it happens again.
#
# WHY A SWEEP AND NOT AN EVENT. Nothing happens when a lead is NOT called, so
# there is no event to hang this off. A scheduled question is the only shape
# the problem has. Consequences worth knowing: everything here is
# eventually-consistent to one sweep interval, and every sweep must be
# idempotent, because "run again" is the only recovery this design has.
#
# THE POOL IS SYSTEM-OWNED. An unassigned lead is re-assigned by this sweep;
# it is never left sitting for a telecaller to claim. That is a confirmed
# client decision (LEAD_ASSIGNMENT_SPEC.md Non-Goals, re-confirmed 2026-09-23)
# and the reason `pool_retry` exists as a reason code at all — see
# docs/PRD_P0_PARITY.md §4.

from datetime import timedelta                                      # noqa: E402
from typing import Iterable, Set, Tuple                             # noqa: E402

from sqlalchemy import and_, func, not_, or_                                    # noqa: E402

from app.models import LeadAssignmentChange, CallLog, Lead, Notification, OrgDndEntry, User            # noqa: E402
from app.models import AudioCall                                    # noqa: E402
from app.services.automation import (                               # noqa: E402
    matching_rule_id,
    pick_assignee,
    record_assignment,
    rechurn_count,
    eligible_telecaller_ids,
)
from app.services import automation_run                             # noqa: E402
from app.services.dashboard_common import TERMINAL_STAGES, alert_config, aware  # noqa: E402
from app.services.dnd import is_dnd, normalised                                 # noqa: E402
from app.utils.memory_bubble import normalize_phone                 # noqa: E402
from app.utils.notifications import add_notification                # noqa: E402
from app.workers.locks import get_lock                              # noqa: E402

RECHURN_NOTIFICATION_TYPE = "lead_rechurned"
RECHURN_CAPPED_TYPE = "rechurn_capped"
SPEED_TO_LEAD_TYPE = "speed_to_lead"
MISSED_CALL_TYPE = "missed_call"

# Everything that counts against the per-org hourly escalation ceiling. The
# re-churn cap escalation is in here too: it is a push to the same founder's
# phone, and a ceiling that only counted two of the three kinds would not be a
# ceiling.
ESCALATION_TYPES = (SPEED_TO_LEAD_TYPE, MISSED_CALL_TYPE, RECHURN_CAPPED_TYPE)

# Per-sweep work caps. A sweep that tried to fix an entire backlog in one pass
# would hold its lock for minutes and time out; capping it means the backlog
# drains over several sweeps instead, which is fine — nothing here is urgent
# to the second — and keeps one bad org from starving the others.
RECHURN_BATCH = 200
POOL_BATCH = 200
ESCALATION_BATCH = 200

# Lock TTL. Only a dead-holder safety net (a worker killed mid-sweep never
# releases), so it must comfortably exceed a normal sweep and stay well under
# the interval between sweeps.
SWEEP_LOCK_TTL_SECONDS = 600

# Speed-to-lead is a question about the first minutes of a lead's life, not
# about the backlog. Without this bound, enabling the escalation would
# immediately breach every uncalled lead an org has ever had — thousands of
# "you never called this" pushes about leads from last quarter, which is the
# zombie report's job, not this one.
SPEED_TO_LEAD_LOOKBACK_HOURS = 48
MISSED_CALL_LOOKBACK_HOURS = 24
# How far back the call index reads when checking whether an OPEN escalation
# has since been resolved. Bounded so one forgotten notification cannot make
# every sweep scan the whole call history.
CALL_INDEX_MAX_DAYS = 30


def _utcnow() -> datetime:
    from datetime import timezone as _tz

    return datetime.now(_tz.utc)


def _lead_key(lead: Lead) -> str:
    """The lead's phone in the same normalised form call-log sync uses. A raw
    string compare fails here: the device logs "+91 98765 43210" while the
    lead row holds "9876543210", and the two are the same person."""
    return normalize_phone(lead.phone) or (lead.contact_key or "")


class _CallIndex:
    """"Who called what, and when" for one org over one bounded window.

    Built once per org per sweep instead of a query per lead — the sweep looks
    at up to a few hundred leads, and a per-lead existence check is a few
    hundred round trips for an answer two dictionaries already hold.

    Indexed by BOTH `lead_id` and normalised phone, because a call reaches a
    lead by either route: `call_logs.lead_id` is set at sync time when the
    number matched a lead then, and the phone key catches the rest — including
    the case the acceptance criteria call out by name, a call placed OUTSIDE
    the app. Those arrive in `call_logs` from the device's own dialer history
    with no app involvement at all, so a lead the telecaller rang from their
    normal phone app must not be treated as uncalled.
    """

    def __init__(self) -> None:
        self.by_tc_lead: Dict[Tuple[str, str], datetime] = {}
        self.by_tc_phone: Dict[Tuple[str, str], datetime] = {}
        self.by_lead: Dict[str, datetime] = {}
        self.by_phone: Dict[str, datetime] = {}
        self.outbound_by_phone: Dict[str, datetime] = {}

    @staticmethod
    def _keep(store: Dict[Any, datetime], key: Any, when: Optional[datetime]) -> None:
        when = aware(when)
        if key is None or when is None:
            return
        if store.get(key) is None or when > store[key]:
            store[key] = when

    def add(self, *, telecaller_id, lead_id, phone_key, when, outbound) -> None:
        if lead_id:
            self._keep(self.by_lead, lead_id, when)
            if telecaller_id:
                self._keep(self.by_tc_lead, (telecaller_id, lead_id), when)
        if phone_key:
            self._keep(self.by_phone, phone_key, when)
            if telecaller_id:
                self._keep(self.by_tc_phone, (telecaller_id, phone_key), when)
            if outbound:
                self._keep(self.outbound_by_phone, phone_key, when)

    def called_since(
        self,
        *,
        lead_id: Optional[str],
        phone_key: Optional[str],
        since: Optional[datetime],
        telecaller_id: Optional[str] = None,
    ) -> bool:
        """`telecaller_id=None` asks "did ANYONE call?"; naming one asks "did
        THIS person call?" — which is what the re-churn rule is about: a
        colleague dialling the number does not discharge the owner's SLA."""
        since = aware(since)
        stores = (
            [self.by_tc_lead.get((telecaller_id, lead_id)), self.by_tc_phone.get((telecaller_id, phone_key))]
            if telecaller_id
            else [self.by_lead.get(lead_id), self.by_phone.get(phone_key)]
        )
        for latest in stores:
            if latest is not None and (since is None or latest >= since):
                return True
        return False

    def returned_since(self, phone_key: Optional[str], since: Optional[datetime]) -> bool:
        """Has anyone dialled this number OUT since `since` — i.e. was the
        missed call returned."""
        latest = self.outbound_by_phone.get(phone_key)
        since = aware(since)
        return latest is not None and (since is None or latest >= since)


def _build_call_index(db, org_id: str, floor: datetime) -> _CallIndex:
    index = _CallIndex()
    for row in db.query(
        CallLog.telecaller_id, CallLog.lead_id, CallLog.phone, CallLog.called_at, CallLog.direction
    ).filter(CallLog.org_id == org_id, CallLog.called_at >= floor):
        index.add(
            telecaller_id=row.telecaller_id,
            lead_id=row.lead_id,
            phone_key=normalize_phone(row.phone),
            when=row.called_at,
            outbound=(row.direction == "outbound"),
        )
    # AudioCall as well: a recording uploaded through the app is proof the
    # call happened even when the device's call-log sync has not run yet (it
    # is batched, and an offline phone can be hours behind). Missing this
    # would re-churn a lead the telecaller demonstrably just worked.
    for row in db.query(AudioCall.telecaller_id, AudioCall.lead_id, AudioCall.timestamp).filter(
        AudioCall.org_id == org_id, AudioCall.timestamp >= floor, AudioCall.lead_id.isnot(None)
    ):
        index.add(
            telecaller_id=row.telecaller_id,
            lead_id=row.lead_id,
            phone_key=None,
            when=row.timestamp,
            outbound=True,
        )
    return index


def _dismissed_at(db, org_id: str, notification_type: str) -> Dict[str, datetime]:
    """{entity_id: when the latest escalation a PERSON closed was raised}. The
    same breach must not come back five minutes after a founder dismissed it;
    a new breach (the lead was reassigned since) still may."""
    out: Dict[str, datetime] = {}
    for entity_id, raised in db.query(Notification.entity_id, Notification.created_at).filter(
        Notification.org_id == org_id, Notification.type == notification_type,
        Notification.resolved_by.isnot(None), Notification.entity_id.isnot(None),
    ):
        raised = aware(raised)
        if entity_id not in out or raised > out[entity_id]:
            out[entity_id] = raised
    return out


def _open_escalation_ids(db, org_id: str, notification_type: str) -> Set[str]:
    """Entity ids that already have an UNRESOLVED escalation of this type.

    This is the whole of suppression, and it is a hard requirement rather than
    a nicety: without it every sweep re-raises every standing breach, so one
    uncalled lead becomes a push every five minutes until someone calls it.
    `resolved_at` is the closed flag. It used to be `read_at`, which meant
    "mark all read" closed every breach and the next sweep raised them again.
    """
    return {
        row.entity_id
        for row in db.query(Notification.entity_id).filter(
            Notification.org_id == org_id,
            Notification.type == notification_type,
            Notification.resolved_at.is_(None),
            Notification.entity_id.isnot(None),
        )
    }


def _escalations_last_hour(db, org_id: str, now: datetime) -> int:
    return (
        db.query(func.count(Notification.id))
        .filter(
            Notification.org_id == org_id,
            Notification.type.in_(ESCALATION_TYPES),
            Notification.created_at >= now - timedelta(hours=1),
        )
        .scalar()
        or 0
    )


def _founder_ids(db, org_id: str) -> List[str]:
    return [
        row.id
        for row in db.query(User.id).filter(
            User.org_id == org_id,
            User.role.in_(("founder", "admin")),
            User.is_active == True,  # noqa: E712
        )
    ]


def _push(db, user_id: Optional[str], title: str, body: str, data: Optional[Dict[str, Any]] = None) -> None:
    """Fail-soft by contract (see app/utils/push_notifications.py): a sweep
    must finish its bookkeeping whether or not FCM is reachable, or a push
    outage becomes a routing outage."""
    if not user_id:
        return
    try:
        from app.utils.push_notifications import send_push_to_user

        send_push_to_user(db, user_id, title, body, data or {})
    except Exception:  # pragma: no cover — send_push_to_user swallows its own
        logger.exception("push failed for user %s", user_id)


def _push_founders(db, org_id: str, title: str, body: str, data: Optional[Dict[str, Any]] = None) -> None:
    for user_id in _founder_ids(db, org_id):
        _push(db, user_id, title, body, data)


def _non_terminal(query):
    """Closed Won / Closed Lost / Junk are done being worked. Re-churning or
    escalating one would chase a decision that has already been made."""
    return query.filter(or_(Lead.pipeline_stage.is_(None), ~Lead.pipeline_stage.in_(TERMINAL_STAGES)))


# ---------------------------------------------------------------------------
# R4 — re-churn
# ---------------------------------------------------------------------------

def _assign_pooled(db, org_id: str, pooled: List[Lead], *, now: datetime, notify: bool) -> int:
    """Give each unowned lead to whoever is eligible now. Does not commit."""
    assigned = 0
    for lead in pooled:
        candidate = pick_assignee(db, org_id, None, source=lead.source, deal_value=lead.deal_value, now=now)
        if candidate is None:
            continue  # still nobody eligible — retried next sweep, never dropped
        change = record_assignment(
            db, lead, candidate, reason="pool_retry", now=now,
            rule_id=matching_rule_id(db, org_id, source=lead.source, deal_value=lead.deal_value),
        )
        if change is None:
            continue
        assigned += 1
        if notify:
            _push(db, candidate, "New lead assigned to you",
                  f"{lead.name or 'A lead'} needs a first call.",
                  {"type": "lead_assigned", "lead_id": lead.id})
    return assigned


def _retry_rule_pool(db, org_id: str, *, now: datetime, notify: bool) -> int:
    """For orgs with re-churn OFF: retry only leads an assignment rule parked
    (outside working hours, or nobody checked in). Leads that were unassigned
    for any other reason are left alone, because nobody asked for them to be
    handed out. That includes a lead that was parked once, then owned, then
    unassigned by hand: any later change takes it out of the waiting list."""
    changes = db.query(LeadAssignmentChange.lead_id).filter(LeadAssignmentChange.org_id == org_id)
    waiting = and_(LeadAssignmentChange.reason == "rule", LeadAssignmentChange.to_user_id.is_(None))
    parked = changes.filter(waiting)
    handled = changes.filter(not_(waiting))
    pooled = (
        _non_terminal(db.query(Lead).filter(
            Lead.org_id == org_id, Lead.assigned_to.is_(None), Lead.dnd.is_(False),
            Lead.id.in_(parked), ~Lead.id.in_(handled)))
        .order_by(Lead.created_at.asc()).limit(POOL_BATCH).all()
    )
    assigned = _assign_pooled(db, org_id, pooled, now=now, notify=notify) if pooled else 0
    db.commit()
    return assigned


def _rechurn_org(db, org_id: str, cfg: Dict[str, int], *, now: datetime, notify: bool) -> Dict[str, Any]:
    sla_minutes = cfg["first_call_sla_minutes"]
    max_cycles = cfg["rechurn_max_cycles"]
    cutoff = now - timedelta(minutes=sla_minutes)

    stale: List[Lead] = (
        _non_terminal(
            db.query(Lead).filter(
                Lead.org_id == org_id,
                Lead.assigned_to.isnot(None),
                Lead.assigned_at.isnot(None),
                Lead.assigned_at < cutoff,
                # Nobody may call them, so a new owner could not either.
                Lead.dnd.is_(False),
            )
        )
        .order_by(Lead.assigned_at.asc())
        .limit(RECHURN_BATCH)
        .all()
    )
    pooled: List[Lead] = (
        _non_terminal(
            db.query(Lead).filter(Lead.org_id == org_id, Lead.assigned_to.is_(None), Lead.dnd.is_(False))
        )
        .order_by(Lead.created_at.asc())
        .limit(POOL_BATCH)
        .all()
    )

    result = {"examined": len(stale), "rechurned": 0, "pooled": 0, "reassigned_from_pool": 0,
              "capped": 0, "called_in_time": 0, "kept": 0}
    if not stale and not pooled:
        return result

    floor = min([aware(l.assigned_at) for l in stale] or [now])
    floor = max(floor, now - timedelta(days=CALL_INDEX_MAX_DAYS))
    index = _build_call_index(db, org_id, floor)
    capped_already = _open_escalation_ids(db, org_id, RECHURN_CAPPED_TYPE)
    capped_dismissed = _dismissed_at(db, org_id, RECHURN_CAPPED_TYPE)

    for lead in stale:
        owner = lead.assigned_to
        if index.called_since(
            lead_id=lead.id, phone_key=_lead_key(lead), since=aware(lead.assigned_at), telecaller_id=owner
        ):
            result["called_in_time"] += 1
            continue

        if rechurn_count(db, lead.id) >= max_cycles:
            # Capped, not looped. A lead nobody calls would otherwise tour the
            # floor forever, one push per lap; past K laps it stops being a
            # routing problem and becomes the founder's decision.
            result["capped"] += 1
            if lead.id in capped_already or (
                lead.id in capped_dismissed and capped_dismissed[lead.id] >= aware(lead.assigned_at)
            ):
                continue
            if notify:
                add_notification(
                    db, org_id=org_id, notification_type=RECHURN_CAPPED_TYPE,
                    title="Lead still uncalled after reassignment",
                    message=(
                        f"{lead.name or 'A lead'} has been reassigned {max_cycles} time(s) and still "
                        f"has no call. It needs a decision rather than another reassignment."
                    ),
                    severity="critical", entity_type="lead", entity_id=lead.id, actor_name="LeadPilot",
                )
                _push_founders(
                    db, org_id, "Lead still uncalled",
                    f"{lead.name or 'A lead'} has been reassigned {max_cycles} time(s) and is still uncalled.",
                    {"type": RECHURN_CAPPED_TYPE, "lead_id": lead.id},
                )
            capped_already.add(lead.id)
            continue

        candidate = pick_assignee(
            db, org_id, None,
            source=lead.source, deal_value=lead.deal_value, exclude={owner}, now=now,
        )
        if candidate is None:
            # Nobody else can take it. Two different situations, two answers:
            if owner in eligible_telecaller_ids(db, org_id):
                # The owner is the ONLY eligible telecaller — the acceptance
                # criteria say to leave the lead with them rather than strand
                # it. `assigned_at` is deliberately NOT refreshed: resetting
                # the clock here would mean this lead could never escalate.
                result["kept"] += 1
                continue
            # The owner is gone (deactivated mid-day) and there is no
            # replacement — pool it, so it is picked up the moment anyone
            # becomes eligible instead of being stranded on a dead account.
            change = record_assignment(db, lead, None, reason="rechurn", now=now,
                                       note="owner no longer eligible; no replacement available")
            if change is not None:
                result["pooled"] += 1
            continue

        change = record_assignment(
            db, lead, candidate, reason="rechurn", now=now,
            rule_id=matching_rule_id(db, org_id, source=lead.source, deal_value=lead.deal_value),
            note=f"no call within {sla_minutes} minutes",
        )
        if change is None:
            continue
        result["rechurned"] += 1
        if notify:
            add_notification(
                db, org_id=org_id, notification_type=RECHURN_NOTIFICATION_TYPE,
                title="Lead reassigned — not called in time",
                message=(
                    f"{lead.name or 'A lead'} went uncalled for {sla_minutes} minutes and was "
                    f"reassigned automatically."
                ),
                severity="warning", entity_type="lead", entity_id=lead.id, actor_name="LeadPilot",
            )
            _push(db, owner, "Lead reassigned",
                  f"{lead.name or 'A lead'} was reassigned — it wasn't called within {sla_minutes} minutes.",
                  {"type": RECHURN_NOTIFICATION_TYPE, "lead_id": lead.id})
            _push(db, candidate, "New lead assigned to you",
                  f"{lead.name or 'A lead'} needs a first call.",
                  {"type": "lead_assigned", "lead_id": lead.id})

    result["reassigned_from_pool"] = _assign_pooled(db, org_id, pooled, now=now, notify=notify)

    db.commit()
    return result


def run_rechurn_sweep(
    db,
    now: Optional[datetime] = None,
    notify: bool = True,
    org_ids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Take stale leads off their owners, and re-assign whatever is pooled.

    GATED PER ORG on `alert_config.rechurn_enabled` (default 0 = off). This is
    the one sweep that changes ownership, and it reads `leads.assigned_at` —
    a column backfilled by migration kk0d1e2f3g4h. Pointing it at an org whose
    backfill has not run treats that org's entire book as SLA-breached and
    re-churns all of it. The backfill ships inside the migration, so the flag
    is belt and braces; it stays because the failure it prevents is not one
    that can be undone.

    Idempotent: re-running changes nothing for a lead already re-churned this
    cycle, because the re-churn stamps a fresh `assigned_at` that is no longer
    past the cutoff. Concurrency-safe: one Redis lock per org (falling back to
    an in-process lock without Redis), so a second beat or a hand-run script
    cannot double-assign the same lead.
    """
    now = now or _utcnow()
    with no_tenant():
        ids = list(org_ids) if org_ids is not None else list(ai_metrics.iter_org_ids(db))

    summary: Dict[str, Any] = {
        "swept_at": now.isoformat(), "orgs": len(ids),
        "gated": [], "disabled": [], "locked": [], "results": {}, "pool_assigned": 0,
    }
    for org_id in ids:
        cfg = alert_config(db, org_id)
        rechurn_on = bool(cfg["rechurn_enabled"])
        if not rechurn_on:
            summary["gated"].append(org_id)
        elif cfg["first_call_sla_minutes"] <= 0:
            summary["disabled"].append(org_id)
            continue
        key = f"rechurn:{org_id}"
        lock = get_lock()
        if not lock.acquire(key, SWEEP_LOCK_TTL_SECONDS):
            summary["locked"].append(org_id)
            continue
        try:
            with tenant(org_id):
                if not rechurn_on:
                    summary["pool_assigned"] += _retry_rule_pool(db, org_id, now=now, notify=notify)
                    continue
                summary["results"][org_id] = _rechurn_org(db, org_id, cfg, now=now, notify=notify)
        except Exception:
            logger.exception("re-churn sweep failed for org %s", org_id)
            db.rollback()
        finally:
            lock.release(key)

    churned = sum(r["rechurned"] for r in summary["results"].values())
    logger.info("re-churn sweep: %d org(s) enabled, %d lead(s) reassigned", len(summary["results"]), churned)
    return summary


# ---------------------------------------------------------------------------
# R5 — escalations
# ---------------------------------------------------------------------------

def _close(row: Notification, now: datetime) -> None:
    row.resolved_at = now
    row.read_at = row.read_at or now


def _resolve_escalations(db, org_id: str, index: _CallIndex, now: datetime) -> int:
    """Close the escalations whose breach has since been fixed.

    Closing stamps `resolved_at`, and marks it read. Closing matters beyond tidiness: suppression
    keys off open escalations, so a breach that is never closed can never
    raise again the next time the same lead goes cold.
    """
    closed = 0
    open_rows = (
        db.query(Notification)
        .filter(
            Notification.org_id == org_id,
            Notification.type.in_((SPEED_TO_LEAD_TYPE, MISSED_CALL_TYPE)),
            Notification.resolved_at.is_(None),
            Notification.entity_id.isnot(None),
        )
        .all()
    )
    # Loaded together: this runs every five minutes, and one query per open
    # row adds up against a remote database.
    lead_ids = {r.entity_id for r in open_rows if r.type == SPEED_TO_LEAD_TYPE}
    call_ids = {r.entity_id for r in open_rows if r.type == MISSED_CALL_TYPE}
    leads = {x.id: x for x in db.query(Lead).filter(Lead.org_id == org_id, Lead.id.in_(lead_ids))} if lead_ids else {}
    calls = {x.id: x for x in db.query(CallLog).filter(CallLog.org_id == org_id, CallLog.id.in_(call_ids))} if call_ids else {}
    blocked = {p for (p,) in db.query(OrgDndEntry.phone).filter(OrgDndEntry.org_id == org_id)} if calls else set()
    for row in open_rows:
        if row.type == SPEED_TO_LEAD_TYPE:
            lead = leads.get(row.entity_id)
            if lead is None:
                # The lead was archived or deleted out from under the alert.
                # Leaving it open would suppress every future escalation for
                # an id that no longer resolves to anything.
                _close(row, now)
                closed += 1
                continue
            clock = aware(lead.assigned_at) or aware(lead.created_at)
            # A lead closed as won, lost or junk no longer needs a first call.
            finished = lead.dnd or lead.pipeline_stage in TERMINAL_STAGES
            if finished or index.called_since(lead_id=lead.id, phone_key=_lead_key(lead), since=clock):
                _close(row, now)
                closed += 1
        else:
            call = calls.get(row.entity_id)
            if call is None:
                _close(row, now)
                closed += 1
                continue
            if normalised(call.phone) in blocked or index.returned_since(
                normalize_phone(call.phone), aware(call.called_at)
            ):
                _close(row, now)
                closed += 1
    return closed


def _escalate_org(db, org_id: str, cfg: Dict[str, int], *, now: datetime, notify: bool) -> Dict[str, Any]:
    result = {"speed_to_lead": 0, "missed_call": 0, "closed": 0, "suppressed": 0, "ceiling_hit": False}

    breached: List[Lead] = []
    floor = now - timedelta(hours=max(SPEED_TO_LEAD_LOOKBACK_HOURS, MISSED_CALL_LOOKBACK_HOURS))
    oldest_open = (
        db.query(func.min(Notification.created_at))
        .filter(
            Notification.org_id == org_id,
            Notification.type.in_((SPEED_TO_LEAD_TYPE, MISSED_CALL_TYPE)),
            Notification.resolved_at.is_(None),
        )
        .scalar()
    )
    if oldest_open is not None:
        floor = min(floor, aware(oldest_open))
    floor = max(floor, now - timedelta(days=CALL_INDEX_MAX_DAYS))
    index = _build_call_index(db, org_id, floor)

    result["closed"] = _resolve_escalations(db, org_id, index, now)

    # The ceiling is counted AFTER closing, and counts what was RAISED in the
    # last hour — closing an alert does not buy budget back, because the push
    # it sent has already reached the phone.
    budget = max(0, cfg["escalation_hourly_max"] - _escalations_last_hour(db, org_id, now))

    speed_minutes = cfg["speed_to_lead_minutes"]
    if speed_minutes > 0:
        cutoff = now - timedelta(minutes=speed_minutes)
        window_floor = now - timedelta(hours=SPEED_TO_LEAD_LOOKBACK_HOURS)
        clock = func.coalesce(Lead.assigned_at, Lead.created_at)
        candidates = (
            _non_terminal(
                db.query(Lead).filter(
                    Lead.org_id == org_id,
                    # Nobody may call them, so there is nothing to chase.
                    Lead.dnd.is_(False),
                    clock < cutoff,
                    clock >= window_floor,
                )
            )
            .order_by(clock.asc())
            .limit(ESCALATION_BATCH)
            .all()
        )
        already = _open_escalation_ids(db, org_id, SPEED_TO_LEAD_TYPE)
        dismissed = _dismissed_at(db, org_id, SPEED_TO_LEAD_TYPE)
        for lead in candidates:
            started = aware(lead.assigned_at) or aware(lead.created_at)
            if index.called_since(lead_id=lead.id, phone_key=_lead_key(lead), since=started):
                continue
            if lead.id in already or (lead.id in dismissed and dismissed[lead.id] >= started):
                result["suppressed"] += 1
                continue
            if budget <= 0:
                result["ceiling_hit"] = True
                result["suppressed"] += 1
                continue
            budget -= 1
            result["speed_to_lead"] += 1
            if notify:
                add_notification(
                    db, org_id=org_id, notification_type=SPEED_TO_LEAD_TYPE,
                    title="Lead not called in time",
                    message=(
                        f"{lead.name or 'A lead'} has had no call attempt in "
                        f"{speed_minutes} minutes since it arrived."
                    ),
                    severity="warning", entity_type="lead", entity_id=lead.id, actor_name="LeadPilot",
                )
                _push_founders(
                    db, org_id, "Lead not called in time",
                    f"{lead.name or 'A lead'} is past the {speed_minutes}-minute first-call target.",
                    {"type": SPEED_TO_LEAD_TYPE, "lead_id": lead.id},
                )
            already.add(lead.id)
            breached.append(lead)

    missed_minutes = cfg["missed_call_minutes"]
    if missed_minutes > 0:
        cutoff = now - timedelta(minutes=missed_minutes)
        window_floor = now - timedelta(hours=MISSED_CALL_LOOKBACK_HOURS)
        missed = (
            db.query(CallLog)
            .filter(
                CallLog.org_id == org_id,
                CallLog.direction == "missed",
                CallLog.called_at < cutoff,
                CallLog.called_at >= window_floor,
            )
            .order_by(CallLog.called_at.asc())
            .limit(ESCALATION_BATCH)
            .all()
        )
        already = _open_escalation_ids(db, org_id, MISSED_CALL_TYPE) | set(
            _dismissed_at(db, org_id, MISSED_CALL_TYPE)
        )
        for call in missed:
            phone_key = normalize_phone(call.phone)
            if index.returned_since(phone_key, aware(call.called_at)):
                continue
            if is_dnd(db, org_id, call.phone):
                continue
            if call.id in already:
                result["suppressed"] += 1
                continue
            if budget <= 0:
                result["ceiling_hit"] = True
                result["suppressed"] += 1
                continue
            budget -= 1
            result["missed_call"] += 1
            if notify:
                add_notification(
                    db, org_id=org_id, notification_type=MISSED_CALL_TYPE,
                    title="Missed call not returned",
                    message=f"A missed call from {call.phone} has not been returned in {missed_minutes} minutes.",
                    severity="warning", entity_type="call_log", entity_id=call.id, actor_name="LeadPilot",
                )
                _push_founders(
                    db, org_id, "Missed call not returned",
                    f"{call.phone} rang {missed_minutes}+ minutes ago and nobody has called back.",
                    {"type": MISSED_CALL_TYPE, "call_log_id": call.id},
                )
            already.add(call.id)

    db.commit()
    if notify:
        for lead in breached:
            automation_run.fire(db, lead, "sla_breached", now=now)
    return result


def run_escalation_sweep(
    db,
    now: Optional[datetime] = None,
    notify: bool = True,
    org_ids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Tell the founder about breaches — once each, and no more than the org's
    hourly ceiling allows.

    SUPPRESSION IS THE FEATURE. A sweep that re-raised every standing breach
    would turn one uncalled lead into a push every five minutes, and a bulk
    import of 500 uncalled leads into 500 pushes. Two independent mechanisms
    stop that, because either alone leaves a hole: per-entity suppression (one
    open escalation per lead) handles the same lead re-breaching, and the
    per-org hourly ceiling handles many DIFFERENT leads breaching at once.

    A threshold of 0 disables its escalation type cleanly — no query runs, no
    notification is written, and existing open ones are still resolvable.

    Unlike the re-churn sweep this is not gated per org: it writes
    notifications and sends pushes, it changes nothing about the data, and the
    lookback windows plus the hourly ceiling bound its blast radius on the day
    it is switched on.
    """
    now = now or _utcnow()
    with no_tenant():
        ids = list(org_ids) if org_ids is not None else list(ai_metrics.iter_org_ids(db))

    summary: Dict[str, Any] = {"swept_at": now.isoformat(), "orgs": len(ids), "locked": [], "results": {}}
    for org_id in ids:
        cfg = alert_config(db, org_id)
        key = f"escalations:{org_id}"
        lock = get_lock()
        if not lock.acquire(key, SWEEP_LOCK_TTL_SECONDS):
            summary["locked"].append(org_id)
            continue
        try:
            with tenant(org_id):
                summary["results"][org_id] = _escalate_org(db, org_id, cfg, now=now, notify=notify)
        except Exception:
            logger.exception("escalation sweep failed for org %s", org_id)
            db.rollback()
        finally:
            lock.release(key)

    raised = sum(r["speed_to_lead"] + r["missed_call"] for r in summary["results"].values())
    logger.info("escalation sweep: %d org(s), %d escalation(s) raised", len(ids), raised)
    return summary


@celery_app.task(
    bind=True,
    name="leadpilot.rechurn_stale_assignments",
    max_retries=2,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
)
def rechurn_stale_assignments(self) -> Dict[str, Any]:
    """Beat entry point for R4 (scheduled in app.workers.beat).

    Retries are for infrastructure only — every org's work is committed
    independently and a per-org failure is caught, logged and skipped inside
    the sweep, so a retry re-runs an idempotent pass rather than replaying
    half a sweep.
    """
    import app.database as app_database

    db = app_database.SessionLocal()
    try:
        return run_rechurn_sweep(db)
    finally:
        db.close()


@celery_app.task(
    bind=True,
    name="leadpilot.escalation_sweep",
    max_retries=2,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
)
def escalation_sweep(self) -> Dict[str, Any]:
    """Beat entry point for R5 (scheduled in app.workers.beat)."""
    import app.database as app_database

    db = app_database.SessionLocal()
    try:
        return run_escalation_sweep(db)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# R1a — Google Sheets lead sources
# ---------------------------------------------------------------------------

#: Longer than one sync can reasonably take (500 rows), shorter than "stuck
#: forever" if a worker dies holding it.
SHEETS_LOCK_TTL_SECONDS = 10 * 60


def run_sheets_sync(db, fetch=None, push=None) -> Dict[str, Any]:
    """Poll every enabled Google Sheets source once.

    Each source is isolated three ways: its own lock (an overlapping beat run
    or a founder's "sync now" can't read the same rows twice), its own tenant,
    and its own try/except (one unshared sheet must not stop the others).
    """
    from app.db.tenancy import INCLUDE_ALL_TENANTS
    from app.models import LeadSource
    from app.services import google_sheets

    with no_tenant():
        sources = (
            db.query(LeadSource.id, LeadSource.org_id)
            .execution_options(**{INCLUDE_ALL_TENANTS: True})
            .filter(LeadSource.kind == google_sheets.KIND, LeadSource.enabled == True)  # noqa: E712
            .all()
        )

    summary: Dict[str, Any] = {"sources": len(sources), "locked": [], "results": {}}
    lock = get_lock()
    for source_id, org_id in sources:
        key = f"sheets-sync:{source_id}"
        if not lock.acquire(key, SHEETS_LOCK_TTL_SECONDS):
            summary["locked"].append(source_id)
            continue
        try:
            with tenant(org_id):
                source = db.query(LeadSource).filter(LeadSource.id == source_id).first()
                if source is None or not source.enabled:
                    continue
                result = google_sheets.sync_source(db, source, fetch=fetch, push=push)
                summary["results"][source_id] = result.as_dict()
        except Exception:
            logger.exception("sheets sync failed for source %s", source_id)
            db.rollback()
        finally:
            lock.release(key)
    return summary


@celery_app.task(bind=True, name="leadpilot.sync_google_sheets")
def sync_google_sheets(self) -> Dict[str, Any]:
    """Beat entry point for Google Sheets lead sources (app.workers.beat).

    No autoretry: the next poll is minutes away and is the retry.
    """
    import app.database as app_database

    db = app_database.SessionLocal()
    try:
        return run_sheets_sync(db)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# R14 — visit reminders
# ---------------------------------------------------------------------------


@celery_app.task(
    bind=True,
    name="leadpilot.send_visit_reminders",
    max_retries=2,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
)
def send_visit_reminders(self) -> Dict[str, Any]:
    """Beat entry point for R14's T-24h and T-2h reminders. Each row is
    claimed by an UPDATE before its push, so overlapping runs can't double-send."""
    import app.database as app_database
    from app.services.appointments import send_due_reminders

    db = app_database.SessionLocal()
    try:
        return send_due_reminders(db)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# R17 — closed-won conversion uploads
# ---------------------------------------------------------------------------


def run_conversion_uploads(db) -> Dict[str, Any]:
    """Per org with an ad-platform connection: queue new closed-won leads,
    then send what is due. One Redis lock per org, like the other sweeps."""
    from app.models import AdPlatformConnection
    from app.services import conversions

    summary: Dict[str, Any] = {"orgs": 0, "locked": [], "results": {}}
    org_ids = [r[0] for r in db.query(AdPlatformConnection.org_id).distinct()]
    lock = get_lock()
    for org_id in org_ids:
        key = f"leadpilot:conversions:{org_id}"
        if not lock.acquire(key, SWEEP_LOCK_TTL_SECONDS):
            summary["locked"].append(org_id)
            continue
        try:
            queued = conversions.enqueue_new(db, org_id)
            sent = conversions.process_due(db, org_id)
            summary["results"][org_id] = {"queued": queued, **sent}
            summary["orgs"] += 1
        except Exception:
            db.rollback()
            logger.exception("conversion sweep failed org_id=%s", org_id)
        finally:
            lock.release(key)
    return summary


@celery_app.task(
    bind=True,
    name="leadpilot.send_conversion_uploads",
    max_retries=2,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
)
def send_conversion_uploads(self) -> Dict[str, Any]:
    import app.database as app_database

    db = app_database.SessionLocal()
    try:
        return run_conversion_uploads(db)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# R15 — morning digest
# ---------------------------------------------------------------------------

def run_daily_digest(db, now: Optional[datetime] = None, push=None) -> Dict[str, Any]:
    """Send each org its digest. Once per org per day by the row it writes, and
    locked so two overlapping runs cannot both write it."""
    from app.services import digest

    with no_tenant():
        ids = list(ai_metrics.iter_org_ids(db))
    sent = 0
    for org_id in ids:
        if not alert_config(db, org_id)["digest_enabled"]:
            continue
        lock, key = get_lock(), f"digest:{org_id}"
        if not lock.acquire(key, SWEEP_LOCK_TTL_SECONDS):
            continue
        try:
            with tenant(org_id):
                sent += bool(digest.send(db, org_id, now=now, push=push))
        except Exception:
            logger.exception("digest failed for org %s", org_id)
            db.rollback()
        finally:
            lock.release(key)
    return {"orgs": len(ids), "sent": sent}


@celery_app.task(bind=True, name="leadpilot.daily_digest", max_retries=2)
def daily_digest(self) -> Dict[str, Any]:
    """Beat entry point for R15 (scheduled in app.workers.beat)."""
    import app.database as app_database

    db = app_database.SessionLocal()
    try:
        return run_daily_digest(db)
    finally:
        db.close()
