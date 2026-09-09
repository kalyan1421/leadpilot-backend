"""Team membership management — list/invite/update org members.

There is no email-sending infra anywhere in this codebase yet, so invites create the
user directly with a generated temp password returned once in the response; the
founder shares it manually. Real email invites are a flagged follow-up, not built here.
"""

import logging
import secrets
import string
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.auth import require_permission
from app.database import get_db
from app.db.tenancy import INCLUDE_ALL_TENANTS
from app.models import AudioCall, Lead, LeadAnalysis, User
from app.utils.lead_intelligence import averaged_debrief_dimensions
from app.utils.push_notifications import send_push_to_user
from app.schemas_auth import Role
from app.schemas_team import (
    InviteMemberRequest,
    InviteMemberResponse,
    SendNotificationRequest,
    SetPasswordRequest,
    TeamMemberResponse,
    UpdateMemberRequest,
)
from app.utils.security import hash_password

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/team", tags=["team"])

VALID_ROLES = frozenset(r.value for r in Role)

# users.email and users.phone are GLOBALLY unique (see models.User), not
# unique-per-org, so every clash check below must look past the caller's
# tenant — scoping them to current_user.org_id would pass the check and then
# blow up on the DB constraint at commit. Under the tenant hook that means an
# explicit per-statement opt-out; nothing else in this module needs one.
_ALL_TENANTS = {INCLUDE_ALL_TENANTS: True}


def _generate_temp_password() -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(12))


def _member_metrics_batch(db: Session, user_ids: List[str]) -> Dict[str, Dict[str, object]]:
    """Batch-computes calls/leads/quality/last_active for many users in 4 queries
    total instead of 4 queries per user — list_team was doing that N+1 in a loop."""
    if not user_ids:
        return {}

    calls_by_user = dict(
        db.query(AudioCall.telecaller_id, func.count(AudioCall.call_id))
        .filter(AudioCall.telecaller_id.in_(user_ids))
        .group_by(AudioCall.telecaller_id)
        .all()
    )
    leads_by_user = dict(
        db.query(Lead.assigned_to, func.count(Lead.id))
        .filter(Lead.assigned_to.in_(user_ids))
        .group_by(Lead.assigned_to)
        .all()
    )
    last_active_by_user = dict(
        db.query(AudioCall.telecaller_id, func.max(AudioCall.timestamp))
        .filter(AudioCall.telecaller_id.in_(user_ids))
        .group_by(AudioCall.telecaller_id)
        .all()
    )

    debriefs_by_user: Dict[str, List[Dict[str, Any]]] = {}
    for telecaller_id, agent_debrief in (
        db.query(AudioCall.telecaller_id, LeadAnalysis.agent_debrief)
        .join(LeadAnalysis, LeadAnalysis.call_id == AudioCall.call_id)
        .filter(
            AudioCall.telecaller_id.in_(user_ids),
            LeadAnalysis.status == "completed",
            LeadAnalysis.agent_debrief.isnot(None),
        )
        .all()
    ):
        if isinstance(agent_debrief, dict):
            debriefs_by_user.setdefault(telecaller_id, []).append(agent_debrief)

    result = {}
    for uid in user_ids:
        # Same /110 composite the Performance and Comparison pages use
        # (5 skill dims * 20 + punctuality * 10), via the shared helper — this
        # page used to average the raw 0-100 agent_debrief.total_score, so the
        # same telecaller showed a different, lower quality number here. None
        # when there are no scored calls yet, so the UI shows "No calls yet"
        # rather than a misleading 0/110.
        debriefs = debriefs_by_user.get(uid, [])
        dims = averaged_debrief_dimensions(debriefs)
        result[uid] = {
            "calls": calls_by_user.get(uid, 0),
            "leads": leads_by_user.get(uid, 0),
            "quality": round(sum(dims.values())) if debriefs else None,
            "last_active": last_active_by_user.get(uid),
        }
    return result


