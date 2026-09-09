"""Password hashing and token issuing/verification for the platform auth module.

FastAPI is the sole identity provider for LeadPilot — the Next.js portals and Flutter
mobile app all authenticate against these endpoints, no separate NestJS auth service.

Two token kinds (see docs/AUTH.md):

  * access token  — HS256 JWT, claims `sub`, `org_id`, `role`, `jti`, `typ="access"`.
                    Short-lived once clients adopt refresh; verified statelessly
                    plus one denylist lookup by `jti`.
  * refresh token — opaque 256-bit random string, never a JWT. Only its SHA-256
                    is stored (app/models_auth.py), so a database read cannot
                    be replayed as a login.
"""

import hashlib
import os
import secrets
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

import bcrypt
import jwt

from app.config import settings

# passlib (the more common choice here) is unmaintained and breaks against bcrypt>=4.1
# (raises ValueError during its own self-test). Using the `bcrypt` package directly
# sidesteps that entirely and is one less abstraction layer.

# Both lifetimes are read from the environment at CALL time, not import time,
# so a deploy can tune them without a code change and tests can override them
# per case. They are not on app.config.Settings because that file is owned by
# a parallel workstream; move them there when the routers are next touched.
#
# AUTH_ACCESS_TOKEN_MINUTES is unset by default so the access lifetime stays
# at settings.jwt_expire_minutes (7 days today). The Flutter app has no
# refresh flow yet: shortening the access token before it does would log every
# telecaller out mid-shift. Set it (60 is the target) once the app refreshes.
ACCESS_TOKEN_MINUTES_ENV = "AUTH_ACCESS_TOKEN_MINUTES"
REFRESH_TOKEN_DAYS_ENV = "JWT_REFRESH_EXPIRE_DAYS"
DEFAULT_REFRESH_TOKEN_DAYS = 30

ACCESS_TOKEN_TYP = "access"


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))


def _positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError(f"{name} must be an integer number, got {raw!r}")
    if value <= 0:
        raise RuntimeError(f"{name} must be positive, got {value}")
    return value


def access_token_minutes() -> int:
    return _positive_int_env(ACCESS_TOKEN_MINUTES_ENV, settings.jwt_expire_minutes)


def refresh_token_days() -> int:
    return _positive_int_env(REFRESH_TOKEN_DAYS_ENV, DEFAULT_REFRESH_TOKEN_DAYS)


def new_jti() -> str:
    return uuid.uuid4().hex


def create_access_token(claims: Dict[str, Any], expires_minutes: Optional[int] = None) -> str:
    """Sign a JWT carrying `sub` (user id), `org_id`, `role`, plus `jti` and `typ`.

    `jti` is what makes an individual token revocable (docs/AUTH.md); a caller
    that needs to know it passes it in, otherwise one is minted here. `typ`
    pins the token kind so nothing else we might sign with the same secret in
    future (e.g. a password-reset link) can be presented as a bearer token.
    """
    expire = datetime.now(timezone.utc) + timedelta(minutes=expires_minutes or access_token_minutes())
    payload = {
        **claims,
        "jti": claims.get("jti") or new_jti(),
        "typ": ACCESS_TOKEN_TYP,
        "iat": datetime.now(timezone.utc),
        "exp": expire,
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> Dict[str, Any]:
    """Raises jwt.PyJWTError (expired/invalid/wrong kind) — callers translate to HTTP 401.

    A token without `typ` is accepted: every token issued before this change
    lacks it and stays valid for up to 7 days after deploy. A token WITH a
    `typ` that is not "access" is rejected outright.
    """
    payload = jwt.decode(token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
    typ = payload.get("typ")
    if typ is not None and typ != ACCESS_TOKEN_TYP:
        raise jwt.InvalidTokenError(f"not an access token (typ={typ!r})")
    return payload


def generate_refresh_token() -> Tuple[str, str]:
    """Returns (raw token to hand to the client, sha256 hex to store).

    256 bits from the OS CSPRNG, urlsafe-base64 (43 chars). The raw value is
    shown to the client exactly once; the server keeps only the hash, so
    even a full read of `refresh_tokens` yields nothing a client can present.
    SHA-256 (not bcrypt) is right here: the input is already high-entropy, so
    a slow hash buys nothing and would cost ~100ms on every refresh.
    """
    raw = secrets.token_urlsafe(32)
    return raw, hash_refresh_token(raw)


def hash_refresh_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class JtiCache:
    """In-process LRU of "is this access-token jti revoked?" answers.

    Puts a 60-second, 10k-entry memory in front of the denylist lookup that
    `get_current_user` does on every request, so the common case (token not
    revoked) costs one dict hit rather than one indexed SELECT. The trade-off
    is documented in docs/AUTH.md: a logout in ANOTHER worker process is
    honoured within `ttl` seconds; the same process forgets the entry at
    logout (`invalidate`) so it is immediate there.
    """

    def __init__(self, max_size: int = 10_000, ttl_seconds: float = 60.0):
        self.max_size = max_size
        self.ttl = ttl_seconds
        self._entries: "OrderedDict[str, Tuple[bool, float]]" = OrderedDict()
        self._lock = threading.Lock()  # sync handlers run in a threadpool

    def get(self, jti: str) -> Optional[bool]:
        with self._lock:
            hit = self._entries.get(jti)
            if hit is None:
                return None
            revoked, expires_at = hit
            if expires_at < time.monotonic():
                del self._entries[jti]
                return None
            self._entries.move_to_end(jti)
            return revoked

    def set(self, jti: str, revoked: bool) -> None:
        with self._lock:
            self._entries[jti] = (revoked, time.monotonic() + self.ttl)
            self._entries.move_to_end(jti)
            while len(self._entries) > self.max_size:
                self._entries.popitem(last=False)

    def invalidate(self, jti: str) -> None:
        with self._lock:
            self._entries.pop(jti, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


revoked_jti_cache = JtiCache()
