"""Covers app/api/dnd.py and app/services/dnd.py — the consent floor that ships
with capture (PRD_P0_PARITY R24a).

The claims under test are the ones that make a suppression trustworthy: it is
keyed on the same normalised phone form as `contact_key` so formatting cannot
defeat it, it survives re-capture, and it never destroys the lead or its
history.
"""

import json
import uuid

from app.models import Lead, LeadEnquiry, Notification, OrgDndEntry, User
from app.services import lead_sources as sources_service
from app.utils.security import create_access_token, hash_password


def _founder(client, email="founder@example.com", org_name="Acme"):
    res = client.post(
        "/api/auth/register",
        json={"org_name": org_name, "name": "Founder", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    return {"Authorization": f"Bearer {body['access_token']}"}, body["user"]["org_id"]


def _telecaller_headers(db_session, org_id):
    user = User(
        id=str(uuid.uuid4()), org_id=org_id, email=f"{uuid.uuid4().hex[:8]}@example.com",
        hashed_password=hash_password("TelecallerPass123!"), name="TC",
        role="telecaller", is_active=True,
    )
    db_session.add(user)
    db_session.commit()
    return {"Authorization": f"Bearer {create_access_token({'sub': user.id, 'org_id': org_id, 'role': 'telecaller'})}"}


def _make_source(client, headers):
    res = client.post("/api/lead-sources", headers=headers, json={"label": "Website form"})
    assert res.status_code == 201, res.text
    return res.json()


def _capture(client, source, payload):
    body = json.dumps(payload).encode()
    return client.post(source["ingest_path"], content=body, headers={
        sources_service.SIGNATURE_HEADER: sources_service.sign(source["secret"], body)})


def _add_lead(client, headers, name="Anita Rao", phone="9876543210"):
    res = client.post("/api/leads", headers=headers, json={"name": name, "phone": phone})
    assert res.status_code in (200, 201), res.text
    return res.json()


def test_adding_a_number_flags_the_lead_without_touching_it(client, db_session):
    headers, _ = _founder(client)
    _add_lead(client, headers)

    res = client.post("/api/dnd", headers=headers,
                      json={"phone": "9876543210", "reason": "Asked not to be called"})
    assert res.status_code == 201, res.text
    assert res.json()["created"] is True

    lead = db_session.query(Lead).one()
    assert lead.dnd is True
    # Suppressed, not hidden and not destroyed: hiding it invites someone to
    # re-add the number from another source and call it in good faith.
    assert lead.deleted_at is None
    assert lead.name == "Anita Rao"


def test_the_list_is_keyed_on_the_same_normalisation_as_contact_key(client, db_session):
    headers, _ = _founder(client)
    client.post("/api/dnd", headers=headers, json={"phone": "+91 98765 43210"})

    entry = db_session.query(OrgDndEntry).one()
    assert entry.phone == "9876543210"

    # A lead added afterwards in a different format is still suppressed.
    _add_lead(client, headers, phone="09876543210")
    assert db_session.query(Lead).one().dnd is True


def test_a_captured_lead_arrives_already_suppressed(client, db_session):
    headers, _ = _founder(client)
    source = _make_source(client, headers)
    client.post("/api/dnd", headers=headers, json={"phone": "9876543210"})

    res = _capture(client, source, {"name": "Anita", "phone": "+919876543210"})
    assert res.status_code == 200, res.text
    assert res.json()["dnd"] is True
    assert db_session.query(Lead).one().dnd is True


def test_dnd_survives_a_re_enquiry(client, db_session):
    """R24a: a fresh enquiry is not consent. If filling in a form again cleared
    the flag, a suppressed number would become callable by accident."""
    headers, _ = _founder(client)
    source = _make_source(client, headers)
    _capture(client, source, {"name": "Anita", "phone": "9876543210"})
    client.post("/api/dnd", headers=headers, json={"phone": "9876543210"})

    res = _capture(client, source, {"name": "Anita", "phone": "9876543210"})
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "re_enquiry"

    lead = db_session.query(Lead).one()
    assert lead.dnd is True
    assert db_session.query(LeadEnquiry).count() == 2     # the enquiry is still logged


def test_dnd_survives_an_archived_leads_revival(client, db_session):
    from datetime import datetime, timezone

    headers, _ = _founder(client)
    source = _make_source(client, headers)
    _capture(client, source, {"name": "Anita", "phone": "9876543210"})
    client.post("/api/dnd", headers=headers, json={"phone": "9876543210"})

    lead = db_session.query(Lead).one()
    lead.deleted_at = datetime.now(timezone.utc)
    db_session.commit()

    assert _capture(client, source, {"name": "Anita", "phone": "9876543210"}).status_code == 200
    db_session.refresh(lead)
    assert lead.deleted_at is None
    assert lead.dnd is True


def test_removing_an_entry_makes_the_lead_callable_again(client, db_session):
    headers, _ = _founder(client)
    _add_lead(client, headers)
    entry_id = client.post("/api/dnd", headers=headers, json={"phone": "9876543210"}).json()["id"]

    res = client.delete(f"/api/dnd/{entry_id}", headers=headers)
    assert res.status_code == 200, res.text
    assert db_session.query(OrgDndEntry).count() == 0
    assert db_session.query(Lead).one().dnd is False


def test_every_change_leaves_an_audit_trail(client, db_session):
    headers, _ = _founder(client)
    _add_lead(client, headers)
    entry = client.post("/api/dnd", headers=headers,
                        json={"phone": "9876543210", "reason": "Asked us to stop"}).json()
    assert entry["created_by_name"] == "Founder"
    assert entry["created_at"]

    client.delete(f"/api/dnd/{entry['id']}", headers=headers)
    types = [n.type for n in db_session.query(Notification).order_by(Notification.created_at).all()]
    assert "dnd_added" in types and "dnd_removed" in types


def test_re_adding_a_number_is_not_an_error(client, db_session):
    headers, _ = _founder(client)
    client.post("/api/dnd", headers=headers, json={"phone": "9876543210"})
    again = client.post("/api/dnd", headers=headers, json={"phone": "09876543210"})
    assert again.status_code == 201
    assert again.json()["created"] is False
    assert db_session.query(OrgDndEntry).count() == 1


def test_a_junk_number_is_refused(client, db_session):
    headers, _ = _founder(client)
    assert client.post("/api/dnd", headers=headers, json={"phone": "123"}).status_code == 422
    assert db_session.query(OrgDndEntry).count() == 0


def test_listing_shows_what_is_suppressed(client):
    headers, _ = _founder(client)
    client.post("/api/dnd", headers=headers, json={"phone": "9876543210", "reason": "Asked"})
    body = client.get("/api/dnd", headers=headers).json()
    assert body["total"] == 1
    assert body["entries"][0]["phone"] == "9876543210"
    assert body["entries"][0]["reason"] == "Asked"


def test_a_telecaller_cannot_change_the_list(client, db_session):
    headers, org_id = _founder(client)
    entry_id = client.post("/api/dnd", headers=headers, json={"phone": "9876543210"}).json()["id"]
    tc = _telecaller_headers(db_session, org_id)

    assert client.get("/api/dnd", headers=tc).status_code == 403
    assert client.post("/api/dnd", headers=tc, json={"phone": "9000000000"}).status_code == 403
    assert client.delete(f"/api/dnd/{entry_id}", headers=tc).status_code == 403


def test_one_orgs_list_does_not_suppress_anothers_lead(client, db_session):
    headers_a, _ = _founder(client)
    client.post("/api/dnd", headers=headers_a, json={"phone": "9876543210"})

    headers_b, _ = _founder(client, email="other@example.com", org_name="Other Co")
    _add_lead(client, headers_b)

    assert client.get("/api/dnd", headers=headers_b).json()["total"] == 0
    other_lead = db_session.query(Lead).filter(Lead.name == "Anita Rao").one()
    assert other_lead.dnd is False


def test_another_org_cannot_delete_an_entry(client):
    headers_a, _ = _founder(client)
    entry_id = client.post("/api/dnd", headers=headers_a, json={"phone": "9876543210"}).json()["id"]
    headers_b, _ = _founder(client, email="other@example.com", org_name="Other Co")
    assert client.delete(f"/api/dnd/{entry_id}", headers=headers_b).status_code == 404
