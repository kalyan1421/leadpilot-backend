"""Org/user auth endpoints. FastAPI is the single identity provider for the whole
platform (web portals + mobile) — there is no separate NestJS auth service.

Token model, roles and the permission matrix are documented in docs/AUTH.md.
"""

import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, FrozenSet, List, Optional, Tuple

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.db.tenancy import INCLUDE_ALL_TENANTS, reset_current_org, set_current_org
from app.models import Organization, User
from app.models_auth import TOKEN_TYP_ACCESS, TOKEN_TYP_REFRESH, RefreshToken
from app.ratelimit import _client_ip, limiter
from app.schemas_auth import (
    ChangePasswordRequest,
    LoginRequest,
    LogoutRequest,
    OrgProfileRequest,
    OrgProfileResponse,
    RefreshRequest,
    RegisterRequest,
    Role,
    TokenResponse,
    UserResponse,
)
from app.utils.security import (
    access_token_minutes,
    create_access_token,
    decode_access_token,
    generate_refresh_token,
    hash_password,
    hash_refresh_token,
    new_jti,
    refresh_token_days,
    revoked_jti_cache,
    verify_password,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])

_bearer = HTTPBearer(auto_error=False)

# Every query on the auth BOOTSTRAP path — who is this bearer, does this
# email exist, is this refresh token live — runs before a tenant has been
# established for the request (that is what these queries are for), and
# `users` / `refresh_tokens` are under the tenant hook like everything else.
# So each of them opts out per statement. Login by email is cross-org by
# nature: the email is unique across ALL orgs and IS how we find the org.
_ALL_TENANTS = {INCLUDE_ALL_TENANTS: True}

# Fixed bcrypt hash used only to equalise login timing: on the "no such account"
# path we still run one bcrypt verify against this so the response takes the same
# ~time as the wrong-password path. Without it, the missing-account path returns
# much faster (no bcrypt), letting an attacker enumerate registered emails by
# timing despite the generic error message.
_DUMMY_PASSWORD_HASH = hash_password("account-enumeration-timing-guard")


# ---------------------------------------------------------------------------
# Roles and permissions
# ---------------------------------------------------------------------------
#
# A permission names one capability on the founder surface; a role is a set
# of them. Routers gate with `require_permission("x:read")` rather than a role
# list so adding a role (or widening one) is an edit to this table, not a hunt
# through every router. `require_role` stays for the founder-only nuances
# (granting the founder role, touching a founder's account) that are about
# WHO you are rather than what you may do.

ALL_PERMISSIONS: FrozenSet[str] = frozenset(
    {
        "dashboard:read",   # boards, KPIs, insights, reports, telecaller performance
        "dashboard:write",  # stage changes, lead edits, archive/restore, notifications
        "team:read",        # team list
        "team:write",       # invite / edit / reset password / push to a member
        "attendance:read",  # everyone's attendance
        "attendance:write", # attendance corrections
        "clients:read",     # (reserved) client records beyond what any user may read
        "clients:write",    # service list, visits, packages
        "leads:import",     # bulk import
        "telemetry:read",   # capture stats / diagnostics
        "org:write",        # org profile / knowledge base
    }
)

ROLE_PERMISSIONS: Dict[Role, FrozenSet[str]] = {
    Role.founder: ALL_PERMISSIONS,
    Role.admin: ALL_PERMISSIONS,
    # ad_manager sees the numbers and the people; changes nothing.
    Role.ad_manager: frozenset(
        {"dashboard:read", "team:read", "attendance:read", "clients:read", "telemetry:read"}
    ),
    # Telecallers use the mobile surface, which gates on identity
    # (get_current_user) and ownership, not on these.
    Role.telecaller: frozenset(),
}


def permissions_for(role: str) -> List[str]:
    """Sorted permission names for a stored role string; [] for an unknown one
    (a role outside the enum must fail closed, never open)."""
    try:
        return sorted(ROLE_PERMISSIONS[Role(role)])
    except ValueError:
        return []


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or str(uuid.uuid4())[:8]


