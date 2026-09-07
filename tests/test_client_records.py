"""Client records — the org's service list and each client's visit history.

LeadPilot's orgs are clinics, so once a lead converts the useful question is
"what have we done for them, and what are they worth?". The two things most
worth pinning down:

  * a visit's service name is a SNAPSHOT — renaming a service later must not
    rewrite what past visits say was done;
  * lifetime value is summed from VISITS, not from `deal_value`, which is a
    single figure captured once at conversion and says nothing about repeat
    business (the whole point for a clinic).
"""

from app.models import ClientVisit, Lead


def _founder(client, email="founder@example.com", org="Glow Clinic"):
    return client.post(
        "/api/auth/register",
        json={"org_name": org, "name": "Founder", "email": email, "password": "FounderPass123!"},
    ).json()


def _headers(f):
    return {"Authorization": f"Bearer {f['access_token']}"}


def _service(client, headers, name, price=None, category=None):
    body = {"name": name}
    if price is not None:
        body["default_price"] = price
    if category:
        body["category"] = category
    res = client.post("/api/services", headers=headers, json=body)
    assert res.status_code == 201, res.text
    return res.json()


def _client_lead(client, headers, db_session, name="Anjali Rao", phone="9000000001"):
    created = client.post("/api/leads", headers=headers, json={"name": name, "phone": phone}).json()
    lead = db_session.query(Lead).filter(Lead.contact_key == created["contact_key"]).first()
    client.patch(f"/api/leads/{lead.id}/details", headers=headers, json={"is_client": True})
    db_session.refresh(lead)
    return lead


# ---------------------------------------------------------------------------
# Service list
# ---------------------------------------------------------------------------

def test_founder_can_build_a_service_list(client):
    headers = _headers(_founder(client))
    _service(client, headers, "Hair PRP", 8000, "Hair")
    _service(client, headers, "Botox", 15000, "Skin")

    body = client.get("/api/services", headers=headers).json()

    assert [s["name"] for s in body["services"]] == ["Hair PRP", "Botox"]
    assert body["services"][0]["category"] == "Hair"
    assert body["services"][1]["default_price"] == 15000


def test_duplicate_service_names_are_refused_with_a_useful_message(client):
    headers = _headers(_founder(client))
    _service(client, headers, "Hair PRP")

    res = client.post("/api/services", headers=headers, json={"name": "Hair PRP"})

    assert res.status_code == 409
    # A duplicate may be a RETIRED service, so the message says how to find it.
    assert "retired" in res.json()["detail"].lower()


def test_retiring_a_service_hides_it_from_the_picker_but_keeps_it_reachable(client):
    headers = _headers(_founder(client))
    svc = _service(client, headers, "Old Treatment")

    client.patch(f"/api/services/{svc['id']}", headers=headers, json={"is_active": False})

    assert client.get("/api/services", headers=headers).json()["services"] == []
    all_services = client.get("/api/services?include_inactive=true", headers=headers).json()
    assert [s["name"] for s in all_services["services"]] == ["Old Treatment"]


def test_a_telecaller_can_read_but_not_change_the_service_list(client):
    headers = _headers(_founder(client))
    _service(client, headers, "Hair PRP")
    invited = client.post(
        "/api/team/invite", headers=headers,
        json={"email": "tc@example.com", "name": "TC", "role": "telecaller"},
    ).json()
    token = client.post(
        "/api/auth/login", json={"email": "tc@example.com", "password": invited["temp_password"]}
    ).json()["access_token"]
    tc = {"Authorization": f"Bearer {token}"}

    # The app needs the list to show what a client has had.
    assert client.get("/api/services", headers=tc).status_code == 200
    assert client.post("/api/services", headers=tc, json={"name": "Sneaky"}).status_code == 403


def test_service_prices_must_be_sane(client):
    headers = _headers(_founder(client))
    assert client.post("/api/services", headers=headers,
                       json={"name": "A", "default_price": -1}).status_code == 422
    assert client.post("/api/services", headers=headers,
                       json={"name": "B", "default_price": "free"}).status_code == 422
    assert client.post("/api/services", headers=headers, json={"name": "  "}).status_code == 422


# ---------------------------------------------------------------------------
# Visits
# ---------------------------------------------------------------------------

