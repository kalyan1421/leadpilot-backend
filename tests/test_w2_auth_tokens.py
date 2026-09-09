"""Phase 4 auth — access + refresh tokens (app/api/auth.py, app/utils/security.py,
app/models_auth.py). What has to hold:

  1. login/register return the old shape PLUS refresh_token / expires_in.
  2. /refresh rotates: a new pair comes back, the old refresh token is dead.
  3. Presenting a rotated token again revokes the whole family (theft signal).
  4. /logout revokes the refresh family AND denylists the access token's jti,
     so the access token stops working before its exp.
  5. Lifetimes come from the environment at call time; the access default is
     unchanged (7 days) until AUTH_ACCESS_TOKEN_MINUTES is set.
  6. Pre-jti tokens still authenticate (7-day transition); non-access `typ` does not.
"""

import datetime as dt
import logging

import jwt
import pytest

from app.config import settings
from app.models_auth import TOKEN_TYP_ACCESS, TOKEN_TYP_REFRESH, RefreshToken
from app.ratelimit import limiter
from app.utils.security import JtiCache, revoked_jti_cache


@pytest.fixture(autouse=True)
def _fresh_jti_cache():
    revoked_jti_cache.clear()
    yield
    revoked_jti_cache.clear()


def _register(client, email="founder@example.com", org="Acme"):
    res = client.post(
        "/api/auth/register",
        json={"org_name": org, "name": "Founder", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _login(client, email="founder@example.com", password="FounderPass123!"):
    res = client.post("/api/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return res.json()


def _me(client, access_token):
    return client.get("/api/auth/me", headers={"Authorization": f"Bearer {access_token}"})


def _refresh(client, refresh_token):
    return client.post("/api/auth/refresh", json={"refresh_token": refresh_token})


# --------------------------------------------------------------------------
# 1. response shape
# --------------------------------------------------------------------------

def test_register_and_login_return_a_refresh_token_and_expires_in(client, db_session):
    reg = _register(client)
    assert reg["token_type"] == "bearer"
    assert reg["expires_in"] == settings.jwt_expire_minutes * 60  # 7 days, unchanged default
    assert len(reg["refresh_token"]) >= 40
    assert reg["user"]["permissions"]  # founder has some

    body = _login(client)
    assert body["refresh_token"] != reg["refresh_token"]
    claims = jwt.decode(body["access_token"], settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
    assert claims["typ"] == "access" and claims["jti"] and claims["sub"] == body["user"]["id"]
    assert claims["exp"] - claims["iat"] == settings.jwt_expire_minutes * 60

    # Only hashes are stored: the raw token never appears in the table.
    rows = db_session.query(RefreshToken).filter(RefreshToken.typ == TOKEN_TYP_REFRESH).all()
    assert len(rows) == 2
    for row in rows:
        assert len(row.token_hash) == 64
        assert row.token_hash not in (reg["refresh_token"], body["refresh_token"])
        assert row.family_id == row.id  # a login starts a new family
        assert row.user_id == body["user"]["id"] and row.org_id == body["user"]["org_id"]


# --------------------------------------------------------------------------
# 2 + 3. rotation and reuse
# --------------------------------------------------------------------------

def test_refresh_rotates_and_the_old_token_is_rejected(client, db_session):
    first = _register(client)
    second = _refresh(client, first["refresh_token"])
    assert second.status_code == 200, second.text
    second = second.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert second["access_token"] != first["access_token"]
    assert _me(client, second["access_token"]).status_code == 200
    # The old access token is still valid until exp (rotation is not logout)...
    assert _me(client, first["access_token"]).status_code == 200

    old_row = db_session.query(RefreshToken).filter(RefreshToken.replaced_by.isnot(None)).one()
    new_row = db_session.query(RefreshToken).filter(RefreshToken.id == old_row.replaced_by).one()
    assert new_row.family_id == old_row.family_id
    assert old_row.revoked_at is None  # replaced, not revoked — that's the reuse signal


def test_reusing_a_rotated_refresh_token_revokes_the_whole_family(client, db_session, caplog):
    first = _register(client)
    second = _refresh(client, first["refresh_token"]).json()
    third = _refresh(client, second["refresh_token"]).json()

    with caplog.at_level(logging.WARNING, logger="app.api.auth"):
        replay = _refresh(client, first["refresh_token"])
    assert replay.status_code == 401
    assert any("reuse" in r.message and first["user"]["id"] in r.message for r in caplog.records)

    # The legitimate client's current token is collateral: everyone logs in again.
    assert _refresh(client, third["refresh_token"]).status_code == 401
    family = db_session.query(RefreshToken).filter(RefreshToken.typ == TOKEN_TYP_REFRESH).all()
    assert len(family) == 3 and all(r.revoked_at is not None for r in family)

    # A fresh login is a new family and is unaffected.
    again = _login(client)
    assert _refresh(client, again["refresh_token"]).status_code == 200


def test_unknown_or_expired_refresh_token_is_401(client, db_session):
    first = _register(client)
    assert _refresh(client, "x" * 43).status_code == 401
    row = db_session.query(RefreshToken).one()
    row.expires_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
    db_session.commit()
    assert _refresh(client, first["refresh_token"]).status_code == 401


def test_refresh_is_refused_for_a_deactivated_user(client, db_session):
    first = _register(client)
    from app.models import User

    user = db_session.query(User).one()
    user.is_active = False
    db_session.commit()
    assert _refresh(client, first["refresh_token"]).status_code == 401


# --------------------------------------------------------------------------
# 4. logout and the access-token denylist
# --------------------------------------------------------------------------

def test_logout_revokes_the_refresh_family_and_the_access_token(client, db_session):
    first = _register(client)
    headers = {"Authorization": f"Bearer {first['access_token']}"}
    assert _me(client, first["access_token"]).status_code == 200

    res = client.post("/api/auth/logout", headers=headers, json={"refresh_token": first["refresh_token"]})
    assert res.status_code == 204

    assert _refresh(client, first["refresh_token"]).status_code == 401
    me = _me(client, first["access_token"])
    assert me.status_code == 401 and "revoked" in me.json()["detail"].lower()

    claims = jwt.decode(first["access_token"], settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
    deny = db_session.query(RefreshToken).filter(RefreshToken.typ == TOKEN_TYP_ACCESS).one()
    assert deny.id == claims["jti"] and deny.revoked_at is not None and deny.token_hash is None
    # Denylist rows die with the token they deny, so the purge can drop them.
    assert int(deny.expires_at.replace(tzinfo=dt.timezone.utc).timestamp()) == claims["exp"]

    # Logging out twice is idempotent, not an error.
    assert client.post("/api/auth/logout", headers=headers, json={"refresh_token": first["refresh_token"]}).status_code == 204


def test_logout_with_only_a_bearer_still_denylists_it(client):
    """The web portal has no refresh token stored yet; its logout must still
    kill the access token."""
    first = _register(client)
    headers = {"Authorization": f"Bearer {first['access_token']}"}
    assert client.post("/api/auth/logout", headers=headers).status_code == 204
    assert _me(client, first["access_token"]).status_code == 401
    # ...and the refresh token, which was never sent, is still usable.
    assert _refresh(client, first["refresh_token"]).status_code == 200


def test_revoked_jti_is_honoured_even_when_the_cache_says_otherwise_in_process(client, db_session):
    """Same process: logout invalidates the cached "not revoked" answer at once."""
    first = _register(client)
    claims = jwt.decode(first["access_token"], settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
    assert _me(client, first["access_token"]).status_code == 200  # caches "not revoked"
    assert revoked_jti_cache.get(claims["jti"]) is False
    client.post("/api/auth/logout", headers={"Authorization": f"Bearer {first['access_token']}"})
    assert revoked_jti_cache.get(claims["jti"]) is None  # forgotten, next check hits the DB
    assert _me(client, first["access_token"]).status_code == 401
    assert revoked_jti_cache.get(claims["jti"]) is True


def test_optional_auth_treats_a_revoked_token_as_anonymous(client):
    """get_current_user_optional must not let a revoked token through as a
    logged-in user on the routes that accept anonymous callers."""
    from fastapi import Depends

    from app.api.auth import get_current_user_optional
    from app.main import app

    def _probe(user=Depends(get_current_user_optional)):
        return {"user": getattr(user, "id", None)}

    app.add_api_route("/_w2/optional", _probe, methods=["GET"])
    try:
        first = _register(client)
        headers = {"Authorization": f"Bearer {first['access_token']}"}
        assert client.get("/_w2/optional", headers=headers).json()["user"] == first["user"]["id"]
        client.post("/api/auth/logout", headers=headers)
        assert client.get("/_w2/optional", headers=headers).json()["user"] is None
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/_w2/optional"]


def test_jti_cache_is_an_lru_with_a_ttl(monkeypatch):
    cache = JtiCache(max_size=2, ttl_seconds=60)
    now = [1000.0]
    monkeypatch.setattr("app.utils.security.time.monotonic", lambda: now[0])
    cache.set("a", False)
    cache.set("b", True)
    cache.set("c", False)  # evicts the least recently used: "a"
    assert cache.get("a") is None and cache.get("b") is True and cache.get("c") is False
    now[0] += 61
    assert cache.get("b") is None  # aged out


# --------------------------------------------------------------------------
# 5. lifetimes from the environment
# --------------------------------------------------------------------------

def test_access_lifetime_env_override(client, monkeypatch):
    monkeypatch.setenv("AUTH_ACCESS_TOKEN_MINUTES", "1")
    body = _register(client)
    assert body["expires_in"] == 60
    claims = jwt.decode(body["access_token"], settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
    assert claims["exp"] - claims["iat"] == 60


def test_refresh_lifetime_env_override(client, db_session, monkeypatch):
    monkeypatch.setenv("JWT_REFRESH_EXPIRE_DAYS", "2")
    _register(client)
    row = db_session.query(RefreshToken).one()
    issued = row.issued_at.replace(tzinfo=dt.timezone.utc)
    expires = row.expires_at.replace(tzinfo=dt.timezone.utc)
    assert expires - issued == dt.timedelta(days=2)


def test_bad_lifetime_env_values_fail_loudly(monkeypatch):
    from app.utils.security import access_token_minutes, refresh_token_days

    monkeypatch.setenv("AUTH_ACCESS_TOKEN_MINUTES", "soon")
    with pytest.raises(RuntimeError):
        access_token_minutes()
    monkeypatch.setenv("JWT_REFRESH_EXPIRE_DAYS", "0")
    with pytest.raises(RuntimeError):
        refresh_token_days()
    monkeypatch.delenv("JWT_REFRESH_EXPIRE_DAYS")
    assert refresh_token_days() == 30


# --------------------------------------------------------------------------
# 6. transition and token kinds
# --------------------------------------------------------------------------

def test_pre_jti_tokens_still_authenticate_but_other_typs_do_not(client):
    body = _register(client)
    base = {"sub": body["user"]["id"], "org_id": body["user"]["org_id"], "role": "founder"}
    exp = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5)

    legacy = jwt.encode({**base, "exp": exp}, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    assert _me(client, legacy).status_code == 200

    reset_link = jwt.encode({**base, "exp": exp, "typ": "reset"}, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    assert _me(client, reset_link).status_code == 401

    # A refresh token is opaque, never a JWT: presenting it as bearer fails.
    assert _me(client, body["refresh_token"]).status_code == 401


def test_refresh_and_logout_are_rate_limited_like_login():
    import app.main  # noqa: F401  — routes registered

    assert "app.api.auth.login" in limiter._route_limits
    assert "app.api.auth.refresh" in limiter._route_limits
    assert "app.api.auth.logout" in limiter._route_limits
