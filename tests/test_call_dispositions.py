"""Call dispositions and the retries they schedule (PRD P0 §5 R7).

Three properties are load-bearing and each has a test that fails loudly if it
regresses:

1. One tap writes exactly ONE FollowUp, and a re-tap writes none. A duplicate
   reminder lands in a real telecaller's list and teaches them to ignore it —
   and it double-counts in the founder's missed-follow-up leakage metric.
2. "Wrong number" keeps the call out of score history and `latest_call`,
   through the same `not_relevant` status the 2026-09-06 behaviour uses, not a
   second rule that the next score reader would forget.
3. `disposition` stays NULL for anyone who skips the sheet. A guessed value is
   indistinguishable from a tapped one once it is in the column.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models import AudioCall, CallLog, Lead, LeadAnalysis, User
from app.schemas_call_log import CallDisposition
from app.services.dispositions import DISPOSITIONS


def _register_founder(client, email="founder@example.com", org_name="Acme"):
    res = client.post(
        "/api/auth/register",
        json={"org_name": org_name, "name": "Founder", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _headers(client, **kwargs):
    return {"Authorization": f"Bearer {_register_founder(client, **kwargs)['access_token']}"}


def _invite_telecaller(client, headers, email="tc@example.com"):
    invited = client.post(
        "/api/team/invite", headers=headers,
        json={"email": email, "name": "TC", "role": "telecaller"},
    ).json()
    token = client.post(
        "/api/auth/login", json={"email": email, "password": invited["temp_password"]}
    ).json()["access_token"]
    return invited["member"], {"Authorization": f"Bearer {token}"}


def _lead_with_call(client, headers, phone="+919876500001", device_call_id="dev-1"):
    """A lead plus one synced call-log row linked to it. Returns (lead_id, call_log_id)."""
    client.post(
        "/api/leads", headers=headers,
        json={"name": "Anjali", "phone": phone, "source": "organic", "reason": "enquiry"},
    )
    client.post(
        "/api/call-log/sync", headers=headers,
        json={"entries": [{
            "device_call_id": device_call_id,
            "phone": phone,
            "direction": "outbound",
            "duration_seconds": 0,
            "called_at": datetime.now(timezone.utc).isoformat(),
        }]},
    )
    entry = client.get("/api/call-log", headers=headers).json()["calls"][0]
    assert entry["lead_id"], "the call should have linked to the lead by phone"
    return entry["lead_id"], entry["id"]


def _disposition(client, headers, call_log_id, disposition, **extra):
    return client.post(
        f"/api/call-log/{call_log_id}/disposition",
        headers=headers,
        json={"disposition": disposition, **extra},
    )


def _open_follow_ups(client, headers):
    return client.get("/api/follow-ups", headers=headers).json()["follow_ups"]


def _hours_from_now(iso: str) -> float:
    due = datetime.fromisoformat(iso)
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    return (due - datetime.now(timezone.utc)).total_seconds() / 3600


# ---------------------------------------------------------------------------
# The retry table
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "disposition,expected_hours",
    [("no_answer", 2), ("busy", 2), ("switched_off", 24)],
)
def test_each_disposition_schedules_its_own_retry(client, disposition, expected_hours):
    headers = _headers(client)
    _lead_id, call_log_id = _lead_with_call(client, headers)

    res = _disposition(client, headers, call_log_id, disposition)

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["disposition"] == disposition
    assert body["follow_up_created"] is True
    assert _hours_from_now(body["follow_up"]["due_at"]) == pytest.approx(expected_hours, abs=0.2)

    follow_ups = _open_follow_ups(client, headers)
    assert len(follow_ups) == 1, "exactly one reminder per disposition"


def test_retapping_the_same_disposition_never_duplicates_the_retry(client):
    """A double-tap on the call-end sheet, or a request retried after a
    timeout, is the same fact reported twice — not two reminders."""
    headers = _headers(client)
    _lead_id, call_log_id = _lead_with_call(client, headers)

    first = _disposition(client, headers, call_log_id, "no_answer").json()
    second = _disposition(client, headers, call_log_id, "no_answer").json()

    assert first["follow_up_created"] is True
    assert second["follow_up_created"] is False
    assert second["already_recorded"] is True
    assert len(_open_follow_ups(client, headers)) == 1


def test_a_second_consecutive_no_answer_moves_the_retry_to_tomorrow(client):
    """'+2h, then +1d if still unanswered' is read literally: the second rung
    is scheduled by the NEXT no-answer, not up front — scheduling both at once
    would fire tomorrow's reminder even if the lead answered the 2h retry."""
    headers = _headers(client)
    lead_id, first_call = _lead_with_call(client, headers, device_call_id="dev-1")
    first = _disposition(client, headers, first_call, "no_answer").json()
    assert _hours_from_now(first["follow_up"]["due_at"]) == pytest.approx(2, abs=0.2)

    # The 2h retry also went unanswered: a second call, tagged the same way.
    client.post(
        "/api/call-log/sync", headers=headers,
        json={"entries": [{
            "device_call_id": "dev-2",
            "phone": "+919876500001",
            "direction": "outbound",
            "duration_seconds": 0,
            "called_at": datetime.now(timezone.utc).isoformat(),
        }]},
    )
    second_call = next(
        c["id"] for c in client.get("/api/call-log", headers=headers).json()["calls"]
        if c["id"] != first_call
    )
    second = _disposition(client, headers, second_call, "no_answer").json()

    assert _hours_from_now(second["follow_up"]["due_at"]) == pytest.approx(24, abs=0.5)


