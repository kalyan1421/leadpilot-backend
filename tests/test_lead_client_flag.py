"""`Lead.client_since` — the customer flag that is deliberately NOT a kanban
stage.

Two invariants, both covered here:

  1. "Client" is a COLUMN, not a 10th kanban stage. Every revenue/goal query in
     dashboard.py keys off `pipeline_stage == "Closed Won"`, so a client parked
     in a stage of their own would silently drop out of revenue. Keeping the two
     separate is what lets a client sit at ANY stage — including a reopened deal
     mid-negotiation — while still counting correctly.

  2. Being a customer survives a reopened deal. `closed_at` is cleared when a
     lead moves back out of Closed Won (so revenue can't double-count);
     `client_since` must NOT be, and must keep its ORIGINAL date.

NOTE: converting a lead to a client now moves it to Closed Won on purpose (the
founder asked for it, and the UI confirms first), so marking a client IS a
revenue event. An earlier version of this file asserted the opposite; that was
the older contract, not a bug being papered over.
"""

from datetime import datetime, timedelta, timezone

from app.models import Lead


def _register_founder(client, email="founder@example.com"):
    return client.post(
        "/api/auth/register",
        json={"org_name": "Acme", "name": "Founder", "email": email, "password": "FounderPass123!"},
    ).json()


def _headers(founder):
    return {"Authorization": f"Bearer {founder['access_token']}"}


def _create_lead(client, headers, name="Anjali Rao", phone="9000000001"):
    res = client.post("/api/leads", headers=headers, json={"name": name, "phone": phone})
    assert res.status_code == 201, res.text
    return res.json()


def _lead_row(db_session, contact_key):
    return db_session.query(Lead).filter(Lead.contact_key == contact_key).first()


def _board_lead(client, headers, lead_id):
    leads = client.get("/api/leads/board", headers=headers).json()["leads"]
    return next(l for l in leads if l["id"] == lead_id)


def test_closing_a_deal_marks_the_lead_a_client(client, db_session):
    founder = _register_founder(client)
    headers = _headers(founder)
    created = _create_lead(client, headers)
    lead = _lead_row(db_session, created["contact_key"])
    assert lead.client_since is None

    res = client.patch(
        f"/api/leads/{lead.id}/stage", headers=headers,
        json={"stage": "Closed Won", "deal_value": 250000},
    )
    assert res.status_code == 200, res.text

    db_session.refresh(lead)
    assert lead.client_since is not None
    assert _board_lead(client, headers, lead.id)["is_client"] is True


def test_client_status_survives_reopening_and_keeps_the_original_date(client, db_session):
    """The core of the design: reopening a deal puts the DEAL back in play, it
    does not un-customer the person — and re-closing must not reset the date
    they became one."""
    founder = _register_founder(client)
    headers = _headers(founder)
    created = _create_lead(client, headers)
    lead = _lead_row(db_session, created["contact_key"])

    client.patch(f"/api/leads/{lead.id}/stage", headers=headers,
                 json={"stage": "Closed Won", "deal_value": 100000})
    db_session.refresh(lead)
    first_client_since = lead.client_since
    assert first_client_since is not None

    # Backward moves out of Closed Won require a note (see _apply_stage_update).
    res = client.patch(f"/api/leads/{lead.id}/stage", headers=headers,
                       json={"stage": "Negotiation", "note": "Customer asked to renegotiate scope."})
    assert res.status_code == 200, res.text
    db_session.refresh(lead)
    # closed_at IS cleared (revenue must not double-count) ...
    assert lead.closed_at is None
    # ... client_since is NOT.
    assert lead.client_since == first_client_since
    assert _board_lead(client, headers, lead.id)["is_client"] is True

    # Re-closing keeps the original date rather than restamping it.
    client.patch(f"/api/leads/{lead.id}/stage", headers=headers,
                 json={"stage": "Closed Won", "deal_value": 120000})
    db_session.refresh(lead)
    assert lead.client_since == first_client_since


