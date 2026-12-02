"""Cover for R4 (lead pool / re-churn) and R5 (escalations).

Both are beat sweeps, and a sweep has failure modes a request does not:

  * It runs again in five minutes, so anything it does must be safe to do
    twice. Every "did it act?" test here is paired with a "does it act again?"
    test.
  * It runs against every org at once, so the blast radius on the day it is
    switched on is the whole customer base. The re-churn gate and the
    escalation ceiling exist for that, and both are tested from the outside.
  * Nobody is watching it. A suppression bug does not show up as an error —
    it shows up as a founder's phone buzzing every five minutes, which is why
    suppression gets as much cover here as the happy path.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models import (
    AudioCall,
    CallLog,
    Lead,
    LeadAssignmentChange,
    Notification,
    Organization,
    User,
)
from app.services.dashboard_common import aware
from app.workers import locks, tasks_ops
from app.workers.tasks_ops import run_escalation_sweep, run_rechurn_sweep
from app.utils.security import hash_password

@pytest.fixture(autouse=True)
def _capture_pushes(monkeypatch):
    """Record pushes instead of sending them. Two reasons, both load-bearing:
    a configured Firebase credential in the developer's environment would make
    these tests send REAL notifications, and the sweeps' contract is that a
    push failure never stops the bookkeeping — which can only be asserted if
    the push is observable."""
    sent = []

    def _fake(db, user_id, title, body, data=None):
        sent.append({"user_id": user_id, "title": title, "body": body, "data": data or {}})
        return True

    import app.utils.push_notifications as push

    monkeypatch.setattr(push, "send_push_to_user", _fake)
    return sent


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------

def _org(db, *, alert_config=None, name="Acme"):
    org = Organization(
        id=str(uuid.uuid4()), name=name, slug=f"acme-{uuid.uuid4().hex[:8]}",
        alert_config=alert_config,
    )
    db.add(org)
    db.commit()
    return org


def _user(db, org_id, role="telecaller", name="TC", is_active=True, user_id=None):
    user = User(
        id=user_id or str(uuid.uuid4()), org_id=org_id,
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        hashed_password=hash_password("Password123!"), name=name, role=role, is_active=is_active,
    )
    db.add(user)
    db.commit()
    return user


def _lead(db, org_id, *, assigned_to=None, assigned_at=None, created_at=None,
          phone="9876543210", name="Anita", stage="New", source=None):
    lead = Lead(
        id=str(uuid.uuid4()), org_id=org_id, contact_key=phone, name=name, phone=phone,
        assigned_to=assigned_to, assigned_at=assigned_at, pipeline_stage=stage, source=source,
        **({"created_at": created_at} if created_at else {}),
    )
    db.add(lead)
    db.commit()
    return lead


def _call_log(db, org_id, telecaller_id, *, phone, called_at, direction="outbound", lead_id=None):
    row = CallLog(
        id=str(uuid.uuid4()), org_id=org_id, telecaller_id=telecaller_id, phone=phone,
        direction=direction, duration_seconds=42, called_at=called_at, lead_id=lead_id,
        device_call_id=uuid.uuid4().hex,
    )
    db.add(row)
    db.commit()
    return row


def _enabled_config(**overrides):
    cfg = {"rechurn_enabled": 1, "first_call_sla_minutes": 60, "rechurn_max_cycles": 2}
    cfg.update(overrides)
    return cfg


def _notifications(db, org_id, kind):
    return db.query(Notification).filter(
        Notification.org_id == org_id, Notification.type == kind
    ).all()


def _changes(db, lead_id, reason=None):
    q = db.query(LeadAssignmentChange).filter(LeadAssignmentChange.lead_id == lead_id)
    if reason:
        q = q.filter(LeadAssignmentChange.reason == reason)
    return q.all()


# ===========================================================================
# R4 — re-churn
# ===========================================================================

def test_the_sweep_does_nothing_to_an_org_that_has_not_opted_in(db_session):
    """The gate is the whole reason this task can be scheduled before any org
    is ready for it. An org with no alert_config is every org on deploy day."""
    org = _org(db_session)
    owner = _user(db_session, org.id)
    now = datetime.now(timezone.utc)
    lead = _lead(db_session, org.id, assigned_to=owner.id, assigned_at=now - timedelta(hours=5))

    summary = run_rechurn_sweep(db_session, now=now, org_ids=[org.id])

    assert summary["gated"] == [org.id]
    assert summary["results"] == {}
    db_session.refresh(lead)
    assert lead.assigned_to == owner.id


def test_an_uncalled_lead_past_the_sla_moves_to_someone_else(db_session, _capture_pushes):
    org = _org(db_session, alert_config=_enabled_config())
    _user(db_session, org.id, role="founder", name="Founder")
    old = _user(db_session, org.id, name="Old", user_id="a-old")
    new = _user(db_session, org.id, name="New", user_id="b-new")
    now = datetime.now(timezone.utc)
    lead = _lead(db_session, org.id, assigned_to=old.id, assigned_at=now - timedelta(hours=3))

    summary = run_rechurn_sweep(db_session, now=now, org_ids=[org.id])

    assert summary["results"][org.id]["rechurned"] == 1
    db_session.refresh(lead)
    assert lead.assigned_to == new.id
    # assigned_at is re-stamped, or the lead would be re-churned every sweep.
    # `aware()` because SQLite drops tzinfo on the way back out (see its docstring).
    assert lead.assigned_at is not None and aware(lead.assigned_at) >= now - timedelta(seconds=1)

    change = _changes(db_session, lead.id, reason="rechurn")
    assert len(change) == 1
    assert (change[0].from_user_id, change[0].to_user_id) == (old.id, new.id)
    assert "60 minutes" in (change[0].note or "")

    assert _notifications(db_session, org.id, tasks_ops.RECHURN_NOTIFICATION_TYPE)
    pushed = {p["user_id"] for p in _capture_pushes}
    assert old.id in pushed and new.id in pushed


def test_a_lead_called_in_time_is_never_re_churned(db_session):
    org = _org(db_session, alert_config=_enabled_config())
    owner = _user(db_session, org.id, name="Owner")
    _user(db_session, org.id, name="Idle")
    now = datetime.now(timezone.utc)
    assigned_at = now - timedelta(hours=3)
    lead = _lead(db_session, org.id, assigned_to=owner.id, assigned_at=assigned_at)
    _call_log(db_session, org.id, owner.id, phone=lead.phone, called_at=assigned_at + timedelta(minutes=5),
              lead_id=lead.id)

    run_rechurn_sweep(db_session, now=now, org_ids=[org.id])

    db_session.refresh(lead)
    assert lead.assigned_to == owner.id
    assert _changes(db_session, lead.id) == []


def test_a_call_placed_outside_the_app_counts_as_a_call(db_session):
    """The acceptance criterion by name. The device's own dialer history syncs
    a raw "+91 98765 43210" with no lead link at all; matching on the string
    would miss it and re-churn a lead the telecaller demonstrably worked."""
    org = _org(db_session, alert_config=_enabled_config())
    owner = _user(db_session, org.id, name="Owner")
    _user(db_session, org.id, name="Idle")
    now = datetime.now(timezone.utc)
    assigned_at = now - timedelta(hours=3)
    lead = _lead(db_session, org.id, assigned_to=owner.id, assigned_at=assigned_at, phone="9876543210")
    _call_log(db_session, org.id, owner.id, phone="+91 98765 43210",
              called_at=assigned_at + timedelta(minutes=10), lead_id=None)

    run_rechurn_sweep(db_session, now=now, org_ids=[org.id])

    db_session.refresh(lead)
    assert lead.assigned_to == owner.id


def test_a_recording_uploaded_through_the_app_also_counts(db_session):
    """Call-log sync is batched and an offline phone can be hours behind; the
    recording is proof the call happened."""
    org = _org(db_session, alert_config=_enabled_config())
    owner = _user(db_session, org.id, name="Owner")
    _user(db_session, org.id, name="Idle")
    now = datetime.now(timezone.utc)
    assigned_at = now - timedelta(hours=3)
    lead = _lead(db_session, org.id, assigned_to=owner.id, assigned_at=assigned_at)
    db_session.add(AudioCall(
        call_id=str(uuid.uuid4()), org_id=org.id, telecaller_id=owner.id, lead_id=lead.id,
        timestamp=assigned_at + timedelta(minutes=8), transcript={}, audio_file_url="local://x.m4a",
    ))
    db_session.commit()

    run_rechurn_sweep(db_session, now=now, org_ids=[org.id])

    db_session.refresh(lead)
    assert lead.assigned_to == owner.id


def test_a_colleagues_call_does_not_discharge_the_owners_sla(db_session):
    org = _org(db_session, alert_config=_enabled_config())
    owner = _user(db_session, org.id, name="Owner", user_id="a-owner")
    other = _user(db_session, org.id, name="Other", user_id="b-other")
    now = datetime.now(timezone.utc)
    assigned_at = now - timedelta(hours=3)
    lead = _lead(db_session, org.id, assigned_to=owner.id, assigned_at=assigned_at)
    _call_log(db_session, org.id, other.id, phone=lead.phone, called_at=assigned_at + timedelta(minutes=5))

    run_rechurn_sweep(db_session, now=now, org_ids=[org.id])

    db_session.refresh(lead)
    assert lead.assigned_to == other.id


def test_the_sweep_is_idempotent(db_session):
    org = _org(db_session, alert_config=_enabled_config())
    old = _user(db_session, org.id, name="Old", user_id="a-old")
    _user(db_session, org.id, name="New", user_id="b-new")
    now = datetime.now(timezone.utc)
    lead = _lead(db_session, org.id, assigned_to=old.id, assigned_at=now - timedelta(hours=3))

    run_rechurn_sweep(db_session, now=now, org_ids=[org.id])
    run_rechurn_sweep(db_session, now=now, org_ids=[org.id])

    assert len(_changes(db_session, lead.id, reason="rechurn")) == 1


def test_a_held_lock_makes_the_sweep_skip_that_org_entirely(db_session):
    org = _org(db_session, alert_config=_enabled_config())
    old = _user(db_session, org.id, name="Old", user_id="a-old")
    _user(db_session, org.id, name="New", user_id="b-new")
    now = datetime.now(timezone.utc)
    lead = _lead(db_session, org.id, assigned_to=old.id, assigned_at=now - timedelta(hours=3))

    assert locks.get_lock().acquire(f"rechurn:{org.id}", 60)
    summary = run_rechurn_sweep(db_session, now=now, org_ids=[org.id])

    assert summary["locked"] == [org.id]
    db_session.refresh(lead)
    assert lead.assigned_to == old.id


def test_re_churn_stops_after_the_cap_and_escalates_once(db_session, _capture_pushes):
    org = _org(db_session, alert_config=_enabled_config(rechurn_max_cycles=2))
    _user(db_session, org.id, role="founder", name="Founder")
    old = _user(db_session, org.id, name="Old", user_id="a-old")
    _user(db_session, org.id, name="New", user_id="b-new")
    now = datetime.now(timezone.utc)
    lead = _lead(db_session, org.id, assigned_to=old.id, assigned_at=now - timedelta(hours=3))
    for _ in range(2):
        db_session.add(LeadAssignmentChange(
            id=str(uuid.uuid4()), org_id=org.id, lead_id=lead.id,
            from_user_id=old.id, to_user_id=old.id, reason="rechurn",
        ))
    db_session.commit()

    first = run_rechurn_sweep(db_session, now=now, org_ids=[org.id])
    assert first["results"][org.id]["capped"] == 1
    assert first["results"][org.id]["rechurned"] == 0
    db_session.refresh(lead)
    assert lead.assigned_to == old.id
    assert len(_notifications(db_session, org.id, tasks_ops.RECHURN_CAPPED_TYPE)) == 1

    # And the escalation does not re-fire on the next sweep, or the founder
    # gets one push every five minutes forever.
    second = run_rechurn_sweep(db_session, now=now + timedelta(minutes=5), org_ids=[org.id])
    assert second["results"][org.id]["capped"] == 1
    assert len(_notifications(db_session, org.id, tasks_ops.RECHURN_CAPPED_TYPE)) == 1


def test_the_only_eligible_telecaller_keeps_the_lead_and_the_clock_keeps_running(db_session):
    org = _org(db_session, alert_config=_enabled_config())
    only = _user(db_session, org.id, name="Only one")
    now = datetime.now(timezone.utc)
    assigned_at = now - timedelta(hours=3)
    lead = _lead(db_session, org.id, assigned_to=only.id, assigned_at=assigned_at)

    summary = run_rechurn_sweep(db_session, now=now, org_ids=[org.id])

    assert summary["results"][org.id]["kept"] == 1
    db_session.refresh(lead)
    assert lead.assigned_to == only.id
    # Not re-stamped: refreshing the clock here would mean this lead could
    # never escalate.
    assert abs((aware(lead.assigned_at) - assigned_at).total_seconds()) < 2
    assert _changes(db_session, lead.id) == []


def test_a_deactivated_owner_with_no_replacement_pools_the_lead(db_session):
    """"Deactivating a telecaller mid-day does not strand their unworked
    leads" — the pool is where it goes when there is nowhere else."""
    org = _org(db_session, alert_config=_enabled_config())
    gone = _user(db_session, org.id, name="Gone", is_active=False)
    now = datetime.now(timezone.utc)
    lead = _lead(db_session, org.id, assigned_to=gone.id, assigned_at=now - timedelta(hours=3))

    summary = run_rechurn_sweep(db_session, now=now, org_ids=[org.id])

    assert summary["results"][org.id]["pooled"] == 1
    db_session.refresh(lead)
    assert lead.assigned_to is None
    # A pooled lead has no owner, so it has no "when the owner got it".
    assert lead.assigned_at is None