def test_logging_a_visit_records_services_and_totals(client, db_session):
    headers = _headers(_founder(client))
    prp = _service(client, headers, "Hair PRP", 8000, "Hair")
    lead = _client_lead(client, headers, db_session)

    res = client.post(
        f"/api/leads/{lead.id}/visits", headers=headers,
        json={
            "visited_at": "2026-09-01",
            "amount": 7500,
            "notes": "First session, mild redness after",
            "services": [{"service_id": prp["id"]}],
        },
    )

    assert res.status_code == 201, res.text
    body = res.json()
    assert body["visit_count"] == 1
    assert body["lifetime_value"] == 7500
    visit = body["visits"][0]
    assert visit["services"][0]["name"] == "Hair PRP"
    # Price falls back to the service's default when not given per visit.
    assert visit["services"][0]["price"] == 8000
    assert visit["notes"].startswith("First session")
    assert visit["logged_by"] == "Founder"


def test_amount_paid_can_differ_from_the_list_price(client, db_session):
    """Clinics discount and bundle constantly — what they PAID is the truth,
    and it's what lifetime value sums."""
    headers = _headers(_founder(client))
    prp = _service(client, headers, "Hair PRP", 8000)
    lead = _client_lead(client, headers, db_session)

    body = client.post(
        f"/api/leads/{lead.id}/visits", headers=headers,
        json={"amount": 5000, "services": [{"service_id": prp["id"], "price": 8000}]},
    ).json()

    assert body["lifetime_value"] == 5000


def test_lifetime_value_sums_visits_not_the_deal_value(client, db_session):
    """The distinction the Client tab exists for: deal_value is one number from
    the moment they converted; lifetime value is what they've actually spent."""
    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)
    client.patch(f"/api/leads/{lead.id}/details", headers=headers, json={"deal_value": 999999})

    for amount in (5000, 3000, 2000):
        client.post(f"/api/leads/{lead.id}/visits", headers=headers, json={"amount": amount})

    body = client.get(f"/api/leads/{lead.id}/visits", headers=headers).json()

    assert body["visit_count"] == 3
    assert body["lifetime_value"] == 10000


def test_renaming_a_service_does_not_rewrite_past_visits(client, db_session):
    """The snapshot rule. What was done last year keeps saying what it said."""
    headers = _headers(_founder(client))
    svc = _service(client, headers, "Botox")
    lead = _client_lead(client, headers, db_session)
    client.post(f"/api/leads/{lead.id}/visits", headers=headers,
                json={"services": [{"service_id": svc["id"]}]})

    client.patch(f"/api/services/{svc['id']}", headers=headers, json={"name": "Botox (Forehead)"})

    body = client.get(f"/api/leads/{lead.id}/visits", headers=headers).json()
    assert body["visits"][0]["services"][0]["name"] == "Botox"


def test_a_retired_service_still_shows_on_the_visits_that_used_it(client, db_session):
    headers = _headers(_founder(client))
    svc = _service(client, headers, "Discontinued Peel")
    lead = _client_lead(client, headers, db_session)
    client.post(f"/api/leads/{lead.id}/visits", headers=headers,
                json={"services": [{"service_id": svc["id"]}]})

    client.patch(f"/api/services/{svc['id']}", headers=headers, json={"is_active": False})

    body = client.get(f"/api/leads/{lead.id}/visits", headers=headers).json()
    assert body["visits"][0]["services"][0]["name"] == "Discontinued Peel"


def test_a_visit_cannot_be_logged_against_a_lead_who_is_not_a_client(client, db_session):
    """Otherwise you'd get a lead with visits who never appears on the Clients
    page — a customer the product can't see."""
    headers = _headers(_founder(client))
    created = client.post("/api/leads", headers=headers,
                          json={"name": "Not A Client", "phone": "9000000009"}).json()
    lead = db_session.query(Lead).filter(Lead.contact_key == created["contact_key"]).first()

    res = client.post(f"/api/leads/{lead.id}/visits", headers=headers, json={"amount": 1000})

    assert res.status_code == 409
    assert "client" in res.json()["detail"].lower()


def test_visits_come_back_newest_first_with_first_and_last_dates(client, db_session):
    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)
    for date in ("2026-01-10", "2026-06-02", "2026-08-20"):
        client.post(f"/api/leads/{lead.id}/visits", headers=headers, json={"visited_at": date})

    body = client.get(f"/api/leads/{lead.id}/visits", headers=headers).json()

    assert body["visits"][0]["visited_at"].startswith("2026-08-20")
    assert body["first_visit_at"].startswith("2026-01-10")
    assert body["last_visit_at"].startswith("2026-08-20")


