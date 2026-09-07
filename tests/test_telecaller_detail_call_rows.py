"""Telecaller Detail's call lists — Call Log / Best Calls / Needs Review are
three TABS over one list in the UI, so every row must describe itself the same
way regardless of which list it came from, and must carry enough to be useful
without opening the call: who it was with, their number, when, how long, score.
"""

import uuid
from datetime import datetime, timedelta, timezone

from app.models import AudioCall, Lead, LeadAnalysis

ROW_KEYS = {
    "call_id", "timestamp", "duration_label", "lead_id", "lead_name", "phone",
    "lead_verdict", "total_score", "has_audio", "capture_source",
}


def _founder(client, email="founder@example.com"):
    return client.post(
        "/api/auth/register",
        json={"org_name": "Acme", "name": "Founder", "email": email, "password": "FounderPass123!"},
    ).json()


def _headers(f):
    return {"Authorization": f"Bearer {f['access_token']}"}


def _telecaller(client, headers, email="tc@example.com"):
    return client.post(
        "/api/team/invite", headers=headers,
        json={"email": email, "name": "Priya", "role": "telecaller"},
    ).json()["member"]


def _lead(client, headers, name, phone):
    return client.post("/api/leads", headers=headers, json={"name": name, "phone": phone}).json()


def _call(db, org_id, tc_id, contact_key, *, when, score=None, turns=None, audio=True):
    call_id = f"call_{contact_key}_{uuid.uuid4().hex[:8]}"
    db.add(AudioCall(
        call_id=call_id, org_id=org_id, telecaller_id=tc_id,
        transcript={"turns": turns if turns is not None else [
            {"speaker": "agent", "text": "hi", "timestamp": "00:01"},
            {"speaker": "customer", "text": "ok", "timestamp": "03:20"},
        ]},
        audio_file_url=f"local://{call_id}.mp3" if audio else "",
        capture_source="app_call", timestamp=when,
    ))
    db.add(LeadAnalysis(
        id=str(uuid.uuid4()), call_id=call_id, org_id=org_id, status="completed",
        lead_verdict="Warm", bant_score=70,
        agent_debrief={"total_score": score} if score is not None else None,
    ))
    db.commit()
    return call_id


def _seed(client, db_session):
    founder = _founder(client)
    headers = _headers(founder)
    tc = _telecaller(client, headers)
    created = _lead(client, headers, "Anjali Rao", "9000000001")
    lead = db_session.query(Lead).filter(Lead.contact_key == created["contact_key"]).first()
    lead.assigned_to = tc["id"]
    db_session.commit()
    return headers, tc, lead


def test_every_call_list_uses_the_same_row_shape(client, db_session):
    headers, tc, lead = _seed(client, db_session)
    now = datetime.now(timezone.utc)
    _call(db_session, lead.org_id, tc["id"], lead.contact_key, when=now - timedelta(hours=2), score=88)
    _call(db_session, lead.org_id, tc["id"], lead.contact_key, when=now - timedelta(hours=1), score=31)

    body = client.get(f"/api/telecallers/performance/{tc['id']}", headers=headers).json()

    assert body["best_calls"] and body["needs_review"] and body["timeline"]
    for name in ("best_calls", "needs_review", "timeline"):
        for row in body[name]:
            assert set(row) == ROW_KEYS, f"{name} row shape drifted"

    # The paginated "View all" page must not drop those fields either.
    log = client.get(f"/api/telecallers/performance/{tc['id']}/calls", headers=headers).json()
    for row in log["calls"]:
        assert set(row) == ROW_KEYS


def test_rows_carry_the_lead_name_number_and_duration(client, db_session):
    headers, tc, lead = _seed(client, db_session)
    _call(db_session, lead.org_id, tc["id"], lead.contact_key,
          when=datetime.now(timezone.utc), score=75)

    row = client.get(f"/api/telecallers/performance/{tc['id']}", headers=headers).json()["timeline"][0]

    assert row["lead_name"] == "Anjali Rao"
    assert row["phone"] == "9000000001"
    assert row["lead_id"] == lead.id
    # Derived from the last transcript turn — there is no duration column.
    assert row["duration_label"] == "03:20"
    assert row["total_score"] == 75
    assert row["has_audio"] is True


def test_a_call_with_no_lead_row_still_renders(client, db_session):
    """A call can land before a lead is formally created; the row falls back to
    the contact key rather than showing "Unknown"."""
    headers, tc, lead = _seed(client, db_session)
    _call(db_session, lead.org_id, tc["id"], "9777777777",
          when=datetime.now(timezone.utc), score=50)

    rows = client.get(f"/api/telecallers/performance/{tc['id']}", headers=headers).json()["timeline"]
    orphan = next(r for r in rows if r["lead_id"] is None)

    assert orphan["lead_name"]
    assert orphan["phone"] == "9777777777"


def test_duration_is_absent_for_a_call_with_no_transcript(client, db_session):
    headers, tc, lead = _seed(client, db_session)
    _call(db_session, lead.org_id, tc["id"], lead.contact_key,
          when=datetime.now(timezone.utc), score=60, turns=[])

    assert client.get(
        f"/api/telecallers/performance/{tc['id']}", headers=headers
    ).json()["timeline"][0]["duration_label"] is None


def test_unscored_calls_appear_in_the_log_but_not_in_best_or_review(client, db_session):
    """Best/Needs Review rank on the agent debrief score; a call without one
    can't be ranked, but it still happened and belongs in the log."""
    headers, tc, lead = _seed(client, db_session)
    _call(db_session, lead.org_id, tc["id"], lead.contact_key,
          when=datetime.now(timezone.utc), score=None)

    body = client.get(f"/api/telecallers/performance/{tc['id']}", headers=headers).json()

    assert len(body["timeline"]) == 1
    assert body["timeline"][0]["total_score"] is None
    assert body["best_calls"] == []
    assert body["needs_review"] == []


def test_leads_assigned_carries_contact_details_and_the_last_call(client, db_session):
    headers, tc, lead = _seed(client, db_session)
    _call(db_session, lead.org_id, tc["id"], lead.contact_key,
          when=datetime.now(timezone.utc) - timedelta(days=1), score=64)

    row = client.get(
        f"/api/telecallers/performance/{tc['id']}", headers=headers
    ).json()["leads_assigned"][0]

    assert row["phone"] == "9000000001"
    assert row["created_at"] is not None
    assert row["days_stuck"] >= 0
    assert row["last_call"]["total_score"] == 64
    assert row["last_call"]["duration_label"] == "03:20"


def test_a_lead_never_called_reports_no_last_call(client, db_session):
    """Rendered as "No calls yet" — the actionable state, not a blank."""
    headers, tc, lead = _seed(client, db_session)

    row = client.get(
        f"/api/telecallers/performance/{tc['id']}", headers=headers
    ).json()["leads_assigned"][0]

    assert row["last_call"] is None


def test_last_call_is_the_most_recent_one(client, db_session):
    headers, tc, lead = _seed(client, db_session)
    now = datetime.now(timezone.utc)
    _call(db_session, lead.org_id, tc["id"], lead.contact_key, when=now - timedelta(days=3), score=20)
    newest = _call(db_session, lead.org_id, tc["id"], lead.contact_key, when=now, score=90)

    row = client.get(
        f"/api/telecallers/performance/{tc['id']}", headers=headers
    ).json()["leads_assigned"][0]

    assert row["last_call"]["call_id"] == newest
    assert row["last_call"]["total_score"] == 90
