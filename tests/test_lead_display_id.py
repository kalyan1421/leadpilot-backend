from app.utils.lead_ids import lead_display_id


def _register_founder(client, org_name="Acme Homes"):
    response = client.post(
        "/api/auth/register",
        json={
            "org_name": org_name,
            "name": "Founder",
            "email": "founder@example.com",
            "password": "FounderPass123!",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["access_token"]


def test_lead_display_id_uses_sanitized_org_slug():
    assert lead_display_id("Acme Homes & Co", "123e4567-e89b-12d3-a456") == "ACME-HOMES-CO-123E4567"


def test_lead_display_id_handles_missing_lead():
    assert lead_display_id("acme", None) is None


def test_board_and_detail_return_same_org_scoped_display_id(client):
    token = _register_founder(client)
    headers = {"Authorization": f"Bearer {token}"}
    created = client.post(
        "/api/leads",
        headers=headers,
        json={"name": "Priya", "phone": "+919999999999"},
    )
    assert created.status_code == 201, created.text
    assert created.json()["display_id"].startswith("ACME-HOMES-")

    board = client.get("/api/leads/board", headers=headers)
    assert board.status_code == 200, board.text
    lead = board.json()["leads"][0]
    assert lead["display_id"] == created.json()["display_id"]

    detail = client.get(f"/api/leads/{lead['id']}", headers=headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["display_id"] == created.json()["display_id"]
