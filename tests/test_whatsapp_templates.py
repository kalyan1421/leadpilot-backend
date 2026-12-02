"""The WhatsApp template library and one-tap share (PRD P0 §5 R8, decision D4).

Two things are being protected here.

**The customer never sees the machinery.** A placeholder this server cannot
fill is removed, not printed. "Hi {{lead_name}}, about your enquiry" landing in
a prospect's WhatsApp tells them in one line that nobody read the message
before it went out.

**The founder never sees a promise we cannot keep.** A `wa.me` link has no
acknowledgement, no delivery receipt and no read receipt: we know WhatsApp was
opened with the message prepared, and nothing more. So every field, string and
count in this feature says "shared". `test_no_response_claims_a_message_was_sent`
is the guard-rail — it reads the real responses of every endpoint here and
fails on the words we are not entitled to use.
"""

import re
import uuid

import pytest
from urllib.parse import unquote

from app.models import Lead, User

BANNED = re.compile(r"\b(sent|delivered)\b", re.IGNORECASE)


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
        json={"email": email, "name": "Priya", "role": "telecaller"},
    ).json()
    token = client.post(
        "/api/auth/login", json={"email": email, "password": invited["temp_password"]}
    ).json()["access_token"]
    return invited["member"], {"Authorization": f"Bearer {token}"}


def _template(client, headers, name="Brochure", body="Hi {{lead_name}}, here are the details.", **extra):
    res = client.post(
        "/api/whatsapp-templates", headers=headers, json={"name": name, "body": body, **extra}
    )
    assert res.status_code == 201, res.text
    return res.json()


def _lead(client, headers, name="Anjali", phone="9876500001"):
    created = client.post(
        "/api/leads", headers=headers,
        json={"name": name, "phone": phone, "source": "organic", "reason": "enquiry"},
    )
    assert created.status_code in (200, 201), created.text
    return created.json()


def _bare_lead(db_session, *, name=None, phone=None):
    """A Lead row the create endpoint would refuse (it requires both a name and
    a phone). Both columns are nullable and older/imported rows do carry gaps,
    so the share path has to survive one."""
    org_id = db_session.query(User).first().org_id
    lead = Lead(
        id=str(uuid.uuid4()),
        org_id=org_id,
        contact_key=f"legacy-{uuid.uuid4().hex[:8]}",
        name=name,
        phone=phone,
    )
    db_session.add(lead)
    db_session.commit()
    return lead


def _share(client, headers, template_id, lead_key, **extra):
    return client.post(
        f"/api/whatsapp-templates/{template_id}/share",
        headers=headers,
        json={"lead_id": lead_key, **extra},
    )


def _message_from(url: str) -> str:
    return unquote(url.split("?text=", 1)[1])


# ---------------------------------------------------------------------------
# Library CRUD
# ---------------------------------------------------------------------------

def test_founder_creates_edits_reorders_and_archives(client):
    headers = _headers(client)
    first = _template(client, headers, name="Brochure")
    second = _template(client, headers, name="Price list", body="Prices for {{lead_name}}")

    edited = client.patch(
        f"/api/whatsapp-templates/{first['id']}", headers=headers, json={"name": "Brochure v2"}
    ).json()
    assert edited["name"] == "Brochure v2"

    reordered = client.post(
        "/api/whatsapp-templates/reorder",
        headers=headers,
        json={"template_ids": [second["id"], first["id"]]},
    ).json()
    assert [t["id"] for t in reordered["templates"]] == [second["id"], first["id"]]

    archived = client.delete(f"/api/whatsapp-templates/{first['id']}", headers=headers).json()
    assert archived["archived"] is True
    listed = client.get("/api/whatsapp-templates", headers=headers).json()
    assert [t["id"] for t in listed["templates"]] == [second["id"]]
    assert client.get(
        "/api/whatsapp-templates", headers=headers, params={"include_archived": True}
    ).json()["total"] == 2


def test_archiving_is_reversible_and_never_deletes(client):
    """Shares point at the template they used; a hard delete would take the
    record of what a customer was shown with it."""
    headers = _headers(client)
    template = _template(client, headers)
    client.delete(f"/api/whatsapp-templates/{template['id']}", headers=headers)

    restored = client.patch(
        f"/api/whatsapp-templates/{template['id']}", headers=headers, json={"archived": False}
    ).json()

    assert restored["archived"] is False
    assert client.get("/api/whatsapp-templates", headers=headers).json()["total"] == 1


