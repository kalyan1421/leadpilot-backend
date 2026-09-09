"""Cross-call intelligence routes: inbox, lead create/dedupe, memory bubbles,
pre-call brief, telecaller score, UI-string translation.

Mounted at `/api` (not `/api/calls`) so these never collide with the dynamic
`/api/calls/{call_id}` routes. Registration ORDER is load-bearing:
`/api/leads/dedupe` must be registered before dashboard's `/api/leads/{lead_id}`
(app/main.py includes this router first). Every handler is a thin shell over
app.services — validate, resolve the caller, one service call, return.

Handlers are plain `def`: FastAPI runs them in its threadpool, the tenant
ContextVar set by the async auth dependency is copied into that thread, and
the synchronous SQLAlchemy work no longer blocks the event loop.
"""

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.auth import get_current_user as _get_current_user
from app.database import get_db
from app.services import leads_intel, memory

intel_router = APIRouter(prefix="/api", tags=["intelligence"])

MAX_TRANSLATE_TEXTS = 200


@intel_router.get("/memory/{contact_key}", status_code=status.HTTP_200_OK)
def get_memory_bubble(
    contact_key: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """The stored memory bubble for a contact (404 outside the caller's leads)."""
    return memory.get_memory_bubble(db, current_user, contact_key)


@intel_router.post("/memory/{contact_key}/rebuild", status_code=status.HTTP_200_OK)
def rebuild_memory_bubble(
    contact_key: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Force-rebuild a contact's memory bubble from all their analysed calls."""
    return memory.rebuild_memory_bubble(db, current_user, contact_key)


@intel_router.get("/inbox", status_code=status.HTTP_200_OK)
def get_inbox(
    bucket: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """One card per contact + header stats; `?bucket=` filters the Figma chips."""
    return leads_intel.inbox(db, current_user, bucket)


@intel_router.get("/leads/dedupe", status_code=status.HTTP_200_OK)
def dedupe_lead(
    phone: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Duplicate check for the Add Outbound Lead screen. Registered BEFORE
    dashboard's /leads/{lead_id} so 'dedupe' is not captured as a lead id."""
    return leads_intel.dedupe(db, current_user, phone)


@intel_router.post("/leads", status_code=status.HTTP_201_CREATED)
def create_lead(
    payload: Dict[str, Any],
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Create a lead ('Save Lead'). 409 on a duplicate number, revives an
    archived lead in place; provenance is stamped from the caller, never the body."""
    return leads_intel.create_lead(db, current_user, payload)


async def get_lead_detail_for_telecaller(contact_key: str, db: Session, current_user) -> Dict[str, Any]:
    """The mobile Lead Detail payload. NOT a route of its own: dashboard's
    `GET /api/leads/{lead_id}` dispatches here for telecallers, because the two
    response contracts (mobile, founder web) share one URL and FastAPI resolves
    overlapping path shapes by registration order (see that route's docstring).
    Kept `async` because dashboard.py awaits it."""
    return leads_intel.lead_detail_for_telecaller(contact_key, db, current_user)


@intel_router.post("/leads/{contact_key}/pre-call-brief/rebuild", status_code=status.HTTP_200_OK)
def rebuild_precall_brief(
    contact_key: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Force-regenerate the pre-call brief; the previous one stays in hand
    while the job runs (poll lead detail until status is 'ready')."""
    return memory.rebuild_precall_brief(db, current_user, contact_key)


@intel_router.get("/telecaller/score", status_code=status.HTTP_200_OK)
def get_telecaller_score(
    window_days: int = 7,
    scope: str = "me",
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Rolling performance + trend (the Score tab). scope=me|team."""
    return leads_intel.telecaller_score_for(db, current_user, window_days=window_days, scope=scope)


@intel_router.post("/translate", status_code=status.HTTP_200_OK)
def translate_texts(payload: Dict[str, Any], current_user=Depends(_get_current_user)):
    """Translate a batch of UI strings (the "View English" toggle).
    Body: {"texts": [...], "target": "en"} -> {"texts": [...]} index-aligned."""
    from app.utils.translation import translate_strings

    texts = payload.get("texts") or []
    target = payload.get("target") or "en"
    if not isinstance(texts, list) or not texts:
        return {"texts": []}
    if len(texts) > MAX_TRANSLATE_TEXTS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=f"Too many texts in one request (max {MAX_TRANSLATE_TEXTS})")
    return {"texts": translate_strings([str(t) for t in texts], target)}