def test_a_lead_who_answered_starts_the_ladder_again(client):
    """The ladder measures CONSECUTIVE no-answers. Someone who picked up last
    week and is unreachable today is on rung one, not rung two."""
    headers = _headers(client)
    lead_id, first_call = _lead_with_call(client, headers, device_call_id="dev-1")
    _disposition(client, headers, first_call, "no_answer")

    for device_id in ("dev-2", "dev-3"):
        client.post(
            "/api/call-log/sync", headers=headers,
            json={"entries": [{
                "device_call_id": device_id,
                "phone": "+919876500001",
                "direction": "outbound",
                "duration_seconds": 120,
                "called_at": datetime.now(timezone.utc).isoformat(),
            }]},
        )
    calls = {c["id"] for c in client.get("/api/call-log", headers=headers).json()["calls"]}
    remaining = sorted(calls - {first_call})
    _disposition(client, headers, remaining[0], "connected")
    latest = _disposition(client, headers, remaining[1], "no_answer").json()

    assert _hours_from_now(latest["follow_up"]["due_at"]) == pytest.approx(2, abs=0.2)


def test_call_back_uses_the_time_the_lead_asked_for(client):
    headers = _headers(client)
    _lead_id, call_log_id = _lead_with_call(client, headers)
    when = datetime.now(timezone.utc) + timedelta(days=3, hours=1)

    body = _disposition(
        client, headers, call_log_id, "call_back", follow_up_at=when.isoformat()
    ).json()

    assert body["follow_up_created"] is True
    assert _hours_from_now(body["follow_up"]["due_at"]) == pytest.approx(73, abs=0.2)


def test_call_back_without_a_time_is_rejected(client):
    """There is no sensible default for 'call me back' — guessing one would
    put a reminder in a telecaller's list at a time nobody agreed to."""
    headers = _headers(client)
    _lead_id, call_log_id = _lead_with_call(client, headers)

    res = _disposition(client, headers, call_log_id, "call_back")

    assert res.status_code == 422, res.text
    assert not _open_follow_ups(client, headers)


def test_rescheduling_a_call_back_moves_the_one_reminder(client):
    headers = _headers(client)
    _lead_id, call_log_id = _lead_with_call(client, headers)
    first = datetime.now(timezone.utc) + timedelta(days=1)
    moved = datetime.now(timezone.utc) + timedelta(days=2)

    _disposition(client, headers, call_log_id, "call_back", follow_up_at=first.isoformat())
    _disposition(client, headers, call_log_id, "call_back", follow_up_at=moved.isoformat())

    follow_ups = _open_follow_ups(client, headers)
    assert len(follow_ups) == 1
    assert _hours_from_now(follow_ups[0]["due_at"]) == pytest.approx(48, abs=0.3)


def test_connected_schedules_nothing(client):
    """The recording, its analysis and the memory bubble are the follow-up on
    an answered call; a reminder on top of every one of them is noise."""
    headers = _headers(client)
    _lead_id, call_log_id = _lead_with_call(client, headers)

    body = _disposition(client, headers, call_log_id, "connected").json()

    assert body["follow_up"] is None
    assert body["follow_up_created"] is False
    assert not _open_follow_ups(client, headers)


def test_an_unknown_disposition_is_refused_at_the_edge(client):
    headers = _headers(client)
    _lead_id, call_log_id = _lead_with_call(client, headers)

    res = _disposition(client, headers, call_log_id, "maybe_later")

    assert res.status_code == 422


def test_the_schema_vocabulary_matches_the_service(client):
    """Two lists of the same six strings in two modules is exactly how a
    seventh gets added to one of them."""
    from typing import get_args

    assert set(get_args(CallDisposition)) == set(DISPOSITIONS)


# ---------------------------------------------------------------------------
# Wrong number
# ---------------------------------------------------------------------------

