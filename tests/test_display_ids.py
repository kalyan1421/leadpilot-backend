"""Sequential lead and client IDs: VELVO-00001 / VELVO-C-00001, configurable."""

from app.models import Lead


def _founder(client, org="Velvo Media", email="f@example.com"):
    f = client.post("/api/auth/register", json={
        "org_name": org, "name": "F", "email": email, "password": "FounderPass123!"}).json()
    return {"Authorization": f"Bearer {f['access_token']}"}


def _ids(client, h):
    return {row["name"]: row for row in client.get("/api/leads/board", headers=h).json()["leads"]}


def test_leads_are_numbered_in_order_with_the_org_name(client):
    h = _founder(client)
    for i, name in enumerate(["A", "B", "C"]):
        client.post("/api/leads", headers=h, json={"name": name, "phone": f"900000000{i}"})

    ids = _ids(client, h)

    assert [ids[n]["display_id"] for n in "ABC"] == ["VELVO-00001", "VELVO-00002", "VELVO-00003"]
    assert ids["A"]["client_display_id"] is None


def test_clients_get_their_own_sequence_and_keep_it(client, db_session):
    h = _founder(client)
    for i, name in enumerate(["A", "B"]):
        client.post("/api/leads", headers=h, json={"name": name, "phone": f"900000001{i}"})
    b = db_session.query(Lead).filter(Lead.name == "B").one()

    client.patch(f"/api/leads/{b.id}/details", headers=h, json={"is_client": True})

    ids = _ids(client, h)
    assert ids["B"]["display_id"] == "VELVO-00002"
    assert ids["B"]["client_display_id"] == "VELVO-C-00001"


def test_format_is_configurable_and_numbers_do_not_change(client):
    h = _founder(client)
    client.post("/api/leads", headers=h, json={"name": "A", "phone": "9000000020"})

    res = client.patch("/api/auth/org", headers=h, json={"lead_id_prefix": "VM", "client_id_prefix": "VMC", "id_digits": 4})
    assert res.status_code == 200
    body = res.json()
    assert body["effective_lead_id_prefix"] == "VM" and body["effective_id_digits"] == 4

    assert _ids(client, h)["A"]["display_id"] == "VM-0001"


def test_numbers_are_per_org(client):
    h1 = _founder(client)
    h2 = _founder(client, org="Glow Skin Clinic", email="g@example.com")
    client.post("/api/leads", headers=h1, json={"name": "A", "phone": "9000000030"})
    client.post("/api/leads", headers=h2, json={"name": "Z", "phone": "9000000031"})

    assert _ids(client, h2)["Z"]["display_id"] == "GLOW-00001"


def test_bad_prefix_is_rejected(client):
    h = _founder(client)
    assert client.patch("/api/auth/org", headers=h, json={"lead_id_prefix": "bad prefix!"}).status_code == 422