def test_a_pooled_lead_is_re_assigned_by_the_engine_not_left_to_be_claimed(db_session, _capture_pushes):
    """The pool is system-owned (confirmed client decision): nothing here
    waits for a telecaller to grab it."""
    org = _org(db_session, alert_config=_enabled_config())
    tc = _user(db_session, org.id, name="Available")
    now = datetime.now(timezone.utc)
    lead = _lead(db_session, org.id, assigned_to=None)

    summary = run_rechurn_sweep(db_session, now=now, org_ids=[org.id])

    assert summary["results"][org.id]["reassigned_from_pool"] == 1
    db_session.refresh(lead)
    assert lead.assigned_to == tc.id
    assert lead.assigned_at is not None
    assert [c.reason for c in _changes(db_session, lead.id)] == ["pool_retry"]
    assert any(p["user_id"] == tc.id for p in _capture_pushes)


def test_a_pooled_lead_with_nobody_eligible_is_retried_not_dropped(db_session):
    org = _org(db_session, alert_config=_enabled_config())
    now = datetime.now(timezone.utc)
    lead = _lead(db_session, org.id, assigned_to=None)

    run_rechurn_sweep(db_session, now=now, org_ids=[org.id])
    db_session.refresh(lead)
    assert lead.assigned_to is None

    tc = _user(db_session, org.id, name="Arrives later")
    run_rechurn_sweep(db_session, now=now + timedelta(minutes=5), org_ids=[org.id])
    db_session.refresh(lead)
    assert lead.assigned_to == tc.id


