"""Client records — the clinic's service list, and what each client actually received.

Two things live here because they're one feature:

  * `/api/services`               the org's treatment list, managed by the founder
  * `/api/leads/{id}/visits`      a client's visit history

A CLIENT is a Lead with `client_since` set (see Lead.client_since) — not a
separate entity — so visits hang off the lead and the person keeps one record
carrying their phone number, calls, recordings and memory bubble.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.auth import get_current_user, require_permission
from app.database import get_db
from app.services import appointments as appt
from app.models import (
    ClientPackage,
    ClientVisit,
    ClientVisitService,
    Lead,
    Organization,
    OrgService,
    User,
)

logger = logging.getLogger(__name__)

services_router = APIRouter(prefix="/api/services", tags=["client-records"])
visits_router = APIRouter(prefix="/api", tags=["client-records"])


# ---------------------------------------------------------------------------
# Service list
# ---------------------------------------------------------------------------

def _service_json(s: OrgService) -> Dict[str, Any]:
    return {
        "id": s.id,
        "name": s.name,
        "default_price": s.default_price,
        "category": s.category,
        "is_active": s.is_active,
    }


@services_router.get("", status_code=status.HTTP_200_OK)
def list_services(
    include_inactive: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The org's treatments.

    Readable by ANY authenticated role, not just founders: the telecaller app
    needs it to show what a client has had, and the visit form needs it to
    offer choices. Writing is founder-only (below).

    Retired services are excluded by default — they shouldn't clutter the
    picker — but the settings screen asks for them so they can be brought back.
    """
    q = db.query(OrgService).filter(OrgService.org_id == current_user.org_id)
    if not include_inactive:
        q = q.filter(OrgService.is_active == True)  # noqa: E712
    services = q.order_by(OrgService.category.asc(), OrgService.name.asc()).all()
    return {"services": [_service_json(s) for s in services]}


def _validated_price(value: Any, field: str = "default_price") -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        price = int(value)
    except (TypeError, ValueError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"{field} must be a whole number")
    if price < 0:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"{field} must not be negative")
    return price


@services_router.post("", status_code=status.HTTP_201_CREATED)
def create_service(
    body: Dict[str, Any],
    current_user: User = Depends(require_permission("clients:write")),
    db: Session = Depends(get_db),
):
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Service name is required")

    service = OrgService(
        id=str(uuid.uuid4()),
        org_id=current_user.org_id,
        name=name,
        default_price=_validated_price(body.get("default_price")),
        category=(body.get("category") or "").strip() or None,
        is_active=True,
    )
    db.add(service)
    try:
        db.commit()
    except IntegrityError:
        # uq_org_services_org_name. Told plainly rather than as a 500 — and the
        # duplicate may be a RETIRED service, which is why the message points
        # at reactivating rather than just "already exists".
        db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f'"{name}" is already on your service list. If you don\'t see it, it may be retired — show retired services to bring it back.',
        )
    db.refresh(service)
    return _service_json(service)


@services_router.post("/import-from-profile", status_code=status.HTTP_200_OK)
def import_services_from_profile(
    current_user: User = Depends(require_permission("clients:write")),
    db: Session = Depends(get_db),
):
    """Pull the treatments already listed on the Organisation Profile into this
    priced list.

    The org profile's "Services Offered" is a knowledge-base field the AI reads;
    this list is what visits are logged against. They were being typed twice.
    Names already present (case-insensitively, retired ones included) are
    skipped rather than duplicated — running this twice is a no-op.
    """
    org = db.query(Organization).filter(Organization.id == current_user.org_id).first()
    profile_services = org.services if org and isinstance(org.services, list) else []

    existing = {
        name.lower()
        for (name,) in db.query(OrgService.name).filter(OrgService.org_id == current_user.org_id)
    }

    created: List[str] = []
    skipped: List[str] = []
    for raw in profile_services:
        name = str(raw or "").strip()
        if not name:
            continue
        if name.lower() in existing:
            skipped.append(name)
            continue
        db.add(
            OrgService(
                id=str(uuid.uuid4()),
                org_id=current_user.org_id,
                name=name,
                # No price on the profile list — the founder fills these in
                # after, rather than the import inventing figures.
                default_price=None,
                is_active=True,
            )
        )
        existing.add(name.lower())
        created.append(name)

    db.commit()
    logger.info(
        "org_services.imported_from_profile org_id=%s by_user=%s created=%s skipped=%s",
        current_user.org_id, current_user.id, len(created), len(skipped),
    )
    return {
        "created": created,
        "skipped": skipped,
        "available": len(profile_services),
    }


