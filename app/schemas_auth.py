"""Pydantic schemas for the org/user/auth module."""

from enum import Enum
from typing import Annotated, List, Optional

from pydantic import model_validator, AfterValidator, BaseModel, EmailStr, Field


class Role(str, Enum):
    """Every role a User row may carry. A request schema typed `role: Role`
    turns an unknown role into a 422 at the edge instead of a string that
    reaches the DB and 500s (or worse, persists) — see docs/AUTH.md for what
    each role may do."""

    founder = "founder"
    admin = "admin"
    ad_manager = "ad_manager"
    telecaller = "telecaller"


def _within_bcrypt_limit(v: str) -> str:
    """bcrypt silently ignores everything past 72 BYTES, so a longer password is
    quietly truncated — two different long passwords sharing a 72-byte prefix
    would both authenticate. Reject the overflow instead of truncating."""
    if len(v.encode("utf-8")) > 72:
        raise ValueError("Password must be at most 72 bytes long.")
    return v


# Password with an 8-char floor and a hard 72-byte ceiling (bcrypt's real limit).
Password = Annotated[str, Field(min_length=8), AfterValidator(_within_bcrypt_limit)]

# Same 72-byte ceiling, no length floor — for verifying an EXISTING password
# (login, change-password's current_password) rather than setting a new one.
# bcrypt.checkpw() raises ValueError (doesn't truncate) on an over-limit
# input; without this cap that propagated as an unhandled 500 instead of a
# clean 401/422, reachable by simply pasting a long string into the password
# field (no malice needed).
BcryptSafeString = Annotated[str, AfterValidator(_within_bcrypt_limit)]