def test_closed_leads_are_left_alone(db_session):
    org = _org(db_session, alert_config=_enabled_config())
    old = _user(db_session, org.id, name="Old", user_id="a-old")
    _user(db_session, org.id, name="New", user_id="b-new")
    now = datetime.now(timezone.utc)
    won = _lead(db_session, org.id, assigned_to=old.id, assigned_at=now - timedelta(hours=3),
                stage="Closed Won", phone="9000000001")

    run_rechurn_sweep(db_session, now=now, org_ids=[org.id])

    db_session.refresh(won)
    assert won.assigned_to == old.id


def test_an_sla_of_zero_disables_re_churn(db_session):
    org = _org(db_session, alert_config=_enabled_config(first_call_sla_minutes=0))
    old = _user(db_session, org.id, name="Old", user_id="a-old")
    _user(db_session, org.id, name="New", user_id="b-new")
    now = datetime.now(timezone.utc)
    lead = _lead(db_session, org.id, assigned_to=old.id, assigned_at=now - timedelta(days=2))

    summary = run_rechurn_sweep(db_session, now=now, org_ids=[org.id])

    assert summary["disabled"] == [org.id]
    db_session.refresh(lead)
    assert lead.assigned_to == old.id


def test_re_churn_respects_assignment_rules(db_session):
    """The sweep re-runs R3 rather than a second copy of the routing logic:
    a source rule still decides where the lead lands."""
    from app.models import AutomationRule

    org = _org(db_session, alert_config=_enabled_config())
    old = _user(db_session, org.id, name="Old", user_id="a-old")
    _user(db_session, org.id, name="Round robin", user_id="b-rr")
    specialist = _user(db_session, org.id, name="Specialist", user_id="c-spec")
    db_session.add(AutomationRule(
        id=str(uuid.uuid4()), org_id=org.id, name="Meta to the specialist", position=0,
        trigger="lead_created", match={"source": "meta"},
        action={"type": "assign", "mode": "specific", "user_id": specialist.id},
    ))
    db_session.commit()
    now = datetime.now(timezone.utc)
    lead = _lead(db_session, org.id, assigned_to=old.id, assigned_at=now - timedelta(hours=3),
                 source="meta")

    run_rechurn_sweep(db_session, now=now, org_ids=[org.id])

    db_session.refresh(lead)
    assert lead.assigned_to == specialist.id
    assert _changes(db_session, lead.id)[0].rule_id is not None