def _unique_slug(db: Session, name: str) -> str:
    base = _slugify(name)
    slug = base
    n = 1
    while db.query(Organization).filter(Organization.slug == slug).first() is not None:
        n += 1
        slug = f"{base}-{n}"
    return slug


def _to_user_response(user: User) -> UserResponse:
    return UserResponse(
        id=user.id,
        org_id=user.org_id,
        org_name=user.organization.name,
        email=user.email,
        name=user.name,
        role=user.role,
        must_reset_password=user.must_reset_password,
        permissions=permissions_for(user.role),
    )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    # SQLite hands back naive datetimes for DateTime(timezone=True) columns;
    # Postgres hands back aware ones. Normalise so comparisons never TypeError.
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _user_by_id(db: Session, user_id: Optional[str]) -> Optional[User]:
    if not user_id:
        return None
    return db.query(User).execution_options(**_ALL_TENANTS).filter(User.id == user_id).first()


def _is_revoked(db: Session, jti: str) -> bool:
    """One indexed denylist lookup, memoised for 60 s in-process (docs/AUTH.md)."""
    cached = revoked_jti_cache.get(jti)
    if cached is not None:
        return cached
    revoked = (
        db.query(RefreshToken.id)
        .execution_options(**_ALL_TENANTS)
        .filter(RefreshToken.id == jti, RefreshToken.typ == TOKEN_TYP_ACCESS)
        .first()
        is not None
    )
    revoked_jti_cache.set(jti, revoked)
    return revoked


def _authenticate_bearer(db: Session, credentials: HTTPAuthorizationCredentials) -> User:
    """Token -> active User, or HTTPException(401). Shared by both dependencies."""
    try:
        payload = decode_access_token(credentials.credentials)
    except jwt.PyJWTError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")
    # Tokens issued before jti existed can't be individually revoked; they age
    # out within the old 7-day lifetime after deploy. Everything since has one.
    jti = payload.get("jti")
    if jti and _is_revoked(db, jti):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Token has been revoked")
    user = _user_by_id(db, payload.get("sub"))
    if user is None or not user.is_active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive")
    return user


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    db: Session = Depends(get_db),
) -> AsyncIterator[User]:
    """Shared dependency for any endpoint (auth or otherwise) that needs the caller's identity.

    Also the ONE place the request's tenant is set (app/db/tenancy.py), from
    the User row — never from the token's own org_id claim, so the two can't
    disagree. It is `async` with `yield` on purpose: a sync dependency runs in
    a threadpool with a COPY of the request context, so a contextvar set there
    never reaches the endpoint (and the reset would fail with "created in a
    different Context"). The async form runs in the request's own task, which
    is what the endpoint, its threadpool offloads and its BackgroundTasks all
    inherit from. The PK lookup (plus the denylist check, usually a cache hit)
    on the event loop is no different from what every handler did until they
    went sync. The reset in `finally` is what makes a leak between requests
    impossible.
    """
    if credentials is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")
    user = _authenticate_bearer(db, credentials)
    token = set_current_org(user.org_id)
    try:
        yield user
    finally:
        reset_current_org(token)


async def get_current_user_optional(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    db: Session = Depends(get_db),
) -> AsyncIterator[Optional[User]]:
    """Same as get_current_user but returns None instead of 401 when no/invalid token.

    Needed on routes the Flutter app still calls anonymously (it doesn't send a bearer
    token yet — see [[leadpilot-supabase-flutter-plan]]). Lets those routes stamp
    org_id/telecaller_id when a caller *does* authenticate, without breaking the ones
    that don't yet. Sets the tenant only when a user resolves (see get_current_user
    for why this is an async generator). A revoked token counts as "no token" here
    too — it must not quietly authenticate on the optional routes.
    """
    user: Optional[User] = None
    if credentials is not None:
        try:
            user = _authenticate_bearer(db, credentials)
        except HTTPException:
            user = None
    if user is None:
        yield None
        return
    token = set_current_org(user.org_id)
    try:
        yield user
    finally:
        reset_current_org(token)