def test_wrong_number_schedules_no_retry_and_flags_the_lead(client):
    headers = _headers(client)
    lead_id, call_log_id = _lead_with_call(client, headers)

    body = _disposition(client, headers, call_log_id, "wrong_number").json()

    assert body["follow_up"] is None
    assert body["flagged_for_review"] is True
    assert not _open_follow_ups(client, headers)

    # The flag is a timeline note, readable where a human will see it.
    timeline = client.get(
        "/api/whatsapp-templates/shares",
        headers=headers,
        params={"lead_id": lead_id, "include_all_kinds": True},
    ).json()["shares"]
    assert any(
        row["kind"] == "note" and (row["extra"] or {}).get("needs_review") for row in timeline
    )


def test_wrong_number_keeps_the_call_out_of_score_history_and_latest_call(client, db_session):
    """Reuses the 2026-09-06 not-relevant path: the call stays visible on the
    timeline, but its score never moves the lead's trend line."""
    headers = _headers(client)
    created = client.post(
        "/api/leads", headers=headers,
        json={"name": "Ravi", "phone": "9876500002", "source": "organic", "reason": "x"},
    ).json()
    lead = db_session.query(Lead).filter(Lead.contact_key == created["contact_key"]).first()
    # A founder-created lead may carry no assignee; the call still belongs to a person.
    owner_id = lead.assigned_to or db_session.query(User).filter(User.org_id == lead.org_id).first().id

    call_id = f"call_{lead.contact_key}_{uuid.uuid4().hex[:8]}"
    db_session.add(AudioCall(
        call_id=call_id, org_id=lead.org_id, telecaller_id=owner_id,
        transcript={"turns": [{"speaker": "agent", "text": "hello", "timestamp": "00:02"}]},
        audio_file_url=f"local://{call_id}.mp3", capture_source="app_call",
        timestamp=datetime.now(timezone.utc),
    ))
    db_session.add(LeadAnalysis(
        id=str(uuid.uuid4()), call_id=call_id, org_id=lead.org_id, status="completed",
        bant_score=71, lead_verdict="Warm", call_summary={"headline": "Not the right person"},
    ))
    db_session.add(CallLog(
        id=str(uuid.uuid4()), org_id=lead.org_id, telecaller_id=owner_id,
        phone=lead.phone, direction="outbound", duration_seconds=12,
        called_at=datetime.now(timezone.utc), device_call_id="dev-wrong",
        audio_call_id=call_id, lead_id=lead.id,
    ))
    db_session.commit()
    call_log_id = db_session.query(CallLog).filter(CallLog.device_call_id == "dev-wrong").first().id

    before = client.get(f"/api/leads/{lead.id}", headers=headers).json()
    assert before["latest_call"] is not None and before["score_history"]

    body = _disposition(client, headers, call_log_id, "wrong_number").json()
    assert body["excluded_from_scoring"] is True

    after = client.get(f"/api/leads/{lead.id}", headers=headers).json()
    assert after["latest_call"] is None, "a wrong number must not be the lead's latest call"
    assert after["score_history"] == [], "a wrong number must not move the score trend"
    # Still on the timeline — hidden history is how a founder loses trust in it.
    assert any(t["call_id"] == call_id for t in after["touchpoints"])


# ---------------------------------------------------------------------------
# Skipping, syncing and who may tag what
# ---------------------------------------------------------------------------

def test_skipping_the_sheet_leaves_the_disposition_null(client):
    """No forced taxonomy: an untagged call is untagged, not 'unknown'."""
    headers = _headers(client)
    _lead_id, call_log_id = _lead_with_call(client, headers)

    entry = client.get("/api/call-log", headers=headers).json()["calls"][0]

    assert entry["id"] == call_log_id
    assert entry["disposition"] is None
    assert entry["disposition_at"] is None


def test_an_offline_disposition_survives_the_sync_and_is_not_applied_twice(client):
    """The app collects outcomes with no signal and replays the queue on
    reconnect — twice, if the first response was lost."""
    headers = _headers(client)
    client.post(
        "/api/leads", headers=headers,
        json={"name": "Meera", "phone": "9876500003", "source": "organic", "reason": "x"},
    )
    entries = {"entries": [{
        "device_call_id": "dev-offline",
        "phone": "9876500003",
        "direction": "outbound",
        "duration_seconds": 0,
        "called_at": datetime.now(timezone.utc).isoformat(),
        "disposition": "busy",
    }]}

    first = client.post("/api/call-log/sync", headers=headers, json=entries).json()
    second = client.post("/api/call-log/sync", headers=headers, json=entries).json()

    assert first["dispositions_recorded"] == 1
    assert first["follow_ups_scheduled"] == 1
    assert second["dispositions_recorded"] == 0
    assert second["follow_ups_scheduled"] == 0
    assert len(_open_follow_ups(client, headers)) == 1
    assert client.get("/api/call-log", headers=headers).json()["calls"][0]["disposition"] == "busy"


