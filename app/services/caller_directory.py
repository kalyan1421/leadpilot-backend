"""R10: what the phone needs to recognise a caller.

The app stores this and looks a ringing number up in it, because the card has
about a second to appear and must work with no signal. It holds the
telecaller's OWN leads only, whatever the org's scoping setting, so a
colleague's lead ringing by mistake shows nothing.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models import Lead, MemoryBubble, User
from app.utils.memory_bubble import normalize_phone

LINE_LENGTH = 90
LIMIT = 5000


def _line(lead: Lead, bubble: Optional[MemoryBubble]) -> Optional[str]:
    """One thing worth remembering: the latest promise, else the plan for the
    next call, else the summary, else why they enquired."""
    promises = [p for p in ((bubble.pending_commitments if bubble else None) or []) if isinstance(p, str) and p.strip()]
    text = (
        promises[-1] if promises
        else (bubble and (bubble.next_call_strategy or bubble.headline)) or lead.reason or ""
    )
    text = " ".join(text.split())
    if len(text) > LINE_LENGTH:
        text = text[: LINE_LENGTH - 1].rsplit(" ", 1)[0] + "…"
    return text or None


def build(db: Session, user: User) -> Dict[str, Any]:
    leads = (
        db.query(Lead)
        .filter(Lead.org_id == user.org_id, Lead.assigned_to == user.id, Lead.phone.isnot(None))
        .order_by(Lead.updated_at.desc()).limit(LIMIT).all()
    )
    bubbles = {
        b.contact_key: b
        for b in db.query(MemoryBubble).join(
            Lead, (Lead.contact_key == MemoryBubble.contact_key) & (Lead.org_id == MemoryBubble.org_id)
        ).filter(MemoryBubble.org_id == user.org_id, Lead.assigned_to == user.id)
    }
    entries: List[Dict[str, Any]] = []
    for lead in leads:
        digits = normalize_phone(lead.phone) or ""
        if len(digits) < 10:
            continue  # a short code would match the wrong people
        bubble = bubbles.get(lead.contact_key)
        entries.append({
            "digits": digits[-10:],
            "contact_key": lead.contact_key,
            "name": lead.name or lead.phone,
            "stage": lead.pipeline_stage,
            "verdict": bubble.running_verdict if bubble else None,
            "line": _line(lead, bubble),
            "is_client": lead.client_since is not None,
            "dnd": bool(lead.dnd),
        })
    return {"entries": entries}