# ===========================================================================
# R5 — escalations
# ===========================================================================

def _escalation_config(**overrides):
    cfg = {"speed_to_lead_minutes": 30, "missed_call_minutes": 15, "escalation_hourly_max": 20}
    cfg.update(overrides)
    return cfg


def test_an_uncalled_lead_raises_exactly_one_escalation(db_session, _capture_pushes):
    org = _org(db_session, alert_config=_escalation_config())
    founder = _user(db_session, org.id, role="founder", name="Founder")
    owner = _user(db_session, org.id, name="Owner")
    now = datetime.now(timezone.utc)
    lead = _lead(db_session, org.id, assigned_to=owner.id, assigned_at=now - timedelta(hours=2))

    first = run_escalation_sweep(db_session, now=now, org_ids=[org.id])
    assert first["results"][org.id]["speed_to_lead"] == 1
    raised = _notifications(db_session, org.id, tasks_ops.SPEED_TO_LEAD_TYPE)
    assert len(raised) == 1 and raised[0].entity_id == lead.id
    assert any(p["user_id"] == founder.id for p in _capture_pushes)

    # Five minutes later the breach is still true — and must still be ONE
    # escalation, not a second push.
    second = run_escalation_sweep(db_session, now=now + timedelta(minutes=5), org_ids=[org.id])
    assert second["results"][org.id]["speed_to_lead"] == 0
    assert second["results"][org.id]["suppressed"] == 1
    assert len(_notifications(db_session, org.id, tasks_ops.SPEED_TO_LEAD_TYPE)) == 1


