"""Who hears about leads that arrived from a pull-based source (Google Sheets).

The rules, per batch of rows handled in one sync:

- Each **new** lead pushes "New lead assigned" to its telecaller — the same push
  the webhook and manual entry send.
- Each **repeat enquiry** goes through `notify_re_enquiry()` (owner, or the
  founders when nobody owns it) — the same as the webhook.
- The founders/admins get **one** dashboard notification and one push for the
  whole batch ("3 new leads from Facebook sheet"). One per lead would turn a
  backlog of 200 rows into 200 pushes on the founder's phone.

Everything here is fail-soft: the leads are already committed, and a failed
notification must never roll them back or stop the next source syncing.
"""

from __future__ import annotations

import logging
from typing import Iterable, List

from sqlalchemy.orm import Session

from app.models import LeadSource, User
from app.services.leads_intel import LeadCreateStatus, notify_re_enquiry
from app.utils.notifications import add_notification

logger = logging.getLogger(__name__)

NOTIFICATION_TYPE = "lead_captured"
AUTOMATION_BATCH_MAX = 25


def _founder_ids(db: Session, org_id: str) -> List[str]:
    return [
        u.id
        for u in db.query(User).filter(
            User.org_id == org_id,
            User.role.in_(("founder", "admin")),
            User.is_active == True,  # noqa: E712
        )
    ]


def _run_automations(db: Session, outcomes: List) -> None:
    """A big batch is somebody's old list being connected, not people asking
    today, so it sets nothing off."""
    from app.services import automation_run  # local: avoids an import cycle

    if len(outcomes) > AUTOMATION_BATCH_MAX:
        logger.info("automations skipped for a batch of %d leads", len(outcomes))
        return
    for outcome in outcomes:
        automation_run.fire(
            db, outcome.lead,
            "re_enquiry" if outcome.status is LeadCreateStatus.RE_ENQUIRY else "lead_created")


def notify_captured_leads(db: Session, source: LeadSource, outcomes: Iterable, *, push=None) -> None:
    outcomes = list(outcomes)
    if push is None:
        from app.utils.push_notifications import send_push_to_user as push

    label = source.label or "a lead source"
    new_leads = []
    for outcome in outcomes:
        lead = outcome.lead
        if lead is None:
            continue
        try:
            if outcome.status is LeadCreateStatus.RE_ENQUIRY:
                notify_re_enquiry(db, lead, enquiry_count=outcome.enquiry_count,
                                  source=label, push=push)
                continue
            new_leads.append(lead)
            if outcome.notify_user_id:
                push(
                    db, outcome.notify_user_id,
                    title="New lead assigned",
                    body=f"{lead.name} has been assigned to you",
                    data={"type": "lead_assigned", "lead_id": lead.id},
                )
        except Exception:
            logger.exception("lead notification failed lead_id=%s", getattr(lead, "id", None))

    _run_automations(db, outcomes)
    if not new_leads:
        return

    count = len(new_leads)
    if count == 1:
        title = "New lead"
        message = f"{new_leads[0].name} came in from {label}."
        entity_id = new_leads[0].id
    else:
        names = ", ".join(l.name for l in new_leads[:3])
        more = f" and {count - 3} more" if count > 3 else ""
        title = f"{count} new leads"
        message = f"{names}{more} came in from {label}."
        entity_id = None
    try:
        add_notification(
            db,
            org_id=source.org_id,
            notification_type=NOTIFICATION_TYPE,
            title=title,
            message=message,
            severity="info",
            entity_type="lead" if entity_id else "lead_source",
            entity_id=entity_id or source.id,
        )
        db.commit()
    except Exception:
        logger.exception("lead_captured notification failed source_id=%s", source.id)
        db.rollback()
        return

    for user_id in _founder_ids(db, source.org_id):
        try:
            push(db, user_id, title=title, body=message,
                 data={"type": NOTIFICATION_TYPE, "source_id": source.id,
                       "lead_id": entity_id or ""})
        except Exception:
            logger.exception("lead_captured push failed user_id=%s", user_id)
