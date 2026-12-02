"""R16 — speed-to-lead and source ROI (docs/PRD_P1_DIFFERENTIATORS.md §R16)."""

import uuid
from datetime import date, datetime, timedelta, timezone

from app.models import CallLog, CampaignSpend, Lead, Organization, User
from app.services import source_roi
from app.utils.security import hash_password

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)


def _org(db):
    org = Organization(id=str(uuid.uuid4()), name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")
    db.add(org)
    db.commit()
    return org


def _user(db, org_id, name="Priya"):
    u = User(id=str(uuid.uuid4()), org_id=org_id, email=f"{uuid.uuid4().hex[:8]}@example.com",
             hashed_password=hash_password("Password123!"), name=name, role="telecaller", is_active=True)
    db.add(u)
    db.commit()
    return u


def _lead(db, org_id, *, phone, source="Meta Ads", assigned_to=None, assigned_at=None,
          stage="New", deal_value=None, closed_at=None, created_at=NOW):
    lead = Lead(id=str(uuid.uuid4()), org_id=org_id, contact_key=phone, name="L", phone=phone,
                source=source, assigned_to=assigned_to, assigned_at=assigned_at, pipeline_stage=stage,
                deal_value=deal_value, closed_at=closed_at, created_at=created_at)
    db.add(lead)
    db.commit()
    return lead


def _call(db, org_id, tc_id, *, phone, at, lead_id=None):
    db.add(CallLog(id=str(uuid.uuid4()), org_id=org_id, telecaller_id=tc_id, phone=phone,
                   direction="outbound", duration_seconds=30, called_at=at, lead_id=lead_id,
                   device_call_id=uuid.uuid4().hex))
    db.commit()


def test_time_to_first_call_counts_from_assignment_not_creation(db_session):
    org = _org(db_session)
    tc = _user(db_session, org.id)
    lead = _lead(db_session, org.id, phone="9000000001", assigned_to=tc.id,
                 assigned_at=NOW, created_at=NOW - timedelta(days=2))
    # A call BEFORE assignment doesn't count; the one 12 minutes after does.
    _call(db_session, org.id, tc.id, phone="9000000001", at=NOW - timedelta(hours=1))
    _call(db_session, org.id, tc.id, phone="+91 90000 00001", at=NOW + timedelta(minutes=12))

    minutes = source_roi.first_call_minutes(db_session, org.id, [lead])

    assert minutes[lead.id] == 12.0


def test_never_assigned_leads_are_excluded_and_uncalled_are_counted(db_session):
    org = _org(db_session)
    tc = _user(db_session, org.id)
    _lead(db_session, org.id, phone="9000000002")  # never assigned
    called = _lead(db_session, org.id, phone="9000000003", assigned_to=tc.id, assigned_at=NOW)
    _lead(db_session, org.id, phone="9000000004", assigned_to=tc.id, assigned_at=NOW, source="Google Ads")
    _call(db_session, org.id, tc.id, phone="9000000003", at=NOW + timedelta(minutes=5), lead_id=called.id)

    result = source_roi.speed_to_lead(db_session, org.id, NOW - timedelta(days=1), NOW + timedelta(days=1))

    assert result["overall"]["leads"] == 2
    assert result["overall"]["called"] == 1
    assert result["overall"]["uncalled"] == 1
    assert result["overall"]["median_minutes"] == 5.0
    by_source = {r["source"]: r for r in result["by_source"]}
    assert by_source["Google Ads"]["uncalled"] == 1
    assert result["by_telecaller"][0]["name"] == "Priya"


def test_manual_spend_is_prorated_to_the_range(db_session):
    org = _org(db_session)
    db_session.add(CampaignSpend(id=str(uuid.uuid4()), org_id=org.id, source="Meta Ads",
                                 period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), amount=30000))
    db_session.commit()

    spent = source_roi.ManualSpendSource(db_session).spend_by_source(org.id, date(2026, 11, 1), date(2026, 11, 10))

    assert spent == {"meta ads": 10000}


def test_roi_reads_spend_only_through_the_interface(db_session):
    org = _org(db_session)
    for i in range(4):
        _lead(db_session, org.id, phone=f"90000001{i}", source="meta ads ", stage="Closed Won",
              deal_value=20000, closed_at=NOW)

    class FakeApiSource:
        name = "fake-api"

        def spend_by_source(self, org_id, start, end):
            return {"meta ads": 40000}

    result = source_roi.source_roi(db_session, org.id, date(2026, 11, 1), date(2026, 11, 30), spend=FakeApiSource())

    row = result["sources"][0]
    assert result["spend_source"] == "fake-api"
    assert row["leads"] == 4 and row["closed_won"] == 4
    assert row["cost_per_lead"] == 10000
    assert row["cost_per_close"] == 10000
    assert row["roas"] == 2.0


def test_too_few_closes_says_not_enough_data(db_session):
    org = _org(db_session)
    _lead(db_session, org.id, phone="9000000200", source="Google Ads", stage="Closed Won",
          deal_value=50000, closed_at=NOW)
    db_session.add(CampaignSpend(id=str(uuid.uuid4()), org_id=org.id, source="Google Ads",
                                 period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), amount=9000))
    db_session.commit()

    row = source_roi.source_roi(db_session, org.id, date(2026, 11, 1), date(2026, 11, 30))["sources"][0]

    assert row["cost_per_close"] is None
    assert row["cost_per_close_status"] == "not_enough_data"
    assert row["cost_per_lead"] == 9000


def _founder(client):
    f = client.post("/api/auth/register", json={
        "org_name": "Glow", "name": "F", "email": "f@example.com", "password": "FounderPass123!"}).json()
    return {"Authorization": f"Bearer {f['access_token']}"}


def test_spend_api_is_audit_stamped_and_editable(client):
    h = _founder(client)
    res = client.post("/api/ad-spend", headers=h, json={
        "source": "Meta Ads", "campaign_label": "Nov hair", "period_start": "2026-11-01",
        "period_end": "2026-11-30", "amount": 25000})
    assert res.status_code == 201, res.text
    row = res.json()
    assert row["entered_by"] == "F"

    edited = client.patch(f"/api/ad-spend/{row['id']}", headers=h, json={"amount": 26000}).json()
    assert edited["amount"] == 26000 and edited["updated_at"]

    bad = client.post("/api/ad-spend", headers=h, json={
        "source": "Meta Ads", "period_start": "2026-11-30", "period_end": "2026-11-01", "amount": 1})
    assert bad.status_code == 422

    roi = client.get("/api/ad-spend/roi?start=2026-11-01&end=2026-11-30", headers=h).json()
    assert roi["totals"]["spend"] == 26000
    assert client.get("/api/ad-spend/speed-to-lead", headers=h).status_code == 200
