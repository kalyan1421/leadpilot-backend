"""R13 — tracked brochure sharing (PRD_P1 §R13)."""

from datetime import datetime, timedelta, timezone

import pytest

from app.models import FileShare, Lead, LeadTouchpoint
from app.services import file_shares as fs

CHROME = "Mozilla/5.0 (Linux; Android 14) Chrome/130 Mobile Safari/537.36"


@pytest.fixture
def pushes(monkeypatch):
    sent = []
    import app.utils.push_notifications as push

    monkeypatch.setattr(push, "send_push_to_user", lambda db, uid, **kw: sent.append((uid, kw["title"])) or True)
    return sent


def _founder(client):
    f = client.post("/api/auth/register", json={
        "org_name": "Glow", "name": "Founder", "email": "f@example.com", "password": "FounderPass123!"}).json()
    return {"Authorization": f"Bearer {f['access_token']}"}


def _setup(client, db_session):
    h = _founder(client)
    created = client.post("/api/leads", headers=h, json={"name": "Meena Rao", "phone": "9876500001"}).json()
    lead = db_session.query(Lead).filter(Lead.contact_key == created["contact_key"]).first()
    f = client.post("/api/files", headers=h, json={
        "label": "Hair PRP brochure", "kind": "brochure", "url": "https://example.com/prp.pdf"}).json()
    return h, lead, f


def _share(client, h, lead, f):
    res = client.post(f"/api/leads/{lead.id}/file-shares", headers=h, json={"file_id": f["id"]})
    assert res.status_code == 201, res.text
    return res.json()


def test_each_share_gets_a_unique_link_and_a_whatsapp_url(client, db_session):
    h, lead, f = _setup(client, db_session)

    a, b = _share(client, h, lead, f), _share(client, h, lead, f)

    assert a["link"] != b["link"]
    assert a["whatsapp_url"].startswith("https://wa.me/919876500001?text=")
    assert "/f/" in a["link"] and a["link"] in a["message"]
    kinds = [t.kind for t in db_session.query(LeadTouchpoint).filter(LeadTouchpoint.lead_id == lead.id)]
    assert kinds.count("file_shared") == 2


def test_first_open_pushes_once_later_opens_only_count(client, db_session, pushes):
    h, lead, f = _setup(client, db_session)
    token = _share(client, h, lead, f)["link"].rsplit("/", 1)[1]

    first = client.get(f"/f/{token}", headers={"user-agent": CHROME}, follow_redirects=False)
    second = client.get(f"/f/{token}", headers={"user-agent": CHROME}, follow_redirects=False)

    assert first.status_code == 302 and first.headers["location"] == "https://example.com/prp.pdf"
    assert second.status_code == 302
    share = db_session.query(FileShare).filter(FileShare.token == token).one()
    db_session.refresh(share)
    assert share.open_count == 2 and share.first_opened_at is not None
    assert len(pushes) == 1 and "opened Hair PRP brochure" in pushes[0][1]
    opened = db_session.query(LeadTouchpoint).filter(
        LeadTouchpoint.lead_id == lead.id, LeadTouchpoint.kind == "file_opened").count()
    assert opened == 1


def test_link_preview_crawlers_are_not_opens(client, db_session, pushes):
    h, lead, f = _setup(client, db_session)
    token = _share(client, h, lead, f)["link"].rsplit("/", 1)[1]

    client.get(f"/f/{token}", headers={"user-agent": "WhatsApp/2.24.1 A"}, follow_redirects=False)

    share = db_session.query(FileShare).filter(FileShare.token == token).one()
    assert share.open_count == 0 and pushes == []


def test_revoked_expired_unknown_and_archived_fail_closed(client, db_session):
    h, lead, f = _setup(client, db_session)
    token = _share(client, h, lead, f)["link"].rsplit("/", 1)[1]

    assert client.get("/f/not-a-real-token", follow_redirects=False).status_code == 410

    share = db_session.query(FileShare).filter(FileShare.token == token).one()
    share.shared_at = datetime.now(timezone.utc) - fs.SHARE_TTL - timedelta(days=1)
    db_session.commit()
    expired = client.get(f"/f/{token}", follow_redirects=False)
    assert expired.status_code == 410 and "example.com" not in expired.text

    token2 = _share(client, h, lead, f)["link"].rsplit("/", 1)[1]
    client.patch(f"/api/files/{f['id']}", headers=h, json={"archived": True})
    assert client.get(f"/f/{token2}", follow_redirects=False).status_code == 410


def test_telecaller_sees_only_active_files_and_never_raw_counts(client, db_session):
    h, lead, f = _setup(client, db_session)
    client.post("/api/files", headers=h, json={"label": "Old price list", "url": "https://example.com/old.pdf"})
    old = [x for x in client.get("/api/files", headers=h).json()["files"] if x["label"] == "Old price list"][0]
    client.patch(f"/api/files/{old['id']}", headers=h, json={"archived": True})

    invite = client.post("/api/team/invite", headers=h, json={
        "email": "tc@example.com", "name": "TC", "role": "telecaller"}).json()
    tok = client.post("/api/auth/login", json={"email": "tc@example.com", "password": invite["temp_password"]}).json()
    th = {"Authorization": f"Bearer {tok['access_token']}"}

    labels = [x["label"] for x in client.get("/api/files?include_archived=true", headers=th).json()["files"]]
    assert labels == ["Hair PRP brochure"]


def test_founder_library_shows_share_and_open_counts(client, db_session):
    h, lead, f = _setup(client, db_session)
    token = _share(client, h, lead, f)["link"].rsplit("/", 1)[1]
    client.get(f"/f/{token}", headers={"user-agent": CHROME}, follow_redirects=False)

    row = client.get("/api/files", headers=h).json()["files"][0]

    assert row["shares"] == 1 and row["opened"] == 1
    shares = client.get(f"/api/leads/{lead.id}/file-shares", headers=h).json()["shares"]
    assert shares[0]["opened"] and shares[0]["shared_by"] == "Founder"


def test_only_https_links_are_accepted(client):
    h = _founder(client)
    res = client.post("/api/files", headers=h, json={"label": "x", "url": "javascript:alert(1)"})
    assert res.status_code == 422
