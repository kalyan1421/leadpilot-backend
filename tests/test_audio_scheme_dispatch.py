"""Regression cover for GET /api/calls/{call_id}/audio's storage-scheme
dispatch fix (commit 0c2381d, 2026-08-21): the endpoint must dispatch on the
STORED URL's own scheme (local:// / supabase:// / s3), not on the server's
configured `settings.storage_mode` — so a server can still serve a
foreign-scheme row, and an orphaned local:// row (file only ever existed on
some OTHER machine) gets a clear, specific 404 instead of a generic one.

Before this fix, a server whose settings.storage_mode != "local" never even
attempted the local:// branch for a local:// row, so scenario (a) below would
have 404'd purely on server config regardless of whether the file was
actually reachable.
"""

import app.api.calls as calls_api
from app.models import AudioCall
from app.utils.local_storage import local_storage_manager


def _register_founder(client, email="founder@example.com", org_name="Acme"):
    res = client.post(
        "/api/auth/register",
        json={"org_name": org_name, "name": "Founder", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _redirect_local_storage(monkeypatch, tmp_path):
    monkeypatch.setattr(local_storage_manager, "storage_path", str(tmp_path))


def _seed_call_with_real_local_file(db_session, org_id, call_id, audio_bytes=b"ID3fake mp3 bytes"):
    """Writes a real file into (the redirected) local storage via the same
    manager the app uses, then a matching AudioCall row — mirroring what the
    upload endpoint does, without going through it."""
    import tempfile
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".mp3")
    tmp.write(audio_bytes)
    tmp.close()
    audio_url = local_storage_manager.save_audio_file(tmp.name, call_id)
    assert audio_url and audio_url.startswith("local://")

    db_session.add(AudioCall(
        call_id=call_id, org_id=org_id, transcript={"turns": []}, audio_file_url=audio_url,
    ))
    db_session.commit()
    return audio_url


def test_serves_a_local_row_even_when_server_is_configured_for_supabase_mode(
    client, db_session, monkeypatch, tmp_path,
):
    """The exact scenario the fix targets: the row is local://, but this
    server instance is (or claims to be) running in supabase mode. It must
    still successfully serve the file rather than 404ing on server config."""
    _redirect_local_storage(monkeypatch, tmp_path)
    founder = _register_founder(client)
    token, org_id = founder["access_token"], founder["user"]["org_id"]

    call_id = "call_localrow_0001"
    _seed_call_with_real_local_file(db_session, org_id, call_id, b"ID3realaudiobytes")

    # Simulate "this server is configured for supabase mode": the module-level
    # s3_manager singleton is whatever storage_mode picked at import time
    # (local, per .env) — swap it for a stand-in that would blow up if the
    # endpoint mistakenly dispatched off IT instead of the row's own URL
    # scheme, proving the dispatch really is scheme-based, not config-based.
    class _ExplodingIfUsed:
        def __getattr__(self, name):
            raise AssertionError(
                "endpoint must not consult the server's configured storage "
                "manager for a local:// row — dispatch is by URL scheme"
            )

    monkeypatch.setattr(calls_api, "s3_manager", _ExplodingIfUsed())
    monkeypatch.setattr(calls_api.settings, "storage_mode", "supabase")

    res = client.get(f"/api/calls/{call_id}/audio", headers={"Authorization": f"Bearer {token}"})

    assert res.status_code == 200, res.text
    assert res.content == b"ID3realaudiobytes"
    assert res.headers["content-type"] == "audio/mpeg"


def test_orphaned_local_row_404s_with_the_specific_unreachable_message(
    client, db_session, monkeypatch, tmp_path,
):
    """A local:// row whose file genuinely doesn't exist anywhere reachable
    from this server (e.g. it only ever existed on the machine that recorded
    it) must 404 with the specific explanatory message, not a generic
    "not found" — the message is what tells a founder debugging this that the
    file lives on someone else's machine rather than being lost/corrupted."""
    _redirect_local_storage(monkeypatch, tmp_path)
    founder = _register_founder(client)
    token, org_id = founder["access_token"], founder["user"]["org_id"]

    call_id = "call_orphaned_0002"
    # Never actually saved via local_storage_manager — the file does not exist
    # anywhere under the (redirected, empty) storage_path.
    db_session.add(AudioCall(
        call_id=call_id, org_id=org_id, transcript={"turns": []},
        audio_file_url=f"local://{call_id}/audio.mp3",
    ))
    db_session.commit()

    res = client.get(f"/api/calls/{call_id}/audio", headers={"Authorization": f"Bearer {token}"})

    assert res.status_code == 404, res.text
    detail = res.json()["detail"]
    assert "stored on a machine that ran the backend locally" in detail
    assert "isn't reachable from this server" in detail


def test_matching_scheme_happy_path_still_works(client, db_session, monkeypatch, tmp_path):
    """Guard against regressing the ordinary case: server in local mode,
    serving its own local:// row."""
    _redirect_local_storage(monkeypatch, tmp_path)
    founder = _register_founder(client)
    token, org_id = founder["access_token"], founder["user"]["org_id"]

    call_id = "call_happypath_0003"
    _seed_call_with_real_local_file(db_session, org_id, call_id, b"ID3happypathbytes")

    res = client.get(f"/api/calls/{call_id}/audio", headers={"Authorization": f"Bearer {token}"})

    assert res.status_code == 200, res.text
    assert res.content == b"ID3happypathbytes"


def test_audio_endpoint_is_org_scoped(client, db_session, monkeypatch, tmp_path):
    """A call belonging to a DIFFERENT org must 404, not leak audio — guards
    the org_id filter this endpoint already applies (see its docstring)."""
    _redirect_local_storage(monkeypatch, tmp_path)
    founder_a = _register_founder(client, email="a@example.com", org_name="Org A")
    founder_b = _register_founder(client, email="b@example.com", org_name="Org B")

    call_id = "call_crossorg_0004"
    _seed_call_with_real_local_file(db_session, founder_a["user"]["org_id"], call_id)

    res = client.get(
        f"/api/calls/{call_id}/audio",
        headers={"Authorization": f"Bearer {founder_b['access_token']}"},
    )
    assert res.status_code == 404