def _active_founder_count(db: Session, org_id: str) -> int:
    """How many active founders this org has right now. Used to refuse the last
    one being demoted or deactivated — see update_member."""
    return (
        db.query(User)
        .filter(User.org_id == org_id, User.role == "founder", User.is_active.is_(True))
        .count()
    )


def _to_member_response(user: User, metrics: Dict[str, object]) -> TeamMemberResponse:
    return TeamMemberResponse(
        id=user.id,
        name=user.name,
        email=user.email,
        phone=user.phone,
        role=user.role,
        status="Active" if user.is_active else "Inactive",
        calls=metrics["calls"],
        leads=metrics["leads"],
        quality=metrics["quality"],
        last_active=metrics["last_active"],
    )


@router.get("", response_model=List[TeamMemberResponse])
def list_team(
    current_user: User = Depends(require_permission("team:read")),
    db: Session = Depends(get_db),
):
    members = db.query(User).filter(User.org_id == current_user.org_id).all()
    metrics_by_user = _member_metrics_batch(db, [m.id for m in members])
    return [_to_member_response(m, metrics_by_user[m.id]) for m in members]


@router.post("/invite", response_model=InviteMemberResponse, status_code=status.HTTP_201_CREATED)
def invite_member(
    body: InviteMemberRequest,
    current_user: User = Depends(require_permission("team:write")),
    db: Session = Depends(get_db),
):
    """Telecallers log into the mobile app with this email + the returned
    temp_password (email/password, not phone/OTP — that's parked for later).
    They don't get a web account; phone is stored as contact info for now."""
    # body.role is already a Role (an unknown one was a 422 before we got here).
    if body.role is Role.founder and current_user.role != Role.founder:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Only a founder can grant the founder role")
    email = body.email.lower()
    existing_by_email = db.query(User).execution_options(**_ALL_TENANTS).filter(func.lower(User.email) == email).first()
    if existing_by_email is not None:
        if existing_by_email.org_id == current_user.org_id:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=f"{existing_by_email.name} is already on your team with this email",
            )
        raise HTTPException(status.HTTP_409_CONFLICT, detail="This email is already registered to another account")
    if body.phone:
        existing_by_phone = db.query(User).execution_options(**_ALL_TENANTS).filter(User.phone == body.phone).first()
        if existing_by_phone is not None:
            if existing_by_phone.org_id == current_user.org_id:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    detail=f"{existing_by_phone.name} is already on your team with this phone number",
                )
            raise HTTPException(status.HTTP_409_CONFLICT, detail="This phone number is already registered to another account")

    temp_password = _generate_temp_password()
    user = User(
        id=str(uuid.uuid4()),
        org_id=current_user.org_id,
        email=email,
        phone=body.phone,
        hashed_password=hash_password(temp_password),
        name=body.name,
        role=body.role.value,
        must_reset_password=True,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        # The pre-checks above (email/phone uniqueness) are TOCTOU against
        # this commit — two concurrent invites for the same email/phone can
        # both pass them before either commits. Without this, the loser's
        # IntegrityError propagated as an unhandled 500 instead of the same
        # 409 the pre-checks already return for the non-racing case.
        db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="This email or phone number is already registered.",
        )
    db.refresh(user)

    # A brand-new invite has no calls/leads/scores yet — skip the metrics queries.
    empty_metrics = {"calls": 0, "leads": 0, "quality": None, "last_active": None}
    return InviteMemberResponse(member=_to_member_response(user, empty_metrics), temp_password=temp_password)


