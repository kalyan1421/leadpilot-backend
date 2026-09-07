"""`latest_call` on lead detail — the newest analysed call, in full, so the
Lead Detail screens can show the recording and that call's AI analysis inline
instead of making three more round-trips.

The contract that matters here is that the FOUNDER and MOBILE lead-detail
endpoints emit the identical block. They reach call history through different
helpers (`_gather_contact_calls` vs `_all_analyses_by_contact`, the latter
applying per-telecaller scoping), so nothing but a test stops the two Lead
Detail screens drifting into showing different things about the same call.
"""

import uuid
from datetime import datetime, timedelta, timezone

from app.models import AudioCall, Lead, LeadAnalysis

LATEST_CALL_KEYS = {
    "call_id", "timestamp", "has_audio", "duration_label", "capture_source",
    "score", "lead_verdict", "sentiment_label", "bant_breakdown", "entities",
    "call_summary", "headline", "key_points", "next_steps",
}


def _register_founder(client, email="founder@example.com"):
    return client.post(
        "/api/auth/register",
        json={"org_name": "Acme", "name": "Founder", "email": email, "password": "FounderPass123!"},
    ).json()


def _invite_telecaller(client, headers, email="tc@example.com"):
    invited = client.post(
        "/api/team/invite", headers=headers,
        json={"email": email, "name": "TC", "role": "telecaller"},
    ).json()
    token = client.post(
        "/api/auth/login", json={"email": email, "password": invited["temp_password"]}
    ).json()["access_token"]
    return invited["member"], {"Authorization": f"Bearer {token}"}


def _add_call(db, lead, *, when, score, headline, audio=True, turns=None, telecaller_id=None):
    """A fully analysed call for `lead`. call_id must embed the contact_key —
    that's how contact_key_from_call_id groups calls onto a contact."""
    call_id = f"call_{lead.contact_key}_{uuid.uuid4().hex[:8]}"
    db.add(AudioCall(
        call_id=call_id,
        org_id=lead.org_id,
        telecaller_id=telecaller_id or lead.assigned_to,
        transcript={"turns": turns if turns is not None else [
            {"speaker": "agent", "text": "hello", "timestamp": "00:02"},
            {"speaker": "customer", "text": "tell me more", "timestamp": "04:31"},
        ]},
        audio_file_url=f"local://{call_id}.mp3" if audio else "",
        capture_source="app_call",
        timestamp=when,
    ))
    db.add(LeadAnalysis(
        id=str(uuid.uuid4()), call_id=call_id, org_id=lead.org_id, status="completed",
        bant_score=score, lead_verdict="Warm",
        bant_breakdown={"budget": {"score": 4}, "need": {"score": 5}},
        entities={"need": "rhinoplasty"},
        call_summary={"headline": headline, "key_moments": ["asked about EMI"],
                      "objections_raised": ["price"], "commitments_made": ["will call back"],
                      "overall_tone": "positive"},
        key_points=["Wants EMI options", "Comparing two clinics"],
        next_steps=[{"step": 1, "text": "Send the EMI breakdown"}],
        sentiment_arc=[{"turn": 1, "role": "customer", "score": 0.8, "label": "positive"}],
    ))
    db.commit()
    return call_id


def _seed(client, db_session):
    founder = _register_founder(client)
    headers = {"Authorization": f"Bearer {founder['access_token']}"}
    member, tc_headers = _invite_telecaller(client, headers)
    created = client.post(
        "/api/leads", headers=tc_headers, json={"name": "Anjali Rao", "phone": "9000000001"}
    ).json()
    lead = db_session.query(Lead).filter(Lead.contact_key == created["contact_key"]).first()
    return headers, tc_headers, lead