def test_making_the_call_closes_the_escalation(db_session):
    org = _org(db_session, alert_config=_escalation_config())
    _user(db_session, org.id, role="founder", name="Founder")
    owner = _user(db_session, org.id, name="Owner")
    now = datetime.now(timezone.utc)
    assigned_at = now - timedelta(hours=2)
    lead = _lead(db_session, org.id, assigned_to=owner.id, assigned_at=assigned_at)

    run_escalation_sweep(db_session, now=now, org_ids=[org.id])
    assert _notifications(db_session, org.id, tasks_ops.SPEED_TO_LEAD_TYPE)[0].read_at is None

    _call_log(db_session, org.id, owner.id, phone=lead.phone, called_at=now, lead_id=lead.id)
    result = run_escalation_sweep(db_session, now=now + timedelta(minutes=5), org_ids=[org.id])

    assert result["results"][org.id]["closed"] == 1
    assert _notifications(db_session, org.id, tasks_ops.SPEED_TO_LEAD_TYPE)[0].read_at is not None


def test_a_bulk_import_cannot_exceed_the_hourly_ceiling(db_session):
    """The 500-uncalled-leads case, which is the whole reason the ceiling
    exists — per-lead suppression alone would happily send 500 pushes."""
    org = _org(db_session, alert_config=_escalation_config(escalation_hourly_max=5))
    _user(db_session, org.id, role="founder", name="Founder")
    owner = _user(db_session, org.id, name="Owner")
    now = datetime.now(timezone.utc)
    for i in range(30):
        _lead(db_session, org.id, assigned_to=owner.id, assigned_at=now - timedelta(hours=2),
              phone=f"90000000{i:02d}", name=f"Imported {i}")

    result = run_escalation_sweep(db_session, now=now, org_ids=[org.id])

    assert result["results"][org.id]["speed_to_lead"] == 5
    assert result["results"][org.id]["ceiling_hit"] is True
    assert len(_notifications(db_session, org.id, tasks_ops.SPEED_TO_LEAD_TYPE)) == 5

    # Still capped within the same hour...
    run_escalation_sweep(db_session, now=now + timedelta(minutes=5), org_ids=[org.id])
    assert len(_notifications(db_session, org.id, tasks_ops.SPEED_TO_LEAD_TYPE)) == 5
    # ...and the backlog drains once the hour has rolled over.
    run_escalation_sweep(db_session, now=now + timedelta(hours=1, minutes=5), org_ids=[org.id])
    assert len(_notifications(db_session, org.id, tasks_ops.SPEED_TO_LEAD_TYPE)) == 10


