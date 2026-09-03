"""Cover for the lead add-into-system audit: who added a lead, who it goes to,
and what "delete" actually does.

Three things had no cover before, because none of them existed:

  * **Provenance.** `Lead.assigned_to` records who OWNS a lead. Nothing recorded
    who PUT IT IN, and the two diverge the moment a founder adds a lead and
    hands it to a telecaller — so "who added this?" was unanswerable.
  * **Founder-chosen assignment at creation.** A founder could only reassign a
    lead after the round-robin had already picked someone.
  * **Deletion.** There was no delete at all. Archiving must hide the lead from
    every read path without destroying its call history; permanent deletion
    must clear the records that are meaningless without the lead while leaving
    the recordings — the org's evidence of work actually done — alone.
"""

import uuid

from app.models import AudioCall, CallLog, FollowUp, Lead, LeadStageChange, User
from app.utils.security import create_access_token, hash_password


def _register_founder(client, email="founder@example.com"):
    res = client.post(
        "/api/auth/register",
        json={"org_name": "Acme", "name": "Founder", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _make_telecaller(db_session, org_id, name="TC", is_active=True):
    user = User(
        id=str(uuid.uuid4()), org_id=org_id, email=f"{uuid.uuid4().hex[:8]}@example.com",
        hashed_password=hash_password("TelecallerPass123!"), name=name,
        role="telecaller", is_active=is_active,
    )
    db_session.add(user)
    db_session.commit()
    token = create_access_token({"sub": user.id, "org_id": org_id, "role": "telecaller"})
    return user, token


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


# ── Provenance ─────────────────────────────────────────────────────────────


def test_founder_added_lead_records_the_founder_as_creator_not_owner(client, db_session):
    """The whole point of the audit trail: creator and owner are different
    people here, so recording only `assigned_to` would credit the telecaller
    with an addition they never made."""
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    tc, _ = _make_telecaller(db_session, org_id, name="Priya")
    headers = _auth(founder["access_token"])

    res = client.post(
        "/api/leads", json={"name": "Rakesh", "phone": "9876543210"}, headers=headers
    )
    assert res.status_code == 201, res.text

    board = client.get("/api/leads/board", headers=headers).json()["leads"]
    assert len(board) == 1
    assert board[0]["created_by_name"] == "Founder"
    assert board[0]["created_by_role"] == "founder"
    # Round-robin handed it to the org's only telecaller — the founder must
    # not have become the owner.
    assert board[0]["telecaller_name"] == "Priya"

    lead = db_session.query(Lead).one()
    assert lead.created_by == founder["user"]["id"]
    assert lead.assigned_to == tc.id


def test_telecaller_added_lead_records_them_as_both_creator_and_owner(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    tc, tc_token = _make_telecaller(db_session, org_id, name="Priya")

    res = client.post(
        "/api/leads", json={"name": "Rakesh", "phone": "9876543210"}, headers=_auth(tc_token)
    )
    assert res.status_code == 201, res.text

    lead = db_session.query(Lead).one()
    assert lead.created_by == tc.id
    assert lead.created_by_role == "telecaller"
    assert lead.assigned_to == tc.id


def test_created_by_role_is_a_snapshot_not_a_live_join(client, db_session):
    """A telecaller later promoted must not retroactively turn every lead they
    ever added into a founder addition."""
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    tc, tc_token = _make_telecaller(db_session, org_id)

    client.post("/api/leads", json={"name": "Rakesh", "phone": "9876543210"}, headers=_auth(tc_token))

    tc.role = "founder"
    db_session.commit()

    assert db_session.query(Lead).one().created_by_role == "telecaller"


# ── Founder-chosen assignment at creation ──────────────────────────────────


def test_founder_can_assign_the_lead_to_a_named_telecaller(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    _busy, _ = _make_telecaller(db_session, org_id, name="Amit")
    chosen, _ = _make_telecaller(db_session, org_id, name="Priya")
    headers = _auth(founder["access_token"])

    res = client.post(
        "/api/leads",
        json={"name": "Rakesh", "phone": "9876543210", "assigned_to": chosen.id},
        headers=headers,
    )
    assert res.status_code == 201, res.text
    assert db_session.query(Lead).one().assigned_to == chosen.id


def test_assigning_to_someone_outside_the_org_is_rejected(client, db_session):
    founder = _register_founder(client)
    other = _register_founder(client, email="other@example.com")
    outsider, _ = _make_telecaller(db_session, other["user"]["org_id"])

    res = client.post(
        "/api/leads",
        json={"name": "Rakesh", "phone": "9876543210", "assigned_to": outsider.id},
        headers=_auth(founder["access_token"]),
    )
    assert res.status_code == 422, res.text
    assert db_session.query(Lead).count() == 0


def test_assigning_to_an_inactive_telecaller_is_rejected(client, db_session):
    """Otherwise the lead lands with someone who cannot log in to work it."""
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    gone, _ = _make_telecaller(db_session, org_id, name="Gone", is_active=False)

    res = client.post(
        "/api/leads",
        json={"name": "Rakesh", "phone": "9876543210", "assigned_to": gone.id},
        headers=_auth(founder["access_token"]),
    )
    assert res.status_code == 422, res.text


def test_telecaller_cannot_assign_a_lead_to_a_teammate(client, db_session):
    """Handing a lead to someone else is a founder action. Silently ignoring
    the field would look to the telecaller like it had worked."""
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    _tc, tc_token = _make_telecaller(db_session, org_id)
    mate, _ = _make_telecaller(db_session, org_id, name="Mate")

    res = client.post(
        "/api/leads",
        json={"name": "Rakesh", "phone": "9876543210", "assigned_to": mate.id},
        headers=_auth(tc_token),
    )
    assert res.status_code == 403, res.text


# ── Archive ────────────────────────────────────────────────────────────────


def test_archived_lead_disappears_from_board_and_detail_but_row_survives(client, db_session):
    founder = _register_founder(client)
    headers = _auth(founder["access_token"])
    client.post("/api/leads", json={"name": "Rakesh", "phone": "9876543210"}, headers=headers)
    lead_id = db_session.query(Lead).one().id

    res = client.delete(f"/api/leads/{lead_id}", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["permanent"] is False

    assert client.get("/api/leads/board", headers=headers).json()["leads"] == []
    assert client.get(f"/api/leads/{lead_id}", headers=headers).status_code == 404

    db_session.expire_all()
    assert db_session.query(Lead).count() == 0, "the global filter must hide it from ORM reads too"


def test_archived_lead_is_excluded_from_founder_analytics(client, db_session):
    """The reason the archive filter is global rather than per-query: an
    aggregate that forgot it would report a lead the founder can no longer
    see or click through to."""
    founder = _register_founder(client)
    headers = _auth(founder["access_token"])
    client.post("/api/leads", json={"name": "Rakesh", "phone": "9876543210"}, headers=headers)
    client.post("/api/leads", json={"name": "Amit", "phone": "9111111111"}, headers=headers)
    keep, drop = db_session.query(Lead).order_by(Lead.name).all()

    client.delete(f"/api/leads/{drop.id}", headers=headers)

    board = client.get("/api/leads/board", headers=headers).json()["leads"]
    assert [entry["name"] for entry in board] == [keep.name]
    ageing = client.get("/api/leads/ageing", headers=headers)
    assert ageing.status_code == 200
    assert client.get("/api/leads/archived", headers=headers).json()["leads"][0]["name"] == drop.name


def test_archived_lead_is_hidden_from_its_telecaller_inbox(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    _tc, tc_token = _make_telecaller(db_session, org_id)
    client.post("/api/leads", json={"name": "Rakesh", "phone": "9876543210"}, headers=_auth(tc_token))
    lead_id = db_session.query(Lead).one().id

    assert client.get("/api/inbox", headers=_auth(tc_token)).json()["leads"]

    client.delete(f"/api/leads/{lead_id}", headers=_auth(founder["access_token"]))
    assert client.get("/api/inbox", headers=_auth(tc_token)).json()["leads"] == []


def test_archiving_twice_is_not_an_error(client, db_session):
    """A double-tap or an offline retry wanted the lead gone, and it is gone."""
    founder = _register_founder(client)
    headers = _auth(founder["access_token"])
    client.post("/api/leads", json={"name": "Rakesh", "phone": "9876543210"}, headers=headers)
    lead_id = db_session.query(Lead).one().id

    assert client.delete(f"/api/leads/{lead_id}", headers=headers).status_code == 200
    second = client.delete(f"/api/leads/{lead_id}", headers=headers)
    assert second.status_code == 200
    assert second.json()["already_archived"] is True


def test_telecaller_cannot_delete_a_lead(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    _tc, tc_token = _make_telecaller(db_session, org_id)
    client.post("/api/leads", json={"name": "Rakesh", "phone": "9876543210"}, headers=_auth(tc_token))
    lead_id = db_session.query(Lead).one().id

    assert client.delete(f"/api/leads/{lead_id}", headers=_auth(tc_token)).status_code == 403


def test_a_founder_cannot_delete_another_orgs_lead(client, db_session):
    founder = _register_founder(client)
    intruder = _register_founder(client, email="intruder@example.com")
    client.post("/api/leads", json={"name": "Rakesh", "phone": "9876543210"},
                headers=_auth(founder["access_token"]))
    lead_id = db_session.query(Lead).one().id

    assert client.delete(f"/api/leads/{lead_id}", headers=_auth(intruder["access_token"])).status_code == 404
    db_session.expire_all()
    assert db_session.query(Lead).count() == 1


# ── Restore ────────────────────────────────────────────────────────────────


def test_restore_brings_the_lead_back_at_the_stage_it_was_archived_from(client, db_session):
    """Not at New — that's where the work actually stopped, and resetting it
    would erase real progress."""
    founder = _register_founder(client)
    headers = _auth(founder["access_token"])
    client.post("/api/leads", json={"name": "Rakesh", "phone": "9876543210"}, headers=headers)
    lead = db_session.query(Lead).one()
    lead.pipeline_stage = "Negotiation"
    db_session.commit()
    lead_id = lead.id

    client.delete(f"/api/leads/{lead_id}", headers=headers)
    res = client.post(f"/api/leads/{lead_id}/restore", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["pipeline_stage"] == "Negotiation"

    board = client.get("/api/leads/board", headers=headers).json()["leads"]
    assert [entry["pipeline_stage"] for entry in board] == ["Negotiation"]


def test_restore_clears_an_owner_who_is_no_longer_active(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    tc, tc_token = _make_telecaller(db_session, org_id)
    client.post("/api/leads", json={"name": "Rakesh", "phone": "9876543210"}, headers=_auth(tc_token))
    lead_id = db_session.query(Lead).one().id
    headers = _auth(founder["access_token"])

    client.delete(f"/api/leads/{lead_id}", headers=headers)
    tc.is_active = False
    db_session.commit()

    res = client.post(f"/api/leads/{lead_id}/restore", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["assigned_to"] is None
    assert "no longer active" in res.json()["message"]


def test_re_adding_an_archived_number_revives_the_same_lead(client, db_session):
    """Neither a 409 (which would make an archived number permanently
    un-addable) nor a second row (which would split the contact's history)."""
    founder = _register_founder(client)
    headers = _auth(founder["access_token"])
    client.post("/api/leads", json={"name": "Rakesh", "phone": "9876543210"}, headers=headers)
    original_id = db_session.query(Lead).one().id
    client.delete(f"/api/leads/{original_id}", headers=headers)

    res = client.post(
        "/api/leads", json={"name": "Rakesh Sharma", "phone": "+91 98765 43210"}, headers=headers
    )
    assert res.status_code == 201, res.text
    assert res.json()["restored"] is True

    db_session.expire_all()
    revived = db_session.query(Lead).one()
    assert revived.id == original_id
    assert revived.name == "Rakesh Sharma"
    assert revived.pipeline_stage == "New"


# ── Permanent delete ───────────────────────────────────────────────────────


def test_permanent_delete_removes_the_row_and_its_dependent_records(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    tc, tc_token = _make_telecaller(db_session, org_id)
    client.post("/api/leads", json={"name": "Rakesh", "phone": "9876543210"}, headers=_auth(tc_token))
    lead = db_session.query(Lead).one()
    lead_id = lead.id

    db_session.add_all([
        LeadStageChange(id=str(uuid.uuid4()), org_id=org_id, lead_id=lead_id,
                        from_stage="New", to_stage="Contacted"),
        FollowUp(id=str(uuid.uuid4()), org_id=org_id, lead_id=lead_id, telecaller_id=tc.id,
                 note="call back", due_at=lead.created_at),
    ])
    db_session.commit()

    res = client.delete(f"/api/leads/{lead_id}?permanent=true", headers=_auth(founder["access_token"]))
    assert res.status_code == 200, res.text
    assert res.json()["permanent"] is True

    db_session.expire_all()
    assert db_session.query(Lead).execution_options(include_archived_leads=True).count() == 0
    assert db_session.query(LeadStageChange).count() == 0
    assert db_session.query(FollowUp).count() == 0


def test_permanent_delete_keeps_the_call_recordings_and_the_activity_log(client, db_session):
    """A lead is a pipeline record; the calls are the org's evidence of work
    done, and they feed attendance and telecaller performance. Deleting the
    lead must not quietly shrink a telecaller's measured output."""
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    tc, tc_token = _make_telecaller(db_session, org_id)
    client.post("/api/leads", json={"name": "Rakesh", "phone": "9876543210"}, headers=_auth(tc_token))
    lead = db_session.query(Lead).one()
    lead_id, contact_key = lead.id, lead.contact_key

    call = AudioCall(call_id=f"call_{contact_key}_abc123", org_id=org_id, telecaller_id=tc.id,
                     transcript={"turns": []}, audio_file_url="local://rec.m4a")
    db_session.add(call)
    db_session.flush()
    db_session.add(CallLog(id=str(uuid.uuid4()), org_id=org_id, telecaller_id=tc.id,
                           phone="9876543210", direction="outbound", duration_seconds=90,
                           called_at=lead.created_at, lead_id=lead_id, audio_call_id=call.call_id))
    db_session.commit()

    res = client.delete(f"/api/leads/{lead_id}?permanent=true", headers=_auth(founder["access_token"]))
    assert res.status_code == 200, res.text
    assert res.json()["recordings_kept"] is True
    assert res.json()["call_logs_detached"] == 1

    db_session.expire_all()
    assert db_session.query(AudioCall).count() == 1, "the recording must survive"
    surviving_log = db_session.query(CallLog).one()
    assert surviving_log.lead_id is None, "detached from the deleted lead, not deleted with it"
