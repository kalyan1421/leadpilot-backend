"""Coverage for exposing Organization.strict_lead_scoping through
GET/PATCH /api/auth/org (the P0-4 rollout toggle from
docs/LEAD_ASSIGNMENT_SPEC.md) — added alongside the founder-web settings
toggle that lets a founder turn per-telecaller lead scoping on."""

import uuid

from app.models import User
from app.utils.security import create_access_token, hash_password


def _register_founder(client, email="founder@example.com"):
    res = client.post(
        "/api/auth/register",
        json={"org_name": "Acme", "name": "Founder", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _make_telecaller(db_session, org_id):
    user = User(
        id=str(uuid.uuid4()), org_id=org_id, email=f"{uuid.uuid4().hex[:8]}@example.com",
        hashed_password=hash_password("TelecallerPass123!"), name="TC", role="telecaller", is_active=True,
    )
    db_session.add(user)
    db_session.commit()
    token = create_access_token({"sub": user.id, "org_id": org_id, "role": "telecaller"})
    return user, token


def test_strict_lead_scoping_defaults_false(client, db_session):
    founder = _register_founder(client)
    headers = {"Authorization": f"Bearer {founder['access_token']}"}

    res = client.get("/api/auth/org", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["strict_lead_scoping"] is False


def test_founder_can_toggle_strict_lead_scoping_on_and_off(client, db_session):
    founder = _register_founder(client)
    headers = {"Authorization": f"Bearer {founder['access_token']}"}

    res = client.patch("/api/auth/org", headers=headers, json={"strict_lead_scoping": True})
    assert res.status_code == 200, res.text
    assert res.json()["strict_lead_scoping"] is True

    # Persisted, not just echoed back.
    res = client.get("/api/auth/org", headers=headers)
    assert res.json()["strict_lead_scoping"] is True

    res = client.patch("/api/auth/org", headers=headers, json={"strict_lead_scoping": False})
    assert res.status_code == 200, res.text
    assert res.json()["strict_lead_scoping"] is False


def test_patching_unrelated_field_leaves_strict_lead_scoping_untouched(client, db_session):
    founder = _register_founder(client)
    headers = {"Authorization": f"Bearer {founder['access_token']}"}
    client.patch("/api/auth/org", headers=headers, json={"strict_lead_scoping": True})

    res = client.patch("/api/auth/org", headers=headers, json={"industry": "Real Estate"})
    assert res.status_code == 200, res.text
    assert res.json()["strict_lead_scoping"] is True


def test_telecaller_cannot_toggle_strict_lead_scoping(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    _, tc_token = _make_telecaller(db_session, org_id)
    headers = {"Authorization": f"Bearer {tc_token}"}

    res = client.patch("/api/auth/org", headers=headers, json={"strict_lead_scoping": True})
    assert res.status_code == 403, res.text
