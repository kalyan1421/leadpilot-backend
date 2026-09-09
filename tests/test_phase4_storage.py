"""Phase 4 storage: one ``Storage`` protocol, scheme dispatch, shims.

Covers: format detection from real magic bytes; protocol conformance for the
local backend and for Supabase over a fake client; ``resolve`` dispatch incl.
legacy bare paths; path-traversal guard; ``download_audio`` streaming +
signed-URL redirect; the removed S3 mode; and every legacy shim name.
"""

from __future__ import annotations

import io
import os
import tempfile

import pytest
from storage3.exceptions import StorageApiError

import app.storage as storage
from app.models import AudioCall
from app.services import calls as calls_service
from app.storage import (
    AudioNotFound,
    Storage,
    StorageBackendRemoved,
    StorageNotConfigured,
    UnsupportedScheme,
    resolve,
    resolved_path,
)
from app.storage.formats import content_type_for, detect_audio_format, detect_audio_format_from_file
from app.storage.local import LocalStorage
from app.storage.supabase import SupabaseStorage

# ---------------------------------------------------------------- fakes


class _FakeBucket:
    """Just enough of storage3's SyncBucketProxy for the adapter."""

    def __init__(self, objects: dict, *, sign_fails: bool = False):
        self.objects = objects
        self.sign_fails = sign_fails
        self.uploads: list = []

    def upload(self, path, file, file_options=None):
        self.objects[path] = bytes(file)
        self.uploads.append((path, file_options))
        return {"Key": path}

    def download(self, path, options=None, query_params=None):
        if path not in self.objects:
            raise StorageApiError("Object not found", "not_found", 404)
        return self.objects[path]

    def remove(self, paths):
        return [{"name": p} for p in paths if self.objects.pop(p, None) is not None]

    def list(self, path=None, options=None):
        prefix = f"{path}/" if path else ""
        return [
            {"name": key[len(prefix):]}
            for key in self.objects
            if key.startswith(prefix) and "/" not in key[len(prefix):]
        ]

    def create_signed_url(self, path, expires_in, options=None):
        if self.sign_fails:
            raise StorageApiError("signing disabled", "InternalError", 500)
        return {"signedURL": f"https://fake.supabase.co/sign/{path}?token=abc&expires={expires_in}",
                "signedUrl": f"https://fake.supabase.co/sign/{path}?token=abc&expires={expires_in}"}


class _FakeStorageApi:
    def __init__(self, bucket):
        self.bucket = bucket

    def from_(self, name):
        assert name == "test-bucket"
        return self.bucket


class _FakeClient:
    def __init__(self, bucket):
        self.storage = _FakeStorageApi(bucket)


def _fake_supabase(objects=None, **kw) -> tuple[SupabaseStorage, _FakeBucket]:
    bucket = _FakeBucket(objects if objects is not None else {}, **kw)
    return SupabaseStorage(client=_FakeClient(bucket), bucket="test-bucket"), bucket


@pytest.fixture
def local(tmp_path) -> LocalStorage:
    return LocalStorage(str(tmp_path))


@pytest.fixture
def use_local(monkeypatch, tmp_path):
    """Point the process-wide local backend (the one routes use) at tmp_path."""
    backend = storage.backend_for_scheme("local")
    monkeypatch.setattr(backend, "storage_path", str(tmp_path))
    return backend


@pytest.fixture
def use_fake_supabase(monkeypatch):
    """Install a Supabase backend over a fake client as the process-wide one."""
    backend, bucket = _fake_supabase()
    monkeypatch.setitem(storage._backends, "supabase", backend)
    return backend, bucket


# ---------------------------------------------------------------- formats

_FTYP = b"\x00\x00\x00\x18ftyp"


