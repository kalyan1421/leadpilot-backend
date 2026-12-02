"""Encrypt integration tokens at rest (Fernet, key from INTEGRATION_SECRET_KEY).

Fails closed: with no key configured, `encrypt` raises instead of storing a
token in the clear, and the API turns that into a readable 503.
"""

from __future__ import annotations

from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from app.config import settings


class SecretBoxUnavailable(RuntimeError):
    """INTEGRATION_SECRET_KEY is missing or invalid."""


def _fernet(key: Optional[str] = None) -> Fernet:
    raw = key if key is not None else settings.integration_secret_key
    if not raw:
        raise SecretBoxUnavailable("INTEGRATION_SECRET_KEY is not set on the server")
    try:
        return Fernet(raw.encode() if isinstance(raw, str) else raw)
    except (ValueError, TypeError) as exc:
        raise SecretBoxUnavailable("INTEGRATION_SECRET_KEY is not a valid Fernet key") from exc


def encrypt(plaintext: str, *, key: Optional[str] = None) -> str:
    return _fernet(key).encrypt(plaintext.encode()).decode()


def decrypt(token: str, *, key: Optional[str] = None) -> str:
    try:
        return _fernet(key).decrypt(token.encode()).decode()
    except InvalidToken as exc:
        raise SecretBoxUnavailable("Stored token can't be decrypted with the current key") from exc
