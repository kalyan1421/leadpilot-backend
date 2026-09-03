"""Phone is the identity of a lead, and one phone number is one lead.

Two layers of history here. create_lead originally keyed new leads by
slugify_contact(name) alone, never checking phone: two display names for the
same real person ("Rakesh S." vs "Rakesh Sharma", a typo, a later name edit)
slugify differently, so re-entering a lead for a number that already had one
spawned a second orphaned row and split the contact's history. That was fixed
by keying on the normalised phone, which merged the duplicate silently.

Silent merge then turned out to be its own bug: the second telecaller got a
201 and believed their enquiry had been saved, when in fact their reason and
source had been discarded into an existing row owned by someone else. So the
duplicate is now REJECTED with 409, naming the owner, and phone is mandatory —
a lead with no number can neither be deduplicated nor called."""


def _register_founder(client, email="founder@example.com"):
    res = client.post(
        "/api/auth/register",
        json={"org_name": "Acme", "name": "Founder", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    return res.json()


def test_same_phone_different_name_is_rejected_as_a_duplicate(client):
    founder = _register_founder(client)
    headers = {"Authorization": f"Bearer {founder['access_token']}"}

    first = client.post(
        "/api/leads",
        json={"name": "Rakesh Sharma", "phone": "9876543210", "reason": "inbound", "source": "meta"},
        headers=headers,
    )
    assert first.status_code == 201, first.text
    assert first.json()["created"] is True

    second = client.post(
        "/api/leads",
        # A typo'd/edited name for the SAME phone number.
        json={"name": "Rakesh S.", "phone": "9876543210", "reason": "walk-in", "source": "referral"},
        headers=headers,
    )
    assert second.status_code == 409, second.text
    # The error has to name the existing lead, or the telecaller is told "this
    # already exists" with no way to find out where it went.
    assert "Rakesh Sharma" in second.json()["detail"]
    assert second.headers["X-Lead-Contact-Key"] == first.json()["contact_key"]

    board = client.get("/api/leads/board", headers=headers)
    assert len(board.json()["leads"]) == 1, "only one lead should exist for this phone number"


def test_duplicate_is_matched_across_phone_formats(client):
    """+91 98765 43210, 098765 43210 and 9876543210 are one person, so all
    three must collide — a duplicate rule that a leading zero defeats is not
    a duplicate rule."""
    founder = _register_founder(client)
    headers = {"Authorization": f"Bearer {founder['access_token']}"}

    client.post(
        "/api/leads",
        json={"name": "Rakesh Sharma", "phone": "9876543210"},
        headers=headers,
    )
    for variant in ("+91 98765 43210", "098765 43210", "0091-9876543210"):
        res = client.post("/api/leads", json={"name": "Rakesh", "phone": variant}, headers=headers)
        assert res.status_code == 409, f"{variant} should have been seen as a duplicate: {res.text}"

    assert len(client.get("/api/leads/board", headers=headers).json()["leads"]) == 1


def test_different_phone_same_name_still_creates_a_second_lead(client):
    """Sanity check the fix isn't over-broad — two genuinely different
    people who happen to share a name must not be merged."""
    founder = _register_founder(client)
    headers = {"Authorization": f"Bearer {founder['access_token']}"}

    client.post(
        "/api/leads",
        json={"name": "Amit Kumar", "phone": "9111111111", "reason": "inbound", "source": "meta"},
        headers=headers,
    )
    second = client.post(
        "/api/leads",
        json={"name": "Amit Kumar", "phone": "9222222222", "reason": "inbound", "source": "meta"},
        headers=headers,
    )
    assert second.status_code == 201, second.text
    assert second.json()["created"] is True

    board = client.get("/api/leads/board", headers=headers)
    assert len(board.json()["leads"]) == 2


def test_phone_is_required(client):
    """A lead with no number can't be deduplicated, can't be dialled, and can't
    have a later recording attached to it, so it is refused at the door rather
    than saved as an un-deduplicable name slug."""
    founder = _register_founder(client)
    headers = {"Authorization": f"Bearer {founder['access_token']}"}

    res = client.post(
        "/api/leads", json={"name": "Priya Verma", "reason": "inbound", "source": "meta"}, headers=headers
    )
    assert res.status_code == 400, res.text
    assert "phone" in res.json()["detail"].lower()

    assert client.get("/api/leads/board", headers=headers).json()["leads"] == []


def test_short_phone_is_rejected(client):
    founder = _register_founder(client)
    headers = {"Authorization": f"Bearer {founder['access_token']}"}

    res = client.post("/api/leads", json={"name": "Priya Verma", "phone": "98765"}, headers=headers)
    assert res.status_code == 400, res.text
