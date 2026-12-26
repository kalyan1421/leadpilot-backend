"""Bugs found reviewing the calling workflow before release. Each test is one
way a founder or telecaller would have met it."""

from datetime import timedelta, timezone

import pytest

from app.models import AudioCall, CallLog, FollowUp, Lead, LeadAssignmentChange, LeadTouchpoint, Notification, User
from app.services import ask, digest
from app.services.dispositions import apply_disposition
from app.workers.tasks_ops import run_escalation_sweep, run_rechurn_sweep
from tests.test_calling_workflow import NOW, _follow_up, _lead, _log, _register, _telecaller, datetime, uuid


@pytest.fixture(autouse=True)
def pushes(monkeypatch):
    import app.utils.push_notifications as push

    monkeypatch.setattr(push, "send_push_to_user", lambda db, uid, **kw: None)


def _rule(client, fh, **kw):
    body = {"name": "Everyone", "trigger": "lead_created", "match": None, "enabled": True, "guards": None,
            "action": {"type": "assign", "mode": "round_robin", "user_ids": []}, **kw}
    res = client.post("/api/automation-rules", headers=fh, json=body)
    assert res.status_code in (200, 201), res.text
    return res.json()["id"]


def _park(db, lead, rule_id=None):
    db.add(LeadAssignmentChange(id=str(uuid.uuid4()), org_id=lead.org_id, lead_id=lead.id, reason="rule", rule_id=rule_id))
    db.commit()


def test_parked_leads_are_shared_out_not_piled_on_one_person(client, db_session):
    _, org = _register(client)
    for name in ("Tara", "Usha", "Vani"):
        _telecaller(client, db_session, org, name)
    for _ in range(9):
        _park(db_session, _lead(db_session, org))

    run_rechurn_sweep(db_session, now=datetime.now(timezone.utc), org_ids=[org])

    owners = [o for (o,) in db_session.query(Lead.assigned_to).filter(Lead.org_id == org)]
    assert sorted(owners.count(o) for o in set(owners)) == [3, 3, 3]


def test_the_sweep_leaves_hand_unassigned_and_blocked_leads_alone(client, db_session):
    fh, org = _register(client)
    me, _h = _telecaller(client, db_session, org)
    by_hand, blocked, waiting = (_lead(db_session, org) for _ in range(3))
    blocked.dnd = True
    for lead in (by_hand, blocked, waiting):
        _park(db_session, lead)
    for owner in (me.id, None):
        assert client.patch(f"/api/leads/{by_hand.id}/details", headers=fh, json={"assigned_to": owner}).status_code == 200

    run_rechurn_sweep(db_session, now=datetime.now(timezone.utc), org_ids=[org])

    db_session.expire_all()
    assert (by_hand.assigned_to, blocked.assigned_to, waiting.assigned_to) == (None, None, me.id)


def test_deleting_a_used_rule_lets_go_of_its_history(client, db_session):
    fh, org = _register(client)
    lead = _lead(db_session, org)
    rule = _rule(client, fh)
    _park(db_session, lead, rule)

    assert client.delete(f"/api/automation-rules/{rule}", headers=fh).status_code == 200

    db_session.expire_all()
    assert [c.rule_id for c in db_session.query(LeadAssignmentChange)] == [None]