def test_a_telecaller_reads_the_library_but_cannot_change_it(client):
    """The library is what the whole team is allowed to say to customers."""
    headers = _headers(client)
    _template(client, headers)
    _member, tc_headers = _invite_telecaller(client, headers)

    assert client.get("/api/whatsapp-templates", headers=tc_headers).json()["total"] == 1
    assert client.post(
        "/api/whatsapp-templates", headers=tc_headers, json={"name": "Mine", "body": "hello"}
    ).status_code == 403


def test_templates_are_org_scoped(client):
    headers_a = _headers(client)
    template = _template(client, headers_a)
    headers_b = _headers(client, email="b@example.com", org_name="OrgB")

    assert client.get("/api/whatsapp-templates", headers=headers_b).json()["total"] == 0
    assert client.patch(
        f"/api/whatsapp-templates/{template['id']}", headers=headers_b, json={"name": "Theirs"}
    ).status_code == 404


def test_the_editor_is_told_about_a_placeholder_we_cannot_fill(client):
    """The customer never sees the typo — it is silently removed — so the
    founder writing the template is the only person who can catch it."""
    headers = _headers(client)
    template = _template(client, headers, body="Hi {{lead_name}}, about {{treatment_plan}}")

    assert template["placeholders"] == ["lead_name", "treatment_plan"]
    assert template["unknown_placeholders"] == ["treatment_plan"]


# ---------------------------------------------------------------------------
# Placeholders and the deep link
# ---------------------------------------------------------------------------

def test_placeholders_resolve_against_the_lead(client):
    headers = _headers(client)
    template = _template(client, headers, body="Hi {{lead_name}}, thanks for calling {{org_name}}.")
    lead = _lead(client, headers, name="Anjali Rao")

    preview = client.get(
        f"/api/whatsapp-templates/{template['id']}/preview",
        headers=headers, params={"lead_id": lead["contact_key"]},
    ).json()

    assert preview["message"] == "Hi Anjali Rao, thanks for calling Acme."
    assert preview["unresolved_placeholders"] == []


def test_a_missing_name_degrades_to_a_greeting_not_to_braces(client, db_session):
    headers = _headers(client)
    template = _template(client, headers, body="Hi {{lead_name}}, here is the price list.")
    lead = _bare_lead(db_session, phone="9876500002")

    message = client.get(
        f"/api/whatsapp-templates/{template['id']}/preview",
        headers=headers, params={"lead_id": lead.id},
    ).json()["message"]

    assert message == "Hi there, here is the price list."
    assert "{{" not in message


def test_an_unknown_placeholder_is_removed_never_rendered(client):
    """A prospect reading "{{treatment_plan}}" learns they are a row in a
    database. Removing it leaves a sentence a human could have written."""
    headers = _headers(client)
    template = _template(client, headers, body="Hi {{lead_name}}, about {{treatment_plan}} — shall we book?")
    lead = _lead(client, headers, name="Ravi", phone="9876500003")

    preview = client.get(
        f"/api/whatsapp-templates/{template['id']}/preview",
        headers=headers, params={"lead_id": lead["contact_key"]},
    ).json()

    assert "{{" not in preview["message"] and "}}" not in preview["message"]
    assert preview["message"] == "Hi Ravi, about — shall we book?"
    assert preview["unresolved_placeholders"] == ["treatment_plan"]


def test_the_deep_link_carries_a_full_international_number(client):
    """wa.me opens a chat with whatever number it is handed: a bare 10-digit
    Indian number reaches a stranger somewhere else in the world."""
    headers = _headers(client)
    template = _template(client, headers, body="Hello")
    lead = _lead(client, headers, phone="98765 00004")

    url = client.get(
        f"/api/whatsapp-templates/{template['id']}/preview",
        headers=headers, params={"lead_id": lead["contact_key"]},
    ).json()["whatsapp_url"]

    assert url.startswith("https://wa.me/919876500004?text=")


def test_the_message_is_url_encoded(client):
    """An unencoded '&' truncates the message at that word."""
    headers = _headers(client)
    template = _template(client, headers, body="Botox & fillers: 50% off? Yes!")
    lead = _lead(client, headers, phone="9876500005")

    url = client.get(
        f"/api/whatsapp-templates/{template['id']}/preview",
        headers=headers, params={"lead_id": lead["contact_key"]},
    ).json()["whatsapp_url"]

    assert "&" not in url.split("?text=", 1)[1]
    assert _message_from(url) == "Botox & fillers: 50% off? Yes!"