def test_a_threshold_of_zero_disables_that_escalation_cleanly(db_session):
    org = _org(db_session, alert_config=_escalation_config(speed_to_lead_minutes=0, missed_call_minutes=0))
    _user(db_session, org.id, role="founder", name="Founder")
    owner = _user(db_session, org.id, name="Owner")
    now = datetime.now(timezone.utc)
    _lead(db_session, org.id, assigned_to=owner.id, assigned_at=now - timedelta(days=1))
    _call_log(db_session, org.id, owner.id, phone="9999988888", direction="missed",
              called_at=now - timedelta(hours=2))

    result = run_escalation_sweep(db_session, now=now, org_ids=[org.id])

    assert result["results"][org.id]["speed_to_lead"] == 0
    assert result["results"][org.id]["missed_call"] == 0
    assert db_session.query(Notification).filter(Notification.org_id == org.id).count() == 0


def test_an_unreturned_missed_call_escalates_and_calling_back_closes_it(db_session):
    org = _org(db_session, alert_config=_escalation_config())
    _user(db_session, org.id, role="founder", name="Founder")
    owner = _user(db_session, org.id, name="Owner")
    now = datetime.now(timezone.utc)
    missed = _call_log(db_session, org.id, owner.id, phone="+91 99999 88888",
                       direction="missed", called_at=now - timedelta(hours=1))

    first = run_escalation_sweep(db_session, now=now, org_ids=[org.id])
    assert first["results"][org.id]["missed_call"] == 1
    assert _notifications(db_session, org.id, tasks_ops.MISSED_CALL_TYPE)[0].entity_id == missed.id

    # Returned from a different formatting of the same number, by anyone.
    _call_log(db_session, org.id, owner.id, phone="9999988888", direction="outbound", called_at=now)
    result = run_escalation_sweep(db_session, now=now + timedelta(minutes=5), org_ids=[org.id])

    assert result["results"][org.id]["closed"] == 1
    assert _notifications(db_session, org.id, tasks_ops.MISSED_CALL_TYPE)[0].read_at is not None


