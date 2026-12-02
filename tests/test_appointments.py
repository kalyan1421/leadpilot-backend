"""R14 — visit scheduler. Pins every acceptance criterion in
docs/PRD_P1_DIFFERENTIATORS.md §R14, above all: a booking never touches
lifetime value or last_visit_at until it is attended."""

from datetime import datetime, timedelta, timezone

from app.models import ClientVisit, Lead
from app.services.appointments import send_due_reminders


def _founder(client, email="founder@example.com"):
    return client.post(
        "/api/auth/register",
        json={"org_name": "Glow Clinic", "name": "Founder", "email": email, "password": "FounderPass123!"},
    ).json()


def _h(f):
    return {"Authorization": f"Bearer {f['access_token']}"}


def _lead(client, headers, db_session, phone="9000000001", client_flag=False):
    created = client.post("/api/leads", headers=headers, json={"name": "Anjali Rao", "phone": phone}).json()
    lead = db_session.query(Lead).filter(Lead.contact_key == created["contact_key"]).first()
    if client_flag:
        client.patch(f"/api/leads/{lead.id}/details", headers=headers, json={"is_client": True})
        db_session.refresh(lead)
    return lead


def _iso(dt):
    return dt.isoformat()


def _book(client, headers, lead_id, when):
    res = client.post(f"/api/leads/{lead_id}/appointments", headers=headers, json={"scheduled_at": _iso(when)})
    assert res.status_code == 201, res.text
    return res.json()


def test_a_prospect_can_be_booked(client, db_session):
    headers = _h(_founder(client))
    lead = _lead(client, headers, db_session)
    assert lead.client_since is None

    body = _book(client, headers, lead.id, datetime.now(timezone.utc) + timedelta(days=2))

    assert body["visits"] == []
    assert [a["status"] for a in body["appointments"]] == ["scheduled"]


def test_a_scheduled_visit_changes_neither_lifetime_value_nor_last_visit(client, db_session):
    headers = _h(_founder(client))
    lead = _lead(client, headers, db_session, client_flag=True)
    past = datetime.now(timezone.utc) - timedelta(days=10)
    client.post(f"/api/leads/{lead.id}/visits", headers=headers, json={"visited_at": _iso(past), "amount": 5000})
    before = client.get(f"/api/leads/{lead.id}/visits", headers=headers).json()

    _book(client, headers, lead.id, datetime.now(timezone.utc) + timedelta(days=3))
    after = client.get(f"/api/leads/{lead.id}/visits", headers=headers).json()

    assert after["lifetime_value"] == before["lifetime_value"] == 5000
    assert after["last_visit_at"] == before["last_visit_at"]
    assert after["visit_count"] == 1

    # The founder board's money query (leads_board._money_by_lead) too.
    from app.services.leads_board import _money_by_lead

    money = _money_by_lead(db_session, lead.org_id, [lead.id])[lead.id]
    assert money["lifetime_value"] == 5000
    assert money["last_visit_at"].replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc)