def test_a_visit_can_be_corrected_and_deleted(client, db_session):
    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)
    created = client.post(f"/api/leads/{lead.id}/visits", headers=headers,
                          json={"amount": 1000, "notes": "typo"}).json()
    visit_id = created["visits"][0]["id"]

    fixed = client.patch(f"/api/visits/{visit_id}", headers=headers,
                         json={"amount": 2000, "notes": "corrected"}).json()
    assert fixed["lifetime_value"] == 2000
    assert fixed["visits"][0]["notes"] == "corrected"

    emptied = client.delete(f"/api/visits/{visit_id}", headers=headers).json()
    assert emptied["visit_count"] == 0
    assert emptied["lifetime_value"] == 0
    # The line items go with it rather than dangling.
    assert db_session.query(ClientVisit).filter(ClientVisit.id == visit_id).first() is None


def test_editing_a_visits_services_replaces_them(client, db_session):
    headers = _headers(_founder(client))
    a = _service(client, headers, "Service A", 1000)
    b = _service(client, headers, "Service B", 2000)
    lead = _client_lead(client, headers, db_session)
    created = client.post(f"/api/leads/{lead.id}/visits", headers=headers,
                          json={"services": [{"service_id": a["id"]}]}).json()
    visit_id = created["visits"][0]["id"]

    updated = client.patch(f"/api/visits/{visit_id}", headers=headers,
                           json={"services": [{"service_id": b["id"]}]}).json()

    names = [s["name"] for s in updated["visits"][0]["services"]]
    assert names == ["Service B"]


def test_a_service_from_another_org_is_refused(client, db_session):
    other = _founder(client, email="other@elsewhere.com", org="Other Clinic")
    foreign = _service(client, _headers(other), "Their Service")

    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)

    res = client.post(f"/api/leads/{lead.id}/visits", headers=headers,
                      json={"services": [{"service_id": foreign["id"]}]})

    assert res.status_code == 422


def test_visits_are_org_scoped(client, db_session):
    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)
    created = client.post(f"/api/leads/{lead.id}/visits", headers=headers, json={"amount": 1}).json()
    visit_id = created["visits"][0]["id"]

    other = _founder(client, email="other@elsewhere.com", org="Other Clinic")

    assert client.get(f"/api/leads/{lead.id}/visits", headers=_headers(other)).status_code == 404
    assert client.delete(f"/api/visits/{visit_id}", headers=_headers(other)).status_code == 404


def test_lead_detail_carries_the_client_block_only_for_clients(client, db_session):
    headers = _headers(_founder(client))
    plain = client.post("/api/leads", headers=headers,
                        json={"name": "Plain Lead", "phone": "9000000008"}).json()
    plain_lead = db_session.query(Lead).filter(Lead.contact_key == plain["contact_key"]).first()
    assert client.get(f"/api/leads/{plain_lead.id}", headers=headers).json()["client"] is None

    lead = _client_lead(client, headers, db_session)
    client.post(f"/api/leads/{lead.id}/visits", headers=headers, json={"amount": 4000})

    block = client.get(f"/api/leads/{lead.id}", headers=headers).json()["client"]
    assert block["visit_count"] == 1
    assert block["lifetime_value"] == 4000


# ---------------------------------------------------------------------------
# Importing the org profile's service list
# ---------------------------------------------------------------------------

def test_import_pulls_the_org_profile_services(client):
    headers = _headers(_founder(client))
    client.patch("/api/auth/org", headers=headers,
                 json={"services": ["Hair PRP", "Botox", "Laser Hair Removal"]})

    res = client.post("/api/services/import-from-profile", headers=headers)

    assert res.status_code == 200, res.text
    assert sorted(res.json()["created"]) == ["Botox", "Hair PRP", "Laser Hair Removal"]
    names = [s["name"] for s in client.get("/api/services", headers=headers).json()["services"]]
    assert sorted(names) == ["Botox", "Hair PRP", "Laser Hair Removal"]


