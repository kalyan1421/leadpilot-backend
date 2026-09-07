"""Bulk lead import (app/api/lead_import.py).

The two things most worth pinning down:

  * the importer and `POST /api/leads` share `_create_lead_row`, so an import
    can never accept a lead the single-lead form would have rejected (or vice
    versa) — the failure mode is silent duplicate creation;
  * push notifications are BATCHED. Firing `_create_lead_row`'s per-row notify
    directly would mean a 200-row import sending 200 notifications.
"""

import csv
import io
from unittest.mock import patch

import pytest

from app.models import Lead


def _register_founder(client, email="founder@example.com"):
    return client.post(
        "/api/auth/register",
        json={"org_name": "Acme", "name": "Founder", "email": email, "password": "FounderPass123!"},
    ).json()


def _headers(founder):
    return {"Authorization": f"Bearer {founder['access_token']}"}


def _invite(client, headers, email, name):
    return client.post(
        "/api/team/invite", headers=headers,
        json={"email": email, "name": name, "role": "telecaller"},
    ).json()["member"]


def _csv_bytes(rows, header=("Name", "Phone No.", "Lead Source", "Enquiry")):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow(r)
    return buf.getvalue().encode()


def _upload(client, headers, data, filename="leads.csv"):
    return client.post(
        "/api/leads/import/parse",
        headers=headers,
        files={"file": (filename, data, "text/csv")},
    )


# ---------------------------------------------------------------------------
# parse
# ---------------------------------------------------------------------------

def test_parse_reads_rows_and_guesses_the_mapping(client):
    founder = _register_founder(client)
    headers = _headers(founder)
    data = _csv_bytes([["Anjali Rao", "9000000001", "Meta Ads", "Rhinoplasty"]])

    res = _upload(client, headers, data)

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["row_count"] == 1
    assert body["rows"][0]["Name"] == "Anjali Rao"
    # Headers are matched on their normalised form, so "Phone No." and
    # "Lead Source" resolve without an exact-string table.
    assert body["suggested_mapping"] == {
        "name": "Name",
        "phone": "Phone No.",
        "source": "Lead Source",
        "reason": "Enquiry",
    }


def test_parse_handles_an_excel_bom_and_semicolon_delimiter(client):
    """Excel's "CSV UTF-8" export writes a BOM; a semicolon delimiter is what
    a European locale produces. Both used to corrupt the first header."""
    founder = _register_founder(client)
    headers = _headers(founder)
    data = "﻿Name;Phone\r\nAnjali Rao;9000000001\r\n".encode("utf-8")

    body = _upload(client, headers, data).json()

    assert body["suggested_mapping"]["name"] == "Name"
    assert body["suggested_mapping"]["phone"] == "Phone"
    assert body["rows"][0]["Name"] == "Anjali Rao"


