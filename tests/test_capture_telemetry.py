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


# ---------------------------------------------------------------------------
# Diagnostic reporting (Phase 0): sdk_int / access_level / details / source
#
# Outcome counts alone can't explain an OEM-specific failure — "not_found" on a
# Samsung means one thing when the app holds all-files access and something
# completely different when Android 13+ refused that permission to a sideloaded
# build. These cover the evidence fields that tell those apart.
# ---------------------------------------------------------------------------

def _diagnostic_report(**overrides):
    body = {
        "outcome": "not_found",
        "device_manufacturer": "samsung",
        "device_model": "SM-A546E",
        "os_version": "Android 14",
        "source": "diagnostic",
        "sdk_int": 34,
        "access_level": "media_audio",
        "details": {
            "dirs": [
                {"path": "/storage/emulated/0/Recordings/Call", "exists": True,
                 "readable": False, "audio_files": 0},
                {"path": "/storage/emulated/0/Sounds", "exists": False,
                 "readable": False, "audio_files": 0},
            ],
            "all_files_granted": False,
        },
    }
    body.update(overrides)
    return body


def test_capture_attempt_persists_the_diagnostic_evidence(client):
    headers = _founder_headers(client)
    res = client.post("/api/telemetry/capture-attempt", headers=headers, json=_diagnostic_report())
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["sdk_int"] == 34
    assert body["access_level"] == "media_audio"
    assert body["source"] == "diagnostic"


def test_diagnostics_read_returns_the_folder_probe(client):
    headers = _founder_headers(client)
    client.post("/api/telemetry/capture-attempt", headers=headers, json=_diagnostic_report())

    res = client.get("/api/telemetry/capture-diagnostics", headers=headers)
    assert res.status_code == 200, res.text
    row = res.json()["rows"][0]
    assert row["device_model"] == "SM-A546E"
    assert row["details"]["dirs"][0]["path"] == "/storage/emulated/0/Recordings/Call"
    assert row["details"]["all_files_granted"] is False


def test_diagnostics_can_be_filtered_to_one_manufacturer(client):
    headers = _founder_headers(client)
    client.post("/api/telemetry/capture-attempt", headers=headers,
                json=_diagnostic_report(device_manufacturer="samsung"))
    client.post("/api/telemetry/capture-attempt", headers=headers,
                json=_diagnostic_report(device_manufacturer="Xiaomi"))

    rows = client.get("/api/telemetry/capture-diagnostics?manufacturer=samsung", headers=headers).json()["rows"]
    assert [r["device_manufacturer"] for r in rows] == ["samsung"]


def test_diagnostics_is_founder_gated_and_org_scoped(client, db_session):
    headers_a = _founder_headers(client, email="a@example.com", org_name="OrgA")
    headers_b = _founder_headers(client, email="b@example.com", org_name="OrgB")
    client.post("/api/telemetry/capture-attempt", headers=headers_b, json=_diagnostic_report())

    assert client.get("/api/telemetry/capture-diagnostics", headers=headers_a).json()["rows"] == []

    org_a_id = client.get("/api/auth/me", headers=headers_a).json()["org_id"]
    _, tc_token = _make_telecaller(db_session, org_a_id)
    res = client.get("/api/telemetry/capture-diagnostics",
                     headers={"Authorization": f"Bearer {tc_token}"})
    assert res.status_code == 403


def test_hand_run_checks_are_excluded_from_the_failure_rate(client):
    """capture-stats is the real-world failure rate. A support session
    re-running the in-app Recording Check five times on one broken handset must
    not read as five fleet failures."""
    headers = _founder_headers(client)
    client.post("/api/telemetry/capture-attempt", headers=headers,
                json=_report(outcome="found", manufacturer="samsung"))
    for _ in range(5):
        client.post("/api/telemetry/capture-attempt", headers=headers,
                    json=_diagnostic_report(outcome="not_found"))

    body = client.get("/api/telemetry/capture-stats", headers=headers).json()
    assert body["total"] == 1
    assert body["rows"][0]["outcome"] == "found"


def test_an_oversized_details_blob_is_replaced_not_stored(client):
    """The endpoint is fire-and-forget — the client never sees an error — so an
    unbounded payload would fill the column silently."""
    headers = _founder_headers(client)
    huge = {"dirs": [{"path": "/x" * 200, "exists": True} for _ in range(500)]}
    res = client.post("/api/telemetry/capture-attempt", headers=headers,
                      json=_diagnostic_report(details=huge))
    assert res.status_code == 201, res.text

    row = client.get("/api/telemetry/capture-diagnostics", headers=headers).json()["rows"][0]
    assert row["details"]["truncated"] is True
    assert row["details"]["size_chars"] > 16_000


def test_an_older_app_build_still_reports_without_the_new_fields(client):
    """Phase-0 columns must not become a hard dependency: an APK already in a
    telecaller's hand keeps posting the old body shape."""
    headers = _founder_headers(client)
    res = client.post("/api/telemetry/capture-attempt", headers=headers, json=_report())
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["source"] == "auto"
    assert body["sdk_int"] is None
