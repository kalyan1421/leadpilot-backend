"""PATCH /api/team/{user_id} could only ever change `role` and `is_active` —
a founder had no way to correct a teammate's name, email or phone from the
dashboard. These cover the fields added to UpdateMemberRequest, and in
particular the two things that make them different from role/is_active:

  * users.email and users.phone are GLOBALLY unique (not per-org), so the
    clash check has to span every org or the DB constraint fires instead;
  * email IS the login identity, so changing it must actually move the
    account's sign-in — a 200 that leaves the old email working would be the
    worst possible outcome.
"""

from unittest.mock import patch

from sqlalchemy.exc import IntegrityError


def _register_founder(client, email="founder@example.com", org="Acme"):
    return client.post(
        "/api/auth/register",
        json={"org_name": org, "name": "Founder", "email": email, "password": "FounderPass123!"},
    ).json()


def _headers(founder):
    return {"Authorization": f"Bearer {founder['access_token']}"}


def _invite(client, headers, email="tc@example.com", name="TC", phone=None):
    body = {"email": email, "name": name, "role": "telecaller"}
    if phone:
        body["phone"] = phone
    res = client.post("/api/team/invite", headers=headers, json=body)
    assert res.status_code == 201, res.text
    return res.json()


def test_founder_can_edit_member_name_email_and_phone(client):
    founder = _register_founder(client)
    headers = _headers(founder)
    member = _invite(client, headers, phone="9990001111")["member"]

    res = client.patch(
        f"/api/team/{member['id']}",
        headers=headers,
        json={"name": "Corrected Name", "email": "Corrected@Example.com", "phone": "9995556666"},
    )

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["name"] == "Corrected Name"
    # Stored lowercased, matching invite_member's normalisation.
    assert body["email"] == "corrected@example.com"
    assert body["phone"] == "9995556666"


def test_email_change_moves_the_login(client):
    """The point of editing an email is that the person signs in with the new
    one. Asserting only the 200 would pass even if the write never landed."""
    founder = _register_founder(client)
    headers = _headers(founder)
    invited = _invite(client, headers, email="old@example.com")
    temp_password = invited["temp_password"]
    member = invited["member"]

    client.patch(f"/api/team/{member['id']}", headers=headers, json={"email": "new@example.com"})

    assert client.post(
        "/api/auth/login", json={"email": "new@example.com", "password": temp_password}
    ).status_code == 200
    assert client.post(
        "/api/auth/login", json={"email": "old@example.com", "password": temp_password}
    ).status_code == 401


def test_email_clash_within_org_is_409(client):
    founder = _register_founder(client)
    headers = _headers(founder)
    _invite(client, headers, email="taken@example.com", name="First")
    second = _invite(client, headers, email="second@example.com", name="Second")["member"]

    res = client.patch(
        f"/api/team/{second['id']}", headers=headers, json={"email": "taken@example.com"}
    )

    assert res.status_code == 409, res.text
    assert "First" in res.json()["detail"]


def test_email_clash_in_another_org_is_also_409(client):
    """The regression this guards: users.email is unique across the whole
    table, so an org-scoped clash check passes and the commit then fails."""
    other = _register_founder(client, email="other@elsewhere.com", org="Elsewhere")
    assert other  # the foreign account now owns other@elsewhere.com

    founder = _register_founder(client)
    headers = _headers(founder)
    member = _invite(client, headers)["member"]

    res = client.patch(
        f"/api/team/{member['id']}", headers=headers, json={"email": "other@elsewhere.com"}
    )

    assert res.status_code == 409, res.text
    assert "another account" in res.json()["detail"]


def test_phone_clash_is_409_and_phone_can_be_cleared(client):
    founder = _register_founder(client)
    headers = _headers(founder)
    _invite(client, headers, email="a@example.com", name="A", phone="9990001111")
    b = _invite(client, headers, email="b@example.com", name="B", phone="9992223333")["member"]

    clash = client.patch(f"/api/team/{b['id']}", headers=headers, json={"phone": "9990001111"})
    assert clash.status_code == 409, clash.text

    # "" clears the number — the only way to free one typed onto the wrong
    # account. Omitting the field entirely must leave it untouched instead.
    cleared = client.patch(f"/api/team/{b['id']}", headers=headers, json={"phone": ""})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["phone"] is None


def test_partial_patch_does_not_blank_other_fields(client):
    founder = _register_founder(client)
    headers = _headers(founder)
    member = _invite(client, headers, name="Keep Me", phone="9994445555")["member"]

    res = client.patch(f"/api/team/{member['id']}", headers=headers, json={"is_active": False})

    assert res.status_code == 200, res.text
    assert res.json()["name"] == "Keep Me"
    assert res.json()["phone"] == "9994445555"


def test_blank_name_is_rejected(client):
    founder = _register_founder(client)
    headers = _headers(founder)
    member = _invite(client, headers)["member"]

    # Pydantic's min_length rejects "" outright; "   " gets past it and is
    # caught by the strip() check in the endpoint.
    assert client.patch(f"/api/team/{member['id']}", headers=headers, json={"name": ""}).status_code == 422
    assert client.patch(f"/api/team/{member['id']}", headers=headers, json={"name": "   "}).status_code == 422


def test_identity_edit_race_returns_409_not_500(client, db_session):
    """Same TOCTOU as invite_member: the uniqueness pre-check and the commit
    are not atomic, so a lost race must surface as the same 409."""
    founder = _register_founder(client)
    headers = _headers(founder)
    member = _invite(client, headers)["member"]

    real_commit = db_session.commit
    calls = 0

    def _commit_that_races_once():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise IntegrityError("update", {}, Exception("uq users_email"))
        return real_commit()

    with patch.object(db_session, "commit", side_effect=_commit_that_races_once):
        res = client.patch(
            f"/api/team/{member['id']}", headers=headers, json={"email": "raced@example.com"}
        )

    assert res.status_code == 409, res.text


def test_telecaller_cannot_edit_a_member(client):
    founder = _register_founder(client)
    headers = _headers(founder)
    invited = _invite(client, headers)
    member = invited["member"]

    tc_login = client.post(
        "/api/auth/login",
        json={"email": member["email"], "password": invited["temp_password"]},
    ).json()
    tc_headers = {"Authorization": f"Bearer {tc_login['access_token']}"}

    res = client.patch(f"/api/team/{member['id']}", headers=tc_headers, json={"name": "Self Promoted"})

    assert res.status_code == 403, res.text