def test_parse_reads_xlsx_without_mangling_numeric_phones(client):
    """Excel stores a phone column as a number; str(9000000001.0) would put a
    '.0' in the middle of the number."""
    openpyxl = pytest.importorskip("openpyxl")
    founder = _register_founder(client)
    headers = _headers(founder)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Name", "Mobile"])
    ws.append(["Anjali Rao", 9000000001])
    buf = io.BytesIO()
    wb.save(buf)

    res = client.post(
        "/api/leads/import/parse",
        headers=headers,
        files={"file": ("leads.xlsx", buf.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["rows"][0]["Mobile"] == "9000000001"


def test_parse_rejects_legacy_xls_with_an_actionable_message(client):
    founder = _register_founder(client)
    headers = _headers(founder)

    res = _upload(client, headers, b"anything", filename="old.xls")

    assert res.status_code == 400
    assert "re-save" in res.json()["detail"].lower()


def test_parse_rejects_an_unsupported_extension(client):
    founder = _register_founder(client)
    res = _upload(client, _headers(founder), b"x", filename="leads.pdf")
    assert res.status_code == 400


def test_parse_makes_duplicate_and_blank_headers_unique(client):
    """Column names are dict keys — a repeated header would otherwise swallow
    the earlier column silently."""
    founder = _register_founder(client)
    data = "Name,Name,\r\nA,B,C\r\n".encode()

    body = _upload(client, _headers(founder), data).json()

    assert len(body["columns"]) == 3
    assert len(set(body["columns"])) == 3


def test_telecaller_cannot_import(client):
    founder = _register_founder(client)
    headers = _headers(founder)
    invited = client.post(
        "/api/team/invite", headers=headers,
        json={"email": "tc@example.com", "name": "TC", "role": "telecaller"},
    ).json()
    token = client.post(
        "/api/auth/login",
        json={"email": "tc@example.com", "password": invited["temp_password"]},
    ).json()["access_token"]

    res = _upload(client, {"Authorization": f"Bearer {token}"}, _csv_bytes([["A", "9000000001", "", ""]]))

    assert res.status_code == 403


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------

_MAPPING = {"name": "Name", "phone": "Phone", "source": "Source", "reason": "Enquiry"}


def _validate(client, headers, rows, mapping=None):
    return client.post(
        "/api/leads/import/validate",
        headers=headers,
        json={"rows": rows, "mapping": mapping or _MAPPING},
    )


def test_validate_flags_missing_and_short_numbers(client):
    founder = _register_founder(client)
    headers = _headers(founder)

    body = _validate(client, headers, [
        {"Name": "Good", "Phone": "9000000001"},
        {"Name": "", "Phone": "9000000002"},
        {"Name": "No Phone", "Phone": ""},
        {"Name": "Short", "Phone": "12345"},
    ]).json()

    assert [r["status"] for r in body["rows"]] == ["ok", "invalid", "invalid", "invalid"]
    assert body["summary"] == {"ok": 1, "duplicate": 0, "invalid": 3}
    assert "at least 10 digits" in body["rows"][3]["errors"][0]


def test_validate_flags_duplicates_against_existing_leads(client):
    founder = _register_founder(client)
    headers = _headers(founder)
    client.post("/api/leads", headers=headers, json={"name": "Existing", "phone": "9000000001"})

    body = _validate(client, headers, [{"Name": "Anjali", "Phone": "+91 90000 00001"}]).json()

    # Matched on the NORMALISED number — the same rule the single-lead form
    # uses, so a differently-formatted duplicate can't slip past.
    assert body["rows"][0]["status"] == "duplicate"
    assert body["rows"][0]["duplicate_of"] == "Existing"


def test_validate_flags_duplicates_within_the_same_file(client):
    """Without this, a sheet listing one number twice validates clean and then
    half-fails at commit."""
    founder = _register_founder(client)
    headers = _headers(founder)

    body = _validate(client, headers, [
        {"Name": "First", "Phone": "9000000001"},
        {"Name": "Second", "Phone": "09000000001"},
    ]).json()

    assert body["rows"][0]["status"] == "ok"
    assert body["rows"][1]["status"] == "duplicate"
    assert "row 1" in body["rows"][1]["duplicate_of"]


def test_validate_requires_name_and_phone_to_be_mapped(client):
    founder = _register_founder(client)
    res = _validate(client, _headers(founder), [{"Name": "A"}], mapping={"name": "Name"})
    assert res.status_code == 422


# ---------------------------------------------------------------------------
# commit
# ---------------------------------------------------------------------------

def _commit(client, headers, rows, **extra):
    return client.post("/api/leads/import/commit", headers=headers, json={"rows": rows, **extra})


def test_commit_creates_leads_with_import_provenance(client, db_session):
    founder = _register_founder(client)
    headers = _headers(founder)

    res = _commit(client, headers, [
        {"name": "Anjali Rao", "phone": "9000000001", "source": "Meta Ads", "reason": "Rhinoplasty"},
        {"name": "Vikram Shetty", "phone": "9000000002"},
    ])

    assert res.status_code == 200, res.text
    assert res.json()["created"] == 2
    lead = db_session.query(Lead).filter(Lead.contact_key == "9000000002").first()
    assert lead.created_by_role == "founder"
    # A sheet with no source column still gets an honest provenance.
    assert lead.source == "Import"


def test_commit_skips_duplicates_instead_of_failing_the_batch(client, db_session):
    founder = _register_founder(client)
    headers = _headers(founder)
    client.post("/api/leads", headers=headers, json={"name": "Existing", "phone": "9000000001"})

    body = _commit(client, headers, [
        {"name": "Dupe", "phone": "9000000001"},
        {"name": "Fresh", "phone": "9000000002"},
    ]).json()

    assert body["created"] == 1
    assert body["skipped"] == 1
    assert db_session.query(Lead).filter(Lead.contact_key == "9000000002").first() is not None
    # The existing lead keeps its own name — a stale sheet must not overwrite
    # good data.
    assert db_session.query(Lead).filter(Lead.contact_key == "9000000001").first().name == "Existing"


def test_commit_reports_unimported_rows_so_nothing_is_lost_silently(client):
    founder = _register_founder(client)
    headers = _headers(founder)

    body = _commit(client, headers, [
        {"name": "Fine", "phone": "9000000001"},
        {"name": "", "phone": "9000000002"},
        {"name": "Bad Number", "phone": "123"},
    ]).json()

    assert body["created"] == 1
    reasons = {f["index"]: f["reason"] for f in body["failed"]}
    assert set(reasons) == {1, 2}


def test_commit_batches_push_notifications_one_per_telecaller(client):
    """The regression this exists for: `_create_lead_row` reports a notify
    target per row, so a naive loop would fire one push per imported lead."""
    founder = _register_founder(client)
    headers = _headers(founder)
    priya = _invite(client, headers, "priya@example.com", "Priya")
    rahul = _invite(client, headers, "rahul@example.com", "Rahul")

    rows = [{"name": f"Lead {i}", "phone": f"90000000{i:02d}",
             "assigned_to": priya["id"] if i % 2 == 0 else rahul["id"]}
            for i in range(10)]

    with patch("app.api.lead_import.send_push_to_user") as push:
        body = _commit(client, headers, rows).json()

    assert body["created"] == 10
    # Ten leads, two telecallers, TWO notifications.
    assert push.call_count == 2
    assert body["notified"] == 2
    bodies = [c.kwargs.get("body", "") for c in push.call_args_list]
    assert all("5 new leads" in b for b in bodies), bodies


def test_commit_round_robins_when_no_owner_is_given(client, db_session):
    founder = _register_founder(client)
    headers = _headers(founder)
    _invite(client, headers, "priya@example.com", "Priya")
    _invite(client, headers, "rahul@example.com", "Rahul")

    _commit(client, headers, [
        {"name": f"Lead {i}", "phone": f"90000000{i:02d}"} for i in range(4)
    ])

    owners = {
        l.assigned_to
        for l in db_session.query(Lead).all()
    }
    # Spread across both telecallers rather than piling onto one.
    assert len(owners) == 2


def test_commit_honours_a_whole_batch_owner(client, db_session):
    founder = _register_founder(client)
    headers = _headers(founder)
    priya = _invite(client, headers, "priya@example.com", "Priya")
    _invite(client, headers, "rahul@example.com", "Rahul")

    _commit(client, headers,
            [{"name": f"Lead {i}", "phone": f"90000000{i:02d}"} for i in range(3)],
            assigned_to=priya["id"])

    assert all(l.assigned_to == priya["id"] for l in db_session.query(Lead).all())


def test_commit_rejects_an_owner_from_another_org(client):
    other = _register_founder(client, email="other@elsewhere.com")
    outsider = _invite(client, _headers(other), "outsider@elsewhere.com", "Outsider")

    founder = _register_founder(client)
    res = _commit(client, _headers(founder),
                  [{"name": "A", "phone": "9000000001"}],
                  assigned_to=outsider["id"])

    assert res.status_code == 422


def test_commit_revives_an_archived_lead_rather_than_duplicating_it(client, db_session):
    """Same behaviour the single-lead form has — the shared core is what makes
    them agree."""
    founder = _register_founder(client)
    headers = _headers(founder)
    created = client.post("/api/leads", headers=headers, json={"name": "Old", "phone": "9000000001"}).json()
    lead = db_session.query(Lead).filter(Lead.contact_key == created["contact_key"]).first()
    lead_id = lead.id
    client.delete(f"/api/leads/{lead_id}", headers=headers)

    body = _commit(client, headers, [{"name": "Back Again", "phone": "9000000001"}]).json()

    assert body["restored"] == 1
    assert body["created"] == 0
    db_session.expire_all()
    revived = db_session.query(Lead).filter(Lead.contact_key == "9000000001").first()
    # The SAME row, so its call history stays attached.
    assert revived.id == lead_id
    assert revived.name == "Back Again"


def test_commit_rejects_an_empty_body(client):
    founder = _register_founder(client)
    assert _commit(client, _headers(founder), []).status_code == 422


def test_import_and_single_create_agree_on_a_bad_number(client):
    """The shared-core guarantee, asserted directly."""
    founder = _register_founder(client)
    headers = _headers(founder)

    single = client.post("/api/leads", headers=headers, json={"name": "A", "phone": "12345"})
    imported = _commit(client, headers, [{"name": "A", "phone": "12345"}]).json()

    assert single.status_code == 400
    assert imported["created"] == 0
    assert len(imported["failed"]) == 1
