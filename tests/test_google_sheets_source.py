"""Covers app/services/google_sheets.py, the beat sweep in app/workers/tasks_ops.py
and POST /api/lead-sources/{id}/sync.

The Sheets API is replaced by a fake fetcher (a list of rows, as the API returns
them), so these tests are about the rules: only rows after the cursor become
leads, the first sync doesn't import history, a half-typed last row waits, a
repeat number is a re-enquiry, and the right people are notified.
"""

import uuid

import pytest

from app.db.tenancy import tenant
from app.models import Lead, LeadSource, Notification, User
from app.services import google_sheets
from app.utils.security import create_access_token, hash_password
from app.workers import tasks_ops

SHEET_URL = "https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit#gid=0"
SHEET_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
HEADER = ["Created Time", "Full Name", "Phone Number", "Campaign", "Message"]


class FakeSheet:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def __call__(self, spreadsheet_id, a1_range):
        self.calls.append((spreadsheet_id, a1_range))
        return [list(r) for r in self.rows]


class PushSpy:
    def __init__(self):
        self.sent = []

    def __call__(self, db, user_id, title, body, data=None):
        self.sent.append({"user_id": user_id, "title": title, "body": body, "data": data})
        return True


def _founder(client):
    res = client.post(
        "/api/auth/register",
        json={"org_name": "Acme", "name": "Founder", "email": "founder@example.com",
              "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    return {"Authorization": f"Bearer {body['access_token']}"}, body["user"]


def _telecaller(db_session, org_id):
    user = User(id=str(uuid.uuid4()), org_id=org_id, email=f"{uuid.uuid4().hex[:8]}@example.com",
                hashed_password=hash_password("TelecallerPass123!"), name="Priya",
                role="telecaller", is_active=True)
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture()
def sheet_source(client, db_session):
    headers, founder = _founder(client)
    telecaller = _telecaller(db_session, founder["org_id"])
    res = client.post("/api/lead-sources", headers=headers, json={
        "label": "Facebook sheet", "kind": "google_sheets",
        "config": {"spreadsheet_url": SHEET_URL, "sheet_name": "Leads"},
    })
    assert res.status_code == 201, res.text
    return {"headers": headers, "founder": founder, "telecaller": telecaller, "source": res.json()}


def _row(db_session, source):
    return db_session.query(LeadSource).filter(LeadSource.id == source["id"]).one()


def _sync(db_session, source, rows, push=None):
    row = _row(db_session, source)
    with tenant(row.org_id):
        return google_sheets.sync_source(db_session, row, fetch=FakeSheet(rows), push=push or PushSpy())


def _leads(db_session, org_id):
    with tenant(org_id):
        return db_session.query(Lead).order_by(Lead.created_at).all()


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def test_create_stores_the_sheet_id_not_the_url(sheet_source):
    cfg = sheet_source["source"]["config"]
    assert cfg["spreadsheet_id"] == SHEET_ID
    assert cfg["sheet_name"] == "Leads"
    assert cfg["import_existing"] is False
    assert "service_account_email" in sheet_source["source"]


def test_a_bad_link_is_refused_at_create(client):
    headers, _ = _founder(client)
    res = client.post("/api/lead-sources", headers=headers, json={
        "label": "Sheet", "kind": "google_sheets", "config": {"spreadsheet_url": "not a link"},
    })
    assert res.status_code == 422
    assert "Google Sheet" in res.json()["detail"]


def test_tab_name_is_quoted_in_the_range(db_session, sheet_source):
    fake = FakeSheet([HEADER])
    row = _row(db_session, sheet_source["source"])
    with tenant(row.org_id):
        google_sheets.sync_source(db_session, row, fetch=fake, push=PushSpy())
    assert fake.calls == [(SHEET_ID, "'Leads'!A:Z")]


# ---------------------------------------------------------------------------
# Cursor
# ---------------------------------------------------------------------------

def test_first_sync_skips_existing_rows_then_imports_new_ones(db_session, sheet_source):
    src, org_id = sheet_source["source"], sheet_source["founder"]["org_id"]
    history = [HEADER, ["t", "Old Lead", "9000000001", "", ""]]

    first = _sync(db_session, src, history)
    assert first.created == 0 and first.cursor == 2
    assert _leads(db_session, org_id) == []

    rows = history + [["t", "Anita Rao", "p:+919876543210", "Diwali", "Rhinoplasty"]]
    second = _sync(db_session, src, rows)
    assert second.created == 1 and second.cursor == 3
    (lead,) = _leads(db_session, org_id)
    assert lead.name == "Anita Rao"
    assert lead.reason == "Rhinoplasty"
    assert lead.assigned_to == sheet_source["telecaller"].id

    # Polling again with nothing new does nothing.
    assert _sync(db_session, src, rows).created == 0
    assert len(_leads(db_session, org_id)) == 1


def test_import_existing_backfills(client, db_session, sheet_source):
    src = sheet_source["source"]
    res = client.patch(f"/api/lead-sources/{src['id']}", headers=sheet_source["headers"], json={
        "config": {"spreadsheet_id": SHEET_ID, "import_existing": True},
    })
    assert res.status_code == 200, res.text
    result = _sync(db_session, src, [HEADER, ["t", "A One", "9000000001"], ["t", "B Two", "9000000002"]])
    assert result.created == 2


def test_half_typed_last_row_waits_but_a_broken_middle_row_is_skipped(db_session, sheet_source):
    src = sheet_source["source"]
    _sync(db_session, src, [HEADER])                                    # cursor at header

    typing = [HEADER, ["t", "Anita", ""]]
    r1 = _sync(db_session, src, typing)
    assert r1.created == 0 and r1.skipped == [] and r1.cursor == 1      # waiting

    later = [HEADER, ["t", "Anita", ""], ["t", "Ravi", "9000000003"]]
    r2 = _sync(db_session, src, later)
    assert r2.created == 1
    assert r2.skipped == ["row 2: no phone"]
    assert "row 2" in _row(db_session, src).last_error


def test_repeat_number_is_a_re_enquiry_not_a_second_lead(db_session, sheet_source):
    src, org_id = sheet_source["source"], sheet_source["founder"]["org_id"]
    _sync(db_session, src, [HEADER])
    rows = [HEADER, ["t", "Anita", "9876543210"], ["t", "Anita R", "+91 98765 43210"]]
    result = _sync(db_session, src, rows)
    assert result.created == 1 and result.re_enquiries == 1
    assert len(_leads(db_session, org_id)) == 1


def test_shrunk_sheet_clamps_cursor_and_tells_the_founder(db_session, sheet_source):
    src = sheet_source["source"]
    _sync(db_session, src, [HEADER, ["t", "A", "9000000001"], ["t", "B", "9000000002"]])
    result = _sync(db_session, src, [HEADER])
    assert result.cursor == 1
    assert "deleted or re-sorted" in _row(db_session, src).last_error


def test_unreadable_sheet_records_error_and_does_not_move_cursor(db_session, sheet_source):
    src = sheet_source["source"]

    def denied(*_):
        raise google_sheets.SheetsConfigError("Can't open the sheet (HTTP 403).")

    row = _row(db_session, src)
    with tenant(row.org_id):
        result = google_sheets.sync_source(db_session, row, fetch=denied, push=PushSpy())
    assert result.error and "403" in row.last_error
    assert row.sync_cursor is None
    assert row.last_sync_at is None


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

def test_new_leads_push_the_telecaller_and_one_summary_to_the_founder(db_session, sheet_source):
    src, org_id = sheet_source["source"], sheet_source["founder"]["org_id"]
    _sync(db_session, src, [HEADER])
    push = PushSpy()
    rows = [HEADER, ["t", "A One", "9000000001"], ["t", "B Two", "9000000002"]]
    _sync(db_session, src, rows, push=push)

    telecaller_id = sheet_source["telecaller"].id
    founder_id = sheet_source["founder"]["id"]
    assigned = [p for p in push.sent if p["title"] == "New lead assigned"]
    summary = [p for p in push.sent if p["user_id"] == founder_id]
    assert {p["user_id"] for p in assigned} <= {telecaller_id, founder_id}
    assert len(assigned) >= 1
    assert len(summary) == 1 and summary[0]["title"] == "2 new leads"

    with tenant(org_id):
        notes = db_session.query(Notification).filter(Notification.type == "lead_captured").all()
    assert len(notes) == 1
    assert "Facebook sheet" in notes[0].message


def test_nothing_new_sends_nothing(db_session, sheet_source):
    src = sheet_source["source"]
    _sync(db_session, src, [HEADER])
    push = PushSpy()
    _sync(db_session, src, [HEADER], push=push)
    assert push.sent == []


# ---------------------------------------------------------------------------
# Beat sweep and sync-now endpoint
# ---------------------------------------------------------------------------

def test_sweep_syncs_enabled_sources_only(client, db_session, sheet_source):
    src = sheet_source["source"]
    fake = FakeSheet([HEADER])
    summary = tasks_ops.run_sheets_sync(db_session, fetch=fake, push=PushSpy())
    assert src["id"] in summary["results"]

    client.patch(f"/api/lead-sources/{src['id']}", headers=sheet_source["headers"],
                 json={"enabled": False})
    fake.calls.clear()
    summary = tasks_ops.run_sheets_sync(db_session, fetch=fake, push=PushSpy())
    assert summary["sources"] == 0 and fake.calls == []


def test_sync_now_rejects_non_sheet_sources(client, sheet_source):
    res = client.post("/api/lead-sources", headers=sheet_source["headers"],
                      json={"label": "Web", "kind": "webhook"})
    res = client.post(f"/api/lead-sources/{res.json()['id']}/sync", headers=sheet_source["headers"])
    assert res.status_code == 400


def test_sync_now_reports_a_missing_service_account(client, sheet_source, monkeypatch):
    monkeypatch.setattr(google_sheets, "_service_account_info", lambda: None)
    monkeypatch.setattr(google_sheets, "_session", None)
    src = sheet_source["source"]
    res = client.post(f"/api/lead-sources/{src['id']}/sync", headers=sheet_source["headers"])
    assert res.status_code == 200, res.text
    assert "not configured" in res.json()["error"]


def test_telecaller_cannot_sync(client, db_session, sheet_source):
    t = sheet_source["telecaller"]
    token = create_access_token({"sub": t.id, "org_id": t.org_id, "role": "telecaller"})
    res = client.post(f"/api/lead-sources/{sheet_source['source']['id']}/sync",
                      headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 403


def test_disabled_sheets_api_is_reported_as_such_not_as_a_sharing_problem():
    from app.services.google_sheets import _access_error

    class Res:
        status_code = 403

        def json(self):
            return {"error": {"status": "PERMISSION_DENIED",
                              "message": "Google Sheets API has not been used in project 123 before or it is disabled.",
                              "details": [{"metadata": {"consumer": "projects/123"}}]}}

    msg = _access_error(Res())
    assert "turned off" in msg and "project 123" in msg and "Share it" not in msg


def test_plain_permission_denied_still_says_share_it():
    from app.services.google_sheets import _access_error

    class Res:
        status_code = 403

        def json(self):
            return {"error": {"status": "PERMISSION_DENIED", "message": "The caller does not have permission"}}

    msg = _access_error(Res())
    assert "Share it with" in msg and "does not have permission" in msg


def _fake_meta(_sid):
    return {"title": "Velvo digital marketing sheet", "tabs": ["Velvo Leads Tracker", "Legend & Instructions"]}


def _fake_rows(_sid, _range):
    return [
        ["S.No", "Business Name", "Contact Person", "Phone Number", "Comments"],
        ["1", "Malik CPA", "Shahana", "972-836-8624", "Voice mail"],
        ["2", "Legend Motorcars", "Greg", "972-272-7500"],
    ]


def test_preview_returns_tabs_headers_samples_and_a_suggested_map():
    from app.services import google_sheets as gs

    p = gs.preview({"spreadsheet_url": "https://docs.google.com/spreadsheets/d/abc123/edit",
                    "sheet_name": "Velvo Leads Tracker"}, fetch=_fake_rows, fetch_meta=_fake_meta)

    assert p["tabs"] == ["Velvo Leads Tracker", "Legend & Instructions"]
    assert p["headers"] == ["S.No", "Business Name", "Contact Person", "Phone Number", "Comments"]
    assert p["data_rows"] == 2
    assert p["sample_rows"][1]["Comments"] == ""  # short row padded, not dropped
    assert p["suggested_map"]["name"] == "Business Name"
    assert p["suggested_map"]["phone"] == "Phone Number"


def test_preview_names_the_real_tabs_when_the_tab_is_wrong():
    import pytest

    from app.services import google_sheets as gs

    with pytest.raises(gs.SheetsConfigError) as exc:
        gs.preview({"spreadsheet_url": "https://docs.google.com/spreadsheets/d/abc123/edit", "sheet_name": "Leads"},
                   fetch=_fake_rows, fetch_meta=_fake_meta)
    assert "Velvo Leads Tracker" in str(exc.value)


def test_preview_endpoint_turns_config_errors_into_422(client):
    f = client.post("/api/auth/register", json={
        "org_name": "Velvo", "name": "F", "email": "f@example.com", "password": "FounderPass123!"}).json()
    h = {"Authorization": f"Bearer {f['access_token']}"}

    res = client.post("/api/lead-sources/preview", headers=h, json={"config": {}})

    assert res.status_code == 422
