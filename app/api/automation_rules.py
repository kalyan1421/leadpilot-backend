"""Founder CRUD for ordered automation rules — assignment AND preset automations share one table and one evaluator.

Skeleton registered up front so router wiring lives in exactly one place and
feature work never has to touch app/main.py. Handlers are added by the
feature that owns this module.

WHAT THESE ENDPOINTS ARE FOR
----------------------------
A rule is an ordered `match -> act` row (see `AutomationRule`). Order is
semantics — the evaluator takes the FIRST match and stops — so `position` is
edited through its own `/reorder` call rather than as a field on one rule,
which is the only way to move a rule without transiently duplicating a
position and changing which rule wins mid-edit.

Everything is validated by `app.services.automation.validate_rule` rather than
by the request schema, because the checks that matter are not shape checks:
they need the org's telecaller list (you cannot route to someone else's
employee), the percentages have to add to 100, and a rule whose action raises
its own trigger has to be refused before it is ever saved. A pydantic model
cannot see the database; this validation can.

Gated on `org:write` (founder/admin) like the rest of org configuration —
routing policy is org configuration, not lead data.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.auth import require_permission
from app.database import get_db
from app.models import AutomationRule, LeadAssignmentChange, User
from app.services import automation_run
from app.services.automation import RUNNABLE_ACTIONS, RuleValidationError, validate_rule

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/automation-rules", tags=["automation_rules"])


# Request bodies live here, not in app/schemas_*.py: `match`, `action` and
# `guards` are deliberately open JSON whose real contract is enforced in the
# service layer (see module docstring), so a typed schema here would be a
# second, weaker copy of that contract rather than the contract itself.
class RuleCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    trigger: str = "lead_created"
    match: Optional[Dict[str, Any]] = None
    action: Dict[str, Any]
    guards: Optional[Dict[str, Any]] = None
    enabled: bool = True


class RuleUpdateRequest(BaseModel):
    """Every field optional: the rules UI sends only what changed, and the
    enable/disable toggle is a one-field PATCH of `enabled`."""

    name: Optional[str] = Field(None, min_length=1, max_length=160)
    trigger: Optional[str] = None
    match: Optional[Dict[str, Any]] = None
    action: Optional[Dict[str, Any]] = None
    guards: Optional[Dict[str, Any]] = None
    enabled: Optional[bool] = None


class RuleReorderRequest(BaseModel):
    ids: List[str] = Field(min_length=1)


def _rule_json(rule: AutomationRule) -> Dict[str, Any]:
    return {
        "id": rule.id,
        "name": rule.name,
        "enabled": rule.enabled,
        "position": rule.position,
        "trigger": rule.trigger,
        "match": rule.match,
        "action": rule.action,
        "guards": rule.guards,
        "created_at": rule.created_at.isoformat() if rule.created_at else None,
        "updated_at": rule.updated_at.isoformat() if rule.updated_at else None,
        # False for an action type nothing carries out yet, so no screen can
        # show it as working.
        "runs": (rule.action or {}).get("type") in ("assign", *RUNNABLE_ACTIONS),
    }


def _org_rules(db: Session, org_id: str) -> List[AutomationRule]:
    return (
        db.query(AutomationRule)
        .filter(AutomationRule.org_id == org_id)
        .order_by(AutomationRule.position.asc(), AutomationRule.id.asc())
        .all()
    )


def _get_rule(db: Session, org_id: str, rule_id: str) -> AutomationRule:
    rule = (
        db.query(AutomationRule)
        .filter(AutomationRule.id == rule_id, AutomationRule.org_id == org_id)
        .first()
    )
    if rule is None:
        # 404 for another org's rule id too — never confirm it exists.
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Rule not found")
    return rule


def _validated(db: Session, org_id: str, *, trigger: str, match, action, guards) -> Dict[str, Any]:
    try:
        return validate_rule(db, org_id, trigger=trigger, match=match, action=action, guards=guards)
    except RuleValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.get("", status_code=status.HTTP_200_OK)
def list_rules(
    current_user: User = Depends(require_permission("org:write")),
    db: Session = Depends(get_db),
):
    """Every rule in evaluation order, enabled or not — a disabled rule is
    still part of the list the founder is reasoning about."""
    return {"rules": [_rule_json(r) for r in _org_rules(db, current_user.org_id)]}


@router.get("/presets")
def list_presets(current_user: User = Depends(require_permission("org:write"))):
    """The ready-made automations, with the settings each one asks for."""
    return {"presets": automation_run.PRESETS}


@router.get("/runs")
def list_runs(
    limit: int = Query(50, ge=1, le=200),
    current_user: User = Depends(require_permission("org:write")),
    db: Session = Depends(get_db),
):
    """What the automations did in the last 30 days, and what they skipped."""
    return automation_run.recent_runs(db, current_user.org_id, limit=limit)


@router.post("", status_code=status.HTTP_201_CREATED)
def create_rule(
    body: RuleCreateRequest,
    current_user: User = Depends(require_permission("org:write")),
    db: Session = Depends(get_db),
):
    """New rules append to the END of the list. A new rule that silently took
    priority over everything already tuned would change routing the moment it
    was saved; making it last means saving it is safe and promoting it is a
    deliberate second action (`/reorder`)."""
    clean = _validated(
        db, current_user.org_id,
        trigger=body.trigger, match=body.match, action=body.action, guards=body.guards,
    )
    last = (
        db.query(func.max(AutomationRule.position))
        .filter(AutomationRule.org_id == current_user.org_id)
        .scalar()
    )
    rule = AutomationRule(
        id=str(uuid.uuid4()),
        org_id=current_user.org_id,
        name=body.name.strip(),
        enabled=body.enabled,
        position=(last + 1) if last is not None else 0,
        trigger=clean["trigger"],
        match=clean["match"],
        action=clean["action"],
        guards=clean["guards"],
        created_by=current_user.id,
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    logger.info("automation rule created org=%s rule=%s trigger=%s", current_user.org_id, rule.id, rule.trigger)
    return _rule_json(rule)


@router.patch("/{rule_id}", status_code=status.HTTP_200_OK)
def update_rule(
    rule_id: str,
    body: RuleUpdateRequest,
    current_user: User = Depends(require_permission("org:write")),
    db: Session = Depends(get_db),
):
    """Edit or enable/disable one rule.

    The whole rule is re-validated even on a one-field PATCH: changing only
    the trigger can turn a previously legal action into a self-triggering
    loop, so validating just the changed field would let exactly the case
    loop protection exists for slip through.
    """
    rule = _get_rule(db, current_user.org_id, rule_id)
    updates = body.model_dump(exclude_unset=True)

    if {"trigger", "match", "action", "guards"} & set(updates):
        clean = _validated(
            db, current_user.org_id,
            trigger=updates.get("trigger", rule.trigger),
            match=updates["match"] if "match" in updates else rule.match,
            action=updates["action"] if "action" in updates else rule.action,
            guards=updates["guards"] if "guards" in updates else rule.guards,
        )
        rule.trigger = clean["trigger"]
        rule.match = clean["match"]
        rule.action = clean["action"]
        rule.guards = clean["guards"]
    if "name" in updates and updates["name"]:
        rule.name = updates["name"].strip()
    if "enabled" in updates:
        rule.enabled = bool(updates["enabled"])

    db.commit()
    db.refresh(rule)
    return _rule_json(rule)


@router.post("/reorder", status_code=status.HTTP_200_OK)
def reorder_rules(
    body: RuleReorderRequest,
    current_user: User = Depends(require_permission("org:write")),
    db: Session = Depends(get_db),
):
    """Rewrite the evaluation order from a complete list of rule ids.

    Complete, not partial, deliberately: with first-match-wins semantics a
    partial reorder leaves the unnamed rules at positions that may now
    interleave the named ones, and "which rule wins?" becomes a question about
    what the client happened to send. Refusing an incomplete list keeps the
    order something the founder chose rather than something that emerged.
    """
    rules = _org_rules(db, current_user.org_id)
    known = {r.id for r in rules}
    requested = list(dict.fromkeys(body.ids))
    if len(requested) != len(body.ids):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="ids contains a duplicate")
    if set(requested) != known:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="ids must name every rule in this organisation, exactly once",
        )
    by_id = {r.id: r for r in rules}
    for position, rule_id in enumerate(requested):
        by_id[rule_id].position = position
    db.commit()
    return {"rules": [_rule_json(r) for r in _org_rules(db, current_user.org_id)]}


@router.delete("/{rule_id}", status_code=status.HTTP_200_OK)
def delete_rule(
    rule_id: str,
    current_user: User = Depends(require_permission("org:write")),
    db: Session = Depends(get_db),
):
    """Hard delete, unlike a lead's archive. What the rule already did stays in
    `lead_assignment_changes`, no longer pointing at it: that column is a real
    foreign key, so Postgres refuses the delete while any row still does."""
    rule = _get_rule(db, current_user.org_id, rule_id)
    db.query(LeadAssignmentChange).filter(
        LeadAssignmentChange.org_id == current_user.org_id, LeadAssignmentChange.rule_id == rule.id,
    ).update({LeadAssignmentChange.rule_id: None}, synchronize_session=False)
    db.delete(rule)
    db.commit()
    return {"deleted": rule_id}
