"""The calling workflow over real HTTP: queue, do-not-call, escalations, the
org calls list, the digest and Ask."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models import (
    AudioCall, CallLog, FollowUp, Lead, LeadEnquiry, MemoryBubble, Notification, User,
)
from app.services import ask, call_queue, digest
from app.services.dispositions import apply_disposition
from app.workers.tasks_ops import run_daily_digest, run_escalation_sweep

NOW = datetime(2026, 12, 23, 6, 30, tzinfo=timezone.utc)  # Wednesday, 12:00 IST


@pytest.fixture(autouse=True)
def pushes(monkeypatch):
    sent = []
    import app.utils.push_notifications as push

    monkeypatch.setattr(push, "send_push_to_user", lambda db, uid, **kw: sent.append((uid, kw)))
    return sent


def _register(client, org="Glow"):
    body = client.post("/api/auth/register", json={
        "org_name": org, "name": "Fay", "email": f"{uuid.uuid4().hex[:8]}@example.com",
        "password": "FounderPass123!"}).json()
    return {"Authorization": f"Bearer {body['access_token']}"}, body["user"]["org_id"]


def _telecaller(client, db, org_id, name="Tara"):
    from app.utils.security import create_access_token, hash_password

    user = User(id=str(uuid.uuid4()), org_id=org_id, email=f"{uuid.uuid4().hex[:8]}@example.com",
                hashed_password=hash_password("Password123!"), name=name, role="telecaller", is_active=True)
    db.add(user)
    db.commit()
    res = client.post("/api/auth/login", json={"email": user.email, "password": "Password123!"})
    assert res.status_code == 200, res.text
    return user, {"Authorization": f"Bearer {res.json()['access_token']}"}


_n = iter(range(10**6))


def _lead(db, org_id, owner=None, *, now=NOW, name="Lead", stage="Assigned", **kw):
    phone = kw.pop("phone", f"98{next(_n):08d}")
    lead = Lead(id=str(uuid.uuid4()), org_id=org_id, contact_key=phone, phone=phone, name=name,
                assigned_to=owner, pipeline_stage=stage, assigned_at=kw.pop("assigned_at", now - timedelta(hours=1)),
                created_at=kw.pop("created_at", now - timedelta(hours=1)), **kw)
    db.add(lead)
    db.commit()
    return lead


def _log(db, lead, user, at, *, disposition=None, direction="outbound", seconds=30):
    row = CallLog(id=str(uuid.uuid4()), org_id=lead.org_id, telecaller_id=user.id, phone=lead.phone, lead_id=lead.id,
                  direction=direction, duration_seconds=seconds, called_at=at, device_call_id=uuid.uuid4().hex,
                  disposition=disposition)
    db.add(row)
    db.commit()
    return row


def _follow_up(db, lead, user, due):
    row = FollowUp(id=str(uuid.uuid4()), org_id=lead.org_id, lead_id=lead.id, telecaller_id=user.id, due_at=due)
    db.add(row)
    db.commit()
    return row


# -- queue ------------------------------------------------------------------

def test_queue_orders_the_five_buckets_and_explains_what_it_left_out(client, db_session):
    _, org = _register(client)
    me, _h = _telecaller(client, db_session, org)
    other, _ = _telecaller(client, db_session, org, "Omar")

    quiet = _lead(db_session, org, me.id, name="Quiet", assigned_at=NOW - timedelta(days=9))
    _log(db_session, quiet, me, NOW - timedelta(days=3))
    fresh = _lead(db_session, org, me.id, name="Fresh")
    hot = _lead(db_session, org, me.id, name="Hot", assigned_at=NOW - timedelta(days=9))
    _log(db_session, hot, me, NOW - timedelta(days=1))
    db_session.add(MemoryBubble(id="b1", contact_key=hot.contact_key, org_id=org, total_calls=1, running_verdict="Hot"))
    due = _lead(db_session, org, me.id, name="Due", assigned_at=NOW - timedelta(days=9))
    _log(db_session, due, me, NOW - timedelta(days=2))
    _follow_up(db_session, due, me, NOW - timedelta(minutes=5))
    again = _lead(db_session, org, me.id, name="Again", assigned_at=NOW - timedelta(days=9))
    _log(db_session, again, me, NOW - timedelta(days=2))
    for i, days in enumerate((5, 1)):
        db_session.add(LeadEnquiry(id=f"e{i}", org_id=org, lead_id=again.id, received_at=NOW - timedelta(days=days)))

    _lead(db_session, org, me.id, name="Blocked", dnd=True)
    later = _lead(db_session, org, me.id, name="Later")
    _follow_up(db_session, later, me, NOW + timedelta(days=1))
    wrong = _lead(db_session, org, me.id, name="Wrong", assigned_at=NOW - timedelta(days=9))
    _log(db_session, wrong, me, NOW - timedelta(days=3), disposition="wrong_number")
    _lead(db_session, org, me.id, name="Won", stage="Closed Won")
    _lead(db_session, org, other.id, name="Theirs")
    db_session.commit()

    q = call_queue.build_queue(db_session, me, now=NOW)

    assert [(i["name"], i["bucket"]) for i in q["items"]] == [
        ("Due", "due"), ("Hot", "hot"), ("Fresh", "new"), ("Again", "re_enquiry"), ("Quiet", "revisit")]
    assert q["skipped"] == {"do_not_call": 1, "scheduled_later": 1, "called_recently": 0, "wrong_number": 1, "no_phone": 0}
    assert q["total"] == 5 and all(i["detail"] for i in q["items"])


def test_a_lead_leaves_the_queue_once_called(client, db_session):
    _, org = _register(client)
    me, h = _telecaller(client, db_session, org)
    now = datetime.now(timezone.utc)
    lead = _lead(db_session, org, me.id, now=now)
    assert [i["lead_id"] for i in client.get("/api/telecaller/queue", headers=h).json()["items"]] == [lead.id]

    _log(db_session, lead, me, now)

    body = client.get("/api/telecaller/queue", headers=h).json()
    assert body["items"] == [] and body["skipped"]["called_recently"] == 1 and body["called_today"] == 1


def test_calling_window_is_advice_for_indian_orgs_only():
    class Org:
        default_country_code = None

    assert call_queue.calling_window(Org, NOW)["open"] is True
    assert call_queue.calling_window(Org, NOW.replace(hour=17))["open"] is False  # 22:30 IST
    Org.default_country_code = "1"
    assert call_queue.calling_window(Org, NOW.replace(hour=17)) == {"applies": False, "open": True, "label": None}


# -- outcomes ---------------------------------------------------------------

def test_an_outcome_completes_the_callback_that_was_due(client, db_session):
    _, org = _register(client)
    me, _h = _telecaller(client, db_session, org)
    lead = _lead(db_session, org, me.id)
    due, future = _follow_up(db_session, lead, me, NOW), _follow_up(db_session, lead, me, NOW + timedelta(days=5))
    log = _log(db_session, lead, me, NOW + timedelta(minutes=1))

    apply_disposition(db_session, call_log=log, actor=me, disposition="connected")
    db_session.commit()

    assert due.completed_at is not None and future.completed_at is None


@pytest.mark.parametrize("seconds,done", [(90, True), (0, False)])
def test_only_an_answered_call_without_an_outcome_completes_the_callback(client, db_session, seconds, done):
    _, org = _register(client)
    me, headers = _telecaller(client, db_session, org)
    lead = _lead(db_session, org, me.id)
    due = _follow_up(db_session, lead, me, NOW)
    entry = {"device_call_id": "d1", "phone": lead.phone, "direction": "outbound",
             "duration_seconds": seconds, "called_at": NOW.isoformat()}

    def sync():
        assert client.post("/api/call-log/sync", headers=headers, json={"entries": [entry]}).status_code == 200
        db_session.refresh(due)

    sync()
    assert (due.completed_at is not None) is done
    if done:
        # Reopened by hand: the phone sending the same call again leaves it be.
        due.completed_at = None
        db_session.commit()
        sync()
        assert due.completed_at is None
    else:
        # The phone reports the talk time a moment later.
        entry["duration_seconds"] = 30
        sync()
        assert due.completed_at is not None


def test_no_retry_is_scheduled_for_a_do_not_call_lead(client, db_session):
    _, org = _register(client)
    me, _h = _telecaller(client, db_session, org)
    lead = _lead(db_session, org, me.id, dnd=True)

    apply_disposition(db_session, call_log=_log(db_session, lead, me, NOW), actor=me, disposition="no_answer")
    db_session.commit()

    assert db_session.query(FollowUp).filter(FollowUp.lead_id == lead.id).count() == 0


# -- do not call ------------------------------------------------------------

def test_a_telecaller_can_add_but_not_lift_and_messages_are_then_blocked(client, db_session):
    fh, org = _register(client)
    me, h = _telecaller(client, db_session, org)
    lead = _lead(db_session, org, me.id)
    template = client.post("/api/whatsapp-templates", headers=fh, json={"name": "Hi", "body": "Hi {{lead_name}}"}).json()
    file = client.post("/api/files", headers=fh, json={"label": "Menu", "kind": "brochure", "url": "https://x.test/a"}).json()

    added = client.post(f"/api/dnd/lead/{lead.id}", headers=h)
    assert added.status_code == 201, added.text
    assert client.delete(f"/api/dnd/{added.json()['id']}", headers=h).status_code == 403

    share = client.post(f"/api/whatsapp-templates/{template['id']}/share", headers=h, json={"lead_id": lead.id})
    brochure = client.post(f"/api/leads/{lead.id}/file-shares", headers=h, json={"file_id": file["id"]})
    assert (share.status_code, brochure.status_code) == (409, 409)
    assert "whatsapp_url" not in share.text + brochure.text


def test_cannot_suppress_another_orgs_lead(client, db_session):
    _, org = _register(client)
    _, other_org = _register(client, "Rival")
    _me, h = _telecaller(client, db_session, org)
    theirs = _lead(db_session, other_org)
    assert client.post(f"/api/dnd/lead/{theirs.id}", headers=h).status_code == 404


# -- escalations ------------------------------------------------------------

def _breach(client, db):
    fh, org = _register(client)
    me, h = _telecaller(client, db, org)
    now = datetime.now(timezone.utc)
    lead = _lead(db, org, me.id, now=now, assigned_at=now - timedelta(hours=2))
    run_escalation_sweep(db, now=now, org_ids=[org])
    return fh, h, org, me, lead, now


def test_reading_an_escalation_does_not_close_it(client, db_session):
    fh, _h, org, me, lead, now = _breach(client, db_session)
    client.post("/api/notifications/read-all", headers=fh)
    db_session.query(Notification).filter(Notification.org_id == org).update({"read_at": now})
    db_session.commit()

    run_escalation_sweep(db_session, now=now + timedelta(minutes=5), org_ids=[org])
    body = client.get("/api/escalations", headers=fh).json()

    assert body["total"] == 1 and body["open_counts"]["speed_to_lead"] == 1
    row = body["escalations"][0]
    assert (row["lead_id"], row["telecaller_name"], row["resolved_at"]) == (lead.id, "Tara", None)
    assert client.get("/api/escalations", headers=fh, params={"telecaller_id": me.id}).json()["total"] == 1
    assert client.get("/api/escalations", headers=fh, params={"telecaller_id": "nobody"}).json()["total"] == 0


def test_a_dismissed_escalation_stays_closed(client, db_session):
    fh, h, org, _me, _lead_, now = _breach(client, db_session)
    eid = client.get("/api/escalations", headers=fh).json()["escalations"][0]["id"]
    assert client.post(f"/api/escalations/{eid}/resolve", headers=h).status_code == 403
    assert client.post(f"/api/escalations/{eid}/resolve", headers=fh).status_code == 200

    run_escalation_sweep(db_session, now=now + timedelta(minutes=5), org_ids=[org])

    assert client.get("/api/escalations", headers=fh).json()["total"] == 0
    closed = client.get("/api/escalations", headers=fh, params={"state": "closed"}).json()["escalations"]
    assert [c["resolved_by"] for c in closed] == ["Fay"]


def test_escalations_are_private_to_the_org(client, db_session):
    fh, *_ = _breach(client, db_session)
    eid = client.get("/api/escalations", headers=fh).json()["escalations"][0]["id"]
    rival, _org = _register(client, "Rival")
    assert client.get("/api/escalations", headers=rival, params={"state": "all"}).json()["total"] == 0
    assert client.post(f"/api/escalations/{eid}/resolve", headers=rival).status_code == 404


# -- calls list -------------------------------------------------------------

def test_calls_list_pages_names_and_filters(client, db_session):
    fh, org = _register(client)
    me, h = _telecaller(client, db_session, org)
    omar, _ = _telecaller(client, db_session, org, "Omar")
    for i in range(3):
        cid = f"c{i}-{org}"
        db_session.add(AudioCall(call_id=cid, org_id=org, telecaller_id=me.id if i else omar.id,
                                 timestamp=NOW - timedelta(hours=i), transcript={}, audio_file_url="local://x"))
    db_session.commit()
    db_session.add(CallLog(id="cl", org_id=org, telecaller_id=omar.id, phone="9800000001", direction="outbound",
                           duration_seconds=9, called_at=NOW, audio_call_id=f"c0-{org}", disposition="connected"))
    db_session.commit()

    body = client.get("/api/calls/list", headers=fh, params={"limit": 2}).json()
    assert body["total"] == 3 and [c["telecaller_name"] for c in body["calls"]] == ["Omar", "Tara"]
    assert body["calls"][0]["disposition"] == "connected"
    assert client.get("/api/calls/list", headers=fh, params={"telecaller_id": me.id}).json()["total"] == 2
    rival, _ = _register(client, "Rival")
    assert client.get("/api/calls/list", headers=rival).json()["total"] == 0


# -- digest -----------------------------------------------------------------

def test_digest_counts_yesterday_and_is_sent_once(client, db_session, pushes):
    fh, org = _register(client)
    me, _h = _telecaller(client, db_session, org)
    yesterday = NOW - timedelta(days=1)
    lead = _lead(db_session, org, me.id, created_at=yesterday)
    _log(db_session, lead, me, yesterday)
    _log(db_session, lead, me, yesterday, seconds=0)
    _lead(db_session, org, me.id, stage="Closed Won", deal_value=125000, closed_at=yesterday, created_at=NOW - timedelta(days=9))

    data = digest.compute(db_session, org, now=NOW)
    assert data["yesterday"] == "Yesterday: 1 new lead, 2 calls (1 answered), 1 deal won for ₹1,25,000."

    assert run_daily_digest(db_session, now=NOW)["sent"] == 1
    assert run_daily_digest(db_session, now=NOW + timedelta(minutes=5))["sent"] == 0
    assert len(pushes) == 1
    assert client.get("/api/digest", headers=fh).status_code == 200


def test_digest_can_be_switched_off(client, db_session, pushes):
    fh, org = _register(client)
    _lead(db_session, org, created_at=NOW - timedelta(days=1))
    assert client.patch("/api/auth/org", headers=fh, json={"alert_config": {"digest_enabled": 0}}).status_code == 200
    db_session.expire_all()
    assert run_daily_digest(db_session, now=NOW)["sent"] == 0 and pushes == []


# -- ask --------------------------------------------------------------------

def test_every_suggested_question_is_answered(client, db_session):
    fh, _org = _register(client)
    for question in client.get("/api/ask/suggestions", headers=fh).json()["suggestions"]:
        body = client.post("/api/ask", headers=fh, json={"question": question}).json()
        assert body["matched"] and body["answer"], question


def test_ask_gives_real_numbers_admits_defeat_and_is_founder_only(client, db_session):
    fh, org = _register(client)
    me, h = _telecaller(client, db_session, org)
    lead = _lead(db_session, org, me.id)
    _log(db_session, lead, me, NOW - timedelta(hours=1))
    _, rival = _register(client, "Rival")
    _lead(db_session, rival, name="Secret")

    calls = ask.ask(db_session, org, "how many calls did each telecaller make this week?", now=NOW)
    assert calls["rows"] == [["Tara", 1, 1]]
    assert ask.ask(db_session, org, "which leads have never been called?", now=NOW)["total_rows"] == 0
    miss = client.post("/api/ask", headers=fh, json={"question": "what is the weather"}).json()
    assert miss["matched"] is False and miss["suggestions"]
    assert client.post("/api/ask", headers=h, json={"question": "revenue"}).status_code == 403


@pytest.mark.parametrize("text,start,end", [
    ("today", "2026-12-23", "2026-12-23"), ("yesterday", "2026-12-22", "2026-12-23"),
    ("last week", "2026-12-14", "2026-12-21"), ("last month", "2026-11-01", "2026-12-01"),
    ("last 7 days", "2026-12-16", "2026-12-23"),
])
def test_ask_periods_are_ist(text, start, end):
    s, e, _ = ask.period_for(text, NOW)
    assert (s.astimezone(ask.IST).date().isoformat(), e.astimezone(ask.IST).date().isoformat()) == (start, end)


# -- brief ------------------------------------------------------------------

def test_the_brief_is_told_about_activity_between_calls(client, db_session):
    from app.services.memory import recent_activity_text
    from app.services.touchpoints import record_touchpoint
    from app.utils.precall_brief import PreCallBriefGenerator

    _, org = _register(client)
    lead = _lead(db_session, org)
    record_touchpoint(db_session, org_id=org, lead_id=lead.id, kind="file_opened", summary="Opened Hair brochure",
                      channel="link", occurred_at=NOW)
    db_session.commit()
    text = recent_activity_text(db_session, org, lead)
    assert text == "Opened Hair brochure (23 Dec)"
    messages = PreCallBriefGenerator._messages(PreCallBriefGenerator.__new__(PreCallBriefGenerator),
                                               "Asha", None, None, None, None, text)
    assert "Opened Hair brochure" in messages[-1]["content"]


# -- assignment rules actually run on new leads -------------------------------

def _rule(client, h, **kw):
    res = client.post("/api/automation-rules", headers=h, json={"name": "r", **kw})
    assert res.status_code == 201, res.text
    return res.json()


def _new_lead(client, h, source, phone):
    res = client.post("/api/leads", headers=h, json={"name": "Asha", "phone": phone, "source": source})
    assert res.status_code == 201, res.text


def test_a_source_rule_decides_who_gets_a_new_lead(client, db_session):
    fh, org = _register(client)
    tara, th = _telecaller(client, db_session, org)
    omar, _ = _telecaller(client, db_session, org, "Omar")
    _rule(client, fh, match={"source": "Meta Ads"}, action={"type": "assign", "mode": "specific", "user_id": omar.id})
    owner = lambda p: db_session.query(Lead).filter(Lead.org_id == org, Lead.phone == p).one().assigned_to  # noqa: E731

    for i in range(3):
        _new_lead(client, fh, "Meta Ads", f"980000100{i}")
        assert owner(f"980000100{i}") == omar.id
    _new_lead(client, fh, "Walk-in", "9800001009")
    assert owner("9800001009") == tara.id  # no rule matched: least loaded, as before
    _new_lead(client, th, "Meta Ads", "9800001010")
    assert owner("9800001010") == tara.id  # a telecaller keeps the lead they typed in


def test_a_lead_parked_by_a_rule_is_handed_out_later_with_rechurn_off(client, db_session):
    from app.workers.tasks_ops import run_rechurn_sweep

    fh, org = _register(client)
    tara, _h = _telecaller(client, db_session, org)
    now = datetime.now(timezone.utc)
    closed_day = (now.astimezone(ask.IST).weekday() + 3) % 7
    rule = _rule(client, fh, action={"type": "assign", "mode": "round_robin"},
                 guards={"working_hours": {"start": "00:00", "end": "23:59", "days": [closed_day]}})
    _new_lead(client, fh, "Web", "9800002001")
    old = _lead(db_session, org, None, name="Old unassigned", stage="New")
    parked = db_session.query(Lead).filter(Lead.phone == "9800002001").one()
    assert parked.assigned_to is None

    run_rechurn_sweep(db_session, now=now, org_ids=[org])
    assert parked.assigned_to is None
    client.patch(f"/api/automation-rules/{rule['id']}", headers=fh, json={"guards": {}})
    db_session.expire_all()
    assert run_rechurn_sweep(db_session, now=now, org_ids=[org])["pool_assigned"] == 1

    assert parked.assigned_to == tara.id and old.assigned_to is None


def test_a_follow_up_scheduled_by_contact_key_is_stored_against_the_lead(client, db_session):
    """The app only knows a lead by contact_key; those requests used to 404."""
    _, org_id = _register(client)
    user, headers = _telecaller(client, db_session, org_id)
    lead = _lead(db_session, org_id, user.id)
    other_headers, other_org = _register(client, org="Other")
    theirs = _lead(db_session, other_org)
    due = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()

    made = client.post("/api/follow-ups", headers=headers, json={"lead_id": lead.contact_key, "due_at": due})
    assert made.status_code == 201, made.text
    assert made.json()["lead_id"] == lead.id
    refused = client.post("/api/follow-ups", headers=headers, json={"lead_id": theirs.contact_key, "due_at": due})
    assert refused.status_code == 404


def test_a_follow_up_resent_hours_later_is_not_duplicated(client, db_session):
    from app.models import FollowUp

    _, org_id = _register(client)
    user, headers = _telecaller(client, db_session, org_id)
    lead = _lead(db_session, org_id, user.id)
    due = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    body = {"lead_id": lead.contact_key, "due_at": due, "note": "Send prices"}

    first = client.post("/api/follow-ups", headers=headers, json=body).json()
    db_session.query(FollowUp).filter(FollowUp.id == first["id"]).update(
        {"created_at": datetime.now(timezone.utc) - timedelta(hours=5)}
    )
    db_session.commit()
    again = client.post("/api/follow-ups", headers=headers, json=body).json()
    assert again["id"] == first["id"]
    other = client.post("/api/follow-ups", headers=headers, json={**body, "note": "Something else"}).json()
    assert other["id"] != first["id"]


def test_nobody_is_chased_to_call_someone_on_the_do_not_call_list(client, db_session):
    headers, org_id = _register(client)
    user, tc_headers = _telecaller(client, db_session, org_id)
    now = datetime.now(timezone.utc)
    lead = _lead(db_session, org_id, user.id, now=now)
    missed = _log(db_session, lead, user, now - timedelta(hours=1), direction="missed")
    quiet = _lead(db_session, org_id, user.id, now=now)

    run_escalation_sweep(db_session, now=now)
    before = client.get("/api/escalations", headers=headers).json()
    assert before["total"] >= 2

    for row in (lead, quiet):
        assert client.post(f"/api/dnd/lead/{row.id}", headers=tc_headers).status_code in (200, 201)
    run_escalation_sweep(db_session, now=now + timedelta(minutes=1))
    assert client.get("/api/escalations", headers=headers).json()["total"] == 0
    run_escalation_sweep(db_session, now=now + timedelta(minutes=2))
    assert client.get("/api/escalations", headers=headers).json()["total"] == 0
    assert missed.id
