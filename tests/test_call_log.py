"""Covers app/api/call_log.py: idempotent sync (re-syncing the same device
call never duplicates it) and direction/date-range filtering on the list."""

from datetime import datetime, timedelta, timezone


def _register_founder(client, email="founder@example.com", org_name="Acme"):
    res = client.post(
        "/api/auth/register",
        json={"org_name": org_name, "name": "Founder", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _auth_headers(client):
    token = _register_founder(client)["access_token"]
    return {"Authorization": f"Bearer {token}"}


def _entry(device_call_id, phone="+919876543210", direction="outbound", duration=42, called_at=None):
    return {
        "device_call_id": device_call_id,
        "phone": phone,
        "direction": direction,
        "duration_seconds": duration,
        "called_at": (called_at or datetime.now(timezone.utc)).isoformat(),
    }


def test_sync_creates_new_entries(client):
    headers = _auth_headers(client)
    res = client.post(
        "/api/call-log/sync",
        headers=headers,
        json={"entries": [_entry("dev-1"), _entry("dev-2", direction="inbound")]},
    )
    assert res.status_code == 200, res.text
    assert res.json()["synced"] == 2

    listed = client.get("/api/call-log", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["total"] == 2


def test_resync_same_device_call_id_upserts_not_duplicates(client):
    headers = _auth_headers(client)
    client.post("/api/call-log/sync", headers=headers, json={"entries": [_entry("dev-1", duration=10)]})
    # Re-sync the same device call, e.g. after the call finally connected.
    res = client.post(
        "/api/call-log/sync",
        headers=headers,
        json={"entries": [_entry("dev-1", duration=90)]},
    )
    assert res.status_code == 200
    listed = client.get("/api/call-log", headers=headers).json()
    assert listed["total"] == 1
    assert listed["calls"][0]["duration_seconds"] == 90


def test_list_filters_by_direction(client):
    headers = _auth_headers(client)
    client.post(
        "/api/call-log/sync",
        headers=headers,
        json={
            "entries": [
                _entry("dev-out", direction="outbound"),
                _entry("dev-in", direction="inbound"),
                _entry("dev-missed", direction="missed"),
            ]
        },
    )
    inbound = client.get("/api/call-log", headers=headers, params={"direction": "inbound"}).json()
    assert inbound["total"] == 1
    assert inbound["calls"][0]["direction"] == "inbound"


def test_list_filters_by_date_range(client):
    headers = _auth_headers(client)
    old = datetime.now(timezone.utc) - timedelta(days=10)
    recent = datetime.now(timezone.utc)
    client.post(
        "/api/call-log/sync",
        headers=headers,
        json={"entries": [_entry("dev-old", called_at=old), _entry("dev-new", called_at=recent)]},
    )
    start = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    res = client.get("/api/call-log", headers=headers, params={"start_date": start}).json()
    assert res["total"] == 1


def test_call_log_is_scoped_to_own_telecaller_and_org(client):
    headers_a = _auth_headers(client)
    # Second, unrelated org/user.
    res = client.post(
        "/api/auth/register",
        json={
            "org_name": "OtherCo",
            "name": "Other Founder",
            "email": "other@example.com",
            "password": "OtherPass123!",
        },
    )
    headers_b = {"Authorization": f"Bearer {res.json()['access_token']}"}

    client.post("/api/call-log/sync", headers=headers_a, json={"entries": [_entry("dev-a")]})
    client.post("/api/call-log/sync", headers=headers_b, json={"entries": [_entry("dev-b")]})

    assert client.get("/api/call-log", headers=headers_a).json()["total"] == 1
    assert client.get("/api/call-log", headers=headers_b).json()["total"] == 1


def test_sync_resolves_lead_id_by_phone_match(client):
    headers = _auth_headers(client)
    lead_res = client.post(
        "/api/leads",
        headers=headers,
        json={"name": "Priya", "phone": "+919999999999", "source": "organic", "reason": "Interested"},
    )
    assert lead_res.status_code in (200, 201), lead_res.text

    client.post(
        "/api/call-log/sync",
        headers=headers,
        json={"entries": [_entry("dev-lead", phone="+919999999999")]},
    )
    listed = client.get("/api/call-log", headers=headers).json()
    assert listed["calls"][0]["lead_id"] is not None


def test_sync_matches_lead_across_differing_phone_formats(client):
    """The device call log reports what was dialled; the Lead row holds what was
    typed in. An exact-string match silently failed to link the two."""
    headers = _auth_headers(client)
    client.post(
        "/api/leads",
        headers=headers,
        json={"name": "Ravi", "phone": "9876500001", "source": "organic", "reason": "x"},
    )

    client.post(
        "/api/call-log/sync",
        headers=headers,
        json={"entries": [_entry("dev-fmt", phone="+91 98765 00001")]},
    )
    listed = client.get("/api/call-log", headers=headers).json()
    assert listed["calls"][0]["lead_id"] is not None


def test_sync_does_not_link_a_number_that_is_not_a_lead(client):
    headers = _auth_headers(client)
    client.post(
        "/api/leads",
        headers=headers,
        json={"name": "Ravi", "phone": "9876500001", "source": "organic", "reason": "x"},
    )

    client.post(
        "/api/call-log/sync",
        headers=headers,
        json={"entries": [_entry("dev-stranger", phone="+919000000009")]},
    )
    listed = client.get("/api/call-log", headers=headers).json()
    assert listed["calls"][0]["lead_id"] is None


# Regression cover: entry.lead_id was trusted verbatim with no check that it
# actually belongs to the caller's own org — a malformed or malicious client
# could link a call-log row to an arbitrary lead id, an IDOR-style linkage
# risk depending on how consuming endpoints join on lead_id.


def test_sync_ignores_a_lead_id_from_another_org(client):
    headers_a = _auth_headers(client)
    headers_b = {"Authorization": f"Bearer {_register_founder(client, email='b@example.com', org_name='OrgB')['access_token']}"}

    other_org_lead = client.post(
        "/api/leads",
        headers=headers_b,
        json={"name": "Not Yours", "phone": "+911111111111", "source": "organic", "reason": "x"},
    ).json()
    other_org_lead_id = client.get("/api/leads/board", headers=headers_b).json()["leads"][0]["id"]

    res = client.post(
        "/api/call-log/sync",
        headers=headers_a,
        json={"entries": [{**_entry("dev-cross-org", phone="+912222222222"), "lead_id": other_org_lead_id}]},
    )
    assert res.status_code == 200, res.text

    listed = client.get("/api/call-log", headers=headers_a).json()
    assert listed["calls"][0]["lead_id"] is None, "a lead id from another org must not be linked"


def test_sync_accepts_a_lead_id_that_actually_belongs_to_the_caller(client):
    headers = _auth_headers(client)
    client.post(
        "/api/leads", headers=headers,
        json={"name": "Own Lead", "phone": "+913333333333", "source": "organic", "reason": "x"},
    )
    own_lead_id = client.get("/api/leads/board", headers=headers).json()["leads"][0]["id"]

    res = client.post(
        "/api/call-log/sync",
        headers=headers,
        json={"entries": [{**_entry("dev-own-org", phone="+914444444444"), "lead_id": own_lead_id}]},
    )
    assert res.status_code == 200, res.text

    listed = client.get("/api/call-log", headers=headers).json()
    assert listed["calls"][0]["lead_id"] == own_lead_id


# ---------------------------------------------------------------------------
# has_audio — "a recording exists", which is NOT the same as "linked to an
# AudioCall". The mobile call list shows a play affordance off this, so a
# false positive means a dead button and a 404.
# ---------------------------------------------------------------------------

def _link_audio(db_session, phone, *, audio_file_url):
    """Attach an AudioCall to the CallLog row for `phone`."""
    import uuid

    from app.models import AudioCall, CallLog

    row = db_session.query(CallLog).filter(CallLog.phone == phone).first()
    assert row is not None, f"no call-log row for {phone}"
    call_id = f"call_{phone}_{uuid.uuid4().hex[:8]}"
    db_session.add(
        AudioCall(
            call_id=call_id,
            org_id=row.org_id,
            telecaller_id=row.telecaller_id,
            transcript={"turns": []},
            audio_file_url=audio_file_url,
            timestamp=row.called_at,
        )
    )
    row.audio_call_id = call_id
    db_session.commit()
    return call_id


def _only(calls, phone):
    return next(c for c in calls if c["phone"] == phone)


def test_has_audio_is_false_without_a_linked_call(client):
    headers = _auth_headers(client)
    client.post("/api/call-log/sync", headers=headers, json={"entries": [_entry("dev-1")]})

    calls = client.get("/api/call-log", headers=headers).json()["calls"]

    assert calls[0]["audio_call_id"] is None
    assert calls[0]["has_audio"] is False


def test_has_audio_is_true_only_when_a_recording_exists(client, db_session):
    """The distinction this flag exists for: an AudioCall row can carry
    analysis with no reachable audio, and that must not advertise playback."""
    headers = _auth_headers(client)
    client.post(
        "/api/call-log/sync",
        headers=headers,
        json={
            "entries": [
                _entry("dev-with", phone="+919000000001"),
                _entry("dev-without", phone="+919000000002"),
            ]
        },
    )
    _link_audio(db_session, "+919000000001", audio_file_url="local://call/audio.mp3")
    _link_audio(db_session, "+919000000002", audio_file_url="")

    calls = client.get("/api/call-log", headers=headers).json()["calls"]

    assert _only(calls, "+919000000001")["has_audio"] is True
    # Linked to an AudioCall, but with no audio behind it.
    assert _only(calls, "+919000000002")["audio_call_id"] is not None
    assert _only(calls, "+919000000002")["has_audio"] is False


def test_has_audio_does_not_leak_across_orgs(client, db_session):
    """The lookup is org-scoped; another org's AudioCall with a colliding id
    must never light up this org's play button."""
    headers = _auth_headers(client)
    client.post(
        "/api/call-log/sync", headers=headers,
        json={"entries": [_entry("dev-1", phone="+919000000003")]},
    )
    call_id = _link_audio(db_session, "+919000000003", audio_file_url="local://x/audio.mp3")

    # Re-home that AudioCall to a different org, as if it belonged elsewhere.
    from app.models import AudioCall

    audio = db_session.query(AudioCall).filter(AudioCall.call_id == call_id).first()
    audio.org_id = "some-other-org"
    db_session.commit()

    calls = client.get("/api/call-log", headers=headers).json()["calls"]

    assert calls[0]["has_audio"] is False