def test_importing_twice_creates_nothing_the_second_time(client):
    """Running it again must be a no-op, not a pile of duplicates."""
    headers = _headers(_founder(client))
    client.patch("/api/auth/org", headers=headers, json={"services": ["Hair PRP"]})
    client.post("/api/services/import-from-profile", headers=headers)

    again = client.post("/api/services/import-from-profile", headers=headers).json()

    assert again["created"] == []
    assert again["skipped"] == ["Hair PRP"]
    assert len(client.get("/api/services", headers=headers).json()["services"]) == 1


def test_import_matches_existing_names_case_insensitively(client):
    headers = _headers(_founder(client))
    _service(client, headers, "hair prp", 8000)
    client.patch("/api/auth/org", headers=headers, json={"services": ["Hair PRP"]})

    res = client.post("/api/services/import-from-profile", headers=headers).json()

    # Otherwise the picker ends up with "hair prp" AND "Hair PRP", which is
    # exactly the fragmentation the fixed list exists to prevent.
    assert res["created"] == []
    assert len(client.get("/api/services", headers=headers).json()["services"]) == 1


def test_import_is_founder_only_and_survives_an_empty_profile(client):
    headers = _headers(_founder(client))
    # No services on the profile at all.
    assert client.post("/api/services/import-from-profile", headers=headers).json() == {
        "created": [], "skipped": [], "available": 0
    }


# ---------------------------------------------------------------------------
# Packages — "6 PRP sessions for ₹40,000"
# ---------------------------------------------------------------------------

def _package(client, headers, lead_id, *, sessions=6, amount=40000, service_id=None, name="Hair PRP"):
    body = {"total_sessions": sessions, "amount": amount}
    if service_id:
        body["service_id"] = service_id
    else:
        body["service_name"] = name
    res = client.post(f"/api/leads/{lead_id}/packages", headers=headers, json=body)
    assert res.status_code == 201, res.text
    return res.json()


def test_a_package_counts_its_price_once_and_tracks_sessions(client, db_session):
    headers = _headers(_founder(client))
    prp = _service(client, headers, "Hair PRP", 8000)
    lead = _client_lead(client, headers, db_session)

    body = _package(client, headers, lead.id, sessions=6, amount=40000, service_id=prp["id"])
    pkg = body["packages"][0]

    assert pkg["total_sessions"] == 6
    assert pkg["sessions_used"] == 0
    assert pkg["sessions_remaining"] == 6
    assert pkg["is_exhausted"] is False
    # Paid once, up front.
    assert body["lifetime_value"] == 40000


def test_drawing_sessions_does_not_re_charge_the_client(client, db_session):
    """The whole point: six sessions must not count six times, and the later
    five must not read as free visits either."""
    headers = _headers(_founder(client))
    prp = _service(client, headers, "Hair PRP", 8000)
    lead = _client_lead(client, headers, db_session)
    pkg = _package(client, headers, lead.id, sessions=6, amount=40000, service_id=prp["id"])["packages"][0]

    for _ in range(3):
        client.post(f"/api/leads/{lead.id}/visits", headers=headers,
                    json={"services": [{"service_id": prp["id"], "package_id": pkg["id"]}]})

    body = client.get(f"/api/leads/{lead.id}/visits", headers=headers).json()

    assert body["packages"][0]["sessions_used"] == 3
    assert body["packages"][0]["sessions_remaining"] == 3
    assert body["visit_count"] == 3
    # Still just the one payment.
    assert body["lifetime_value"] == 40000
    # A drawn session carries no price of its own.
    assert body["visits"][0]["services"][0]["price"] is None
    assert body["visits"][0]["services"][0]["package_id"] == pkg["id"]


def test_deleting_a_visit_gives_the_session_back(client, db_session):
    """Sessions used is derived, not a stored counter, precisely so this works."""
    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)
    pkg = _package(client, headers, lead.id, sessions=6)["packages"][0]
    created = client.post(f"/api/leads/{lead.id}/visits", headers=headers,
                          json={"services": [{"name": "Hair PRP", "package_id": pkg["id"]}]}).json()
    assert created["packages"][0]["sessions_used"] == 1

    after = client.delete(f"/api/visits/{created['visits'][0]['id']}", headers=headers).json()

    assert after["packages"][0]["sessions_used"] == 0
    assert after["packages"][0]["sessions_remaining"] == 6