class RegisterRequest(BaseModel):
    """First user of a brand-new org — creates both the org and the founder account."""

    org_name: str = Field(min_length=2, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    email: EmailStr
    password: Password


class LoginRequest(BaseModel):
    email: EmailStr
    password: BcryptSafeString


class UserResponse(BaseModel):
    id: str
    org_id: str
    org_name: str
    email: str
    name: str
    # `str`, not `Role`, on purpose: this is what every authenticated call
    # renders. A stored role outside the enum (legacy data, a manual SQL edit)
    # must degrade to "no permissions", not turn /me into a 500 and lock the
    # account out of the product entirely.
    role: str
    must_reset_password: bool
    # What this role may do (auth.ROLE_PERMISSIONS). Additive: clients that
    # branch on `role` keep working, new ones can branch on this instead.
    permissions: List[str] = []

    class Config:
        from_attributes = True


class TokenResponse(BaseModel):
    """Same shape as before plus the refresh fields: existing clients ignore
    the extras, new ones store `refresh_token` and refresh before
    `expires_in` seconds are up (docs/AUTH.md)."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int
    refresh_token: str
    user: UserResponse


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=16, max_length=256)


class LogoutRequest(BaseModel):
    """`refresh_token` is optional so a client that never stored one (the web
    portal today) can still revoke the access token it is sending as bearer."""

    refresh_token: Optional[str] = Field(None, min_length=16, max_length=256)


class ChangePasswordRequest(BaseModel):
    current_password: BcryptSafeString
    new_password: Password


class AlertConfig(BaseModel):
    """Founder-configurable alert thresholds. All optional; any left None falls
    back to the insights engine's built-in default. Sent as a whole object by
    the settings form, so a save never partially clobbers the stored blob."""

    wastage_days: Optional[int] = Field(None, ge=1, le=90)
    zombie_days: Optional[int] = Field(None, ge=1, le=90)
    performance_gap: Optional[int] = Field(None, ge=1, le=110)
    quality_floor: Optional[int] = Field(None, ge=0, le=100)
    # Team Health board (Active/Break/Inactive) idle thresholds, in minutes.
    break_threshold_min: Optional[int] = Field(None, ge=1, le=180)
    inactive_threshold_min: Optional[int] = Field(None, ge=1, le=480)
    # Days since a client's last visit before they're "due for recall" — the
    # clinic question of "who hasn't been back?". Lives in this blob rather
    # than its own column so it needs no migration and is tuned alongside the
    # other thresholds.
    recall_days: Optional[int] = Field(None, ge=7, le=730)

    # Routing SLA, re-churn and escalations (PRD_P0_PARITY R4/R5). Defaults
    # live in dashboard_common.ALERT_DEFAULTS; a key missing here is silently
    # dropped on PATCH, which is how these were un-editable before.
    first_call_sla_minutes: Optional[int] = Field(None, ge=5, le=1440)
    rechurn_max_cycles: Optional[int] = Field(None, ge=1, le=10)
    rechurn_enabled: Optional[int] = Field(None, ge=0, le=1)
    speed_to_lead_minutes: Optional[int] = Field(None, ge=0, le=1440)   # 0 = off
    missed_call_minutes: Optional[int] = Field(None, ge=0, le=1440)     # 0 = off
    escalation_hourly_max: Optional[int] = Field(None, ge=1, le=200)
    digest_enabled: Optional[int] = Field(None, ge=0, le=1)


class OrgProfileRequest(BaseModel):
    """All fields optional — the onboarding wizard sends everything at once on
    launch, the settings page sends only what changed on an edit."""

    # max_length on the string fields mirrors the Organization column widths so
    # overlong input is rejected with a clean 422 instead of hitting a Postgres
    # "value too long" DataError → opaque 500. target_audience/address/logo_url
    # are TEXT (unbounded) and the list fields are JSON (no width limit), so no
    # cap there. logo_url in particular carries a base64 data URL from the logo
    # upload, which is far larger than any VARCHAR width — capping it rejected
    # every logo upload during onboarding.
    name: Optional[str] = Field(None, min_length=2, max_length=255)
    industry: Optional[str] = Field(None, max_length=100)
    website_url: Optional[str] = Field(None, max_length=500)
    services: Optional[List[str]] = None
    pricing_min: Optional[int] = None
    pricing_max: Optional[int] = None
    target_audience: Optional[str] = None
    competitors: Optional[List[str]] = None
    brand_voice: Optional[str] = Field(None, max_length=50)
    languages: Optional[List[str]] = None
    usps: Optional[List[str]] = None
    monthly_revenue_target: Optional[int] = None
    logo_url: Optional[str] = None
    address: Optional[str] = None
    alert_config: Optional[AlertConfig] = None
    # P0-4 rollout flag for per-telecaller lead scoping (see
    # docs/LEAD_ASSIGNMENT_SPEC.md). Founder-only, and should only be flipped
    # to True after scripts/backfill_lead_assignment.py has been run for this
    # org — otherwise a telecaller's inbox goes from "everything" to "empty".
    strict_lead_scoping: Optional[bool] = None
    # Digits only, e.g. "1" (US) or "91" (India). Applied to bare local numbers.
    default_country_code: Optional[str] = Field(None, pattern=r"^[1-9][0-9]{0,3}$")
    # Display-ID format. Letters, digits and hyphens; null = derived default.
    lead_id_prefix: Optional[str] = Field(None, pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,19}$")
    client_id_prefix: Optional[str] = Field(None, pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,19}$")
    id_digits: Optional[int] = Field(None, ge=3, le=8)


class OrgProfileResponse(BaseModel):
    id: str
    name: str
    slug: str
    industry: Optional[str] = None
    website_url: Optional[str] = None
    services: Optional[List[str]] = None
    pricing_min: Optional[int] = None
    pricing_max: Optional[int] = None
    target_audience: Optional[str] = None
    competitors: Optional[List[str]] = None
    brand_voice: Optional[str] = None
    languages: Optional[List[str]] = None
    usps: Optional[List[str]] = None
    monthly_revenue_target: Optional[int] = None
    logo_url: Optional[str] = None
    address: Optional[str] = None
    alert_config: Optional[AlertConfig] = None
    strict_lead_scoping: bool = False
    default_country_code: Optional[str] = None
    lead_id_prefix: Optional[str] = None
    client_id_prefix: Optional[str] = None
    id_digits: Optional[int] = None
    effective_lead_id_prefix: Optional[str] = None
    effective_client_id_prefix: Optional[str] = None
    effective_id_digits: Optional[int] = None

    @model_validator(mode="after")
    def _effective_ids(self):
        from app.utils import lead_ids

        self.effective_lead_id_prefix = lead_ids.lead_prefix(self)
        self.effective_client_id_prefix = lead_ids.client_prefix(self)
        self.effective_id_digits = lead_ids.id_digits(self)
        return self

    class Config:
        from_attributes = True