def test_permanent_delete_clears_new_history_but_not_payments(client, db_session):
    fh, org = _register(client)
    me, h = _telecaller(client, db_session, org)
    plain, paying = _lead(db_session, org, me.id), _lead(db_session, org, me.id)
    _park(db_session, plain)
    db_session.add(LeadTouchpoint(id=str(uuid.uuid4()), org_id=org, lead_id=plain.id, kind="note", summary="x", occurred_at=NOW))
    db_session.commit()
    visit = client.post(f"/api/leads/{paying.id}/appointments", headers=h, json={
        "scheduled_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()})
    assert visit.status_code in (200, 201), visit.text

    assert client.delete(f"/api/leads/{plain.id}?permanent=true", headers=fh).status_code == 200
    refused = client.delete(f"/api/leads/{paying.id}?permanent=true", headers=fh)

    assert refused.status_code == 409 and "Archive it instead" in refused.json()["detail"]
    db_session.expire_all()
    assert db_session.query(LeadTouchpoint).filter(LeadTouchpoint.kind == "note").count() == 0
    assert [x.id for x in db_session.query(Lead)] == [paying.id]


def test_an_escalation_closes_when_the_lead_is_finished(client, db_session):
    _, org = _register(client)
    me, _h = _telecaller(client, db_session, org)
    now = datetime.now(timezone.utc)
    lead = _lead(db_session, org, me.id, now=now, assigned_at=now - timedelta(hours=2))
    run_escalation_sweep(db_session, now=now, org_ids=[org])
    lead.pipeline_stage = "Closed Lost"
    db_session.commit()

    run_escalation_sweep(db_session, now=now + timedelta(minutes=5), org_ids=[org])

    row = db_session.query(Notification).filter(Notification.type == "speed_to_lead").one()
    assert row.resolved_at is not None


def test_a_recorded_call_counts_as_called(client, db_session):
    _, org = _register(client)
    lead = _lead(db_session, org)
    _lead(db_session, org)
    db_session.add(AudioCall(call_id="rec-1", org_id=org, lead_id=lead.id, transcript={}, audio_file_url="x"))
    db_session.commit()

    assert digest.compute(db_session, org)["figures"]["uncalled_leads"] == 1
    assert ask._uncalled(db_session, org, (NOW, NOW, "today"), NOW)["total_rows"] == 1


def test_correcting_an_outcome_replaces_its_own_retry_only(client, db_session):
    _, org = _register(client)
    me, _h = _telecaller(client, db_session, org)
    lead = _lead(db_session, org, me.id)
    now = datetime.now(timezone.utc)
    typed_by_hand = _follow_up(db_session, lead, me, now + timedelta(days=3))
    log = _log(db_session, lead, me, now)
    due = lambda: sorted(f.due_at.replace(tzinfo=timezone.utc) for f in db_session.query(FollowUp))  # noqa: E731

    apply_disposition(db_session, call_log=log, actor=me, disposition="no_answer")
    db_session.commit()
    assert len(due()) == 2
    tomorrow = now + timedelta(days=1)
    apply_disposition(db_session, call_log=log, actor=me, disposition="call_back", follow_up_at=tomorrow)
    db_session.commit()
    assert due() == [tomorrow, now + timedelta(days=3)]
    apply_disposition(db_session, call_log=log, actor=me, disposition="connected")
    db_session.commit()
    assert [f.id for f in db_session.query(FollowUp)] == [typed_by_hand.id]


@pytest.mark.parametrize("hours_ago,hours_left", [(1, 1), (8, 0)])
def test_a_retry_is_counted_from_the_call_not_the_sync(client, db_session, hours_ago, hours_left):
    _, org = _register(client)
    me, _h = _telecaller(client, db_session, org)
    lead = _lead(db_session, org, me.id)
    now = datetime.now(timezone.utc)
    log = _log(db_session, lead, me, now - timedelta(hours=hours_ago))

    out = apply_disposition(db_session, call_log=log, actor=me, disposition="no_answer")

    assert abs(out.follow_up.due_at - (now + timedelta(hours=hours_left))) < timedelta(minutes=1)


def test_the_phone_names_a_lead_by_contact_key(client, db_session):
    _, org = _register(client)
    me, h = _telecaller(client, db_session, org)
    lead = _lead(db_session, org, me.id)
    entry = {"device_call_id": "d1", "phone": "9000000099", "direction": "outbound", "duration_seconds": 5,
             "called_at": NOW.isoformat(), "lead_id": lead.contact_key}

    client.post("/api/call-log/sync", headers=h, json={"entries": [entry]})

    assert db_session.query(CallLog).one().lead_id == lead.id


def test_a_shared_phone_only_gets_the_current_persons_pushes(client, db_session):
    _, org = _register(client)
    first, h1 = _telecaller(client, db_session, org, "Tara")
    second, h2 = _telecaller(client, db_session, org, "Usha")
    for h in (h1, h2):
        assert client.post("/api/auth/fcm-token", headers=h, json={"token": "phone"}).status_code == 204

    db_session.expire_all()
    assert [db_session.get(User, u.id).fcm_token for u in (first, second)] == [None, "phone"]


def test_a_failed_call_never_shows_the_providers_error():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.services.calls import processing_status

    db = MagicMock()
    first = db.query.return_value.filter.return_value.first
    first.return_value = None
    call = SimpleNamespace(call_id="c1", transcript={"error": "headers: {'x-request-id': 'abc'} 403"})
    status = processing_status(db, call)
    assert (status["failed"], status["error"]) == (True, "The recording could not be transcribed.")

    first.return_value = SimpleNamespace(status="failed", error="Traceback: key sk_123")
    call.transcript = {"turns": [{"text": "hi"}]}
    status = processing_status(db, call)
    assert (status["failed"], status["error"]) == (True, "The call could not be analysed.")