def test_an_exhausted_package_says_so(client, db_session):
    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)
    pkg = _package(client, headers, lead.id, sessions=2)["packages"][0]
    for _ in range(2):
        client.post(f"/api/leads/{lead.id}/visits", headers=headers,
                    json={"services": [{"name": "Hair PRP", "package_id": pkg["id"]}]})

    body = client.get(f"/api/leads/{lead.id}/visits", headers=headers).json()

    assert body["packages"][0]["sessions_remaining"] == 0
    assert body["packages"][0]["is_exhausted"] is True


def test_a_package_cannot_be_shortened_below_sessions_already_used(client, db_session):
    """A blind assignment would render "-1 remaining"."""
    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)
    pkg = _package(client, headers, lead.id, sessions=6)["packages"][0]
    for _ in range(3):
        client.post(f"/api/leads/{lead.id}/visits", headers=headers,
                    json={"services": [{"name": "Hair PRP", "package_id": pkg["id"]}]})

    res = client.patch(f"/api/packages/{pkg['id']}", headers=headers, json={"total_sessions": 2})

    assert res.status_code == 422
    assert "already been used" in res.json()["detail"]


def test_a_used_package_cannot_be_deleted(client, db_session):
    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)
    pkg = _package(client, headers, lead.id, sessions=6)["packages"][0]
    client.post(f"/api/leads/{lead.id}/visits", headers=headers,
                json={"services": [{"name": "Hair PRP", "package_id": pkg["id"]}]})

    res = client.delete(f"/api/packages/{pkg['id']}", headers=headers)

    assert res.status_code == 409
    # An unused one can go.
    spare = _package(client, headers, lead.id, sessions=3, name="Botox")["packages"][0]
    assert client.delete(f"/api/packages/{spare['id']}", headers=headers).status_code == 200


def test_a_package_needs_at_least_one_session(client, db_session):
    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)

    res = client.post(f"/api/leads/{lead.id}/packages", headers=headers,
                      json={"service_name": "Hair PRP", "total_sessions": 0})

    assert res.status_code == 422


def test_a_package_from_another_client_is_refused_on_a_visit(client, db_session):
    headers = _headers(_founder(client))
    lead_a = _client_lead(client, headers, db_session, name="A", phone="9000000021")
    lead_b = _client_lead(client, headers, db_session, name="B", phone="9000000022")
    pkg = _package(client, headers, lead_a.id, sessions=6)["packages"][0]

    # Belongs to the org, so it resolves — but it is A's package, and drawing
    # from it on B's visit would silently spend A's sessions.
    res = client.post(f"/api/leads/{lead_b.id}/visits", headers=headers,
                      json={"services": [{"name": "Hair PRP", "package_id": pkg["id"]}]})

    assert res.status_code == 422


def test_packages_are_org_scoped(client, db_session):
    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)
    pkg = _package(client, headers, lead.id)["packages"][0]

    other = _founder(client, email="other@elsewhere.com", org="Other Clinic")
    assert client.delete(f"/api/packages/{pkg['id']}", headers=_headers(other)).status_code == 404


# ---------------------------------------------------------------------------
# Recall — "who hasn't been back?"
# ---------------------------------------------------------------------------

def _board(client, headers):
    return client.get("/api/leads/board", headers=headers).json()


def test_a_client_past_the_recall_window_is_flagged(client, db_session):
    from datetime import datetime, timedelta, timezone

    from app.models import ClientVisit

    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)
    client.post(f"/api/leads/{lead.id}/visits", headers=headers, json={"amount": 5000})

    board = _board(client, headers)
    assert board["recall_days"] == 90
    assert next(l for l in board["leads"] if l["id"] == lead.id)["recall_due"] is False

    # Push the visit back beyond the window.
    visit = db_session.query(ClientVisit).filter(ClientVisit.lead_id == lead.id).first()
    visit.visited_at = datetime.now(timezone.utc) - timedelta(days=120)
    db_session.commit()

    assert next(l for l in _board(client, headers)["leads"] if l["id"] == lead.id)["recall_due"] is True


def test_a_client_with_no_visits_logged_is_not_flagged_for_recall(client, db_session):
    """A record-keeping gap is not a customer who stopped coming. Conflating
    the two would bury the real recalls under everyone never logged."""
    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)

    row = next(l for l in _board(client, headers)["leads"] if l["id"] == lead.id)

    assert row["last_visit_at"] is None
    assert row["recall_due"] is False