def test_marking_attended_enters_revenue_once_and_makes_a_client(client, db_session):
    headers = _h(_founder(client))
    lead = _lead(client, headers, db_session)
    booked = _book(client, headers, lead.id, datetime.now(timezone.utc) + timedelta(hours=30))
    visit_id = booked["appointments"][0]["id"]

    res = client.post(
        f"/api/visits/{visit_id}/status", headers=headers,
        json={"status": "attended", "amount": 12000, "services": [{"name": "Consultation", "price": 12000}]},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["lifetime_value"] == 12000
    assert body["visits"][0]["services"][0]["name"] == "Consultation"
    db_session.refresh(lead)
    assert lead.client_since is not None

    # Re-posting attended is a no-op, not a second charge.
    again = client.post(f"/api/visits/{visit_id}/status", headers=headers, json={"status": "attended", "amount": 999})
    assert again.status_code == 200
    assert again.json()["lifetime_value"] == 12000


def test_no_show_is_distinct_from_cancelled_and_reportable(client, db_session):
    headers = _h(_founder(client))
    lead = _lead(client, headers, db_session)
    when = datetime.now(timezone.utc) + timedelta(days=1)
    a = _book(client, headers, lead.id, when)["appointments"][0]["id"]
    b = _book(client, headers, lead.id, when + timedelta(hours=1))["appointments"][1]["id"]

    client.post(f"/api/visits/{a}/status", headers=headers, json={"status": "no_show"})
    client.post(f"/api/visits/{b}/status", headers=headers, json={"status": "cancelled"})

    listing = client.get("/api/appointments", headers=headers).json()
    statuses = sorted(x["status"] for x in listing["appointments"])
    assert statuses == ["cancelled", "no_show"]
    assert listing["last_30_days"]["no_show"] == 1
    assert listing["last_30_days"]["cancelled"] == 1


def test_illegal_transitions_are_rejected(client, db_session):
    headers = _h(_founder(client))
    lead = _lead(client, headers, db_session)
    vid = _book(client, headers, lead.id, datetime.now(timezone.utc) + timedelta(days=1))["appointments"][0]["id"]
    client.post(f"/api/visits/{vid}/status", headers=headers, json={"status": "cancelled"})

    res = client.post(f"/api/visits/{vid}/status", headers=headers, json={"status": "attended"})

    assert res.status_code == 409


def test_a_booking_cannot_carry_money_before_it_is_attended(client, db_session):
    headers = _h(_founder(client))
    lead = _lead(client, headers, db_session)
    vid = _book(client, headers, lead.id, datetime.now(timezone.utc) + timedelta(days=1))["appointments"][0]["id"]

    assert client.patch(f"/api/visits/{vid}", headers=headers, json={"amount": 500}).status_code == 409
    res = client.post(f"/api/visits/{vid}/status", headers=headers, json={"status": "confirmed", "amount": 500})
    assert res.status_code == 422


def test_booking_in_the_past_is_refused(client, db_session):
    headers = _h(_founder(client))
    lead = _lead(client, headers, db_session)
    res = client.post(
        f"/api/leads/{lead.id}/appointments", headers=headers,
        json={"scheduled_at": _iso(datetime.now(timezone.utc) - timedelta(days=1))},
    )
    assert res.status_code == 422


def test_existing_rows_read_as_attended(db_session, client):
    headers = _h(_founder(client))
    lead = _lead(client, headers, db_session, client_flag=True)
    res = client.post(f"/api/leads/{lead.id}/visits", headers=headers, json={"amount": 100})
    assert res.json()["visits"][0]["status"] == "attended"


def test_reminders_fire_once_each_and_stop_when_cancelled(client, db_session):
    headers = _h(_founder(client))
    lead = _lead(client, headers, db_session)
    now = datetime.now(timezone.utc)
    vid = _book(client, headers, lead.id, now + timedelta(hours=30))["appointments"][0]["id"]
    sent = []
    push = lambda db, uid, **kw: sent.append(kw["title"])  # noqa: E731

    # 30h out: nothing yet.
    assert send_due_reminders(db_session, now=now, push=push) == {"24h": 0, "2h": 0}
    # 23h before: the 24h reminder, once.
    t24 = now + timedelta(hours=7)
    assert send_due_reminders(db_session, now=t24, push=push)["24h"] == 1
    assert send_due_reminders(db_session, now=t24 + timedelta(minutes=5), push=push)["24h"] == 0
    # 1h50m before: the 2h reminder, once.
    t2 = now + timedelta(hours=28, minutes=10)
    assert send_due_reminders(db_session, now=t2, push=push)["2h"] == 1
    assert send_due_reminders(db_session, now=t2, push=push)["2h"] == 0
    assert len(sent) == 2 and "tomorrow" in sent[0]

    # A cancelled booking gets nothing further.
    vid2 = _book(client, headers, lead.id, now + timedelta(hours=40))["appointments"][-1]["id"]
    client.post(f"/api/visits/{vid2}/status", headers=headers, json={"status": "cancelled"})
    assert send_due_reminders(db_session, now=now + timedelta(hours=17), push=push) == {"24h": 0, "2h": 0}
    assert db_session.get(ClientVisit, vid).status == "scheduled"


def test_a_booking_inside_24h_skips_the_tomorrow_reminder(client, db_session):
    headers = _h(_founder(client))
    lead = _lead(client, headers, db_session)
    now = datetime.now(timezone.utc)
    _book(client, headers, lead.id, now + timedelta(hours=3))
    sent = []

    result = send_due_reminders(db_session, now=now + timedelta(minutes=1), push=lambda db, uid, **kw: sent.append(kw))

    assert result == {"24h": 0, "2h": 0}