def test_a_malformed_disposition_does_not_cost_the_whole_sync(client):
    """A call-back with no time is dropped, loudly, but the calls in the same
    batch still sync — the client cannot repair a rejected entry offline, so a
    422 for the batch would strand every good call behind it."""
    headers = _headers(client)
    res = client.post(
        "/api/call-log/sync", headers=headers,
        json={"entries": [
            {
                "device_call_id": "dev-bad",
                "phone": "9876500004",
                "direction": "outbound",
                "duration_seconds": 0,
                "called_at": datetime.now(timezone.utc).isoformat(),
                "disposition": "call_back",
            },
            {
                "device_call_id": "dev-good",
                "phone": "9876500005",
                "direction": "outbound",
                "duration_seconds": 30,
                "called_at": datetime.now(timezone.utc).isoformat(),
            },
        ]},
    )

    assert res.status_code == 200, res.text
    assert res.json()["synced"] == 2
    assert res.json()["dispositions_recorded"] == 0
    assert client.get("/api/call-log", headers=headers).json()["total"] == 2


def test_a_telecaller_cannot_tag_someone_elses_call(client):
    headers = _headers(client)
    _lead_id, call_log_id = _lead_with_call(client, headers)
    _member, tc_headers = _invite_telecaller(client, headers)

    res = _disposition(client, tc_headers, call_log_id, "busy")

    assert res.status_code == 404


def test_a_call_from_another_org_is_invisible(client):
    headers_a = _headers(client)
    _lead_id, call_log_id = _lead_with_call(client, headers_a)
    headers_b = _headers(client, email="b@example.com", org_name="OrgB")

    assert _disposition(client, headers_b, call_log_id, "busy").status_code == 404


# ---------------------------------------------------------------------------
# Founder visibility
# ---------------------------------------------------------------------------

def test_the_founder_reads_dispositions_on_the_lead_timeline(client):
    """R7's whole point is that 'no answer' and 'wrong number' stop being
    indistinguishable stage moves — which only pays off if the founder can see
    them."""
    headers = _headers(client)
    lead_id, call_log_id = _lead_with_call(client, headers)
    _disposition(client, headers, call_log_id, "switched_off")

    body = client.get(f"/api/call-log/lead/{lead_id}", headers=headers).json()

    assert body["total"] == 1
    assert body["calls"][0]["disposition"] == "switched_off"
    assert body["calls"][0]["disposition_at"] is not None
    assert body["calls"][0]["telecaller_id"] is not None


def test_the_call_list_filters_by_disposition(client):
    headers = _headers(client)
    _lead_id, first = _lead_with_call(client, headers, device_call_id="dev-1")
    client.post(
        "/api/call-log/sync", headers=headers,
        json={"entries": [{
            "device_call_id": "dev-2", "phone": "+919876500001", "direction": "outbound",
            "duration_seconds": 5, "called_at": datetime.now(timezone.utc).isoformat(),
        }]},
    )
    _disposition(client, headers, first, "wrong_number")

    filtered = client.get(
        "/api/call-log", headers=headers, params={"disposition": "wrong_number"}
    ).json()

    assert filtered["total"] == 1
    assert filtered["calls"][0]["id"] == first


def test_a_founder_may_read_a_members_calls_but_a_telecaller_may_not(client):
    headers = _headers(client)
    member, tc_headers = _invite_telecaller(client, headers)
    client.post(
        "/api/call-log/sync", headers=tc_headers,
        json={"entries": [{
            "device_call_id": "dev-tc", "phone": "9876500006", "direction": "outbound",
            "duration_seconds": 12, "called_at": datetime.now(timezone.utc).isoformat(),
        }]},
    )

    as_founder = client.get("/api/call-log", headers=headers, params={"telecaller_id": member["id"]})
    as_peer = client.get("/api/call-log", headers=tc_headers, params={"telecaller_id": "someone-else"})

    assert as_founder.status_code == 200
    assert as_founder.json()["total"] == 1
    assert as_peer.status_code == 403


def test_a_lead_from_another_org_is_not_readable(client):
    headers_a = _headers(client)
    lead_id, _call = _lead_with_call(client, headers_a)
    headers_b = _headers(client, email="b2@example.com", org_name="OrgB2")

    assert client.get(f"/api/call-log/lead/{lead_id}", headers=headers_b).status_code == 404
