"""Coverage for app.utils.sarvam._run_with_rotation()'s key-classification
logic found in the 2026-09-03 recording-pipeline audit — a single revoked/
malformed key among several configured keys used to take down every request
that happened to land on it, instead of being skipped in favor of a working
key. A single misconfigured key (only one configured, and it's bad) must
still fail loudly rather than being silently swallowed.
"""

import app.utils.sarvam as sarvam


class _FakeApiError(Exception):
    def __init__(self, status_code, message="error"):
        super().__init__(message)
        self.status_code = status_code


def test_a_revoked_key_is_skipped_when_other_keys_are_configured(monkeypatch):
    monkeypatch.setattr(sarvam.settings, "sarvam_api_keys", "bad-key,good-key")
    monkeypatch.setattr(sarvam, "_key_idx", 0)
    monkeypatch.setattr(sarvam, "_client_for", lambda key: key)

    def call(client):
        if client == "bad-key":
            raise _FakeApiError(401, "invalid API key")
        return f"ok via {client}"

    result = sarvam._run_with_rotation(call)

    assert result == "ok via good-key"


def test_all_keys_invalid_raises_a_clear_error(monkeypatch):
    monkeypatch.setattr(sarvam.settings, "sarvam_api_keys", "bad-key-1,bad-key-2")
    monkeypatch.setattr(sarvam, "_key_idx", 0)
    monkeypatch.setattr(sarvam, "_client_for", lambda key: key)

    def call(client):
        raise _FakeApiError(401, "invalid API key")

    try:
        sarvam._run_with_rotation(call)
        assert False, "expected RuntimeError"
    except RuntimeError as e:
        assert "invalid" in str(e).lower()


def test_a_single_invalid_key_still_raises_immediately(monkeypatch):
    """No key to rotate to — this is a config error, and must surface clearly
    rather than being retried or silently absorbed."""
    monkeypatch.setattr(sarvam.settings, "sarvam_api_keys", "only-key")
    monkeypatch.setattr(sarvam, "_key_idx", 0)
    monkeypatch.setattr(sarvam, "_client_for", lambda key: key)

    def call(client):
        raise _FakeApiError(401, "invalid API key")

    try:
        sarvam._run_with_rotation(call)
        assert False, "expected the 401 to propagate"
    except _FakeApiError:
        pass