def test_a_lead_with_no_phone_fails_clearly(client, db_session):
    """The device-side failure (no WhatsApp installed) is the app's to handle;
    this is the one the server can see."""
    headers = _headers(client)
    template = _template(client, headers, body="Hello")
    lead = _bare_lead(db_session, name="No Phone")

    res = client.get(
        f"/api/whatsapp-templates/{template['id']}/preview",
        headers=headers, params={"lead_id": lead.id},
    )

    assert res.status_code == 422
    assert "phone" in res.json()["detail"].lower()


def test_an_attachment_url_rides_along_in_the_body(client):
    """A wa.me link carries text and nothing else — it cannot attach a file."""
    headers = _headers(client)
    template = _template(
        client, headers, body="Hi {{lead_name}}, our brochure:",
        attachment_url="https://files.example.com/brochure.pdf",
    )
    lead = _lead(client, headers, name="Meera", phone="9876500006")

    message = client.get(
        f"/api/whatsapp-templates/{template['id']}/preview",
        headers=headers, params={"lead_id": lead["contact_key"]},
    ).json()["message"]

    assert message == "Hi Meera, our brochure:\nhttps://files.example.com/brochure.pdf"


def test_an_edited_message_still_cannot_leak_a_placeholder(client):
    """An edited body is exactly where a stray {{...}} survives."""
    headers = _headers(client)
    template = _template(client, headers)
    lead = _lead(client, headers, name="Ravi", phone="9876500007")

    shared = _share(
        client, headers, template["id"], lead["contact_key"],
        message_override="Hi {{lead_name}}, resending as promised. {{nonsense}}",
    ).json()

    assert shared["message"] == "Hi Ravi, resending as promised."
    assert "{{" not in shared["message"]


# ---------------------------------------------------------------------------
# Sharing and the timeline
# ---------------------------------------------------------------------------

def test_a_share_logs_exactly_one_touchpoint_on_the_lead(client):
    headers = _headers(client)
    template = _template(client, headers)
    lead = _lead(client, headers, name="Anjali", phone="9876500008")

    res = _share(client, headers, template["id"], lead["contact_key"])

    assert res.status_code == 201, res.text
    body = res.json()
    assert body["touchpoint_id"] and body["shared_at"]
    shares = client.get(
        "/api/whatsapp-templates/shares", headers=headers, params={"lead_id": lead["contact_key"]}
    ).json()
    assert shares["total"] == 1
    row = shares["shares"][0]
    assert row["kind"] == "whatsapp_shared"
    assert row["template_id"] == template["id"]
    assert row["shared_at"]
    # The honest flag: nothing acknowledged this message.
    assert row["confirmed"] is False
    # What was actually shared, not what the template says today.
    assert row["extra"]["message"] == body["message"]


def test_two_shares_are_two_touchpoints(client):
    """Unlike a disposition re-tap, sharing twice is two real actions."""
    headers = _headers(client)
    template = _template(client, headers)
    lead = _lead(client, headers, phone="9876500009")

    _share(client, headers, template["id"], lead["contact_key"])
    _share(client, headers, template["id"], lead["contact_key"])

    assert client.get(
        "/api/whatsapp-templates/shares", headers=headers, params={"lead_id": lead["contact_key"]}
    ).json()["total"] == 2


def test_a_preview_logs_nothing(client):
    """A timeline that counted previews would overstate the team's activity."""
    headers = _headers(client)
    template = _template(client, headers)
    lead = _lead(client, headers, phone="9876500010")

    client.get(
        f"/api/whatsapp-templates/{template['id']}/preview",
        headers=headers, params={"lead_id": lead["contact_key"]},
    )

    assert client.get(
        "/api/whatsapp-templates/shares", headers=headers, params={"lead_id": lead["contact_key"]}
    ).json()["total"] == 0


def test_an_archived_template_cannot_be_shared(client):
    headers = _headers(client)
    template = _template(client, headers)
    lead = _lead(client, headers, phone="9876500011")
    client.delete(f"/api/whatsapp-templates/{template['id']}", headers=headers)

    assert _share(client, headers, template["id"], lead["contact_key"]).status_code == 404


def test_a_lead_from_another_org_cannot_be_messaged(client):
    headers_a = _headers(client)
    template = _template(client, headers_a)
    headers_b = _headers(client, email="b2@example.com", org_name="OrgB2")
    their_lead = _lead(client, headers_b, phone="9876500012")

    assert _share(client, headers_a, template["id"], their_lead["contact_key"]).status_code == 404


