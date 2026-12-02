"""Covers app/api/ingest.py — the signed inbound webhook (PRD_P0_PARITY R1a)
and the re-enquiry merge it makes safe (R2, decision D1).

The tests that matter most here are the ones about what must NOT happen: a
lead created by an unsigned request, a half-populated lead from a malformed
payload, a pipeline stage rewound by a form submission, and an ingest path
that writes a Lead row without going through `create_lead_row()`.
"""

import json
import uuid
from datetime import datetime, timezone

import pytest

from app.models import Lead, LeadEnquiry, LeadSource, Notification, User
from app.services import lead_sources as sources_service
from app.utils.security import create_access_token, hash_password


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _register_founder(client, email="founder@example.com", org_name="Acme"):
    res = client.post(
        "/api/auth/register",
        json={"org_name": org_name, "name": "Founder", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _founder(client, email="founder@example.com", org_name="Acme"):
    body = _register_founder(client, email=email, org_name=org_name)
    return {"Authorization": f"Bearer {body['access_token']}"}, body["user"]["org_id"]


def _telecaller(db_session, org_id, name="Priya"):
    user = User(
        id=str(uuid.uuid4()),
        org_id=org_id,
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        hashed_password=hash_password("TelecallerPass123!"),
        name=name,
        role="telecaller",
        is_active=True,
    )
    db_session.add(user)
    db_session.commit()
    token = create_access_token({"sub": user.id, "org_id": org_id, "role": "telecaller"})
    return user, {"Authorization": f"Bearer {token}"}


def _make_source(client, headers, **kwargs):
    payload = {"label": "Website form", "kind": "webhook"}
    payload.update(kwargs)
    res = client.post("/api/lead-sources", headers=headers, json=payload)
    assert res.status_code == 201, res.text
    return res.json()


def _post(client, source, payload, *, secret=None, signature=None, timestamp=None):
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if signature is None and secret is not None:
        signature = sources_service.sign(secret, body, timestamp)
    if signature is not None:
        headers[sources_service.SIGNATURE_HEADER] = signature
    if timestamp is not None:
        headers[sources_service.TIMESTAMP_HEADER] = timestamp
    return client.post(source["ingest_path"], content=body, headers=headers)


@pytest.fixture()
def capture(client, db_session):
    """A founder, a telecaller (so round-robin has somewhere to go) and a
    configured webhook source."""
    headers, org_id = _founder(client)
    telecaller, _ = _telecaller(db_session, org_id)
    source = _make_source(client, headers)
    return {
        "headers": headers,
        "org_id": org_id,
        "telecaller": telecaller,
        "source": source,
        "secret": source["secret"],
    }


def _source_row(db_session, source):
    return db_session.query(LeadSource).filter(LeadSource.id == source["id"]).one()


# ---------------------------------------------------------------------------
# R1a — signature, enablement, payload handling
# ---------------------------------------------------------------------------

def test_signed_payload_creates_a_lead(client, db_session, capture):
    res = _post(client, capture["source"], {"name": "Anita Rao", "phone": "9876543210"},
                secret=capture["secret"])
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "created"

    lead = db_session.query(Lead).one()
    assert lead.name == "Anita Rao"
    assert lead.contact_key == "9876543210"
    assert lead.source == "Website form"
    # Nobody in the org typed this in, and saying a person did would be a lie
    # the provenance columns exist to prevent.
    assert lead.created_by is None
    assert lead.created_by_role == "system"
    assert lead.assigned_to == capture["telecaller"].id

    source = _source_row(db_session, capture["source"])
    assert source.last_sync_at is not None
    assert source.last_error is None


def test_first_enquiry_is_recorded_with_its_raw_payload(client, db_session, capture):
    """R24a: 'where did this come from, and when' has to be answerable from
    stored evidence, not inferred from a 50-character source label."""
    payload = {"name": "Anita Rao", "phone": "9876543210", "utm_campaign": "diwali"}
    _post(client, capture["source"], payload, secret=capture["secret"])

    enquiry = db_session.query(LeadEnquiry).one()
    assert enquiry.payload == payload
    assert enquiry.source_id == capture["source"]["id"]
    assert enquiry.source == "Website form"
    assert enquiry.received_at is not None


def test_invalid_signature_is_401_and_not_counted_as_a_sync(client, db_session, capture):
    res = _post(client, capture["source"], {"name": "Anita", "phone": "9876543210"},
                signature="sha256=" + "0" * 64)
    assert res.status_code == 401
    assert db_session.query(Lead).count() == 0

    source = _source_row(db_session, capture["source"])
    assert source.last_sync_at is None
    assert source.last_error is not None
    assert source.last_error_at is not None


def test_missing_signature_is_401(client, db_session, capture):
    res = _post(client, capture["source"], {"name": "Anita", "phone": "9876543210"})
    assert res.status_code == 401
    assert db_session.query(Lead).count() == 0
    assert _source_row(db_session, capture["source"]).last_sync_at is None


def test_signature_covers_the_body(client, db_session, capture):
    """A signature lifted from one delivery must not validate another."""
    body = json.dumps({"name": "Anita", "phone": "9876543210"}).encode()
    stolen = sources_service.sign(capture["secret"], body)
    res = _post(client, capture["source"], {"name": "Someone Else", "phone": "9000000000"},
                signature=stolen)
    assert res.status_code == 401
    assert db_session.query(Lead).count() == 0


def test_a_stale_timestamp_is_rejected(client, db_session, capture):
    res = _post(client, capture["source"], {"name": "Anita", "phone": "9876543210"},
                secret=capture["secret"], timestamp="1000000000")
    assert res.status_code == 401
    assert db_session.query(Lead).count() == 0


def test_a_fresh_timestamp_is_accepted(client, db_session, capture):
    now = str(int(datetime.now(timezone.utc).timestamp()))
    res = _post(client, capture["source"], {"name": "Anita", "phone": "9876543210"},
                secret=capture["secret"], timestamp=now)
    assert res.status_code == 200, res.text
    assert db_session.query(Lead).count() == 1


def test_disabled_source_creates_nothing(client, db_session, capture):
    client.patch(f"/api/lead-sources/{capture['source']['id']}",
                 headers=capture["headers"], json={"enabled": False})

    res = _post(client, capture["source"], {"name": "Anita", "phone": "9876543210"},
                secret=capture["secret"])
    assert res.status_code == 403
    assert db_session.query(Lead).count() == 0
    assert db_session.query(LeadEnquiry).count() == 0
    source = _source_row(db_session, capture["source"])
    assert source.last_sync_at is None
    # A source someone switched off is behaving as told: not an error to chase.
    assert source.last_error is None


def test_unknown_token_is_404(client, db_session, capture):
    res = client.post("/api/ingest/not-a-real-token", json={"name": "A", "phone": "9876543210"})
    assert res.status_code == 404
    assert db_session.query(Lead).count() == 0


def test_malformed_body_is_logged_verbatim_and_creates_nothing(client, db_session, capture):
    raw = b"{not json at all"
    res = client.post(
        capture["source"]["ingest_path"],
        content=raw,
        headers={
            "Content-Type": "application/json",
            sources_service.SIGNATURE_HEADER: sources_service.sign(capture["secret"], raw),
        },
    )
    assert res.status_code == 400
    assert db_session.query(Lead).count() == 0

    source = _source_row(db_session, capture["source"])
    assert "not json at all" in source.last_error
    assert source.last_sync_at is None


def test_payload_missing_a_phone_is_refused_not_half_created(client, db_session, capture):
    res = _post(client, capture["source"], {"name": "Anita Rao", "city": "Hyderabad"},
                secret=capture["secret"])
    assert res.status_code == 422
    assert "phone" in res.json()["detail"]
    assert db_session.query(Lead).count() == 0
    assert db_session.query(LeadEnquiry).count() == 0

    source = _source_row(db_session, capture["source"])
    # The founder needs the field names that DID arrive, or the mapping is
    # unfixable from this end.
    assert "city" in source.last_error
    assert source.last_sync_at is None


def test_a_junk_phone_number_is_refused(client, db_session, capture):
    res = _post(client, capture["source"], {"name": "Anita", "phone": "12"},
                secret=capture["secret"])
    assert res.status_code == 422
    assert db_session.query(Lead).count() == 0
    assert _source_row(db_session, capture["source"]).last_error is not None


def test_a_successful_delivery_clears_a_previous_error(client, db_session, capture):
    _post(client, capture["source"], {"name": "Anita"}, secret=capture["secret"])
    assert _source_row(db_session, capture["source"]).last_error is not None

    _post(client, capture["source"], {"name": "Anita", "phone": "9876543210"},
          secret=capture["secret"])
    source = _source_row(db_session, capture["source"])
    assert source.last_error is None
    assert source.last_sync_at is not None


# ---------------------------------------------------------------------------
# R1a — field mapping
# ---------------------------------------------------------------------------

def test_spreadsheet_header_aliases_are_reused_for_webhooks(client, db_session, capture):
    """The mapping table is the CSV importer's, imported rather than copied —
    so "Mobile No" works in a webhook exactly as it does in a sheet."""
    res = _post(client, capture["source"],
                {"Full Name": "Ravi Kumar", "Mobile No": "+91 90000 11111",
                 "Enquiry Type": "Rhinoplasty"},
                secret=capture["secret"])
    assert res.status_code == 200, res.text

    lead = db_session.query(Lead).one()
    assert lead.name == "Ravi Kumar"
    assert lead.contact_key == "9000011111"
    assert lead.reason == "Rhinoplasty"


def test_nested_payloads_are_mapped(client, db_session, capture):
    res = _post(client, capture["source"],
                {"event": "new_lead", "data": {"lead": {"name": "Deep Nested", "phone": "9123456780"}}},
                secret=capture["secret"])
    assert res.status_code == 200, res.text
    assert db_session.query(Lead).one().name == "Deep Nested"


def test_a_custom_field_map_replaces_the_default(client, db_session, capture):
    client.patch(
        f"/api/lead-sources/{capture['source']['id']}",
        headers=capture["headers"],
        json={"field_map": {"customer": "name", "cell": "phone"}},
    )
    res = _post(client, capture["source"], {"customer": "Mapped Person", "cell": "9876500001"},
                secret=capture["secret"])
    assert res.status_code == 200, res.text
    assert db_session.query(Lead).one().name == "Mapped Person"


# ---------------------------------------------------------------------------
# R1a — ad click identifiers (captured now because they cannot be captured later)
# ---------------------------------------------------------------------------

def test_ad_click_ids_are_promoted_to_the_lead_and_kept_on_the_enquiry(client, db_session, capture):
    payload = {
        "name": "Ad Clicker",
        "phone": "9876500002",
        "fbclid": "FB.1.2.3",
        "tracking": {"gclid": "Cj0KCQ", "wbraid": "WB123"},
    }
    res = _post(client, capture["source"], payload, secret=capture["secret"])
    assert res.status_code == 200, res.text

    lead = db_session.query(Lead).one()
    assert lead.ad_click_ids == {"fbclid": "FB.1.2.3", "gclid": "Cj0KCQ", "wbraid": "WB123"}
    assert db_session.query(LeadEnquiry).one().payload["tracking"]["gclid"] == "Cj0KCQ"


def test_a_later_click_id_does_not_erase_an_earlier_one(client, db_session, capture):
    _post(client, capture["source"], {"name": "Ad Clicker", "phone": "9876500002",
                                      "fbclid": "FB.1"}, secret=capture["secret"])
    _post(client, capture["source"], {"name": "Ad Clicker", "phone": "9876500002",
                                      "gclid": "GG.2"}, secret=capture["secret"])
    lead = db_session.query(Lead).one()
    assert lead.ad_click_ids == {"fbclid": "FB.1", "gclid": "GG.2"}


def test_metas_leadgen_id_is_kept(client, db_session, capture):
    _post(client, capture["source"], {"name": "Meta Lead", "phone": "9876500003",
                                      "lead_id": "1234567890"}, secret=capture["secret"])
    assert db_session.query(Lead).one().ad_click_ids == {"lead_id": "1234567890"}


# ---------------------------------------------------------------------------
# The architectural constraint: everything goes through create_lead_row()
# ---------------------------------------------------------------------------

def test_ingest_calls_create_lead_row(client, db_session, capture, monkeypatch):
    """Dedupe, assignment, provenance, DND and the re-enquiry merge all live in
    `create_lead_row`. An adapter that wrote a Lead itself would bypass every
    one of them silently, so the funnel is asserted rather than trusted."""
    import app.api.ingest as ingest_module

    calls = []
    real = ingest_module.create_lead_row

    def _spy(*args, **kwargs):
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(ingest_module, "create_lead_row", _spy)
    res = _post(client, capture["source"], {"name": "Funnelled", "phone": "9876500004"},
                secret=capture["secret"])
    assert res.status_code == 200, res.text
    assert len(calls) == 1
    assert calls[0]["origin"] is ingest_module.LeadOrigin.CAPTURED
    assert calls[0]["source_id"] == capture["source"]["id"]


def test_no_capture_module_constructs_a_lead_row_itself(client):
    """The static half of the same guard: a future adapter that reaches for
    `Lead(...)` instead of `create_lead_row()` fails here, at the moment it is
    written, rather than in production when a lead is never assigned."""
    import pathlib

    import app.api.ingest as ingest_module
    import app.services.lead_sources as sources_module

    for module in (ingest_module, sources_module):
        text = pathlib.Path(module.__file__).read_text()
        assert "Lead(" not in text, f"{module.__name__} builds a Lead row directly"
        assert "db.add(Lead" not in text


# ---------------------------------------------------------------------------
# R2 — re-enquiry merge
# ---------------------------------------------------------------------------

def test_a_captured_duplicate_merges_and_returns_success(client, db_session, capture):
    first = _post(client, capture["source"], {"name": "Anita Rao", "phone": "9876543210"},
                  secret=capture["secret"])
    assert first.json()["status"] == "created"

    second = _post(client, capture["source"],
                   {"name": "Anita Rao", "phone": "+91 98765 43210", "message": "still interested"},
                   secret=capture["secret"])
    # Never an error to the sender: a 409 to a webhook is how a retry-storm starts.
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["status"] == "re_enquiry"
    assert body["enquiry_count"] == 2

    assert db_session.query(Lead).count() == 1
    assert db_session.query(LeadEnquiry).count() == 2


def test_a_manual_duplicate_is_still_a_hard_409(client, db_session, capture):
    """Decision D1: the 2026-09-03 guard-rail against a telecaller re-adding a
    teammate's lead is untouched by the merge behaviour."""
    _post(client, capture["source"], {"name": "Anita Rao", "phone": "9876543210"},
          secret=capture["secret"])

    res = client.post("/api/leads", headers=capture["headers"],
                      json={"name": "Anita Rao", "phone": "9876543210"})
    assert res.status_code == 409
    assert db_session.query(Lead).count() == 1
    # A refused manual entry is not an enquiry either.
    assert db_session.query(LeadEnquiry).count() == 1


def test_a_re_enquiry_never_moves_the_deal(client, db_session, capture):
    _post(client, capture["source"], {"name": "Anita Rao", "phone": "9876543210"},
          secret=capture["secret"])

    lead = db_session.query(Lead).one()
    closed = datetime(2026, 9, 1, tzinfo=timezone.utc)
    lead.pipeline_stage = "Negotiation"
    lead.deal_value = 75000
    lead.closed_at = closed
    lead.client_since = closed
    db_session.commit()

    res = _post(client, capture["source"], {"name": "Anita Rao", "phone": "9876543210"},
                secret=capture["secret"])
    assert res.status_code == 200, res.text

    db_session.refresh(lead)
    assert lead.pipeline_stage == "Negotiation"
    assert lead.deal_value == 75000
    assert lead.closed_at is not None
    assert lead.client_since is not None


def test_an_archived_lead_is_revived_and_logs_the_enquiry(client, db_session, capture):
    _post(client, capture["source"], {"name": "Anita Rao", "phone": "9876543210"},
          secret=capture["secret"])
    lead = db_session.query(Lead).one()
    lead.deleted_at = datetime.now(timezone.utc)
    lead.pipeline_stage = "Closed Lost"
    db_session.commit()

    res = _post(client, capture["source"], {"name": "Anita Rao", "phone": "9876543210"},
                secret=capture["secret"])
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "restored"

    db_session.refresh(lead)
    assert lead.deleted_at is None
    assert lead.pipeline_stage == "New"           # the existing revive path, unchanged
    assert db_session.query(LeadEnquiry).count() == 2


def test_a_re_enquiry_pushes_to_the_assigned_owner(client, db_session, capture, monkeypatch):
    import app.services.leads_intel as leads_intel

    sent = []
    monkeypatch.setattr(leads_intel, "send_push_to_user",
                        lambda db, user_id, **kw: sent.append((user_id, kw)))

    _post(client, capture["source"], {"name": "Anita Rao", "phone": "9876543210"},
          secret=capture["secret"])
    sent.clear()
    _post(client, capture["source"], {"name": "Anita Rao", "phone": "9876543210"},
          secret=capture["secret"])

    assert [user_id for user_id, _ in sent] == [capture["telecaller"].id]
    assert sent[0][1]["data"]["type"] == "lead_re_enquiry"


def test_an_unassigned_re_enquiry_goes_to_the_founder(client, db_session, monkeypatch):
    """No telecaller in the org, so nothing is assigned and the founder is the
    only person who can act on it."""
    import app.services.leads_intel as leads_intel

    headers, org_id = _founder(client)
    source = _make_source(client, headers)
    sent = []
    monkeypatch.setattr(leads_intel, "send_push_to_user",
                        lambda db, user_id, **kw: sent.append(user_id))

    _post(client, source, {"name": "Anita Rao", "phone": "9876543210"}, secret=source["secret"])
    sent.clear()
    _post(client, source, {"name": "Anita Rao", "phone": "9876543210"}, secret=source["secret"])

    founder = db_session.query(User).filter(User.role == "founder").one()
    assert sent == [founder.id]
    assert db_session.query(Notification).filter(
        Notification.type == "lead_re_enquiry"
    ).count() == 1


def test_one_failing_source_does_not_touch_another(client, db_session, capture):
    """R1a: sources are isolated. A sender signing with a stale secret must not
    make a healthy integration next to it look broken."""
    other = _make_source(client, capture["headers"], label="IndiaMart", kind="indiamart")

    _post(client, capture["source"], {"name": "Anita"}, secret=capture["secret"])      # fails
    ok = _post(client, other, {"name": "Ravi", "phone": "9876500009"}, secret=other["secret"])
    assert ok.status_code == 200, ok.text

    broken = _source_row(db_session, capture["source"])
    healthy = _source_row(db_session, other)
    assert broken.last_error is not None and broken.last_sync_at is None
    assert healthy.last_error is None and healthy.last_sync_at is not None


# ---------------------------------------------------------------------------
# What the telecaller app can see about provenance
# ---------------------------------------------------------------------------

def test_lead_detail_carries_the_enquiry_history_and_the_dnd_flag(client, db_session, capture):
    """R2 wants "Nth enquiry · source · date" on the lead, and R24a wants the
    call action disabled with a stated reason — both need the data to reach
    the app."""
    from app.services.leads_intel import lead_detail_for_telecaller

    _post(client, capture["source"], {"name": "Anita Rao", "phone": "9876543210"},
          secret=capture["secret"])
    _post(client, capture["source"], {"name": "Anita Rao", "phone": "9876543210"},
          secret=capture["secret"])
    client.post("/api/dnd", headers=capture["headers"], json={"phone": "9876543210"})

    detail = lead_detail_for_telecaller("9876543210", db_session, capture["telecaller"])
    assert detail["dnd"] is True
    assert [e["label"] for e in detail["enquiries"]] == ["2nd enquiry", "1st enquiry"]
    assert detail["enquiries"][0]["source"] == "Website form"
    # Evidence stays server-side; the screen gets the fact, not the payload.
    assert "payload" not in detail["enquiries"][0]
