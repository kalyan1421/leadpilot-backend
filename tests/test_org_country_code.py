"""A US org's bare local numbers are read as US numbers, not Indian."""


def _founder(client):
    f = client.post("/api/auth/register", json={
        "org_name": "Velvo", "name": "F", "email": "f@example.com", "password": "FounderPass123!"}).json()
    return {"Authorization": f"Bearer {f['access_token']}"}


def test_bare_number_gets_the_org_country_code_and_dedupes_with_plus_form(client):
    h = _founder(client)
    assert client.patch("/api/auth/org", headers=h, json={"default_country_code": "1"}).status_code == 200

    first = client.post("/api/leads", headers=h, json={"name": "Malik CPA", "phone": "972-836-8624"})
    again = client.post("/api/leads", headers=h, json={"name": "Malik CPA", "phone": "+1 972 836 8624"})

    assert first.status_code == 201
    assert again.status_code == 409  # same person, not a second lead


def test_indian_orgs_are_unchanged(client, db_session):
    from app.models import Lead

    h = _founder(client)
    created = client.post("/api/leads", headers=h, json={"name": "A", "phone": "9876543210"}).json()
    lead = db_session.query(Lead).filter(Lead.contact_key == created["contact_key"]).one()
    assert lead.phone == "9876543210"


def test_invalid_country_code_is_rejected(client):
    h = _founder(client)
    assert client.patch("/api/auth/org", headers=h, json={"default_country_code": "+1"}).status_code == 422