def test_a_telecaller_shares_and_the_founder_sees_it_on_the_timeline(client):
    headers = _headers(client)
    template = _template(client, headers)
    _member, tc_headers = _invite_telecaller(client, headers)
    lead = _lead(client, tc_headers, name="Kiran", phone="9876500013")

    _share(client, tc_headers, template["id"], lead["contact_key"])

    shares = client.get(
        "/api/whatsapp-templates/shares", headers=headers, params={"lead_id": lead["contact_key"]}
    ).json()
    assert shares["total"] == 1
    assert shares["shares"][0]["user_id"]


def test_the_timeline_can_return_every_kind_of_touchpoint(client):
    """One reader for the whole timeline, so file shares and notes (later
    waves) do not each grow their own endpoint."""
    headers = _headers(client)
    template = _template(client, headers)
    lead = _lead(client, headers, phone="9876500014")
    _share(client, headers, template["id"], lead["contact_key"])

    everything = client.get(
        "/api/whatsapp-templates/shares",
        headers=headers,
        params={"lead_id": lead["contact_key"], "include_all_kinds": True},
    ).json()

    assert everything["total"] == 1


# ---------------------------------------------------------------------------
# The honesty guard-rail
# ---------------------------------------------------------------------------

def test_no_response_claims_a_message_was_sent(client):
    """Reads the REAL responses of every endpoint in this feature and fails on
    "sent" or "delivered".

    On a wa.me deep link we know one thing: WhatsApp was opened with the
    message prepared. A founder reading "12 sent today" would treat it as a
    delivery metric and staff against it. This test is what stops the next
    edit to a field name or a user-facing string from quietly turning an
    honest number into a false one.
    """
    headers = _headers(client)
    template = _template(
        client, headers, name="Follow up", body="Hi {{lead_name}}, sharing the details.",
        attachment_url="https://files.example.com/brochure.pdf",
    )
    lead = _lead(client, headers, name="Anjali", phone="9876500015")

    responses = {
        "list": client.get("/api/whatsapp-templates", headers=headers),
        "create": client.post(
            "/api/whatsapp-templates", headers=headers, json={"name": "Second", "body": "Hello"}
        ),
        "update": client.patch(
            f"/api/whatsapp-templates/{template['id']}", headers=headers, json={"name": "Follow up v2"}
        ),
        "reorder": client.post(
            "/api/whatsapp-templates/reorder", headers=headers,
            json={"template_ids": [template["id"]]},
        ),
        "preview": client.get(
            f"/api/whatsapp-templates/{template['id']}/preview",
            headers=headers, params={"lead_id": lead["contact_key"]},
        ),
        "share": _share(client, headers, template["id"], lead["contact_key"]),
        "shares": client.get(
            "/api/whatsapp-templates/shares", headers=headers,
            params={"lead_id": lead["contact_key"], "include_all_kinds": True},
        ),
        "archive": client.delete(f"/api/whatsapp-templates/{template['id']}", headers=headers),
    }

    for label, response in responses.items():
        assert response.status_code < 400, f"{label}: {response.text}"
        offending = BANNED.search(response.text)
        assert offending is None, (
            f"{label} response says {offending.group(0)!r}. This transport cannot know a "
            "message left the phone — say 'shared'."
        )


# ---------------------------------------------------------------------------
# Units worth pinning directly
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("9876543210", "919876543210"),       # bare national number
        ("+91 98765 43210", "919876543210"),  # already international
        ("098765 43210", "919876543210"),     # national trunk prefix
        ("0091-98765-43210", "919876543210"), # IDD dial-out
        ("+1 (415) 555-0123", "14155550123"), # a number that isn't Indian
        ("12345", ""),                        # too short to be a phone number
        ("", ""),
        (None, ""),
    ],
)
def test_wa_phone_normalisation(raw, expected):
    """Every one of these spellings reaches the app from a real contact list,
    and wa.me dials whatever it is handed."""
    from app.services.whatsapp_share import normalise_wa_phone

    assert normalise_wa_phone(raw) == expected


def test_an_unknown_touchpoint_kind_is_a_programming_error(db_session):
    """A typo'd kind would insert cleanly and then never match a timeline
    filter — a row that exists and is invisible is worse than a crash."""
    import pytest as _pytest

    from app.services.touchpoints import record_touchpoint

    with _pytest.raises(ValueError):
        record_touchpoint(
            db_session, org_id="org", lead_id="lead", kind="whatsapp_sent"
        )