@pytest.mark.parametrize(
    "header, expected",
    [
        (b"ID3\x04\x00" + b"\x00" * 11, "mp3"),
        (b"\xff\xfb\x90\x00" + b"\x00" * 12, "mp3"),
        (b"\xff\xf3\x90\x00" + b"\x00" * 12, "mp3"),
        (b"\xff\xf2\x90\x00" + b"\x00" * 12, "mp3"),
        (b"RIFF\x24\x08\x00\x00WAVEfmt ", "wav"),
        (_FTYP + b"M4A \x00\x00\x00\x00", "m4a"),
        (_FTYP + b"isom\x00\x00\x02\x00", "m4a"),  # plain MP4 container
        (_FTYP + b"3gp4\x00\x00\x00\x00", "3gp"),
        (_FTYP + b"3g2a\x00\x00\x00\x00", "3gp"),
        (b"OggS\x00\x02" + b"\x00" * 10, "ogg"),
        (b"OggS\x00\x02" + b"\x00" * 6 + b"OpusHead"[:4], "ogg"),  # opus rides in ogg
        (b"fLaC\x00\x00\x00\x22" + b"\x00" * 8, "flac"),
        (b"#!AMR\n" + b"\x00" * 10, "amr"),
        (b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81" + b"\x00" * 8, "webm"),
        (b"\xff\xf1\x50\x80" + b"\x00" * 12, "aac"),
        (b"\xff\xf9\x50\x80" + b"\x00" * 12, "aac"),
        (b"\x00" * 16, "mp3"),  # unknown -> default
        (b"", "mp3"),
    ],
)
def test_detect_audio_format_table(header, expected):
    assert detect_audio_format(header) == expected


def test_ftyp_at_offset_zero_is_not_an_iso_bmff_file():
    # The old S3 sniffer checked startswith(b"ftyp") — the box type is at offset 4.
    assert detect_audio_format(b"ftypM4A " + b"\x00" * 8) == "mp3"


def test_detect_from_file_falls_back_to_extension_then_mp3(tmp_path):
    wav = tmp_path / "x.wav"
    wav.write_bytes(b"\x00" * 16)
    assert detect_audio_format_from_file(str(wav)) == "wav"
    mpeg = tmp_path / "x.mpeg"
    mpeg.write_bytes(b"\x00" * 16)
    assert detect_audio_format_from_file(str(mpeg)) == "mp3"
    odd = tmp_path / "x.bin"
    odd.write_bytes(b"\x00" * 16)
    assert detect_audio_format_from_file(str(odd)) == "mp3"
    real = tmp_path / "x.bin"
    real.write_bytes(b"#!AMR\n" + b"\x00" * 10)
    assert detect_audio_format_from_file(str(real)) == "amr"


def test_content_types():
    assert content_type_for("amr") == "audio/amr"
    assert content_type_for("3gp") == "audio/3gpp"
    assert content_type_for("mpeg") == "audio/mpeg"
    assert content_type_for("webm") == "audio/webm"
    assert content_type_for("unknown") == "audio/mpeg"


# ---------------------------------------------------------------- protocol conformance


def _conformance(backend: Storage, expected_url: str, tmp_root: str | None):
    assert isinstance(backend, Storage)
    url = backend.put("call_conf_0001", b"ID3hello", ext="mp3", content_type="audio/mpeg")
    assert url == expected_url
    assert backend.exists(url)
    assert backend.find("call_conf_0001") == url
    with backend.open(url) as fh:
        assert fh.read() == b"ID3hello"

    path = backend.resolve_to_path(url)
    assert os.path.isfile(path)
    with open(path, "rb") as fh:
        assert fh.read() == b"ID3hello"
    if tmp_root is not None:
        assert path.startswith(tmp_root)  # durable file, not a temp copy
    else:
        assert path.endswith(".mp3")
        os.unlink(path)  # remote: caller-owned temp copy

    # BinaryIO input is accepted too, and overwrites
    url2 = backend.put("call_conf_0001", io.BytesIO(b"ID3again"), ext="mp3", content_type="audio/mpeg")
    assert url2 == url
    with backend.open(url) as fh:
        assert fh.read() == b"ID3again"

    backend.delete(url)
    assert not backend.exists(url)
    assert backend.find("call_conf_0001") is None
    with pytest.raises(AudioNotFound):
        backend.open(url)
    with pytest.raises(AudioNotFound):
        backend.resolve_to_path(url)
    backend.delete(url)  # idempotent


def test_local_backend_conforms(local, tmp_path):
    _conformance(local, "local://call_conf_0001/audio.mp3", str(tmp_path))
    assert local.signed_url("local://call_conf_0001/audio.mp3") is None


def test_supabase_backend_conforms_over_fake_client():
    backend, bucket = _fake_supabase()
    _conformance(backend, "supabase://calls/call_conf_0001/audio.mp3", None)
    path, options = bucket.uploads[0]
    assert path == "calls/call_conf_0001/audio.mp3"
    assert options == {"content-type": "audio/mpeg", "upsert": "true"}


def test_supabase_signed_url_uses_create_signed_url():
    backend, _ = _fake_supabase({"calls/c1/audio.m4a": b"x"})
    signed = backend.signed_url("supabase://calls/c1/audio.m4a", expires_seconds=120)
    assert signed == "https://fake.supabase.co/sign/calls/c1/audio.m4a?token=abc&expires=120"


def test_supabase_signed_url_failure_returns_none(caplog):
    backend, _ = _fake_supabase({"calls/c1/audio.m4a": b"x"}, sign_fails=True)
    with caplog.at_level("WARNING"):
        assert backend.signed_url("supabase://calls/c1/audio.m4a") is None
    assert "Could not sign" in caplog.text


def test_supabase_unconfigured_raises_storage_not_configured(monkeypatch):
    monkeypatch.setattr(storage.settings, "supabase_url", "")
    monkeypatch.setattr(storage.settings, "supabase_service_role_key", "")
    backend = SupabaseStorage()
    with pytest.raises(StorageNotConfigured):
        backend.open("supabase://calls/c1/audio.mp3")
    assert backend.signed_url("supabase://calls/c1/audio.mp3") is None


def test_supabase_rejects_foreign_scheme():
    backend, _ = _fake_supabase()
    with pytest.raises(UnsupportedScheme):
        backend.open("local://c1/audio.mp3")


def test_resolved_path_cleans_up_remote_temp_copy_only(use_fake_supabase, use_local):
    backend, bucket = use_fake_supabase
    bucket.objects["calls/c9/audio.mp3"] = b"ID3remote"
    with resolved_path("supabase://calls/c9/audio.mp3") as path:
        assert open(path, "rb").read() == b"ID3remote"
    assert not os.path.exists(path)

    url = use_local.put("c9", b"ID3local", ext="mp3", content_type="audio/mpeg")
    with resolved_path(url) as path:
        assert os.path.isfile(path)
    assert os.path.isfile(path)


# ---------------------------------------------------------------- resolve / schemes


def test_resolve_dispatches_on_scheme(use_local, use_fake_supabase):
    assert resolve("local://c1/audio.mp3").storage is use_local
    assert resolve("supabase://calls/c1/audio.mp3").storage is use_fake_supabase[0]
    assert resolve("local://c1/audio.3gp").content_type == "audio/3gpp"
    assert resolve("supabase://calls/c1/audio.mpeg").ext == "mp3"


def test_resolve_legacy_bare_path_row(use_local, tmp_path):
    legacy = tmp_path / "old.wav"
    legacy.write_bytes(b"RIFF....WAVEbytes")
    item = resolve(str(legacy))
    assert item.storage is use_local
    assert item.ext == "wav"
    with item.open() as fh:
        assert fh.read() == b"RIFF....WAVEbytes"


@pytest.mark.parametrize("url", ["s3://bucket/calls/c1/audio.mp3", "https://bkt.s3.amazonaws.com/calls/c1/audio.mp3"])
def test_resolve_s3_urls_say_the_backend_was_removed(url):
    with pytest.raises(StorageBackendRemoved, match="git history"):
        resolve(url)


@pytest.mark.parametrize("url", ["https://example.com/a.mp3", "ftp://x/y.mp3", "relative/path.mp3", "gs://b/k"])
def test_resolve_rejects_unknown_schemes(url):
    with pytest.raises(UnsupportedScheme):
        resolve(url)


def test_s3_mode_errors_clearly_at_first_use(monkeypatch):
    monkeypatch.setattr(storage.settings, "storage_mode", "s3")
    with pytest.raises(StorageBackendRemoved, match="removed in the Phase 4 storage refactor"):
        storage.get_storage()
    from app.utils.s3 import get_storage_manager

    with pytest.raises(StorageBackendRemoved):
        get_storage_manager()
    import app.utils.s3 as s3_shim

    with pytest.raises(StorageBackendRemoved):
        s3_shim.S3Manager


def test_unknown_mode_is_rejected(monkeypatch):
    monkeypatch.setattr(storage.settings, "storage_mode", "gcs")
    with pytest.raises(UnsupportedScheme):
        storage.get_storage()


def test_validate_configuration_fails_fast_for_unconfigured_supabase(monkeypatch):
    monkeypatch.setattr(storage.settings, "storage_mode", "supabase")
    monkeypatch.setattr(storage.settings, "supabase_url", "")
    with pytest.raises(StorageNotConfigured):
        storage.validate_configuration()


# ---------------------------------------------------------------- traversal guard


def test_put_refuses_call_id_escaping_root(local):
    with pytest.raises(ValueError):
        local.put("../../evil", b"x", ext="mp3", content_type="audio/mpeg")
    with pytest.raises(ValueError):
        local.put("ok", b"x", ext="../x", content_type="audio/mpeg")


def test_open_refuses_url_escaping_root(local):
    with pytest.raises(ValueError):
        local.open("local://../../../etc/passwd")
    assert local.exists("local://../../../etc/passwd") is False
    assert local.find("../..") is None
    with pytest.raises((ValueError, AudioNotFound)):
        local.resolve_to_path("local://c1/../../x/audio.mp3")


# ---------------------------------------------------------------- download_audio endpoint


def _register_founder(client, email="founder@example.com", org_name="Acme"):
    res = client.post(
        "/api/auth/register",
        json={"org_name": org_name, "name": "Founder", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _seed(db_session, org_id, call_id, audio_url):
    db_session.add(AudioCall(call_id=call_id, org_id=org_id, transcript={"turns": []}, audio_file_url=audio_url))
    db_session.commit()


def test_download_audio_streams_local_rows(client, db_session, use_local):
    founder = _register_founder(client)
    token, org_id = founder["access_token"], founder["user"]["org_id"]
    url = use_local.put("call_p4_0001", b"ID3streamed", ext="mp3", content_type="audio/mpeg")
    _seed(db_session, org_id, "call_p4_0001", url)

    res = client.get("/api/calls/call_p4_0001/audio", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 200, res.text
    assert res.content == b"ID3streamed"
    assert res.headers["content-type"] == "audio/mpeg"
    assert res.headers["content-length"] == str(len(b"ID3streamed"))
    assert res.headers["content-disposition"] == "attachment; filename=call_p4_0001.mp3"

    # local cannot sign, so ?redirect=1 still streams
    res = client.get("/api/calls/call_p4_0001/audio?redirect=1", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 200
    assert res.content == b"ID3streamed"


def test_download_audio_streams_supabase_rows_by_default(client, db_session, use_fake_supabase):
    backend, bucket = use_fake_supabase
    founder = _register_founder(client)
    token, org_id = founder["access_token"], founder["user"]["org_id"]
    bucket.objects["calls/call_p4_0002/audio.m4a"] = b"\x00\x00\x00\x18ftypM4A bytes"
    _seed(db_session, org_id, "call_p4_0002", "supabase://calls/call_p4_0002/audio.m4a")

    res = client.get("/api/calls/call_p4_0002/audio", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 200, res.text
    assert res.content == b"\x00\x00\x00\x18ftypM4A bytes"
    assert res.headers["content-type"] == "audio/mp4"


def test_download_audio_redirects_to_signed_url_when_asked(client, db_session, use_fake_supabase):
    backend, bucket = use_fake_supabase
    founder = _register_founder(client)
    token, org_id = founder["access_token"], founder["user"]["org_id"]
    bucket.objects["calls/call_p4_0003/audio.mp3"] = b"ID3x"
    _seed(db_session, org_id, "call_p4_0003", "supabase://calls/call_p4_0003/audio.mp3")

    res = client.get(
        "/api/calls/call_p4_0003/audio?redirect=1",
        headers={"Authorization": f"Bearer {token}"},
        follow_redirects=False,
    )
    assert res.status_code == 302, res.text
    assert res.headers["location"].startswith("https://fake.supabase.co/sign/calls/call_p4_0003/audio.mp3")


def test_download_audio_streams_when_signing_fails(client, db_session, monkeypatch):
    backend, bucket = _fake_supabase({"calls/call_p4_0004/audio.mp3": b"ID3fallback"}, sign_fails=True)
    monkeypatch.setitem(storage._backends, "supabase", backend)
    founder = _register_founder(client)
    token, org_id = founder["access_token"], founder["user"]["org_id"]
    _seed(db_session, org_id, "call_p4_0004", "supabase://calls/call_p4_0004/audio.mp3")

    res = client.get(
        "/api/calls/call_p4_0004/audio?redirect=1",
        headers={"Authorization": f"Bearer {token}"},
        follow_redirects=False,
    )
    assert res.status_code == 200
    assert res.content == b"ID3fallback"


def test_download_audio_supabase_missing_object_404s(client, db_session, use_fake_supabase):
    founder = _register_founder(client)
    token, org_id = founder["access_token"], founder["user"]["org_id"]
    _seed(db_session, org_id, "call_p4_0005", "supabase://calls/call_p4_0005/audio.mp3")

    res = client.get("/api/calls/call_p4_0005/audio", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 404
    assert res.json()["detail"] == "Audio file not found for call call_p4_0005"


def test_download_audio_s3_row_reports_removed_backend(client, db_session, use_local):
    founder = _register_founder(client)
    token, org_id = founder["access_token"], founder["user"]["org_id"]
    _seed(db_session, org_id, "call_p4_0006", "https://old-bucket.s3.amazonaws.com/calls/call_p4_0006/audio.mp3")

    res = client.get("/api/calls/call_p4_0006/audio", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 500
    assert "removed" in res.json()["detail"]


def test_download_audio_ingests_external_http_rows_once(client, db_session, use_local, monkeypatch):
    founder = _register_founder(client)
    token, org_id = founder["access_token"], founder["user"]["org_id"]
    _seed(db_session, org_id, "call_p4_0007", "https://recordings.example.com/abc.amr")

    class _Resp:
        content = b"#!AMR\n" + b"\x00" * 10

        def raise_for_status(self):
            return None

    import requests

    monkeypatch.setattr(requests, "get", lambda url, timeout: _Resp())
    res = client.get("/api/calls/call_p4_0007/audio", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == "audio/amr"
    db_session.expire_all()
    row = db_session.query(AudioCall).filter(AudioCall.call_id == "call_p4_0007").one()
    assert row.audio_file_url == "local://call_p4_0007/audio.amr"


def test_call_header_carries_signed_audio_url(client, db_session, use_fake_supabase, use_local):
    founder = _register_founder(client)
    token, org_id = founder["access_token"], founder["user"]["org_id"]
    _seed(db_session, org_id, "call_hdr_0001", "supabase://calls/call_hdr_0001/audio.mp3")
    _seed(db_session, org_id, "call_hdr_0002", "local://call_hdr_0002/audio.mp3")

    hdr = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/calls/call_hdr_0001/header", headers=hdr).json()["audio_url"].startswith(
        "https://fake.supabase.co/sign/"
    )
    assert client.get("/api/calls/call_hdr_0002/header", headers=hdr).json()["audio_url"] is None


def test_signed_audio_url_helper_never_raises(use_fake_supabase):
    class _Row:
        def __init__(self, url):
            self.audio_file_url = url

    assert calls_service.signed_audio_url(_Row(None)) is None
    assert calls_service.signed_audio_url(_Row("https://x.s3.amazonaws.com/k")) is None
    assert calls_service.signed_audio_url(_Row("weird://k")) is None
    assert calls_service.signed_audio_url(_Row("supabase://calls/c/audio.mp3")).startswith("https://fake.supabase.co/")


# ---------------------------------------------------------------- shims


def test_every_legacy_shim_name_is_importable():
    from app.utils.local_storage import LocalStorageManager, local_storage_manager  # noqa: F401
    from app.utils.supabase_storage import SupabaseStorageManager  # noqa: F401
    import app.utils.supabase_storage as supa_shim
    from app.utils.s3 import get_storage_manager, s3_manager  # noqa: F401

    assert isinstance(local_storage_manager, LocalStorageManager)
    assert get_storage_manager() is local_storage_manager  # STORAGE_MODE=local in tests
    assert s3_manager is local_storage_manager
    assert supa_shim.supabase_storage_manager is None
    assert calls_service.get_storage is storage.get_storage


def test_legacy_manager_surface_over_local(tmp_path):
    from app.utils.local_storage import local_storage_manager

    local_storage_manager.storage_path = str(tmp_path)  # what existing tests do to redirect storage
    assert storage.backend_for_scheme("local").storage_path == str(tmp_path)

    src = tmp_path / "in.bin"
    src.write_bytes(b"#!AMR\n" + b"\x00" * 10)
    url = local_storage_manager.save_audio_file(str(src), "call_legacy_0001")
    assert url == "local://call_legacy_0001/audio.amr"
    assert local_storage_manager.get_audio_file_path("call_legacy_0001") == str(
        tmp_path / "calls" / "call_legacy_0001" / "audio.amr"
    )
    key = local_storage_manager.extract_s3_key_from_url(url)
    assert key == "calls/call_legacy_0001/audio.amr"
    assert local_storage_manager.file_exists(key)
    assert local_storage_manager.download_audio_file(key).read().startswith(b"#!AMR")
    assert local_storage_manager.download_audio_file(url).read().startswith(b"#!AMR")
    assert local_storage_manager._get_content_type("amr") == "audio/amr"
    assert local_storage_manager._detect_audio_format_from_headers(str(src)) == "amr"
    assert local_storage_manager.bucket_name == "local"
    assert local_storage_manager.save_audio_file(str(tmp_path / "missing"), "x") is None
    assert local_storage_manager.get_audio_file_path("nope") is None
    assert local_storage_manager.download_and_upload_audio(url, "call_legacy_0001") == url


def test_legacy_manager_surface_over_supabase():
    from app.utils.supabase_storage import SupabaseStorageManager

    backend, bucket = _fake_supabase({"calls/c7/audio.mp3": b"ID3seven"})
    manager = SupabaseStorageManager(backend)
    assert manager.extract_s3_key_from_url("supabase://calls/c7/audio.mp3") == "calls/c7/audio.mp3"
    assert manager.file_exists("calls/c7/audio.mp3")
    assert manager.download_audio_file("calls/c7/audio.mp3").read() == b"ID3seven"
    path = manager.get_audio_file_path("c7")
    assert path and path.endswith(".mp3")
    os.unlink(path)
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp.write(b"RIFF\x00\x00\x00\x00WAVEfmt ")
    assert manager.save_audio_file(tmp.name, "c8") == "supabase://calls/c8/audio.wav"
    os.unlink(tmp.name)
    assert manager.bucket_name == "test-bucket"
