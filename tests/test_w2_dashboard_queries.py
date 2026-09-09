"""Phase 4 (dashboard side) — the behaviour the SQL rewrite has to preserve,
and the query shapes it exists to produce.

The route snapshot in tests/test_w2_dashboard_services.py pins the CONTRACT
(paths, methods, statuses). This file pins the parts a "just move the code"
refactor could quietly break:

  - the newest-analysis-per-contact query still skips failed/pending rows, so
    a lead whose latest call failed to analyse keeps its last real score
    rather than dropping to none;
  - "never called" is a NOT EXISTS on the Phase-3 `audio_calls.lead_id`, and
    still honours the legacy call_id-slug link for rows the backfill could
    not match;
  - the paginated listings page and total correctly;
  - the board does not issue a query per lead;
  - the handlers are synchronous and the tenant still reaches them.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from app.models import AudioCall, Lead, LeadAnalysis, Organization, User

NOW = datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _founder(client, org="Acme", email=None):
    email = email or f"f{uuid.uuid4().hex[:8]}@example.com"
    body = client.post("/api/auth/register", json={
        "org_name": org, "name": "Founder", "email": email, "password": "FounderPass123!",
    }).json()
    return body, {"Authorization": f"Bearer {body['access_token']}"}


def _org_id(db, founder):
    return db.query(User).filter(User.email == founder["user"]["email"]).first().org_id


def _lead(db, org_id, contact_key, *, stage="New", created_at=None, name=None, assigned_to=None):
    lead = Lead(
        id=str(uuid.uuid4()), org_id=org_id, contact_key=contact_key,
        name=name or f"Lead {contact_key}", phone=contact_key, pipeline_stage=stage,
        assigned_to=assigned_to, created_at=created_at or NOW, updated_at=created_at or NOW,
    )
    db.add(lead)
    db.commit()
    return lead


def _call(db, org_id, contact_key, *, lead_id=None, when=None, status="completed",
          verdict="Warm", score=50.0, telecaller_id=None):
    """One call and its analysis. `lead_id=None` reproduces a pre-Phase-3 row:
    the only link back to the lead is the slug inside `call_id`."""
    call_id = f"call_{contact_key}_{uuid.uuid4().hex[:8]}"
    db.add(AudioCall(
        call_id=call_id, org_id=org_id, lead_id=lead_id, telecaller_id=telecaller_id,
        transcript={"turns": [{"speaker": "agent", "text": "hi", "timestamp": "02:00"}]},
        audio_file_url="", timestamp=when or NOW,
    ))
    db.add(LeadAnalysis(
        id=str(uuid.uuid4()), call_id=call_id, org_id=org_id, status=status,
        lead_verdict=verdict, bant_score=score, agent_debrief={"total_score": 60},
    ))
    db.commit()
    return call_id


def _board_lead(client, headers, lead_id, **params):
    body = client.get("/api/leads/board", headers=headers, params=params).json()
    return next((row for row in body["leads"] if row["id"] == lead_id), None)


# ---------------------------------------------------------------------------
# 1. Newest analysis per contact — only completed rows take part
# ---------------------------------------------------------------------------

def test_a_failed_analysis_does_not_erase_the_last_real_score(client, db_session):
    """The window function partitions over every call of the lead, so the
    newest one wins — but only among `status='completed'` rows. A lead whose
    most recent call failed to analyse must keep the score from the call
    before it, not fall back to no score at all."""
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    lead = _lead(db_session, org_id, "9000000001")

    _call(db_session, org_id, lead.contact_key, lead_id=lead.id,
          when=NOW - timedelta(days=2), verdict="Hot", score=88.0)
    _call(db_session, org_id, lead.contact_key, lead_id=lead.id,
          when=NOW - timedelta(hours=1), status="failed", verdict=None, score=None)

    row = _board_lead(client, headers, lead.id)
    assert row["score"] == 88, "a failed newest call must not blank out the last completed score"


@pytest.mark.parametrize("ignored_status", ["failed", "pending", "processing", "not_relevant"])
def test_only_completed_analyses_are_ranked(client, db_session, ignored_status):
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    lead = _lead(db_session, org_id, "9000000002")

    _call(db_session, org_id, lead.contact_key, lead_id=lead.id,
          when=NOW - timedelta(days=3), verdict="Cold", score=21.0)
    _call(db_session, org_id, lead.contact_key, lead_id=lead.id, when=NOW,
          status=ignored_status, verdict="Hot", score=99.0)

    assert _board_lead(client, headers, lead.id)["score"] == 21


def test_the_newest_completed_call_wins(client, db_session):
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    lead = _lead(db_session, org_id, "9000000003")

    _call(db_session, org_id, lead.contact_key, lead_id=lead.id,
          when=NOW - timedelta(days=5), verdict="Cold", score=10.0)
    _call(db_session, org_id, lead.contact_key, lead_id=lead.id,
          when=NOW - timedelta(days=1), verdict="Hot", score=90.0)

    assert _board_lead(client, headers, lead.id)["score"] == 90


def test_a_legacy_call_with_no_lead_id_still_scores_its_lead(client, db_session):
    """Rows the Phase-3 backfill could not match carry a NULL `lead_id`; they
    are keyed by the slug in `call_id` instead. Both eras must resolve."""
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    lead = _lead(db_session, org_id, "9000000004")

    _call(db_session, org_id, lead.contact_key, lead_id=None, verdict="Hot", score=77.0)

    assert _board_lead(client, headers, lead.id)["score"] == 77


# ---------------------------------------------------------------------------
# 2. Wastage — NOT EXISTS over audio_calls.lead_id
# ---------------------------------------------------------------------------

def _wasted_ids(client, headers):
    return {row["id"] for row in client.get("/api/leads/wastage", headers=headers).json()["leads"]}


def test_wastage_lists_only_old_untouched_leads(client, db_session):
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    old = NOW - timedelta(days=10)

    never_called = _lead(db_session, org_id, "9100000001", created_at=old)
    called = _lead(db_session, org_id, "9100000002", created_at=old)
    _call(db_session, org_id, called.contact_key, lead_id=called.id)
    too_new = _lead(db_session, org_id, "9100000003", created_at=NOW)
    in_progress = _lead(db_session, org_id, "9100000004", stage="Negotiation", created_at=old)

    wasted = _wasted_ids(client, headers)
    assert never_called.id in wasted
    assert called.id not in wasted, "a lead with a call is not wasted (NOT EXISTS on lead_id)"
    assert too_new.id not in wasted, "the age threshold is applied in SQL"
    assert in_progress.id not in wasted, "wastage is only New/Assigned"


def test_wastage_honours_the_legacy_call_link(client, db_session):
    """A pre-Phase-3 call has no `lead_id`, so the NOT EXISTS alone would call
    its lead untouched. The slug fallback has to catch it."""
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    lead = _lead(db_session, org_id, "9100000005", created_at=NOW - timedelta(days=10))

    _call(db_session, org_id, lead.contact_key, lead_id=None)

    assert lead.id not in _wasted_ids(client, headers)


def test_wastage_reports_the_age_and_the_org_threshold(client, db_session):
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    _lead(db_session, org_id, "9100000006", created_at=NOW - timedelta(days=9))

    body = client.get("/api/leads/wastage", headers=headers).json()
    assert body["total_wasted"] == 1
    assert body["threshold_days"] == 3
    assert body["leads"][0]["days_since_created"] == 9


def test_wastage_and_zombie_are_sorted_stalest_first(client, db_session):
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    for days in (4, 30, 12):
        _lead(db_session, org_id, f"920000{days:04d}", created_at=NOW - timedelta(days=days))
    for days in (8, 40, 20):
        _lead(db_session, org_id, f"930000{days:04d}", stage="Contacted",
              created_at=NOW - timedelta(days=days))

    wasted = client.get("/api/leads/wastage", headers=headers).json()["leads"]
    assert [row["days_since_created"] for row in wasted] == [30, 12, 4]
    zombies = client.get("/api/leads/zombie", headers=headers).json()["leads"]
    assert [row["days_stalled"] for row in zombies] == [40, 20, 8]


# ---------------------------------------------------------------------------
# 3. Pagination
# ---------------------------------------------------------------------------

def test_the_board_pages_and_reports_the_true_total(client, db_session):
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    for i in range(12):
        _lead(db_session, org_id, f"94000000{i:02d}", created_at=NOW - timedelta(days=20 - i))

    first = client.get("/api/leads/board", headers=headers, params={"limit": 5}).json()
    assert len(first["leads"]) == 5 and first["total"] == 12

    second = client.get("/api/leads/board", headers=headers, params={"limit": 5, "offset": 5}).json()
    assert len(second["leads"]) == 5 and second["total"] == 12
    assert not ({row["id"] for row in first["leads"]} & {row["id"] for row in second["leads"]})

    last = client.get("/api/leads/board", headers=headers, params={"limit": 5, "offset": 10}).json()
    assert len(last["leads"]) == 2 and last["total"] == 12


def test_the_archive_bin_pages_too(client, db_session):
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    leads = [_lead(db_session, org_id, f"95000000{i:02d}") for i in range(6)]
    for lead in leads:
        assert client.delete(f"/api/leads/{lead.id}", headers=headers).status_code == 200

    page = client.get("/api/leads/archived", headers=headers, params={"limit": 4}).json()
    assert len(page["leads"]) == 4 and page["total"] == 6
    rest = client.get("/api/leads/archived", headers=headers, params={"limit": 4, "offset": 4}).json()
    assert len(rest["leads"]) == 2 and rest["total"] == 6


def test_the_board_refuses_an_oversized_page(client, db_session):
    _founder_body, headers = _founder(client)
    assert client.get("/api/leads/board", headers=headers, params={"limit": 5000}).status_code == 422


def test_the_telecaller_call_log_pages(client, db_session):
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    tc = User(id=str(uuid.uuid4()), org_id=org_id, name="Priya", role="telecaller",
              email=f"tc{uuid.uuid4().hex[:6]}@example.com", hashed_password="x")
    db_session.add(tc)
    db_session.commit()
    lead = _lead(db_session, org_id, "9600000001", assigned_to=tc.id)
    for i in range(7):
        _call(db_session, org_id, lead.contact_key, lead_id=lead.id,
              telecaller_id=tc.id, when=NOW - timedelta(hours=i))

    url = f"/api/telecallers/performance/{tc.id}/calls"
    page = client.get(url, headers=headers, params={"limit": 3}).json()
    assert page["total"] == 7 and len(page["calls"]) == 3 and page["skip"] == 0

    rest = client.get(url, headers=headers, params={"limit": 3, "skip": 6}).json()
    assert rest["total"] == 7 and len(rest["calls"]) == 1
    assert rest["calls"][0]["call_id"] not in {row["call_id"] for row in page["calls"]}


# ---------------------------------------------------------------------------
# 4. Query count — the board must not scale with the size of its page
# ---------------------------------------------------------------------------

BOARD_STATEMENT_BUDGET = 6  # incl. the auth dependency's own user + org lookups


def _count_statements(db_session, fn):
    engine = db_session.get_bind()
    statements = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    return statements


def test_the_board_issues_a_fixed_number_of_statements(client, db_session):
    """50 leads, each with calls and an analysis, must not become 50 queries.
    A regression here is invisible in the response and lethal in production —
    it is the exact shape (`for lead in leads: db.query(...)`) this phase
    removed."""
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    for i in range(50):
        lead = _lead(db_session, org_id, f"97000{i:06d}", stage="Contacted")
        _call(db_session, org_id, lead.contact_key, lead_id=lead.id,
              when=NOW - timedelta(hours=i))

    statements = _count_statements(
        db_session, lambda: client.get("/api/leads/board", headers=headers)
    )
    assert len(statements) <= BOARD_STATEMENT_BUDGET, (
        f"{len(statements)} statements for one board render:\n"
        + "\n".join(f"  {s.splitlines()[0][:110]}" for s in statements)
    )


def test_the_board_costs_the_same_at_ten_leads_and_at_fifty(client, db_session):
    """The stronger form of the budget above: the count must not move with the
    row count at all."""
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    for i in range(10):
        _lead(db_session, org_id, f"98000{i:06d}")
    # Warm the auth token-denylist LRU (60s TTL) first: its one-off lookup is
    # not the board's cost, and counting it would make the first sample bigger
    # than the second for a reason that has nothing to do with row count.
    client.get("/api/leads/board", headers=headers)
    small = _count_statements(db_session, lambda: client.get("/api/leads/board", headers=headers))
    for i in range(10, 50):
        _lead(db_session, org_id, f"98000{i:06d}")
    large = _count_statements(db_session, lambda: client.get("/api/leads/board", headers=headers))

    assert len(small) == len(large)


# ---------------------------------------------------------------------------
# 5. Sync handlers: concurrency model + tenant scoping
# ---------------------------------------------------------------------------

def test_dashboard_handlers_are_synchronous(client):
    """Phase 4 turned the dashboard's `async def` handlers into plain `def` so
    FastAPI runs their blocking psycopg2 work in the threadpool instead of on
    the event loop (plan §4.3). `get_lead_detail` is the one documented
    exception: it awaits another router's coroutine for the mobile branch."""
    import inspect

    from app.api import insights, leads_board, notifications, telecallers

    # app.api.dashboard.router holds lazy include placeholders on this FastAPI
    # version (see the route-snapshot test), so the endpoints are read from the
    # sub-routers that actually declare them.
    routes = [
        route
        for module in (telecallers, insights, notifications, leads_board)
        for route in module.router.routes
    ]
    assert len(routes) == 28, f"expected the full dashboard surface, got {len(routes)}"
    coroutines = {route.name for route in routes if inspect.iscoroutinefunction(route.endpoint)}
    assert coroutines == {"get_lead_detail"}, coroutines


