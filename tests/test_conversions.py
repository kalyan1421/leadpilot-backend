"""R17 — closed-won back to Meta and Google (PRD_P1 §R17)."""

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet

from app.models import AdPlatformConnection, ConversionUpload, Lead, OrgDndEntry, Organization
from app.services import conversions, secret_box

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)
KEY = Fernet.generate_key().decode()


@pytest.fixture(autouse=True)
def _secret_key(monkeypatch):
    monkeypatch.setattr(secret_box.settings, "integration_secret_key", KEY)


class _Res:
    def __init__(self, code=200, body=None):
        self.status_code, self._body = code, body or {}

    def json(self):
        return self._body


class Recorder:
    def __init__(self, code=200):
        self.calls, self.code = [], code

    def __call__(self, url, **kw):
        self.calls.append((url, kw))
        if "oauth2" in url:
            return _Res(200, {"access_token": "at"})
        return _Res(self.code, {"error": {"message": "bad token"}} if self.code >= 300 else {})


def _org(db):
    org = Organization(id=str(uuid.uuid4()), name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")
    db.add(org)
    db.commit()
    return org


def _connect(db, org_id, platform="meta", enabled=True):
    secret = {"access_token": "tok"} if platform == "meta" else {
        "developer_token": "d", "client_id": "c", "client_secret": "s", "refresh_token": "r"}
    config = {"dataset_id": "123"} if platform == "meta" else {"customer_id": "111-222-3333", "conversion_action_id": "9"}
    db.add(AdPlatformConnection(id=str(uuid.uuid4()), org_id=org_id, platform=platform, enabled=enabled,
                                config=config, secret_encrypted=secret_box.encrypt(json.dumps(secret))))
    db.commit()


def _won(db, org_id, *, phone="9876543210", source="Meta Ads", clicks=None, created_by="someone", dnd=False):
    lead = Lead(id=str(uuid.uuid4()), org_id=org_id, contact_key=phone, name="Meena", phone=phone,
                source=source, pipeline_stage="Closed Won", deal_value=40000, closed_at=NOW - timedelta(days=1),
                ad_click_ids=clicks, created_by=created_by, dnd=dnd)
    db.add(lead)
    db.commit()
    return lead


def _uploads(db, lead_id):
    return db.query(ConversionUpload).filter(ConversionUpload.lead_id == lead_id).all()


def test_click_id_lead_uploads_matched_by_click_id(db_session):
    org = _org(db_session)
    _connect(db_session, org.id)
    lead = _won(db_session, org.id, clicks={"lead_id": "555"})
    post = Recorder()

    conversions.enqueue_new(db_session, org.id, now=NOW)
    result = conversions.process_due(db_session, org.id, now=NOW, post=post)

    row = _uploads(db_session, lead.id)[0]
    assert result["sent"] == 1 and row.status == "sent" and row.matched_by == "click_id"
    body = post.calls[0][1]["json"]["data"][0]
    assert body["user_data"]["lead_id"] == 555


def test_without_click_id_falls_back_to_hashed_contact_and_never_sends_plaintext(db_session):
    org = _org(db_session)
    _connect(db_session, org.id)
    lead = _won(db_session, org.id)
    post = Recorder()

    conversions.enqueue_new(db_session, org.id, now=NOW)
    conversions.process_due(db_session, org.id, now=NOW, post=post)

    assert _uploads(db_session, lead.id)[0].matched_by == "hashed_contact"
    sent = json.dumps(post.calls[0][1])
    assert "9876543210" not in sent and "919876543210" not in sent
    assert conversions.sha256("919876543210") in sent


def test_reclosing_never_double_reports(db_session):
    org = _org(db_session)
    _connect(db_session, org.id)
    lead = _won(db_session, org.id)
    conversions.enqueue_new(db_session, org.id, now=NOW)
    lead.pipeline_stage, lead.closed_at = "Negotiation", None
    db_session.commit()
    lead.pipeline_stage, lead.closed_at = "Closed Won", NOW
    db_session.commit()

    conversions.enqueue_new(db_session, org.id, now=NOW)

    assert len(_uploads(db_session, lead.id)) == 1


def test_only_that_platforms_leads_are_uploaded(db_session):
    org = _org(db_session)
    _connect(db_session, org.id, "meta")
    _connect(db_session, org.id, "google")
    walk_in = _won(db_session, org.id, phone="9000000001", source="Walk-in")
    google = _won(db_session, org.id, phone="9000000002", source="Referral", clicks={"gclid": "abc"})

    conversions.enqueue_new(db_session, org.id, now=NOW)

    assert _uploads(db_session, walk_in.id) == []
    assert [u.platform for u in _uploads(db_session, google.id)] == ["google"]


def test_failure_retries_with_backoff_and_keeps_a_readable_error(db_session):
    org = _org(db_session)
    _connect(db_session, org.id)
    lead = _won(db_session, org.id)
    conversions.enqueue_new(db_session, org.id, now=NOW)

    conversions.process_due(db_session, org.id, now=NOW, post=Recorder(code=400))
    row = _uploads(db_session, lead.id)[0]
    assert row.status == "failed" and "bad token" in row.last_error and row.attempt_count == 1

    # Not due again a minute later; due after the backoff.
    assert conversions.process_due(db_session, org.id, now=NOW + timedelta(minutes=1), post=Recorder())["sent"] == 0
    assert conversions.process_due(db_session, org.id, now=NOW + timedelta(minutes=6), post=Recorder())["sent"] == 1


def test_off_switch_is_respected_by_the_queue(db_session):
    org = _org(db_session)
    _connect(db_session, org.id, enabled=True)
    lead = _won(db_session, org.id)
    conversions.enqueue_new(db_session, org.id, now=NOW)
    db_session.query(AdPlatformConnection).update({"enabled": False})
    db_session.commit()
    post = Recorder()

    conversions.process_due(db_session, org.id, now=NOW, post=post)

    row = _uploads(db_session, lead.id)[0]
    assert post.calls == [] and row.status == "skipped" and row.skip_reason == "disabled"


def test_dnd_and_no_basis_are_skipped_with_a_reason(db_session):
    org = _org(db_session)
    _connect(db_session, org.id)
    flagged = _won(db_session, org.id, phone="9000000011", dnd=True)
    listed = _won(db_session, org.id, phone="9000000012")
    db_session.add(OrgDndEntry(id=str(uuid.uuid4()), org_id=org.id, phone="9000000012"))
    no_basis = _won(db_session, org.id, phone="9000000013", created_by=None)
    db_session.commit()

    conversions.enqueue_new(db_session, org.id, now=NOW)

    assert _uploads(db_session, flagged.id)[0].skip_reason == "dnd"
    assert _uploads(db_session, listed.id)[0].skip_reason == "dnd"
    assert _uploads(db_session, no_basis.id)[0].skip_reason == "no_basis"


def test_google_payload_uses_gclid_through_data_manager(db_session):
    org = _org(db_session)
    _connect(db_session, org.id, "google")
    lead = _won(db_session, org.id, source="Google Ads", clicks={"gclid": "Cj0K"})
    post = Recorder()

    conversions.enqueue_new(db_session, org.id, now=NOW)
    conversions.process_due(db_session, org.id, now=NOW, post=post)

    url, kw = [c for c in post.calls if "events:ingest" in c[0]][0]
    assert url == "https://datamanager.googleapis.com/v1/events:ingest"
    assert "developer-token" not in kw["headers"]
    dest, event = kw["json"]["destinations"][0], kw["json"]["events"][0]
    assert dest["operatingAccount"] == {"accountType": "GOOGLE_ADS", "accountId": "1112223333"}
    assert dest["productDestinationId"] == "9"
    assert event["adIdentifiers"] == {"gclid": "Cj0K"} and event["conversionValue"] == 40000
    assert datetime.fromisoformat(event["eventTimestamp"]).tzinfo is not None
    assert _uploads(db_session, lead.id)[0].status == "sent"


def _founder(client):
    f = client.post("/api/auth/register", json={
        "org_name": "Glow", "name": "F", "email": "f@example.com", "password": "FounderPass123!"}).json()
    return {"Authorization": f"Bearer {f['access_token']}"}


def test_api_never_returns_tokens(client):
    h = _founder(client)
    res = client.put("/api/ad-connections/meta", headers=h, json={
        "enabled": True, "config": {"dataset_id": "123"}, "secret": {"access_token": "super-secret"}})
    assert res.status_code == 200, res.text
    listing = client.get("/api/ad-connections", headers=h).json()
    assert "super-secret" not in json.dumps(listing)
    meta = listing["connections"][0]
    assert meta["has_secret"] and meta["enabled"] and meta["config"] == {"dataset_id": "123"}


def test_saving_a_token_without_a_server_key_is_refused(client, monkeypatch):
    monkeypatch.setattr(secret_box.settings, "integration_secret_key", None)
    h = _founder(client)
    res = client.put("/api/ad-connections/meta", headers=h, json={"secret": {"access_token": "x"}})
    assert res.status_code == 503


def test_google_hashes_the_phone_with_its_plus_sign(db_session):
    org = _org(db_session)
    lead = _won(db_session, org.id, source="Google Ads")
    hashed = conversions.google_hashed_contact(lead)
    assert hashed["phone"] == conversions.sha256("+919876543210")
    assert conversions.hashed_contact(lead)["phone"] == conversions.sha256("919876543210")
