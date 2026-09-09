"""Pydantic schemas for the team-management module."""

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, EmailStr, Field

from app.schemas_auth import Password, Role


class TeamMemberResponse(BaseModel):
    id: str
    name: str
    email: str
    phone: Optional[str] = None
    # `str` on the way OUT (see UserResponse.role for why a stored value
    # outside the enum must render, not 500).
    role: str
    status: str  # "Active" / "Inactive", derived from User.is_active
    calls: int
    leads: int
    quality: Optional[int] = None
    last_active: Optional[datetime] = None

    class Config:
        from_attributes = True


class InviteMemberRequest(BaseModel):
    email: EmailStr
    name: str = Field(min_length=1, max_length=255)
    # Typed as the enum so an unknown role is a 422 at the edge (docs/AUTH.md).
    role: Role
    phone: Optional[str] = Field(None, max_length=20)


class InviteMemberResponse(BaseModel):
    member: TeamMemberResponse
    temp_password: str


class UpdateMemberRequest(BaseModel):
    """Every field is optional and only applied when present — a PATCH that
    only flips `is_active` must not blank out the member's phone.

    `name`/`email`/`phone` were missing entirely until now, which is why a
    founder had no way to correct a teammate's details from the dashboard.
    Note that `email` is the member's LOGIN identity (see auth.login), so
    changing it changes how they sign in — the UI warns about that.
    """

    role: Optional[Role] = None
    is_active: Optional[bool] = None
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    email: Optional[EmailStr] = None
    # Explicitly nullable: passing "" clears the stored number (normalised to
    # None in the endpoint), which is the only way to free a phone number that
    # was typed onto the wrong account.
    phone: Optional[str] = Field(None, max_length=20)


class SetPasswordRequest(BaseModel):
    """Empty/omitted new_password -> a random temp password is generated (the
    original reset behaviour). Provided -> the founder's chosen value is used
    instead, still one-time-displayed and still forces must_reset_password."""

    new_password: Optional[Password] = None


class SendNotificationRequest(BaseModel):
    """Founder-authored, targeted push message for one telecaller."""

    title: str = Field(min_length=1, max_length=80)
    message: str = Field(min_length=1, max_length=240)
