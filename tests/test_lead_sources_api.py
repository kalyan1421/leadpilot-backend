"""Covers app/api/lead_sources.py — founder CRUD over inbound sources
(PRD_P0_PARITY R1a): credential handling, sync health, and the org boundary.
"""

import json
import uuid

from app.models import LeadEnquiry, LeadSource, User
from app.schemas_ingest import SourceKind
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


def _create(client, headers, **kwargs):
    payload = {"label": "Website form"}
    payload.update(kwargs)
    res = client.post("/api/lead-sources", headers=headers, json=payload)
    assert res.status_code == 201, res.text
    return res.json()


def test_create_returns_the_secret_exactly_once(client, db_session):
    headers, _ = _founder(client)
    created = _create(client, headers)
    secret = created["secret"]
    assert secret and created["ingest_token"]
    assert created["ingest_path"] == f"/api/ingest/{created['ingest_token']}"

    listed = client.get("/api/lead-sources", headers=headers).json()["sources"]
    assert [s["id"] for s in listed] == [created["id"]]
    assert "secret" not in listed[0]

    # Only a digest is kept, so no endpoint could hand the secret back even if
    # one wanted to.
    row = db_session.query(LeadSource).one()
    assert secret not in (row.secret_hash or "")
    assert row.secret_hash.startswith("sha256$")


def test_a_new_source_is_seeded_with_the_importers_aliases(client):
    headers, _ = _founder(client)
    created = _create(client, headers)
    assert created["field_map"]["mobileno"] == "phone"
    assert created["field_map"]["fullname"] == "name"


def test_sync_health_is_visible(client, db_session):
    headers, _ = _founder(client)
    _create(client, headers)
    row = db_session.query(LeadSource).one()
    sources_service.record_error(db_session, row, "boom")

    listed = client.get("/api/lead-sources", headers=headers).json()["sources"][0]
    assert listed["last_sync_at"] is None
    assert "boom" in listed["last_error"]
    assert listed["last_error_at"] is not None


def test_patch_leaves_omitted_fields_alone(client, db_session):
    headers, _ = _founder(client)
    created = _create(client, headers, config={"page_id": "42"})

    res = client.patch(f"/api/lead-sources/{created['id']}", headers=headers,
                       json={"enabled": False})
    assert res.status_code == 200, res.text
    assert res.json()["enabled"] is False
    assert res.json()["config"] == {"page_id": "42"}
    assert res.json()["label"] == "Website form"


def test_a_field_map_cannot_target_a_field_that_does_not_exist(client):
    headers, _ = _founder(client)
    res = client.post("/api/lead-sources", headers=headers,
                      json={"label": "Bad", "field_map": {"Budget": "budget"}})
    assert res.status_code == 422
    assert "budget" in res.text


def test_an_unknown_kind_is_refused(client):
    headers, _ = _founder(client)
    res = client.post("/api/lead-sources", headers=headers,
                      json={"label": "Mystery", "kind": "carrier_pigeon"})
    assert res.status_code == 422


def test_rotating_the_secret_invalidates_the_old_one(client, db_session):
    headers, _ = _founder(client)
    created = _create(client, headers)
    body = json.dumps({"name": "Anita", "phone": "9876543210"}).encode()

    rotated = client.post(f"/api/lead-sources/{created['id']}/rotate-secret", headers=headers)
    assert rotated.status_code == 200, rotated.text
    new_secret = rotated.json()["secret"]
    assert new_secret != created["secret"]

    stale = client.post(created["ingest_path"], content=body, headers={
        sources_service.SIGNATURE_HEADER: sources_service.sign(created["secret"], body)})
    assert stale.status_code == 401

    fresh = client.post(created["ingest_path"], content=body, headers={
        sources_service.SIGNATURE_HEADER: sources_service.sign(new_secret, body)})
    assert fresh.status_code == 200, fresh.text


def test_deleting_a_source_keeps_the_leads_it_captured(client, db_session):
    """Removing an integration must not erase the evidence of how a person's
    number was obtained."""
    headers, _ = _founder(client)
    created = _create(client, headers)
    body = json.dumps({"name": "Anita", "phone": "9876543210"}).encode()
    client.post(created["ingest_path"], content=body, headers={
        sources_service.SIGNATURE_HEADER: sources_service.sign(created["secret"], body)})

    res = client.delete(f"/api/lead-sources/{created['id']}", headers=headers)
    assert res.status_code == 200, res.text
    assert db_session.query(LeadSource).count() == 0

    enquiry = db_session.query(LeadEnquiry).one()
    assert enquiry.source_id is None
    assert enquiry.source == "Website form"      # the snapshot survives the source
    assert enquiry.payload["phone"] == "9876543210"


def test_a_telecaller_cannot_reach_the_source_hub(client, db_session):
    headers, org_id = _founder(client)
    created = _create(client, headers)
    tc = _telecaller_headers(db_session, org_id)

    assert client.get("/api/lead-sources", headers=tc).status_code == 403
    assert client.post("/api/lead-sources", headers=tc, json={"label": "X"}).status_code == 403
    assert client.patch(f"/api/lead-sources/{created['id']}", headers=tc,
                        json={"enabled": False}).status_code == 403
    assert client.delete(f"/api/lead-sources/{created['id']}", headers=tc).status_code == 403


def test_another_org_cannot_see_or_change_a_source(client):
    headers_a, _ = _founder(client)
    created = _create(client, headers_a)
    headers_b, _ = _founder(client, email="other@example.com", org_name="Other Co")

    assert client.get("/api/lead-sources", headers=headers_b).json()["sources"] == []
    assert client.patch(f"/api/lead-sources/{created['id']}", headers=headers_b,
                        json={"enabled": False}).status_code == 404
    assert client.delete(f"/api/lead-sources/{created['id']}", headers=headers_b).status_code == 404


def test_the_kind_literal_matches_the_services_vocabulary():
    """The schema spells its kinds out (a Literal needs literals); this is the
    pin that stops the two lists drifting apart."""
    import typing

    assert set(typing.get_args(SourceKind)) == set(sources_service.SOURCE_KINDS)
