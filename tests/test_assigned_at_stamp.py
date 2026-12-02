"""Every way a lead gets an owner stamps assigned_at (R4/R5/R16 depend on it)."""

import uuid
from datetime import datetime, timedelta, timezone

from app.models import Lead, Organization


def _org(db):
    org = Organization(id=str(uuid.uuid4()), name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")
    db.add(org)
    db.commit()
    return org


def test_manual_create_with_owner_stamps_assigned_at(client, db_session):
    f = client.post("/api/auth/register", json={
        "org_name": "Glow", "name": "F", "email": "f@example.com", "password": "FounderPass123!"}).json()
    h = {"Authorization": f"Bearer {f['access_token']}"}
    client.post("/api/team/invite", headers=h, json={"email": "tc@example.com", "name": "TC", "role": "telecaller"})

    created = client.post("/api/leads", headers=h, json={"name": "A", "phone": "9000000001"}).json()

    lead = db_session.query(Lead).filter(Lead.contact_key == created["contact_key"]).one()
    assert lead.assigned_to is not None
    assert lead.assigned_at is not None


def test_reassignment_restamps_and_unassign_clears(db_session):
    org = _org(db_session)
    past = datetime.now(timezone.utc) - timedelta(days=3)
    lead = Lead(id=str(uuid.uuid4()), org_id=org.id, contact_key="k1", name="A", phone="1",
                assigned_to=None)
    db_session.add(lead)
    db_session.commit()
    assert lead.assigned_at is None

    lead.assigned_to = "u1"
    db_session.commit()
    first = lead.assigned_at
    assert first is not None

    db_session.expire(lead)
    lead.assigned_to = "u2"
    db_session.commit()
    assert lead.assigned_at is not None and lead.assigned_at >= first.replace(tzinfo=lead.assigned_at.tzinfo)

    lead.assigned_to = None
    db_session.commit()
    assert lead.assigned_at is None

    explicit = Lead(id=str(uuid.uuid4()), org_id=org.id, contact_key="k2", name="B", phone="2",
                    assigned_at=past, assigned_to="u1")
    db_session.add(explicit)
    db_session.commit()
    assert explicit.assigned_at.replace(tzinfo=timezone.utc) == past