@services_router.patch("/{service_id}", status_code=status.HTTP_200_OK)
def update_service(
    service_id: str,
    body: Dict[str, Any],
    current_user: User = Depends(require_permission("clients:write")),
    db: Session = Depends(get_db),
):
    """Rename, reprice, recategorise or retire a service.

    Renaming does NOT rewrite history: past visits carry their own snapshot of
    the name (ClientVisitService.service_name), so what was done last year keeps
    saying what it said.
    """
    service = (
        db.query(OrgService)
        .filter(OrgService.id == service_id, OrgService.org_id == current_user.org_id)
        .first()
    )
    if service is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Service not found")

    editable = {"name", "default_price", "category", "is_active"}
    unknown = set(body) - editable
    if unknown:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Unsupported field(s): {sorted(unknown)}")

    if "name" in body:
        name = (body["name"] or "").strip()
        if not name:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Service name cannot be blank")
        service.name = name
    if "default_price" in body:
        service.default_price = _validated_price(body["default_price"])
    if "category" in body:
        service.category = (body["category"] or "").strip() or None
    if "is_active" in body:
        if not isinstance(body["is_active"], bool):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="is_active must be true or false")
        service.is_active = body["is_active"]

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Another service already uses that name.")
    db.refresh(service)
    return _service_json(service)


# ---------------------------------------------------------------------------
# Visits
# ---------------------------------------------------------------------------

def _load_client_lead(db: Session, lead_id: str, current_user: User) -> Lead:
    """The lead these visits belong to, with the same access rules the rest of
    the lead endpoints use."""
    from app.api.calls import _scoping_active

    lead = (
        db.query(Lead)
        .filter(Lead.id == lead_id, Lead.org_id == current_user.org_id)
        .first()
    )
    if lead is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Lead not found")
    # 404 rather than 403 under strict scoping, so the response doesn't confirm
    # the lead exists under someone else's ownership — same as get_lead_detail.
    if _scoping_active(current_user) and lead.assigned_to != current_user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Lead not found")
    return lead


def _visit_json(v: ClientVisit, user_names: Dict[str, str]) -> Dict[str, Any]:
    return {
        "id": v.id,
        # R14: a row is either an attended visit or a booking. Always say which.
        "status": v.status,
        "scheduled_at": v.scheduled_at.isoformat() if v.scheduled_at else None,
        "visited_at": v.visited_at.isoformat() if v.visited_at else None,
        "amount": v.amount,
        "notes": v.notes,
        "logged_by": user_names.get(v.created_by),
        "services": [
            {
                "id": s.id,
                "service_id": s.service_id,
                "name": s.service_name,
                "price": s.price,
                # Set when this session came out of a prepaid package rather
                # than being paid for on the day.
                "package_id": s.package_id,
            }
            for s in v.services
        ],
    }


def _package_json(p: ClientPackage, used: int) -> Dict[str, Any]:
    remaining = max(0, (p.total_sessions or 0) - used)
    return {
        "id": p.id,
        "service_id": p.service_id,
        "service_name": p.service_name,
        "total_sessions": p.total_sessions,
        "sessions_used": used,
        "sessions_remaining": remaining,
        # The question reception is actually asked, answered directly rather
        # than left as arithmetic on the client.
        "is_exhausted": remaining == 0,
        "amount": p.amount,
        "purchased_at": p.purchased_at.isoformat() if p.purchased_at else None,
        "notes": p.notes,
    }