@router.patch("/{user_id}", response_model=TeamMemberResponse)
def update_member(
    user_id: str,
    body: UpdateMemberRequest,
    current_user: User = Depends(require_permission("team:write")),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == user_id, User.org_id == current_user.org_id).first()
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Team member not found")
    # Identity fields join role/is_active under this guard. An admin renaming a
    # founder or moving their login email is every bit as much "modifying a
    # founder's account" as demoting them — arguably more, since changing the
    # email is what decides who can sign in as them.
    _touches_founder_account = any(
        v is not None for v in (body.role, body.is_active, body.name, body.email, body.phone)
    )
    if user.role == "founder" and current_user.role != "founder" and _touches_founder_account:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Only a founder can modify a founder's account")

    # Both guards below have to run BEFORE anything is assigned to `user`,
    # because the checks compare the requested change against the stored role.
    #
    # Self-demotion was an unrecoverable lockout: a founder could PATCH their
    # own role to "telecaller", which commits and immediately 403s them out of
    # every founder endpoint — including this one, so there is no way back
    # from inside the product. Changing your own role is never a thing the UI
    # needs, so refuse it outright rather than trying to police which target
    # roles are safe.
    if user.id == current_user.id and body.role is not None and body.role != user.role:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="You can't change your own role — ask another founder to do it.",
        )

    # Same lockout one step removed: demoting or deactivating the org's only
    # founder leaves nobody who can invite, promote, or manage the team. One
    # rule covers both paths — if this user counts as an active founder today
    # and wouldn't after the update, they must not be the last one.
    final_role = body.role if body.role is not None else user.role
    final_active = body.is_active if body.is_active is not None else user.is_active
    is_active_founder_now = user.role == "founder" and user.is_active
    stays_active_founder = final_role == "founder" and final_active
    if is_active_founder_now and not stays_active_founder and _active_founder_count(db, current_user.org_id) <= 1:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="This is the only founder account. Promote someone else to founder first.",
        )

    if body.role is not None:
        if body.role is Role.founder and current_user.role != Role.founder:
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Only a founder can grant the founder role")
        user.role = body.role.value
    deactivated = False
    if body.is_active is not None:
        if user.id == current_user.id and body.is_active is False:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Cannot deactivate your own account")
        deactivated = body.is_active is False and user.is_active is True
        user.is_active = body.is_active

    # --- Identity fields -----------------------------------------------------
    # users.email and users.phone are GLOBALLY unique (see models.User), not
    # unique-per-org, so both clash checks must span every org — scoping them to
    # current_user.org_id would pass the check and then blow up on the DB
    # constraint at commit. Same shape as invite_member's pre-checks above.
    changed: List[str] = []
    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="name cannot be blank")
        if name != user.name:
            user.name = name
            changed.append("name")

    if body.email is not None:
        email = body.email.strip().lower()
        if email != (user.email or "").lower():
            clash = (
                db.query(User)
                .execution_options(**_ALL_TENANTS)
                .filter(func.lower(User.email) == email, User.id != user.id)
                .first()
            )
            if clash is not None:
                if clash.org_id == current_user.org_id:
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        detail=f"{clash.name} on your team already uses this email address",
                    )
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    detail="This email is already registered to another account",
                )
            user.email = email
            changed.append("email")

    if body.phone is not None:
        # "" means "clear it", which is distinct from omitting the field
        # entirely (leave it alone) — see UpdateMemberRequest.phone.
        phone = body.phone.strip() or None
        if phone != user.phone:
            if phone is not None:
                clash = (
                    db.query(User)
                    .execution_options(**_ALL_TENANTS)
                    .filter(User.phone == phone, User.id != user.id)
                    .first()
                )
                if clash is not None:
                    if clash.org_id == current_user.org_id:
                        raise HTTPException(
                            status.HTTP_409_CONFLICT,
                            detail=f"{clash.name} on your team already uses this phone number",
                        )
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        detail="This phone number is already registered to another account",
                    )
            user.phone = phone
            changed.append("phone")

    try:
        db.commit()
    except IntegrityError:
        # The uniqueness pre-checks above are TOCTOU against this commit: two
        # founders editing two members to the same email both pass them and
        # race to UPDATE. The loser must get the same 409 as the non-racing
        # case, not an unhandled 500 — identical reasoning to invite_member.
        db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="This email or phone number is already registered.",
        )
    db.refresh(user)
    if changed:
        # An email change rewrites who can sign in as this person, so the
        # change is traceable in the logs even though the API returns 200 the
        # same way it does for a role tweak. Values are deliberately not
        # logged — only which fields moved.
        logger.info(
            "team.member_updated user_id=%s org_id=%s by_user=%s fields=%s",
            user.id, current_user.org_id, current_user.id, ",".join(changed),
        )
    if deactivated:
        # messaging.send() is a blocking HTTPS round-trip to Google. This
        # handler is sync (FastAPI runs it in its threadpool), so the call
        # blocks only this worker thread, never the event loop.
        send_push_to_user(
            db, user.id,
            title="Account deactivated",
            body="Your account has been deactivated by your founder",
            data={"type": "account_deactivated"},
        )
    metrics = _member_metrics_batch(db, [user.id])[user.id]
    return _to_member_response(user, metrics)