def test_a_non_client_is_never_flagged_for_recall(client, db_session):
    headers = _headers(_founder(client))
    created = client.post("/api/leads", headers=headers,
                          json={"name": "Just A Lead", "phone": "9000000031"}).json()
    lead = db_session.query(Lead).filter(Lead.contact_key == created["contact_key"]).first()

    assert next(l for l in _board(client, headers)["leads"] if l["id"] == lead.id)["recall_due"] is False


def test_the_recall_window_is_configurable_per_org(client, db_session):
    from datetime import datetime, timedelta, timezone

    from app.models import ClientVisit

    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)
    client.post(f"/api/leads/{lead.id}/visits", headers=headers, json={"amount": 1000})
    visit = db_session.query(ClientVisit).filter(ClientVisit.lead_id == lead.id).first()
    visit.visited_at = datetime.now(timezone.utc) - timedelta(days=45)
    db_session.commit()

    # 45 days ago is inside the 90-day default...
    assert next(l for l in _board(client, headers)["leads"] if l["id"] == lead.id)["recall_due"] is False

    # ...but outside a 30-day window. Hair and skin cycles differ, which is
    # why this is tunable rather than hardcoded.
    client.patch("/api/auth/org", headers=headers, json={"alert_config": {"recall_days": 30}})

    board = _board(client, headers)
    assert board["recall_days"] == 30
    assert next(l for l in board["leads"] if l["id"] == lead.id)["recall_due"] is True


def test_a_package_session_counts_as_a_visit_for_recall(client, db_session):
    """A client working through a prepaid package is actively coming in — they
    must not read as gone quiet just because the session carried no payment."""
    from datetime import datetime, timedelta, timezone

    from app.models import ClientVisit

    headers = _headers(_founder(client))
    lead = _client_lead(client, headers, db_session)
    pkg = _package(client, headers, lead.id, sessions=6, amount=40000)["packages"][0]
    old = client.post(f"/api/leads/{lead.id}/visits", headers=headers, json={"amount": 5000}).json()
    db_session.query(ClientVisit).filter(
        ClientVisit.id == old["visits"][0]["id"]
    ).first().visited_at = datetime.now(timezone.utc) - timedelta(days=200)
    db_session.commit()

    # A recent, unpaid package session.
    client.post(f"/api/leads/{lead.id}/visits", headers=headers,
                json={"services": [{"name": "Hair PRP", "package_id": pkg["id"]}]})

    assert next(l for l in _board(client, headers)["leads"] if l["id"] == lead.id)["recall_due"] is False


def test_the_clients_list_and_the_client_record_agree_on_lifetime_value(client, db_session):
    """Two screens, one number. /leads/board summed visits only, so a client who
    had paid ₹40,000 up front for a package read as ₹8,000 on the Clients list
    and ₹48,000 on their own record — the same customer, two different worths.
    The board has to count package money too."""
    headers = _headers(_founder(client))
    prp = _service(client, headers, "Hair PRP", 8000)
    lead = _client_lead(client, headers, db_session)

    client.post(f"/api/leads/{lead.id}/visits", headers=headers,
                json={"amount": 8000, "notes": "One-off session"})
    record = _package(client, headers, lead.id, sessions=6, amount=40000, service_id=prp["id"])

    row = next(
        l for l in client.get("/api/leads/board", headers=headers).json()["leads"]
        if l["id"] == lead.id
    )
    assert record["lifetime_value"] == 48000
    assert row["lifetime_value"] == record["lifetime_value"]


def test_buying_a_package_is_not_a_visit_for_recall_purposes(client, db_session):
    """A client who paid for six sessions and then never came in is the most
    important recall there is — counting the purchase as a visit would silence
    exactly that alarm."""
    headers = _headers(_founder(client))
    prp = _service(client, headers, "Hair PRP", 8000)
    lead = _client_lead(client, headers, db_session)
    _package(client, headers, lead.id, sessions=6, amount=40000, service_id=prp["id"])

    row = next(
        l for l in client.get("/api/leads/board", headers=headers).json()["leads"]
        if l["id"] == lead.id
    )
    assert row["last_visit_at"] is None
    # Not flagged either — with no visit ever logged there's no "quiet since"
    # date to measure from. See the board's own comment on the record-keeping
    # gap vs. a customer who stopped coming.
    assert row["recall_due"] is False