def _visits_payload(db: Session, lead: Lead) -> Dict[str, Any]:
    """A client's whole visit history, their packages, and the totals the
    Client tab shows."""
    rows = (
        db.query(ClientVisit)
        .filter(ClientVisit.lead_id == lead.id, ClientVisit.org_id == lead.org_id)
        .order_by(ClientVisit.visited_at.desc())
        .all()
    )
    # R14 audit: history, money, first/last visit and package usage come from
    # ATTENDED rows only. A booking is not history, carries no money, and must
    # not push last_visit_at into the future (that would silence recall).
    visits = [v for v in rows if v.status == appt.ATTENDED]
    bookings = sorted(
        (v for v in rows if v.status != appt.ATTENDED),
        key=lambda v: v.scheduled_at or v.visited_at,
    )
    user_ids = {v.created_by for v in rows if v.created_by}
    user_names = (
        {u.id: u.name for u in db.query(User).filter(User.id.in_(user_ids))} if user_ids else {}
    )

    packages = (
        db.query(ClientPackage)
        .filter(ClientPackage.lead_id == lead.id, ClientPackage.org_id == lead.org_id)
        .order_by(ClientPackage.purchased_at.desc())
        .all()
    )
    # Sessions used is DERIVED from the line items pointing at each package,
    # never stored — so deleting a visit hands the session back automatically
    # instead of leaving a counter that drifts out of step with reality.
    used_by_package: Dict[str, int] = {}
    for v in visits:
        for line in v.services:
            if line.package_id:
                used_by_package[line.package_id] = used_by_package.get(line.package_id, 0) + 1

    return {
        "visits": [_visit_json(v, user_names) for v in visits],
        "visit_count": len(visits),
        # Upcoming and closed-out bookings (scheduled, confirmed, no-show,
        # cancelled), oldest first. Never counted in the figures below.
        "appointments": [_visit_json(v, user_names) for v in bookings],
        "packages": [_package_json(p, used_by_package.get(p.id, 0)) for p in packages],
        # Real money received — deliberately NOT Lead.deal_value, which is a
        # single figure captured once at conversion and says nothing about
        # repeat business.
        #
        # A package's price is counted ONCE, here, at purchase. Sessions drawn
        # from it carry no amount of their own, so a 6-session package neither
        # counts six times nor reads as five free visits.
        "lifetime_value": sum(v.amount or 0 for v in visits) + sum(p.amount or 0 for p in packages),
        "first_visit_at": visits[-1].visited_at.isoformat() if visits else None,
        "last_visit_at": visits[0].visited_at.isoformat() if visits else None,
    }


@visits_router.get("/leads/{lead_id}/visits", status_code=status.HTTP_200_OK)
def list_visits(
    lead_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return _visits_payload(db, _load_client_lead(db, lead_id, current_user))


def _parse_visited_at(raw: Any) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="visited_at must be an ISO date")
    # A date-only value ("2026-09-06") parses naive; stamp it UTC so it can be
    # compared and sorted against everything else in the table.
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _apply_services(
    db: Session, visit: ClientVisit, org_id: str, raw_services: Any, lead_id: str
) -> None:
    """Replace a visit's line items from the request.

    Each entry is `{service_id?, name?, price?}`. A `service_id` is resolved
    against the org's list and its name SNAPSHOTTED onto the row; a bare name
    is accepted too, so the form isn't blocked when a treatment hasn't been
    added to the list yet.
    """
    if raw_services is None:
        return
    if not isinstance(raw_services, list):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="services must be a list")

    visit.services.clear()
    db.flush()

    for entry in raw_services:
        if not isinstance(entry, dict):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Each service must be an object")
        service_id = (entry.get("service_id") or "").strip() or None
        name = (entry.get("name") or "").strip()
        price = _validated_price(entry.get("price"), field="price")
        package_id = (entry.get("package_id") or "").strip() or None

        if service_id:
            source = (
                db.query(OrgService)
                .filter(OrgService.id == service_id, OrgService.org_id == org_id)
                .first()
            )
            if source is None:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="One of the services isn't on your service list",
                )
            name = name or source.name
            if price is None:
                price = source.default_price
        if package_id:
            # Scoped to the LEAD, not just the org. An org-only check would let
            # one client's visit silently spend another client's prepaid
            # sessions — the money is already banked, so nothing would look
            # wrong until someone ran out early.
            pkg = (
                db.query(ClientPackage)
                .filter(
                    ClientPackage.id == package_id,
                    ClientPackage.org_id == org_id,
                    ClientPackage.lead_id == lead_id,
                )
                .first()
            )
            if pkg is None:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="That package doesn't belong to this client",
                )
            name = name or pkg.service_name
            # A session drawn from a package was already paid for at purchase.
            # Carrying a price here would double-count it in lifetime value.
            price = None

        if not name:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Each service needs a name")

        visit.services.append(
            ClientVisitService(
                id=str(uuid.uuid4()),
                service_id=service_id,
                service_name=name,
                price=price,
                package_id=package_id,
            )
        )