def test_the_tenant_context_reaches_a_sync_dashboard_handler(client, db_session, monkeypatch):
    """The auth dependency is async and sets the tenant contextvar; a `def`
    handler runs in the threadpool with a COPY of that context. If that ever
    stops holding, the ORM hook silently stops filtering — so assert the value
    is actually visible from inside the service the handler calls."""
    from app.db.tenancy import current_org_id
    from app.services import insights as insights_service

    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    seen = {}
    original = insights_service.zombie_leads

    def _record(db, org, threshold_days=7):
        seen["org"] = current_org_id.get()
        return original(db, org, threshold_days)

    monkeypatch.setattr(insights_service, "zombie_leads", _record)
    assert client.get("/api/leads/zombie", headers=headers).status_code == 200
    assert seen["org"] == org_id


@pytest.mark.parametrize("path", [
    "/api/leads/board",
    "/api/leads/zombie",
    "/api/leads/wastage",
    "/api/leads/ageing",
    "/api/leads/quality",
    "/api/dashboard/snapshot",
    "/api/dashboard/activity",
    "/api/insights",
])
def test_no_dashboard_aggregate_leaks_another_org(client, db_session, path):
    """One founder per org, with the other org's data deliberately shaped to
    show up in every aggregate under test."""
    _a, headers_a = _founder(client, org="Alpha")
    b, _headers_b = _founder(client, org="Beta")
    org_b = _org_id(db_session, b)

    beta_lead = _lead(db_session, org_b, "9900000001", stage="Contacted",
                      name="Beta Secret", created_at=NOW - timedelta(days=60))
    _call(db_session, org_b, beta_lead.contact_key, lead_id=beta_lead.id, verdict="Hot", score=95.0)

    body = client.get(path, headers=headers_a)
    assert body.status_code == 200
    assert "Beta Secret" not in body.text
    assert beta_lead.id not in body.text


