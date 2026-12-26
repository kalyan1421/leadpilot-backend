"""Lead touchpoints — the non-call half of the lead timeline.

A call already has three tables behind it (`audio_calls`, `call_logs`,
`lead_analysis`). Everything else a telecaller does TO a lead — sharing a
WhatsApp message, sharing a brochure, leaving a note — had nowhere to live, so
the founder's timeline could only ever show calls and the work in between was
invisible.

Why a service rather than inserts at each call site: `lead_touchpoints` is
written by several features that ship in different waves (R8 WhatsApp shares
now; R13 file shares, notes and SMS later). If each one inserts its own rows
there will be three spellings of `kind`, three opinions on which timestamp
means "when it happened", and a timeline that has to special-case all of them.
One writer and one reader keeps the timeline a single source of truth.

HONESTY CONSTRAINT (read `LeadTouchpoint`'s docstring in app/models.py first)
----------------------------------------------------------------------------
`whatsapp_shared` is named for exactly what we know: the telecaller opened
WhatsApp with the message prepared. On a `wa.me` deep link (locked decision D4)
there is no API acknowledgement, no delivery receipt and no read receipt — we
cannot know the human pressed the button. Every kind here is therefore named
"…_shared", never "…_sent", and nothing in this module may introduce a field
that implies a receipt we do not have. A count labelled "Sent" would be read as
a delivery metric by the founder paying for it, and it would be wrong.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy.orm import Session

from app.models import LeadTouchpoint

logger = logging.getLogger(__name__)

# The kind vocabulary. Kept here (not as free strings at the call sites) so a
# typo is an ImportError at the call site rather than a row that silently never
# matches a timeline filter.
KIND_WHATSAPP_SHARED = "whatsapp_shared"   # WhatsApp opened with a message prepared
KIND_SMS_SHARED = "sms_shared"             # same deal on the SMS transport
KIND_FILE_SHARED = "file_shared"           # a brochure/price list/location link handed over
KIND_FILE_OPENED = "file_opened"           # the prospect opened OUR link — the one thing we can prove
KIND_NOTE = "note"                         # a human note on the lead, incl. "needs review" flags
KIND_AUTOMATION = "automation"             # a founder's rule ran; `extra` says which and what it did

TOUCHPOINT_KINDS = frozenset(
    {KIND_WHATSAPP_SHARED, KIND_SMS_SHARED, KIND_FILE_SHARED, KIND_FILE_OPENED, KIND_NOTE, KIND_AUTOMATION}
)
#: What people did, as opposed to what a rule did.
HUMAN_KINDS = TOUCHPOINT_KINDS - {KIND_AUTOMATION}

#: Kinds that record an OUTBOUND attempt whose receipt we do not have. Anything
#: counting these must say "shared". `file_opened` is deliberately absent: that
#: one is a real, observed event, because the link is ours.
OPTIMISTIC_KINDS = frozenset({KIND_WHATSAPP_SHARED, KIND_SMS_SHARED, KIND_FILE_SHARED})


def record_touchpoint(
    db: Session,
    *,
    org_id: str,
    lead_id: str,
    kind: str,
    user_id: Optional[str] = None,
    channel: Optional[str] = None,
    summary: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
    template_id: Optional[str] = None,
    occurred_at: Optional[datetime] = None,
) -> LeadTouchpoint:
    """Stage one timeline row. Flushed, NOT committed.

    Commit-free for the same reason `add_notification` is (app/utils/
    notifications.py): the touchpoint and the business event that caused it
    must land in one transaction, so a failed share can never leave a timeline
    entry claiming it happened. Flushed rather than merely added so the caller
    can return the row's id in its response without a second round trip.
    """
    if kind not in TOUCHPOINT_KINDS:
        # A programming error, not a user error — fail loudly rather than
        # writing a row no reader will ever match.
        raise ValueError(f"unknown touchpoint kind {kind!r}; add it to TOUCHPOINT_KINDS")

    row = LeadTouchpoint(
        id=str(uuid.uuid4()),
        org_id=org_id,
        lead_id=lead_id,
        user_id=user_id,
        kind=kind,
        channel=channel,
        summary=summary,
        extra=extra,
        template_id=template_id,
        # `occurred_at` is when the thing HAPPENED; `created_at` is when we
        # heard about it. They diverge whenever the mobile app syncs an action
        # taken offline, and the timeline must order by the former.
        occurred_at=occurred_at or datetime.now(timezone.utc),
    )
    db.add(row)
    db.flush()
    return row


def touchpoints_for_lead(
    db: Session,
    *,
    org_id: str,
    lead_id: str,
    kinds: Optional[Iterable[str]] = None,
    limit: int = 100,
) -> List[LeadTouchpoint]:
    """This lead's timeline rows, newest first, org-scoped.

    `org_id` is passed explicitly even though the tenant hook (app/db/
    tenancy.py) already filters org-scoped models: this function is meant to be
    callable from workers and scripts that open their own session, where no
    tenant is set and the hook is a no-op.
    """
    query = db.query(LeadTouchpoint).filter(
        LeadTouchpoint.org_id == org_id,
        LeadTouchpoint.lead_id == lead_id,
    )
    if kinds is not None:
        kinds = list(kinds)
        if not kinds:
            return []
        query = query.filter(LeadTouchpoint.kind.in_(kinds))
    return query.order_by(LeadTouchpoint.occurred_at.desc()).limit(limit).all()


def timeline_payload(rows: Iterable[LeadTouchpoint]) -> List[Dict[str, Any]]:
    """Serialise touchpoints for a timeline response.

    The key is `shared_at`, not `sent_at`: see the module docstring. This is
    the shape the founder lead-detail timeline should merge with its call
    touchpoints when it picks these up — one shape, defined once, so the two
    apps cannot drift into disagreeing about what a share is.
    """
    return [
        {
            "id": row.id,
            "kind": row.kind,
            "channel": row.channel,
            "summary": row.summary,
            "template_id": row.template_id,
            "user_id": row.user_id,
            "shared_at": row.occurred_at.isoformat() if row.occurred_at else None,
            "extra": row.extra,
            # Stated on every row rather than left to each UI to remember. On
            # this transport an outbound touchpoint is an optimistic record:
            # we saw the message prepared, nothing acknowledged it afterwards.
            "confirmed": row.kind not in OPTIMISTIC_KINDS,
        }
        for row in rows
    ]