@visits_router.post("/leads/{lead_id}/visits", status_code=status.HTTP_201_CREATED)
def create_visit(
    lead_id: str,
    body: Dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Log a visit against a client."""
    lead = _load_client_lead(db, lead_id, current_user)
    if lead.client_since is None:
        # Visits are an after-sale record. Silently accepting one for a lead
        # who was never converted would leave a "client" with visits and no
        # client status, invisible on the Clients page.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"{lead.name or 'This lead'} isn't a client yet — mark them as a client first.",
        )

    visit = ClientVisit(
        id=str(uuid.uuid4()),
        org_id=lead.org_id,
        lead_id=lead.id,
        status=appt.ATTENDED,
        visited_at=_parse_visited_at(body.get("visited_at")),
        amount=_validated_price(body.get("amount"), field="amount"),
        notes=(body.get("notes") or "").strip() or None,
        created_by=current_user.id,
    )
    db.add(visit)
    _apply_services(db, visit, lead.org_id, body.get("services") or [], lead.id)
    db.commit()
    logger.info(
        "client_visit.created lead_id=%s org_id=%s by_user=%s services=%s",
        lead.id, lead.org_id, current_user.id, len(visit.services),
    )
    return _visits_payload(db, lead)


@visits_router.patch("/visits/{visit_id}", status_code=status.HTTP_200_OK)
def update_visit(
    visit_id: str,
    body: Dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    visit = (
        db.query(ClientVisit)
        .filter(ClientVisit.id == visit_id, ClientVisit.org_id == current_user.org_id)
        .first()
    )
    if visit is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Visit not found")
    lead = _load_client_lead(db, visit.lead_id, current_user)

    if "status" in body:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Change a visit's status with POST /api/visits/{id}/status.",
        )
    if visit.status != appt.ATTENDED:
        # A booking holds no money and no treatments until it is attended.
        if "amount" in body or "services" in body or "visited_at" in body:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail="Mark this visit as attended before adding treatments or payment.",
            )
        if "scheduled_at" in body:
            appt.reschedule(visit, appt.parse_when(body["scheduled_at"], "scheduled_at"))
    elif "scheduled_at" in body:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="An attended visit can't be rescheduled.")

    if "visited_at" in body:
        visit.visited_at = _parse_visited_at(body["visited_at"])
    if "amount" in body:
        visit.amount = _validated_price(body["amount"], field="amount")
    if "notes" in body:
        visit.notes = (body["notes"] or "").strip() or None
    if "services" in body:
        _apply_services(db, visit, visit.org_id, body["services"], visit.lead_id)

    db.commit()
    return _visits_payload(db, lead)


@visits_router.delete("/visits/{visit_id}", status_code=status.HTTP_200_OK)
def delete_visit(
    visit_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Hard delete — a visit logged by mistake has no history worth keeping,
    unlike a lead (whose calls and recordings key off it)."""
    visit = (
        db.query(ClientVisit)
        .filter(ClientVisit.id == visit_id, ClientVisit.org_id == current_user.org_id)
        .first()
    )
    if visit is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Visit not found")
    lead = _load_client_lead(db, visit.lead_id, current_user)

    db.delete(visit)
    db.commit()
    logger.info(
        "client_visit.deleted visit_id=%s lead_id=%s by_user=%s",
        visit_id, lead.id, current_user.id,
    )
    return _visits_payload(db, lead)


# ---------------------------------------------------------------------------
# Appointments (R14)
# ---------------------------------------------------------------------------

@visits_router.post("/leads/{lead_id}/appointments", status_code=status.HTTP_201_CREATED)
def book_appointment(
    lead_id: str,
    body: Dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Book a visit or meeting. Works for prospects, not only clients.
    Body: {scheduled_at: ISO date-time, notes?}."""
    lead = _load_client_lead(db, lead_id, current_user)
    appt.book(
        db, lead, current_user,
        scheduled_at=appt.parse_when(body.get("scheduled_at"), "scheduled_at"),
        notes=body.get("notes"),
    )
    db.commit()
    return _visits_payload(db, lead)


@visits_router.post("/visits/{visit_id}/status", status_code=status.HTTP_200_OK)
def change_visit_status(
    visit_id: str,
    body: Dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Log the outcome of a booking: confirmed, attended, no_show, cancelled.

    Marking attended is the ONE place a booking enters revenue: `amount` and
    `services` are accepted only here and only for attended. Illegal moves
    (e.g. cancelled -> attended) are a 409.
    """
    visit = (
        db.query(ClientVisit)
        .filter(ClientVisit.id == visit_id, ClientVisit.org_id == current_user.org_id)
        .first()
    )
    if visit is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Visit not found")
    lead = _load_client_lead(db, visit.lead_id, current_user)
    target = str(body.get("status") or "").strip()
    was = visit.status
    if target != appt.ATTENDED and ("amount" in body or "services" in body):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Payment and treatments can only be recorded when marking a visit attended.",
        )
    visited_at = _parse_visited_at(body["visited_at"]) if body.get("visited_at") else None
    appt.set_status(visit, lead, target, visited_at=visited_at)
    if target == appt.ATTENDED and was != appt.ATTENDED:
        visit.amount = _validated_price(body.get("amount"), field="amount")
        _apply_services(db, visit, lead.org_id, body.get("services") or [], lead.id)
    if "notes" in body:
        visit.notes = (body["notes"] or "").strip() or None
    db.commit()
    logger.info("appointment.status visit_id=%s %s->%s by_user=%s", visit.id, was, visit.status, current_user.id)
    return _visits_payload(db, lead)


@visits_router.get("/appointments", status_code=status.HTTP_200_OK)
def list_appointments(
    start: Optional[str] = None,
    end: Optional[str] = None,
    status_filter: Optional[str] = None,
    mine: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Bookings in a date range, soonest first. Telecallers always get only
    their own (leads they own or visits they booked); founders may pass
    `mine=true`. `status_filter` is a comma list, e.g. `scheduled,confirmed`."""
    from app.api.calls import _scoping_active

    statuses = [s for s in (status_filter or "").split(",") if s] or None
    if statuses and any(s not in appt.STATUSES for s in statuses):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unknown status in status_filter")
    is_telecaller = (current_user.role or "") == "telecaller"
    items = appt.list_appointments(
        db, current_user,
        start=appt.parse_when(start, "start") if start else None,
        end=appt.parse_when(end, "end") if end else None,
        statuses=statuses,
        only_mine=mine or is_telecaller or _scoping_active(current_user),
    )
    since = datetime.now(timezone.utc) - timedelta(days=30)
    return {"appointments": items, "last_30_days": appt.no_show_rate(db, current_user.org_id, since)}


# ---------------------------------------------------------------------------
# Packages
# ---------------------------------------------------------------------------

@visits_router.post("/leads/{lead_id}/packages", status_code=status.HTTP_201_CREATED)
def create_package(
    lead_id: str,
    body: Dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Record that a client bought a block of sessions.

    The amount is captured HERE, once, at purchase — sessions drawn from it
    later carry no price, so the package's value counts exactly once toward
    lifetime value.
    """
    lead = _load_client_lead(db, lead_id, current_user)
    if lead.client_since is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"{lead.name or 'This lead'} isn't a client yet — mark them as a client first.",
        )

    service_id = (body.get("service_id") or "").strip() or None
    name = (body.get("service_name") or body.get("name") or "").strip()
    if service_id:
        source = (
            db.query(OrgService)
            .filter(OrgService.id == service_id, OrgService.org_id == lead.org_id)
            .first()
        )
        if source is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="That service isn't on your service list",
            )
        name = name or source.name
    if not name:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="A package needs a treatment")

    try:
        total_sessions = int(body.get("total_sessions"))
    except (TypeError, ValueError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="total_sessions must be a whole number")
    if total_sessions < 1:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="A package needs at least one session")

    package = ClientPackage(
        id=str(uuid.uuid4()),
        org_id=lead.org_id,
        lead_id=lead.id,
        service_id=service_id,
        service_name=name,
        total_sessions=total_sessions,
        amount=_validated_price(body.get("amount"), field="amount"),
        purchased_at=_parse_visited_at(body.get("purchased_at")),
        notes=(body.get("notes") or "").strip() or None,
        created_by=current_user.id,
    )
    db.add(package)
    db.commit()
    logger.info(
        "client_package.created lead_id=%s org_id=%s by_user=%s sessions=%s",
        lead.id, lead.org_id, current_user.id, total_sessions,
    )
    return _visits_payload(db, lead)


