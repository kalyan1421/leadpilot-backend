"""GET /api/calls/{call_id}/audio must answer byte-range requests.

The telecaller app streams recordings with just_audio/ExoPlayer. A response
without `Accept-Ranges` is treated as unseekable — the player's slider goes
dead on every recording — and a seek issues `Range: bytes=N-`, which a server
that ignores ranges answers by re-sending the whole file from zero.
"""

import pytest

from app.models import AudioCall
from app.services.calls import parse_range
from app.storage import backend_for_scheme
from fastapi import HTTPException

AUDIO = b"ID3" + bytes(range(256)) * 4  # 1027 bytes, deterministic


@pytest.fixture
def seeded(client, db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(backend_for_scheme("local"), "storage_path", str(tmp_path))
    res = client.post(
        "/api/auth/register",
        json={"org_name": "Acme", "name": "Founder", "email": "range@example.com",
              "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    token, org_id = res.json()["access_token"], res.json()["user"]["org_id"]

    call_id = "call_range_0001"
    url = backend_for_scheme("local").put(call_id, AUDIO, ext="mp3", content_type="audio/mpeg")
    db_session.add(AudioCall(call_id=call_id, org_id=org_id, transcript={"turns": []}, audio_file_url=url))
    db_session.commit()
    return call_id, {"Authorization": f"Bearer {token}"}


def test_full_response_advertises_range_support(seeded, client):
    call_id, auth = seeded
    res = client.get(f"/api/calls/{call_id}/audio", headers=auth)
    assert res.status_code == 200
    assert res.headers["accept-ranges"] == "bytes"
    assert res.headers["content-length"] == str(len(AUDIO))
    assert res.content == AUDIO


def test_range_returns_206_with_only_the_requested_bytes(seeded, client):
    call_id, auth = seeded
    res = client.get(f"/api/calls/{call_id}/audio", headers={**auth, "Range": "bytes=10-19"})
    assert res.status_code == 206
    assert res.content == AUDIO[10:20]
    assert res.headers["content-range"] == f"bytes 10-19/{len(AUDIO)}"
    assert res.headers["content-length"] == "10"


def test_open_ended_range_runs_to_the_end_of_the_file(seeded, client):
    call_id, auth = seeded
    res = client.get(f"/api/calls/{call_id}/audio", headers={**auth, "Range": "bytes=1000-"})
    assert res.status_code == 206
    assert res.content == AUDIO[1000:]
    assert res.headers["content-range"] == f"bytes 1000-{len(AUDIO) - 1}/{len(AUDIO)}"


def test_single_byte_probe_is_cheap_and_exact(seeded, client):
    """What the app's player uses to learn the real HTTP status before giving
    the telecaller an error message."""
    call_id, auth = seeded
    res = client.get(f"/api/calls/{call_id}/audio", headers={**auth, "Range": "bytes=0-0"})
    assert res.status_code == 206
    assert res.content == AUDIO[:1]


def test_range_past_the_end_is_416_not_a_truncated_200(seeded, client):
    call_id, auth = seeded
    res = client.get(f"/api/calls/{call_id}/audio", headers={**auth, "Range": f"bytes={len(AUDIO)}-"})
    assert res.status_code == 416
    assert res.headers["content-range"] == f"bytes */{len(AUDIO)}"


def test_unsupported_range_forms_fall_back_to_the_whole_file(seeded, client):
    call_id, auth = seeded
    for value in ("items=0-10", "bytes=0-10,20-30", "bytes=abc", "bytes=-"):
        res = client.get(f"/api/calls/{call_id}/audio", headers={**auth, "Range": value})
        assert res.status_code == 200, value
        assert res.content == AUDIO, value


@pytest.mark.parametrize(
    "header,size,expected",
    [
        (None, 100, None),
        ("bytes=0-", None, None),          # unknown size: nothing to resolve against
        ("bytes=0-9", 100, (0, 9)),
        ("bytes=90-", 100, (90, 99)),
        ("bytes=0-500", 100, (0, 99)),     # clamped to the end of the object
        ("bytes=-10", 100, (90, 99)),      # suffix form
        ("bytes=-500", 100, (0, 99)),      # suffix longer than the object
        ("BYTES = 5 - 9", 100, (5, 9)),    # case and whitespace tolerant
    ],
)
def test_parse_range_cases(header, size, expected):
    assert parse_range(header, size) == expected


def test_parse_range_rejects_a_start_past_the_end():
    with pytest.raises(HTTPException) as exc:
        parse_range("bytes=100-", 100)
    assert exc.value.status_code == 416
