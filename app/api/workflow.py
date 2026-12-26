"""Calling-workflow routes: the telecaller's queue, and the founder's
escalations, digest and Ask page. Thin over app/services."""

from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.auth import get_current_user, require_permission, require_role
from app.database import get_db
from app.models import User
from app.services import ask as ask_service
from app.services import call_queue, caller_directory, digest, escalations

router = APIRouter(prefix="/api", tags=["workflow"])

_reader = require_permission("dashboard:read")
_founder = require_role("founder", "admin")


@router.get("/telecaller/queue")
def get_queue(limit: int = Query(100, ge=1, le=300), user: User = Depends(get_current_user),
              db: Session = Depends(get_db)):
    """The caller's own leads in calling order, each with the reason it is there."""
    return call_queue.build_queue(db, user, limit=limit)


@router.get("/telecaller/caller-directory")
def get_caller_directory(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The caller's own leads, small enough to keep on the phone for caller ID."""
    return caller_directory.build(db, user)


@router.get("/escalations")
def list_escalations(
    state: Literal["open", "closed", "all"] = "open",
    type: Optional[Literal["speed_to_lead", "missed_call", "rechurn_capped"]] = None,
    telecaller_id: Optional[str] = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    user: User = Depends(_reader),
    db: Session = Depends(get_db),
):
    return escalations.listing(db, user.org_id, state=state, kind=type, telecaller_id=telecaller_id,
                               skip=skip, limit=limit)


@router.post("/escalations/{escalation_id}/resolve")
def resolve_escalation(escalation_id: str, user: User = Depends(_founder), db: Session = Depends(get_db)):
    return escalations.resolve(db, user, escalation_id)


@router.get("/digest")
def get_digest(user: User = Depends(_reader), db: Session = Depends(get_db)):
    """The same figures the morning push carries, computed now."""
    return digest.compute(db, user.org_id)


class AskRequest(BaseModel):
    question: str = Field(min_length=2, max_length=300)


@router.get("/ask/suggestions")
def ask_suggestions(user: User = Depends(_founder)):
    return {"suggestions": ask_service.SUGGESTIONS}


@router.post("/ask")
def ask_question(body: AskRequest, user: User = Depends(_founder), db: Session = Depends(get_db)):
    return ask_service.ask(db, user.org_id, body.question)
