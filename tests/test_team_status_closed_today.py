"""The Performance Matrix's "Deals Closed Today" card.

The page's own subtitle is "who is working and how today is going", and the
card pairs a count with a rupee figure. Those two came from different places:
the count from `closed_won` (every lead the telecaller has EVER closed) and the
money from `revenue_today`. A team that closed a big deal last month and
nothing today read as "1 deal · 0" — a number that cannot be true of any single
day.
"""

import uuid
from datetime import datetime, timedelta, timezone

from app.models import Lead


def _founder(client, email="founder@example.com"):
    return client.post(
        "/api/auth/register",
        json={"org_name": "Acme", "name": "Founder", "email": email, "password": "FounderPass123!"},
    ).json()


def _headers(f):
    return {"Authorization": f"Bearer {f['access_token']}"}


def _telecaller(client, headers, email="tc@example.com"):
    return client.post(
        "/api/team/invite", headers=headers,
        json={"email": email, "name": "Priya", "role": "telecaller"},
    ).json()["member"]


def _closed_lead(db, org_id, tc_id, *, value, closed_at):
    lead = Lead(
        id=str(uuid.uuid4()), org_id=org_id, assigned_to=tc_id,
        name="Someone", contact_key=uuid.uuid4().hex[:10], phone="9000000000",
        pipeline_stage="Closed Won", deal_value=value, closed_at=closed_at,
    )
    db.add(lead)
    db.commit()
    return lead


def _row(client, headers, tc_id):
    body = client.get("/api/telecallers/status", headers=headers).json()
    return next(t for t in body["telecallers"] if t["id"] == tc_id)


def test_a_deal_closed_last_month_is_not_closed_today(client, db_session):
    founder = _founder(client)
    headers = _headers(founder)
    tc = _telecaller(client, headers)
    _closed_lead(
        db_session, founder["user"]["org_id"], tc["id"],
        value=400000, closed_at=datetime.now(timezone.utc) - timedelta(days=35),
    )

    row = _row(client, headers, tc["id"])
    assert row["closed_today"] == 0
    assert row["revenue_today"] == 0
    # Still counted where it belongs: their all-time total.
    assert row["closed_won"] == 1


def test_the_count_and_the_money_come_from_the_same_deals(client, db_session):
    founder = _founder(client)
    headers = _headers(founder)
    tc = _telecaller(client, headers)
    org_id = founder["user"]["org_id"]

    now = datetime.now(timezone.utc)
    _closed_lead(db_session, org_id, tc["id"], value=60000, closed_at=now)
    _closed_lead(db_session, org_id, tc["id"], value=90000, closed_at=now)
    _closed_lead(db_session, org_id, tc["id"], value=920000, closed_at=now - timedelta(days=14))

    row = _row(client, headers, tc["id"])
    assert row["closed_today"] == 2
    assert row["revenue_today"] == 150000
    assert row["closed_won"] == 3, "all-time must still include the older deal"