@visits_router.patch("/packages/{package_id}", status_code=status.HTTP_200_OK)
def update_package(
    package_id: str,
    body: Dict[str, Any],
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    package = (
        db.query(ClientPackage)
        .filter(ClientPackage.id == package_id, ClientPackage.org_id == current_user.org_id)
        .first()
    )
    if package is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Package not found")
    lead = _load_client_lead(db, package.lead_id, current_user)

    if "total_sessions" in body:
        try:
            total = int(body["total_sessions"])
        except (TypeError, ValueError):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="total_sessions must be a whole number")
        used = (
            db.query(ClientVisitService)
            .filter(ClientVisitService.package_id == package.id)
            .count()
        )
        if total < used:
            # Refusing beats silently showing "-2 remaining", which is what a
            # blind assignment would produce.
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"{used} sessions have already been used, so the package can't be shortened below {used}.",
            )
        package.total_sessions = total
    if "amount" in body:
        package.amount = _validated_price(body["amount"], field="amount")
    if "purchased_at" in body:
        package.purchased_at = _parse_visited_at(body["purchased_at"])
    if "notes" in body:
        package.notes = (body["notes"] or "").strip() or None

    db.commit()
    return _visits_payload(db, lead)


@visits_router.delete("/packages/{package_id}", status_code=status.HTTP_200_OK)
def delete_package(
    package_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    package = (
        db.query(ClientPackage)
        .filter(ClientPackage.id == package_id, ClientPackage.org_id == current_user.org_id)
        .first()
    )
    if package is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Package not found")
    lead = _load_client_lead(db, package.lead_id, current_user)

    used = (
        db.query(ClientVisitService).filter(ClientVisitService.package_id == package.id).count()
    )
    if used:
        # Deleting would orphan those line items' FK and rewrite history that
        # already happened. Correcting the session count is the right move.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"{used} {'session has' if used == 1 else 'sessions have'} already been used from this package, so it can't be deleted.",
        )

    db.delete(package)
    db.commit()
    return _visits_payload(db, lead)