def require_role(*roles: "Role | str"):
    """Dependency factory: 403s unless the caller's role is one of `roles`.

    Lives here (not in team.py, where it was first written) because it's a
    general identity-module concern — the org-profile endpoints below need it
    too, and this avoids a circular import between auth.py and team.py.
    A role name that isn't in the enum is a programming error and fails at
    import, when the route is declared, not at request time.
    """
    allowed = frozenset(Role(r).value for r in roles)

    def _check(user: User = Depends(get_current_user)) -> User:
        if user.role not in allowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Insufficient role")
        return user

    return _check


def require_permission(permission: str):
    """Dependency factory: 403s unless the caller's role grants `permission`
    (ROLE_PERMISSIONS). Unknown permission names fail at import, like roles."""
    if permission not in ALL_PERMISSIONS:
        raise ValueError(f"unknown permission {permission!r}; add it to ALL_PERMISSIONS")

    def _check(user: User = Depends(get_current_user)) -> User:
        if permission not in permissions_for(user.role):
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")
        return user

    return _check


# ---------------------------------------------------------------------------
# Token issue / rotate / revoke
# ---------------------------------------------------------------------------

def _issue_tokens(
    db: Session, user: User, request: Request, family_id: Optional[str] = None
) -> Tuple[TokenResponse, RefreshToken]:
    """Mint an access token and a refresh token for `user`, adding (not
    committing) the refresh row. `family_id` links a rotation to the login
    that started it; None starts a new family."""
    now = _utcnow()
    jti = new_jti()
    access = create_access_token({"sub": user.id, "org_id": user.org_id, "role": user.role, "jti": jti})
    raw_refresh, token_hash = generate_refresh_token()
    row_id = uuid.uuid4().hex
    row = RefreshToken(
        id=row_id,
        user_id=user.id,
        org_id=user.org_id,
        typ=TOKEN_TYP_REFRESH,
        token_hash=token_hash,
        family_id=family_id or row_id,
        issued_at=now,
        expires_at=now + timedelta(days=refresh_token_days()),
        user_agent=(request.headers.get("user-agent") or "")[:255] or None,
        ip=(_client_ip(request) or "")[:64] or None,
    )
    db.add(row)
    response = TokenResponse(
        access_token=access,
        expires_in=access_token_minutes() * 60,
        refresh_token=raw_refresh,
        user=_to_user_response(user),
    )
    return response, row


def _refresh_row_for(db: Session, raw_token: str) -> Optional[RefreshToken]:
    return (
        db.query(RefreshToken)
        .execution_options(**_ALL_TENANTS)
        .filter(
            RefreshToken.token_hash == hash_refresh_token(raw_token),
            RefreshToken.typ == TOKEN_TYP_REFRESH,
        )
        .first()
    )