@router.post("/{user_id}/reset-password", response_model=InviteMemberResponse)
def reset_member_password(
    user_id: str,
    body: SetPasswordRequest = SetPasswordRequest(),
    current_user: User = Depends(require_permission("team:write")),
    db: Session = Depends(get_db),
):
    """Sets a team member's password when their temp password is lost, needs
    rotating, or the founder wants it to be something specific — same
    generation/response shape as invite_member, since the founder shares this
    new one manually the same way either way. body.new_password omitted/empty
    -> a random temp password is generated (the original behaviour); provided
    -> that exact value is used instead. Either way must_reset_password is set
    so the member still confirms it by logging in with it once."""
    user = db.query(User).filter(User.id == user_id, User.org_id == current_user.org_id).first()
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Team member not found")
    if user.role == "founder" and current_user.role != "founder":
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Only a founder can reset a founder's password")

    new_password = body.new_password or _generate_temp_password()
    user.hashed_password = hash_password(new_password)
    user.must_reset_password = True
    db.commit()
    db.refresh(user)
    # The new password itself never goes in the push payload — FCM isn't a
    # secure channel for it, and the founder already shares it out of band
    # (same as invite_member). This just tells the telecaller to expect it.
    # Blocking Firebase round-trip; sync handler, so it holds a threadpool
    # thread, not the event loop (see update_member).
    send_push_to_user(
        db, user.id,
        title="Password reset",
        body="Your founder reset your password — ask them for the new one",
        data={"type": "password_reset"},
    )

    metrics = _member_metrics_batch(db, [user.id])[user.id]
    return InviteMemberResponse(member=_to_member_response(user, metrics), temp_password=new_password)


@router.post("/{user_id}/notification", status_code=status.HTTP_200_OK)
def send_member_notification(
    user_id: str,
    body: SendNotificationRequest,
    current_user: User = Depends(require_permission("team:write")),
    db: Session = Depends(get_db),
):
    """Sends a founder-authored push to one active telecaller in their org."""
    user = (
        db.query(User)
        .filter(
            User.id == user_id,
            User.org_id == current_user.org_id,
            User.role == "telecaller",
        )
        .first()
    )
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Telecaller not found")
    if not user.is_active:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="This telecaller account is inactive")
    if not user.fcm_token:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="No device is registered. Ask the telecaller to open the app and sign in first.",
        )

    title = body.title.strip()
    message = body.message.strip()
    if not title or not message:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Title and message are required")

    # Blocking Firebase round-trip; sync handler, so the founder waits on a
    # threadpool thread and the event loop keeps serving everyone else.
    sent = send_push_to_user(
        db,
        user.id,
        title=title,
        body=message,
        data={"type": "founder_message", "sender_id": current_user.id},
    )
    if not sent:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Firebase could not deliver this notification. Check the production Firebase configuration and try again.",
        )

    logger.info(
        "founder push sent org_id=%s sender_id=%s recipient_id=%s",
        current_user.org_id,
        current_user.id,
        user.id,
    )
    return {"sent": True, "recipient_id": user.id, "recipient_name": user.name}