def test_the_snapshot_counts_only_the_callers_org(client, db_session):
    a, headers_a = _founder(client, org="Alpha")
    b, _hb = _founder(client, org="Beta")
    org_a, org_b = _org_id(db_session, a), _org_id(db_session, b)

    _lead(db_session, org_a, "9910000001")
    for i in range(3):
        _lead(db_session, org_b, f"992000000{i}")

    snapshot = client.get("/api/dashboard/snapshot", headers=headers_a).json()
    assert snapshot["total_leads"] == 1


def test_an_orgs_alert_thresholds_drive_its_own_leakage_reports(client, db_session):
    """The wastage/zombie cutoffs come from `organizations.alert_config`, and
    the insight built on them has to quote the same number the endpoint does."""
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    org = db_session.query(Organization).filter(Organization.id == org_id).first()
    org.alert_config = {"wastage_days": 30, "zombie_days": 45}
    db_session.commit()

    _lead(db_session, org_id, "9930000001", created_at=NOW - timedelta(days=10))

    body = client.get("/api/leads/wastage", headers=headers).json()
    assert body["threshold_days"] == 30
    assert body["leads"] == [], "10 days old is not wasted under a 30-day threshold"
    assert client.get("/api/leads/zombie", headers=headers).json()["threshold_days"] == 45


