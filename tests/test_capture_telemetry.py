"""Covers app/api/telemetry.py: capture-attempt reporting (POST) and the
org-scoped aggregate stats read (GET), including that stats is founder/admin
gated and a telecaller's own JWT can still POST a report."""

import uuid

from app.models import User
from app.utils.security import create_access_token, hash_password


def _register_founder(client, email="founder@example.com", org_name="Acme"):
    res = client.post(
        "/api/auth/register",
        json={"org_name": org_name, "name": "Founder", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _founder_headers(client, email="founder@example.com", org_name="Acme"):
    token = _register_founder(client, email=email, org_name=org_name)["access_token"]
    return {"Authorization": f"Bearer {token}"}


def _make_telecaller(db_session, org_id):
    user = User(
        id=str(uuid.uuid4()),
        org_id=org_id,
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        hashed_password=hash_password("TelecallerPass123!"),
        name="TC",
        role="telecaller",
        is_active=True,
    )
    db_session.add(user)
    db_session.commit()
    token = create_access_token({"sub": user.id, "org_id": org_id, "role": "telecaller"})
    return user, token


def _report(outcome="not_found", manufacturer="Xiaomi", model="Redmi Note 12", os_version="Android 13"):
    return {
        "outcome": outcome,
        "device_manufacturer": manufacturer,
        "device_model": model,
        "os_version": os_version,
    }


def test_report_capture_attempt_persists_row(client):
    headers = _founder_headers(client)
    res = client.post("/api/telemetry/capture-attempt", headers=headers, json=_report())
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["outcome"] == "not_found"
    assert body["device_manufacturer"] == "Xiaomi"
    assert body["id"]


def test_report_accepts_missing_device_fields(client):
    headers = _founder_headers(client)
    res = client.post(
        "/api/telemetry/capture-attempt",
        headers=headers,
        json={"outcome": "unsupported"},
    )
    assert res.status_code == 201, res.text
    assert res.json()["device_manufacturer"] is None


def test_report_rejects_unknown_outcome(client):
    headers = _founder_headers(client)
    res = client.post(
        "/api/telemetry/capture-attempt",
        headers=headers,
        json=_report(outcome="something_else"),
    )
    assert res.status_code == 422


def test_report_requires_auth(client):
    res = client.post("/api/telemetry/capture-attempt", json=_report())
    assert res.status_code == 401


def test_telecaller_can_report_but_not_read_stats(client, db_session):
    org = _register_founder(client)
    org_id = org["user"]["org_id"]
    _, tc_token = _make_telecaller(db_session, org_id)
    tc_headers = {"Authorization": f"Bearer {tc_token}"}

    res = client.post("/api/telemetry/capture-attempt", headers=tc_headers, json=_report())
    assert res.status_code == 201, res.text

    stats_res = client.get("/api/telemetry/capture-stats", headers=tc_headers)
    assert stats_res.status_code == 403


def test_capture_stats_groups_by_outcome_and_device(client):
    headers = _founder_headers(client)
    client.post("/api/telemetry/capture-attempt", headers=headers, json=_report(outcome="found", manufacturer="Samsung"))
    client.post("/api/telemetry/capture-attempt", headers=headers, json=_report(outcome="not_found", manufacturer="Samsung"))
    client.post("/api/telemetry/capture-attempt", headers=headers, json=_report(outcome="not_found", manufacturer="Samsung"))
    client.post("/api/telemetry/capture-attempt", headers=headers, json=_report(outcome="not_found", manufacturer="Xiaomi"))

    res = client.get("/api/telemetry/capture-stats", headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total"] == 4

    by_key = {(r["outcome"], r["device_manufacturer"]): r["count"] for r in body["rows"]}
    assert by_key[("not_found", "Samsung")] == 2
    assert by_key[("not_found", "Xiaomi")] == 1
    assert by_key[("found", "Samsung")] == 1


def test_capture_stats_is_scoped_to_own_org(client):
    headers_a = _founder_headers(client, email="a@example.com", org_name="OrgA")
    headers_b = _founder_headers(client, email="b@example.com", org_name="OrgB")

    client.post("/api/telemetry/capture-attempt", headers=headers_a, json=_report())
    client.post("/api/telemetry/capture-attempt", headers=headers_b, json=_report())
    client.post("/api/telemetry/capture-attempt", headers=headers_b, json=_report())

    res_a = client.get("/api/telemetry/capture-stats", headers=headers_a).json()
    res_b = client.get("/api/telemetry/capture-stats", headers=headers_b).json()
    assert res_a["total"] == 1
    assert res_b["total"] == 2