def test_latest_call_is_the_newest_analysed_call(client, db_session):
    headers, _tc, lead = _seed(client, db_session)
    now = datetime.now(timezone.utc)
    _add_call(db_session, lead, when=now - timedelta(days=3), score=40, headline="First chat")
    newest_id = _add_call(db_session, lead, when=now - timedelta(hours=1), score=88, headline="Ready to book")

    body = client.get(f"/api/leads/{lead.id}", headers=headers).json()
    latest = body["latest_call"]

    assert latest is not None
    assert latest["call_id"] == newest_id
    assert latest["score"] == 88
    assert latest["headline"] == "Ready to book"
    assert latest["has_audio"] is True
    # Derived from the LAST transcript turn — AudioCall has no duration column.
    assert latest["duration_label"] == "04:31"
    assert latest["key_points"] == ["Wants EMI options", "Comparing two clinics"]
    assert latest["next_steps"] == [{"step": 1, "text": "Send the EMI breakdown"}]
    assert latest["call_summary"]["objections_raised"] == ["price"]
    assert latest["sentiment_label"] == "positive"


def test_latest_call_is_null_when_nothing_is_analysed(client, db_session):
    """The section is omitted rather than rendered empty — same contract lead
    detail already honours for a missing memory bubble or follow-up."""
    headers, _tc, lead = _seed(client, db_session)

    body = client.get(f"/api/leads/{lead.id}", headers=headers).json()

    assert body["latest_call"] is None


def test_has_audio_is_false_when_there_is_no_recording(client, db_session):
    """A row can carry analysis with no reachable audio. The UI keys its play
    button off this, so it must not claim a recording that isn't there."""
    headers, _tc, lead = _seed(client, db_session)
    _add_call(db_session, lead, when=datetime.now(timezone.utc), score=50,
              headline="Notes only", audio=False)

    latest = client.get(f"/api/leads/{lead.id}", headers=headers).json()["latest_call"]

    assert latest["has_audio"] is False


def test_duration_label_is_null_for_a_call_with_no_turns(client, db_session):
    headers, _tc, lead = _seed(client, db_session)
    _add_call(db_session, lead, when=datetime.now(timezone.utc), score=50,
              headline="No transcript", turns=[])

    latest = client.get(f"/api/leads/{lead.id}", headers=headers).json()["latest_call"]

    assert latest["duration_label"] is None


def test_founder_and_mobile_emit_the_same_latest_call_block(client, db_session):
    """Two builders exist because the endpoints read history through different
    helpers. This is what stops them drifting."""
    headers, tc_headers, lead = _seed(client, db_session)
    now = datetime.now(timezone.utc)
    _add_call(db_session, lead, when=now - timedelta(days=2), score=30, headline="Old")
    _add_call(db_session, lead, when=now, score=77, headline="Latest")

    founder_latest = client.get(f"/api/leads/{lead.id}", headers=headers).json()["latest_call"]
    mobile_latest = client.get(f"/api/leads/{lead.contact_key}", headers=tc_headers).json()["latest_call"]

    assert set(founder_latest) == LATEST_CALL_KEYS
    assert set(mobile_latest) == LATEST_CALL_KEYS
    for key in LATEST_CALL_KEYS:
        assert founder_latest[key] == mobile_latest[key], f"{key} differs between surfaces"


def test_touchpoints_still_carry_the_history(client, db_session):
    """latest_call is additive — it must not have replaced the timeline."""
    headers, _tc, lead = _seed(client, db_session)
    now = datetime.now(timezone.utc)
    _add_call(db_session, lead, when=now - timedelta(days=2), score=30, headline="Old")
    _add_call(db_session, lead, when=now, score=77, headline="Latest")

    body = client.get(f"/api/leads/{lead.id}", headers=headers).json()

    assert len(body["touchpoints"]) == 2
    # Newest first in the timeline.
    assert body["touchpoints"][0]["summary"] == "Latest"


def test_mobile_call_history_reports_audio_availability(client, db_session):
    headers, tc_headers, lead = _seed(client, db_session)
    _add_call(db_session, lead, when=datetime.now(timezone.utc), score=60, headline="With audio")

    body = client.get(f"/api/leads/{lead.contact_key}", headers=tc_headers).json()

    assert body["calls"][0]["has_audio"] is True
    assert body["calls"][0]["duration_label"] == "04:31"


# ---------------------------------------------------------------------------
# not_relevant calls — they belong in the thread, but their score is not a
# judgement about the lead, and the UI must be able to tell them apart.
# ---------------------------------------------------------------------------