def _revoke_family(db: Session, family_id: Optional[str], now: datetime) -> int:
    """Revoke every still-live refresh token descended from one login."""
    if not family_id:
        return 0
    return (
        db.query(RefreshToken)
        .execution_options(**_ALL_TENANTS)
        .filter(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
        .update({RefreshToken.revoked_at: now}, synchronize_session=False)
    )


def _denylist_access_token(db: Session, payload: Dict[str, Any], now: datetime) -> None:
    """Record an access token's jti as revoked until its own `exp`, after
    which the row is dead weight and the purge can drop it."""
    jti = payload.get("jti")
    if not jti:
        return  # pre-jti token: nothing to key on, it expires on its own
    already = (
        db.query(RefreshToken.id)
        .execution_options(**_ALL_TENANTS)
        .filter(RefreshToken.id == jti)
        .first()
    )
    if already is None:
        exp = payload.get("exp")
        expires_at = (
            datetime.fromtimestamp(exp, tz=timezone.utc) if exp else now + timedelta(minutes=access_token_minutes())
        )
        db.add(
            RefreshToken(
                id=jti,
                user_id=payload["sub"],
                org_id=payload.get("org_id") or "",
                typ=TOKEN_TYP_ACCESS,
                issued_at=now,
                expires_at=expires_at,
                revoked_at=now,
            )
        )
    # Forget any cached "not revoked" answer in THIS process immediately;
    # other workers pick it up when their cache entry ages out (≤60 s).
    revoked_jti_cache.invalidate(jti)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/hour")
def register(request: Request, body: RegisterRequest, db: Session = Depends(get_db)):
    """Create a new org and its first user (role=founder). One call, not two, so the
    founder onboarding flow never ends up with an org and no owner."""
    email = body.email.lower()
    # Cross-org on purpose: email is unique across every org.
    if (
        db.query(User).execution_options(**_ALL_TENANTS).filter(func.lower(User.email) == email).first()
        is not None
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Email already registered")

    org = Organization(id=str(uuid.uuid4()), name=body.org_name, slug=_unique_slug(db, body.org_name))
    db.add(org)
    db.flush()  # assign org.id before the FK reference below

    user = User(
        id=str(uuid.uuid4()),
        org_id=org.id,
        email=email,
        hashed_password=hash_password(body.password),
        name=body.name,
        role=Role.founder.value,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        # The email-uniqueness pre-check above is TOCTOU against this commit
        # — two concurrent registrations with the same email can both pass
        # it before either commits. Without this, the loser's IntegrityError
        # propagated as an unhandled 500 instead of the same 409 the
        # pre-check already returns for the non-racing case.
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Email already registered")
    db.refresh(user)

    response, _ = _issue_tokens(db, user, request)
    db.commit()
    return response


@router.post("/login", response_model=TokenResponse)
@limiter.limit("10/minute")
def login(request: Request, body: LoginRequest, db: Session = Depends(get_db)):
    email = body.email.lower()
    # Cross-org on purpose: the email is how we find out WHICH org this is.
    user = db.query(User).execution_options(**_ALL_TENANTS).filter(func.lower(User.email) == email).first()
    if user is None:
        # Spend the same bcrypt work as the wrong-password path so response timing
        # can't be used to tell whether an email is registered. Client still gets
        # the generic message; the server log distinguishes "no such account" from
        # "wrong password" so a failed login is debuggable without guessing.
        verify_password(body.password, _DUMMY_PASSWORD_HASH)
        logger.warning("login failed: no account for %s", email)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Incorrect email or password")
    if not verify_password(body.password, user.hashed_password):
        logger.warning("login failed: bad password for %s (user %s)", email, user.id)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Incorrect email or password")
    if not user.is_active:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Account is disabled")

    response, _ = _issue_tokens(db, user, request)
    db.commit()
    return response


@router.post("/refresh", response_model=TokenResponse)
@limiter.limit("10/minute")
def refresh(request: Request, body: RefreshRequest, db: Session = Depends(get_db)):
    """Trade a live refresh token for a new access + refresh pair (rotation).

    The presented token is marked `replaced_by` the new one. Presenting it
    AGAIN is treated as theft: the legitimate client already holds the
    successor, so a second presenter is someone who copied the old value.
    Rather than guess which of the two is the attacker, the whole family is
    revoked and both must log in again (docs/AUTH.md).
    """
    now = _utcnow()
    row = _refresh_row_for(db, body.refresh_token)
    if row is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")
    if row.revoked_at is not None or row.replaced_by is not None:
        revoked = _revoke_family(db, row.family_id, now)
        db.commit()
        logger.warning(
            "refresh token reuse: user=%s family=%s — revoked %d token(s) in the family",
            row.user_id, row.family_id, revoked,
        )
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Refresh token reused; session revoked")
    if _as_utc(row.expires_at) <= now:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Refresh token expired")
    user = _user_by_id(db, row.user_id)
    if user is None or not user.is_active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive")

    response, new_row = _issue_tokens(db, user, request, family_id=row.family_id)
    row.replaced_by = new_row.id
    db.commit()
    return response


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("10/minute")
def logout(
    request: Request,
    body: LogoutRequest = LogoutRequest(),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    db: Session = Depends(get_db),
):
    """Revoke this session: the refresh token's whole family, and the access
    token presented as bearer (so it stops working before its `exp`).

    Deliberately lenient — an expired/invalid bearer is simply nothing to
    revoke, and an unknown refresh token is treated the same, because the
    caller's intent ("I'm done") is satisfied either way and a 401 here would
    trap a client with a stale access token in a logged-in state.
    """
    now = _utcnow()
    if credentials is not None:
        try:
            payload = decode_access_token(credentials.credentials)
        except jwt.PyJWTError:
            payload = None
        if payload is not None and payload.get("sub"):
            _denylist_access_token(db, payload, now)
    if body.refresh_token:
        row = _refresh_row_for(db, body.refresh_token)
        if row is not None:
            _revoke_family(db, row.family_id, now)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/me", response_model=UserResponse)
def me(current_user: User = Depends(get_current_user)):
    return _to_user_response(current_user)


@router.post("/fcm-token", status_code=status.HTTP_204_NO_CONTENT)
def register_fcm_token(
    body: Dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Registers/refreshes this device's Firebase Cloud Messaging token so
    push_notifications.send_push_to_user can actually reach it. Called on
    every successful login and whenever FCM rotates the token — one token per
    user (the telecaller app is single-device in practice), so this always
    overwrites rather than appending."""
    token = (body.get("token") or "").strip()
    if not token:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="token is required")
    # A shared phone has one token: whoever signs in takes it over, or the last
    # person's lead names keep arriving on it.
    db.query(User).execution_options(**_ALL_TENANTS).filter(
        User.fcm_token == token, User.id != current_user.id
    ).update({User.fcm_token: None}, synchronize_session=False)
    current_user.fcm_token = token
    db.commit()


@router.post("/change-password", response_model=UserResponse)
@limiter.limit("10/minute")
def change_password(
    request: Request,
    body: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Self-service password change — for a founder/admin changing their own
    password by choice, and for a telecaller clearing must_reset_password after
    an invite/reset (their temp password is exactly what current_password is)."""
    if not verify_password(body.current_password, current_user.hashed_password):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Current password is incorrect")

    current_user.hashed_password = hash_password(body.new_password)
    current_user.must_reset_password = False
    db.commit()
    db.refresh(current_user)
    return _to_user_response(current_user)


@router.get("/org", response_model=OrgProfileResponse)
def get_org_profile(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    org = db.query(Organization).filter(Organization.id == current_user.org_id).first()
    if org is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Organization not found")
    return org


@router.patch("/org", response_model=OrgProfileResponse)
def update_org_profile(
    body: OrgProfileRequest,
    current_user: User = Depends(require_permission("org:write")),
    db: Session = Depends(get_db),
):
    """Handles both the onboarding wizard's final step (sends everything at once
    — registration creates a placeholder org/name so signup stays a single
    atomic call) and later edits from the settings page (sends only what
    changed). Every field is the Organisation Knowledge Base every AI feature
    — scoring relevance, follow-up tone, script generation — is meant to read
    from; persisting it here is what makes that possible."""
    org = db.query(Organization).filter(Organization.id == current_user.org_id).first()
    if org is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Organization not found")

    updates = body.model_dump(exclude_unset=True)
    if "name" in updates and updates["name"]:
        org.name = updates.pop("name")
        if org.slug.startswith(_slugify(org.name)) is False:
            org.slug = _unique_slug(db, org.name)
    for field, value in updates.items():
        setattr(org, field, value)

    db.commit()
    db.refresh(org)
    return org