def test_a_missed_call_already_returned_never_escalates(db_session):
    org = _org(db_session, alert_config=_escalation_config())
    _user(db_session, org.id, role="founder", name="Founder")
    owner = _user(db_session, org.id, name="Owner")
    now = datetime.now(timezone.utc)
    _call_log(db_session, org.id, owner.id, phone="9999988888", direction="missed",
              called_at=now - timedelta(hours=1))
    _call_log(db_session, org.id, owner.id, phone="9999988888", direction="outbound",
              called_at=now - timedelta(minutes=50))

    result = run_escalation_sweep(db_session, now=now, org_ids=[org.id])

    assert result["results"][org.id]["missed_call"] == 0


def test_the_backlog_is_out_of_scope_for_speed_to_lead(db_session):
    """A lead from last quarter is the zombie report's problem. Escalating it
    on the day this switches on would bury the founder in history."""
    org = _org(db_session, alert_config=_escalation_config())
    _user(db_session, org.id, role="founder", name="Founder")
    owner = _user(db_session, org.id, name="Owner")
    now = datetime.now(timezone.utc)
    _lead(db_session, org.id, assigned_to=owner.id, assigned_at=now - timedelta(days=30))

    result = run_escalation_sweep(db_session, now=now, org_ids=[org.id])

    assert result["results"][org.id]["speed_to_lead"] == 0


def test_an_unassigned_lead_still_has_a_speed_to_lead_clock(db_session):
    """The clock starts when the lead ARRIVES. A lead nobody could be given
    is the worst case, not an exemption."""
    org = _org(db_session, alert_config=_escalation_config())
    _user(db_session, org.id, role="founder", name="Founder")
    now = datetime.now(timezone.utc)
    _lead(db_session, org.id, assigned_to=None, created_at=now - timedelta(hours=3))

    result = run_escalation_sweep(db_session, now=now, org_ids=[org.id])

    assert result["results"][org.id]["speed_to_lead"] == 1


def test_escalations_do_not_cross_organisations(db_session):
    a = _org(db_session, alert_config=_escalation_config(), name="A")
    b = _org(db_session, alert_config=_escalation_config(), name="B")
    _user(db_session, a.id, role="founder", name="Founder A")
    _user(db_session, b.id, role="founder", name="Founder B")
    owner_a = _user(db_session, a.id, name="Owner A")
    now = datetime.now(timezone.utc)
    _lead(db_session, a.id, assigned_to=owner_a.id, assigned_at=now - timedelta(hours=2))

    run_escalation_sweep(db_session, now=now, org_ids=[a.id, b.id])

    assert len(_notifications(db_session, a.id, tasks_ops.SPEED_TO_LEAD_TYPE)) == 1
    assert _notifications(db_session, b.id, tasks_ops.SPEED_TO_LEAD_TYPE) == []


def test_both_sweeps_are_registered_on_the_beat_schedule(db_session):
    """The schedule entry is part of the deliverable: a sweep nothing calls is
    not a feature."""
    from app.workers.beat import BEAT_SCHEDULE

    tasks = {entry["task"] for entry in BEAT_SCHEDULE.values()}
    assert "leadpilot.rechurn_stale_assignments" in tasks
    assert "leadpilot.escalation_sweep" in tasks