def test_touchpoints_flag_a_not_relevant_call(client, db_session):
    """The bug this guards: a wrong-number call was rendered with "Score 8"
    alongside genuinely scored calls, so the number read as the AI's verdict on
    the lead when the analyser had explicitly said otherwise."""
    headers, _tc, lead = _seed(client, db_session)
    now = datetime.now(timezone.utc)
    _add_call(db_session, lead, when=now - timedelta(hours=2), score=70, headline="Real call")
    odd_id = _add_call(db_session, lead, when=now, score=8, headline="Wrong number")

    analysis = db_session.query(LeadAnalysis).filter(LeadAnalysis.call_id == odd_id).first()
    analysis.status = "not_relevant"
    analysis.relevance_reason = "Wrong number — no conversation about the service"
    db_session.commit()

    body = client.get(f"/api/leads/{lead.id}", headers=headers).json()
    newest = body["touchpoints"][0]

    assert newest["analysis_status"] == "not_relevant"
    assert "Wrong number" in newest["relevance_reason"]
    # Still present — it genuinely happened.
    assert len(body["touchpoints"]) == 2
    assert body["touchpoints"][1]["analysis_status"] == "completed"


def test_touchpoints_carry_recording_availability_and_duration(client, db_session):
    headers, _tc, lead = _seed(client, db_session)
    _add_call(db_session, lead, when=datetime.now(timezone.utc), score=55, headline="With audio")

    t = client.get(f"/api/leads/{lead.id}", headers=headers).json()["touchpoints"][0]

    assert t["has_audio"] is True
    assert t["duration_label"] == "04:31"


def test_score_history_and_lead_score_skip_not_relevant_calls(client, db_session):
    """A wrong-number call scoring 8 was dragging the lead's score trend (and
    the headline score) down as though the lead had got worse."""
    headers, _tc, lead = _seed(client, db_session)
    now = datetime.now(timezone.utc)
    _add_call(db_session, lead, when=now - timedelta(hours=2), score=91, headline="Real")
    junk_id = _add_call(db_session, lead, when=now, score=8, headline="Wrong number")
    a = db_session.query(LeadAnalysis).filter(LeadAnalysis.call_id == junk_id).first()
    a.status = "not_relevant"
    db_session.commit()

    body = client.get(f"/api/leads/{lead.id}", headers=headers).json()

    assert [p["score"] for p in body["score_history"]] == [91]
    # The headline score is the latest RELEVANT score, not the latest score.
    assert body["score"] == 91
    # ...while the call itself is still listed.
    assert len(body["touchpoints"]) == 2


def test_latest_call_skips_a_not_relevant_newest_call(client, db_session):
    """A wrong-number call arriving after a real one must not become "Latest
    Call" — its analysis is empty and it buries the last real conversation."""
    headers, tc_headers, lead = _seed(client, db_session)
    now = datetime.now(timezone.utc)
    real_id = _add_call(db_session, lead, when=now - timedelta(hours=3), score=91, headline="The real one")
    junk_id = _add_call(db_session, lead, when=now, score=8, headline="Wrong number")
    a = db_session.query(LeadAnalysis).filter(LeadAnalysis.call_id == junk_id).first()
    a.status = "not_relevant"
    db_session.commit()

    founder = client.get(f"/api/leads/{lead.id}", headers=headers).json()
    mobile = client.get(f"/api/leads/{lead.contact_key}", headers=tc_headers).json()

    assert founder["latest_call"]["call_id"] == real_id
    assert founder["latest_call"]["headline"] == "The real one"
    # Both surfaces must agree on which call is "the latest".
    assert mobile["latest_call"]["call_id"] == real_id


def test_latest_call_is_null_when_every_call_is_not_relevant(client, db_session):
    headers, _tc, lead = _seed(client, db_session)
    cid = _add_call(db_session, lead, when=datetime.now(timezone.utc), score=5, headline="Wrong number")
    a = db_session.query(LeadAnalysis).filter(LeadAnalysis.call_id == cid).first()
    a.status = "not_relevant"
    db_session.commit()

    body = client.get(f"/api/leads/{lead.id}", headers=headers).json()

    assert body["latest_call"] is None
    assert len(body["touchpoints"]) == 1
