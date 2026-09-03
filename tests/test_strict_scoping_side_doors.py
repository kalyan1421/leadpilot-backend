"""LEAD_ASSIGNMENT_SPEC P0.5: the per-call side doors.

Enabling `strict_lead_scoping` closed the two loudest doors — `GET /api/inbox`
and lead detail. The spec's own follow-up section flagged that it did NOT close
the rest: every per-call endpoint in calls.py filtered by `org_id` alone, so a
telecaller who knew or guessed a teammate's `call_id` could still pull down the
recording, the transcript, the full BANT analysis and the memory bubble. That
is the same leak the flag was turned on to stop, reachable one URL over.

The rule these tests pin down is deliberately "my call OR a call on my lead",
not "my call". A lead assigned to me can hold calls a founder or a previous
owner uploaded, and the mobile Lead Detail screen lists that whole history —
scoping on `telecaller_id` alone would render those rows and then 404 on tap.
"""

import uuid

from app.models import AudioCall, Lead, LeadAnalysis, MemoryBubble, Organization, User
from app.utils.security import create_access_token, hash_password


def _register_founder(client, email="founder@example.com"):
    res = client.post(
        "/api/auth/register",
        json={"org_name": "Acme", "name": "Founder", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _make_telecaller(db_session, org_id, name="TC"):
    user = User(
        id=str(uuid.uuid4()), org_id=org_id, email=f"{uuid.uuid4().hex[:8]}@example.com",
        hashed_password=hash_password("TelecallerPass123!"), name=name,
        role="telecaller", is_active=True,
    )
    db_session.add(user)
    db_session.commit()
    return user, create_access_token({"sub": user.id, "org_id": org_id, "role": "telecaller"})


def _enable_strict_scoping(db_session, org_id):
    org = db_session.query(Organization).filter(Organization.id == org_id).one()
    org.strict_lead_scoping = True
    db_session.commit()


def _seed_call(db_session, org_id, contact_key, telecaller_id):
    call = AudioCall(
        call_id=f"call_{contact_key}_{uuid.uuid4().hex[:8]}", org_id=org_id,
        telecaller_id=telecaller_id, transcript={"turns": [{"role": "AGENT", "content": "hi", "timestamp": "0:01"}]},
        audio_file_url="local://rec.m4a",
    )
    db_session.add(call)
    db_session.flush()
    db_session.add(LeadAnalysis(
        id=str(uuid.uuid4()), org_id=org_id, call_id=call.call_id,
        bant_score=70.0, lead_verdict="Warm", status="completed",
    ))
    db_session.add(MemoryBubble(
        id=str(uuid.uuid4()), org_id=org_id, contact_key=contact_key, headline="knows the product",
    ))
    db_session.commit()
    return call


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


PER_CALL_PATHS = [
    "/api/calls/{call_id}",
    "/api/calls/{call_id}/transcript",
    "/api/calls/{call_id}/lead-analysis",
    "/api/calls/{call_id}/score",
    "/api/calls/{call_id}/memory",
    "/api/calls/{call_id}/processing-status",
    "/api/calls/{call_id}/header",
]


def _setup_two_telecallers_one_lead_each(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    mine, my_token = _make_telecaller(db_session, org_id, name="Mine")
    theirs, their_token = _make_telecaller(db_session, org_id, name="Theirs")
    _enable_strict_scoping(db_session, org_id)

    their_lead = Lead(
        id=str(uuid.uuid4()), org_id=org_id, contact_key="9998887777",
        name="Their Lead", phone="9998887777", assigned_to=theirs.id,
    )
    db_session.add(their_lead)
    db_session.commit()
    their_call = _seed_call(db_session, org_id, "9998887777", theirs.id)
    return founder, mine, my_token, theirs, their_call


def test_telecaller_cannot_read_a_teammates_call_through_any_per_call_endpoint(client, db_session):
    founder, _mine, my_token, _theirs, their_call = _setup_two_telecallers_one_lead_each(client, db_session)

    for template in PER_CALL_PATHS:
        path = template.format(call_id=their_call.call_id)
        res = client.get(path, headers=_auth(my_token))
        assert res.status_code == 404, f"{path} leaked a teammate's call: {res.status_code}"


def test_the_owning_telecaller_still_reads_their_own_call(client, db_session):
    """The guard has to close the door without locking out the owner."""
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    mine, my_token = _make_telecaller(db_session, org_id, name="Mine")
    _enable_strict_scoping(db_session, org_id)
    db_session.add(Lead(id=str(uuid.uuid4()), org_id=org_id, contact_key="9998887777",
                        name="My Lead", phone="9998887777", assigned_to=mine.id))
    db_session.commit()
    call = _seed_call(db_session, org_id, "9998887777", mine.id)

    for template in PER_CALL_PATHS:
        path = template.format(call_id=call.call_id)
        assert client.get(path, headers=_auth(my_token)).status_code == 200, path


def test_a_call_on_my_lead_uploaded_by_someone_else_stays_readable(client, db_session):
    """The reason the rule isn't a plain telecaller_id match: the founder
    uploaded this recording, but the lead is mine and my Lead Detail screen
    lists the call. Scoping on telecaller_id alone would 404 it on tap."""
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    mine, my_token = _make_telecaller(db_session, org_id, name="Mine")
    _enable_strict_scoping(db_session, org_id)
    db_session.add(Lead(id=str(uuid.uuid4()), org_id=org_id, contact_key="9998887777",
                        name="My Lead", phone="9998887777", assigned_to=mine.id))
    db_session.commit()
    call = _seed_call(db_session, org_id, "9998887777", founder["user"]["id"])

    res = client.get(f"/api/calls/{call.call_id}/lead-analysis", headers=_auth(my_token))
    assert res.status_code == 200, res.text


def test_founder_still_sees_every_call_in_the_org(client, db_session):
    founder, _mine, _my_token, _theirs, their_call = _setup_two_telecallers_one_lead_each(client, db_session)
    headers = _auth(founder["access_token"])

    for template in PER_CALL_PATHS:
        path = template.format(call_id=their_call.call_id)
        assert client.get(path, headers=headers).status_code == 200, path


def test_scoping_off_keeps_todays_org_wide_behaviour(client, db_session):
    """The flag is the rollout control (P0-4) — an org that hasn't opted in
    must be untouched by all of this."""
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    _mine, my_token = _make_telecaller(db_session, org_id, name="Mine")
    theirs, _ = _make_telecaller(db_session, org_id, name="Theirs")
    db_session.add(Lead(id=str(uuid.uuid4()), org_id=org_id, contact_key="9998887777",
                        name="Their Lead", phone="9998887777", assigned_to=theirs.id))
    db_session.commit()
    call = _seed_call(db_session, org_id, "9998887777", theirs.id)

    assert client.get(f"/api/calls/{call.call_id}", headers=_auth(my_token)).status_code == 200


def test_memory_bubble_by_contact_key_is_scoped(client, db_session):
    """Contact-addressed, so it never reaches the per-call guard — the richest
    single artefact about a lead needed its own check."""
    founder, _mine, my_token, _theirs, _call = _setup_two_telecallers_one_lead_each(client, db_session)

    assert client.get("/api/memory/9998887777", headers=_auth(my_token)).status_code == 404
    assert client.get("/api/memory/9998887777", headers=_auth(founder["access_token"])).status_code == 200


def test_memory_rebuild_by_contact_key_is_scoped(client, db_session):
    """Not just a read leak — an unscoped rebuild spends real LLM budget and
    overwrites the real owner's cached bubble."""
    _founder, _mine, my_token, _theirs, _call = _setup_two_telecallers_one_lead_each(client, db_session)

    res = client.post("/api/memory/9998887777/rebuild", headers=_auth(my_token))
    assert res.status_code == 404, res.text


def test_bulk_call_list_and_count_are_scoped_to_the_callers_own_calls(client, db_session):
    _founder, mine, my_token, _theirs, _their_call = _setup_two_telecallers_one_lead_each(client, db_session)
    _seed_call(db_session, mine.org_id, "9111111111", mine.id)

    assert client.get("/api/calls/count", headers=_auth(my_token)).json()["total"] == 1
    assert len(client.get("/api/calls/", headers=_auth(my_token)).json()) == 1