# ---------------------------------------------------------------------------
# 6. Pagination is opt-in. The board must never silently truncate.
# ---------------------------------------------------------------------------

def test_the_board_returns_every_lead_when_no_limit_is_asked_for(client, db_session):
    """The founder web sends no pagination params, renders every lead as a
    kanban card and has no "next page" control, so a default page size here
    would hide leads with nothing on screen to say so. Worse, the board is
    ordered oldest-first: the leads that would vanish are the newest ones, the
    only ones a sales pipeline is really about.
    """
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    for i in range(205):
        _lead(db_session, org_id, f"96000{i:06d}",
              created_at=NOW - timedelta(days=300 - i), name=f"Lead {i:03d}")

    body = client.get("/api/leads/board", headers=headers).json()

    assert len(body["leads"]) == 205, "every lead, not a page of them"
    assert body["total"] == 205
    # The newest lead is present, which is the failure this test exists for.
    assert body["leads"][-1]["name"] == "Lead 204"


def test_the_board_still_pages_when_a_client_asks(client, db_session):
    """Opt-in pagination keeps working for a caller that wants it, and `total`
    reports the whole set rather than the page."""
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    for i in range(30):
        _lead(db_session, org_id, f"95000{i:06d}",
              created_at=NOW - timedelta(days=100 - i), name=f"Lead {i:02d}")

    first = client.get("/api/leads/board?limit=10", headers=headers).json()
    assert [lead["name"] for lead in first["leads"]] == [f"Lead {i:02d}" for i in range(10)]
    assert first["total"] == 30

    second = client.get("/api/leads/board?limit=10&offset=10", headers=headers).json()
    assert [lead["name"] for lead in second["leads"]] == [f"Lead {i:02d}" for i in range(10, 20)]
    assert second["total"] == 30

    tail = client.get("/api/leads/board?limit=10&offset=25", headers=headers).json()
    assert len(tail["leads"]) == 5 and tail["total"] == 30


def test_the_archive_bin_also_returns_everything_by_default(client, db_session):
    founder, headers = _founder(client)
    org_id = _org_id(db_session, founder)
    for i in range(3):
        lead = _lead(db_session, org_id, f"94000{i:06d}", name=f"Gone {i}")
        lead.deleted_at = NOW - timedelta(days=i)
    db_session.commit()

    body = client.get("/api/leads/archived", headers=headers).json()
    assert len(body["leads"]) == 3 and body["total"] == 3