def test_converting_moves_the_lead_to_closed_won_and_counts_revenue(client, db_session):
    """Converting is now DELIBERATELY a revenue event: a client is someone who
    bought, so the stage follows and the deal value lands in the month's
    figures. (This replaced an earlier contract where marking a client left the
    stage alone — the founder asked for the stage to follow, which is why the
    UI confirms before doing it.)"""
    founder = _register_founder(client)
    headers = _headers(founder)
    created = _create_lead(client, headers, name="Open Lead", phone="9000000003")
    lead = _lead_row(db_session, created["contact_key"])
    assert lead.pipeline_stage == "New"

    before = client.get("/api/dashboard/revenue?range=30", headers=headers).json()

    res = client.patch(
        f"/api/leads/{lead.id}/details", headers=headers,
        json={"is_client": True, "deal_value": 250000},
    )
    assert res.status_code == 200, res.text

    db_session.refresh(lead)
    assert lead.pipeline_stage == "Closed Won"
    assert lead.deal_value == 250000
    assert lead.client_since is not None
    # closed_at is what revenue keys off — the stage move must go through the
    # normal path, not a bare pipeline_stage assignment.
    assert lead.closed_at is not None

    after = client.get("/api/dashboard/revenue?range=30", headers=headers).json()
    assert after["mtd_total"] == before["mtd_total"] + 250000


def test_converting_without_a_deal_value_still_wins_the_deal(client, db_session):
    """Deal value is optional — a clinic often converts someone before any
    money is agreed, and blocking that would push them to invent a number."""
    founder = _register_founder(client)
    headers = _headers(founder)
    created = _create_lead(client, headers)
    lead = _lead_row(db_session, created["contact_key"])

    res = client.patch(f"/api/leads/{lead.id}/details", headers=headers, json={"is_client": True})

    assert res.status_code == 200, res.text
    db_session.refresh(lead)
    assert lead.pipeline_stage == "Closed Won"
    assert lead.deal_value is None


def test_converting_an_already_won_lead_keeps_its_deal_value(client, db_session):
    """Marking an existing Closed Won lead as a client must not blank the
    value that was recorded when it closed."""
    founder = _register_founder(client)
    headers = _headers(founder)
    created = _create_lead(client, headers)
    lead = _lead_row(db_session, created["contact_key"])
    client.patch(f"/api/leads/{lead.id}/stage", headers=headers,
                 json={"stage": "Closed Won", "deal_value": 400000})

    client.patch(f"/api/leads/{lead.id}/details", headers=headers, json={"is_client": True})

    db_session.refresh(lead)
    assert lead.deal_value == 400000
    assert lead.pipeline_stage == "Closed Won"


def test_unmarking_a_client_does_not_reopen_the_deal(client, db_session):
    """The stage move is one-way. The deal was still won; reopening it is a
    separate, explicit action that requires a note."""
    founder = _register_founder(client)
    headers = _headers(founder)
    created = _create_lead(client, headers)
    lead = _lead_row(db_session, created["contact_key"])
    client.patch(f"/api/leads/{lead.id}/details", headers=headers,
                 json={"is_client": True, "deal_value": 100000})

    client.patch(f"/api/leads/{lead.id}/details", headers=headers, json={"is_client": False})

    db_session.refresh(lead)
    assert lead.client_since is None
    assert lead.pipeline_stage == "Closed Won"
    assert lead.deal_value == 100000


def test_a_client_at_a_non_won_stage_still_reads_as_a_client(client, db_session):
    """Conversion moves the stage forward, but a client REOPENED for a new deal
    sits at an active stage and must keep their client status — the original
    reason this is a column and not a kanban stage."""
    founder = _register_founder(client)
    headers = _headers(founder)
    created = _create_lead(client, headers)
    lead = _lead_row(db_session, created["contact_key"])
    client.patch(f"/api/leads/{lead.id}/details", headers=headers, json={"is_client": True})

    client.patch(f"/api/leads/{lead.id}/stage", headers=headers,
                 json={"stage": "Negotiation", "note": "Back for a second treatment."})

    db_session.refresh(lead)
    assert lead.pipeline_stage == "Negotiation"
    assert lead.client_since is not None
    assert _board_lead(client, headers, lead.id)["is_client"] is True


def test_founder_can_mark_and_unmark_by_hand(client, db_session):
    founder = _register_founder(client)
    headers = _headers(founder)
    created = _create_lead(client, headers)
    lead = _lead_row(db_session, created["contact_key"])

    client.patch(f"/api/leads/{lead.id}/details", headers=headers, json={"is_client": True})
    db_session.refresh(lead)
    marked_at = lead.client_since
    assert marked_at is not None

    # Re-marking is idempotent — it must not restamp the date.
    client.patch(f"/api/leads/{lead.id}/details", headers=headers, json={"is_client": True})
    db_session.refresh(lead)
    assert lead.client_since == marked_at

    client.patch(f"/api/leads/{lead.id}/details", headers=headers, json={"is_client": False})
    db_session.refresh(lead)
    assert lead.client_since is None
    assert _board_lead(client, headers, lead.id)["is_client"] is False


def test_is_client_must_be_a_boolean(client, db_session):
    founder = _register_founder(client)
    headers = _headers(founder)
    created = _create_lead(client, headers)
    lead = _lead_row(db_session, created["contact_key"])

    res = client.patch(f"/api/leads/{lead.id}/details", headers=headers, json={"is_client": "yes"})
    assert res.status_code == 422, res.text


def test_details_patch_still_rejects_unknown_fields(client, db_session):
    """is_client was added to the allow-list by hand — make sure that didn't
    accidentally open the endpoint up to arbitrary field writes."""
    founder = _register_founder(client)
    headers = _headers(founder)
    created = _create_lead(client, headers)
    lead = _lead_row(db_session, created["contact_key"])

    res = client.patch(f"/api/leads/{lead.id}/details", headers=headers, json={"pipeline_stage": "Closed Won"})
    assert res.status_code == 422, res.text


def test_telecaller_can_flag_their_own_lead_by_contact(client, db_session):
    founder = _register_founder(client)
    headers = _headers(founder)
    invited = client.post(
        "/api/team/invite", headers=headers,
        json={"email": "tc@example.com", "name": "TC", "role": "telecaller"},
    ).json()
    tc_token = client.post(
        "/api/auth/login",
        json={"email": "tc@example.com", "password": invited["temp_password"]},
    ).json()["access_token"]
    tc_headers = {"Authorization": f"Bearer {tc_token}"}

    created = client.post(
        "/api/leads", headers=tc_headers, json={"name": "Mine", "phone": "9000000004"}
    ).json()

    res = client.patch(
        f"/api/leads/by-contact/{created['contact_key']}/client",
        headers=tc_headers, json={"is_client": True},
    )
    assert res.status_code == 200, res.text
    assert res.json()["is_client"] is True
    assert res.json()["client_since"] is not None

    off = client.patch(
        f"/api/leads/by-contact/{created['contact_key']}/client",
        headers=tc_headers, json={"is_client": False},
    )
    assert off.status_code == 200
    assert off.json()["is_client"] is False


def test_client_endpoint_rejects_a_missing_or_non_boolean_flag(client):
    founder = _register_founder(client)
    headers = _headers(founder)
    created = _create_lead(client, headers)

    assert client.patch(
        f"/api/leads/by-contact/{created['contact_key']}/client", headers=headers, json={}
    ).status_code == 422
    assert client.patch(
        f"/api/leads/by-contact/{created['contact_key']}/client", headers=headers, json={"is_client": 1}
    ).status_code == 422


def test_scoped_telecaller_cannot_flag_someone_elses_lead(client, db_session):
    """With strict_lead_scoping on, knowing a contact_key must not be enough to
    change another telecaller's lead — and the refusal is a 404, so it doesn't
    confirm the lead exists."""
    founder = _register_founder(client)
    headers = _headers(founder)
    client.patch("/api/auth/org", headers=headers, json={"strict_lead_scoping": True})

    def _invite(email, name):
        invited = client.post(
            "/api/team/invite", headers=headers,
            json={"email": email, "name": name, "role": "telecaller"},
        ).json()
        token = client.post(
            "/api/auth/login", json={"email": email, "password": invited["temp_password"]}
        ).json()["access_token"]
        return {"Authorization": f"Bearer {token}"}

    owner = _invite("owner@example.com", "Owner")
    intruder = _invite("intruder@example.com", "Intruder")

    created = client.post(
        "/api/leads", headers=owner, json={"name": "Owned", "phone": "9000000005"}
    ).json()

    res = client.patch(
        f"/api/leads/by-contact/{created['contact_key']}/client",
        headers=intruder, json={"is_client": True},
    )
    assert res.status_code == 404, res.text

    lead = _lead_row(db_session, created["contact_key"])
    assert lead.client_since is None


def test_archived_lead_keeps_client_status_through_restore(client, db_session):
    founder = _register_founder(client)
    headers = _headers(founder)
    created = _create_lead(client, headers)
    lead = _lead_row(db_session, created["contact_key"])
    client.patch(f"/api/leads/{lead.id}/details", headers=headers, json={"is_client": True})
    db_session.refresh(lead)
    marked_at = lead.client_since

    assert client.delete(f"/api/leads/{lead.id}", headers=headers).status_code == 200
    assert client.post(f"/api/leads/{lead.id}/restore", headers=headers).status_code == 200

    db_session.expire_all()
    restored = _lead_row(db_session, created["contact_key"])
    assert restored.client_since == marked_at
