"""Call dispositions and the retries they schedule (PRD P0 §5 R7).

A telecaller ends a call and taps one outcome. That tap is the only structured
signal we get from an unconnected call — there is no recording, no transcript
and no analysis when nobody picked up — and until now "no answer", "wrong
number" and "call me next week" were all indistinguishable free-text stage
moves.

Two rules shape everything below.

1. **The retry engine is configuration, not machinery.** `FollowUp` already
   exists, is already synced by the mobile app, already feeds the founder's
   missed-follow-up leakage metric and already fires 3-stage reminders. A
   disposition therefore schedules a `FollowUp` row; it does not invent a
   parallel reminder system that the dashboard would not know about.

2. **A disposition is optional and never inferred.** `call_logs.disposition`
   stays NULL for every row nobody tagged — the overwhelming majority of
   history — because a back-filled guess is indistinguishable from a real tap
   once it is in the column, and every count built on it would then be fiction.

| Disposition   | Consequence                                              |
|---------------|----------------------------------------------------------|
| no_answer     | FollowUp +2h; a SECOND consecutive no-answer moves to +1d |
| busy          | FollowUp +2h                                              |
| switched_off  | FollowUp +1d                                              |
| wrong_number  | no retry; not-relevant path + flagged for review          |
| call_back     | FollowUp at the time the lead asked for                   |
| connected     | nothing — the analysis pipeline takes over                |

The "+1d if still unanswered" row is read literally: the second stage is not
scheduled up front (that would fire even if the lead answered the +2h retry),
it is what the NEXT no-answer tap on the same lead schedules.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.models import CallLog, FollowUp, Lead, LeadAnalysis, User
from app.services.touchpoints import KIND_NOTE, record_touchpoint
from app.utils.notifications import add_notification

logger = logging.getLogger(__name__)

NO_ANSWER = "no_answer"
BUSY = "busy"
SWITCHED_OFF = "switched_off"
WRONG_NUMBER = "wrong_number"
CALL_BACK = "call_back"
CONNECTED = "connected"

#: The whole vocabulary. Ordered as the call-end sheet shows it.
DISPOSITIONS = (NO_ANSWER, BUSY, SWITCHED_OFF, WRONG_NUMBER, CALL_BACK, CONNECTED)

#: How long until the automatic retry, by disposition. `no_answer` carries its
#: ladder separately (see `_no_answer_delay`); the rest are flat.
RETRY_DELAYS = {
    BUSY: timedelta(hours=2),
    SWITCHED_OFF: timedelta(days=1),
}
FIRST_NO_ANSWER_DELAY = timedelta(hours=2)
REPEAT_NO_ANSWER_DELAY = timedelta(days=1)
EARLY_CALL_GRACE = timedelta(minutes=15)

#: Prefix on every note this module writes. It is the only marker that tells an
#: automatically-scheduled retry apart from one a human typed, which is what
#: makes a re-tap idempotent (and a `call_back` re-tap a reschedule rather than
#: a second reminder) without a new column on `follow_ups` to link them.
AUTO_NOTE_PREFIX = "Auto follow-up"

_NOTES = {
    BUSY: f"{AUTO_NOTE_PREFIX} · Line was busy — retry in 2 hours",
    SWITCHED_OFF: f"{AUTO_NOTE_PREFIX} · Phone was switched off — retry tomorrow",
    CALL_BACK: f"{AUTO_NOTE_PREFIX} · Lead asked to be called back at this time",
}
_FIRST_NO_ANSWER_NOTE = f"{AUTO_NOTE_PREFIX} · No answer — retry in 2 hours"
_REPEAT_NO_ANSWER_NOTE = f"{AUTO_NOTE_PREFIX} · Still no answer — retry tomorrow"


@dataclass
class DispositionOutcome:
    """What one disposition tap did. Every flag is something the caller must be
    able to tell the telecaller about without guessing."""

    call_log: CallLog
    follow_up: Optional[FollowUp] = None
    #: False when the tap was a repeat (or the disposition schedules nothing).
    follow_up_created: bool = False
    #: True when an identical disposition was already recorded on this call —
    #: the re-tap case, which must never produce a second reminder.
    already_recorded: bool = False
    #: wrong_number only: the lead was marked for a human to look at.
    flagged_for_review: bool = False
    #: wrong_number only: this call cannot move the lead's score or become its
    #: `latest_call`.
    excluded_from_scoring: bool = False


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    """UTC-aware, whatever the driver returned. SQLite (the test DB) drops
    tzinfo on the way back out of a `DateTime(timezone=True)` column, so any
    comparison against `datetime.now(timezone.utc)` raises without this."""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _no_answer_streak(db: Session, call_log: CallLog) -> int:
    """How many no-answer taps in a row this lead has just collected, current
    one included.

    Counts backwards from the newest disposition and stops at the first tap
    that was not a no-answer, so a lead who picked up last week and is
    unreachable today starts the ladder again at +2h rather than being pushed
    straight to tomorrow. A call log with no lead attached has no history to
    count, so it is always the first rung.
    """
    if not call_log.lead_id:
        return 1
    rows = (
        db.query(CallLog.disposition)
        .filter(
            CallLog.org_id == call_log.org_id,
            CallLog.lead_id == call_log.lead_id,
            CallLog.disposition.isnot(None),
            CallLog.disposition_at.isnot(None),
        )
        .order_by(CallLog.disposition_at.asc())
        .all()
    )
    streak = 0
    for (value,) in reversed(rows):
        if value != NO_ANSWER:
            break
        streak += 1
    return max(streak, 1)


def _existing_auto_follow_up(db: Session, call_log: CallLog) -> Optional[FollowUp]:
    """The open, automatically-scheduled retry already sitting on this lead for
    this telecaller, if any. Used to make a re-tap a no-op."""
    if not call_log.lead_id:
        return None
    return (
        db.query(FollowUp)
        .filter(
            FollowUp.org_id == call_log.org_id,
            FollowUp.telecaller_id == call_log.telecaller_id,
            FollowUp.lead_id == call_log.lead_id,
            FollowUp.completed_at.is_(None),
            FollowUp.note.like(f"{AUTO_NOTE_PREFIX}%"),
        )
        .order_by(FollowUp.due_at.desc())
        .first()
    )


def _withdraw_retry(db: Session, call_log: CallLog) -> None:
    """The outcome is being corrected, so the retry its first answer scheduled
    goes too. One left by an earlier call is not this call's to remove."""
    row = _existing_auto_follow_up(db, call_log)
    recorded = _aware(call_log.disposition_at)
    if row is not None and _aware(row.created_at) >= recorded - timedelta(minutes=1):
        db.delete(row)
        db.flush()


def _schedule_retry(
    db: Session, call_log: CallLog, *, due_at: datetime, note: str
) -> tuple[FollowUp, bool]:
    """Stage exactly one retry. Returns `(row, created)`.

    Belt-and-braces against duplicates: the caller has already established this
    is not a re-tap, but a call log that lost its `disposition` write and was
    re-tagged (or two devices syncing the same offline queue) would otherwise
    stack two identical reminders on one telecaller's list — which is precisely
    the pollution of the missed-follow-up metric that the create endpoint's own
    30-second guard exists to stop. An open follow-up already due at the same
    instant IS this reminder.
    """
    existing = (
        db.query(FollowUp)
        .filter(
            FollowUp.org_id == call_log.org_id,
            FollowUp.telecaller_id == call_log.telecaller_id,
            FollowUp.lead_id == call_log.lead_id,
            FollowUp.due_at == due_at,
            FollowUp.completed_at.is_(None),
        )
        .first()
    )
    if existing is not None:
        return existing, False

    row = FollowUp(
        id=str(uuid4()),
        org_id=call_log.org_id,
        # The retry belongs to whoever made the call, not to whoever happened
        # to record the outcome — a founder tidying up dispositions from the
        # web must not pull a telecaller's callbacks onto their own list.
        telecaller_id=call_log.telecaller_id,
        lead_id=call_log.lead_id,
        note=note,
        due_at=due_at,
    )
    db.add(row)
    db.flush()
    return row, True


def complete_due_follow_ups(db: Session, call_log: CallLog) -> None:
    """The call that was due has been made. Without this the old callback stays
    open: top of the queue forever, and counted as missed on the dashboard."""
    called_at = _aware(call_log.called_at)
    if not call_log.lead_id or called_at is None:
        return
    for row in db.query(FollowUp).filter(
        FollowUp.org_id == call_log.org_id, FollowUp.telecaller_id == call_log.telecaller_id,
        FollowUp.lead_id == call_log.lead_id, FollowUp.completed_at.is_(None),
    ):
        # A few minutes early still counts as keeping the appointment.
        if _aware(row.due_at) <= called_at + EARLY_CALL_GRACE:
            row.completed_at = called_at


def _is_do_not_call(db: Session, call_log: CallLog) -> bool:
    if not call_log.lead_id:
        return False
    lead = db.query(Lead).filter(Lead.id == call_log.lead_id).first()
    return bool(lead and lead.dnd)


def _mark_wrong_number(db: Session, call_log: CallLog, actor: User) -> tuple[bool, bool]:
    """Apply the existing not-relevant path and flag the lead for a human.

    Returns `(excluded_from_scoring, flagged_for_review)`.

    Reuses `lead_analysis.status = "not_relevant"` rather than inventing a
    second "ignore this call" rule: every score reader already filters on it
    (`latest_call_block`, `latest_call_block_from_history` and the lead-detail
    `score_history` in app/services/leads_board.py all drop not-relevant
    calls, while the touchpoint list keeps them visible without a score). A
    parallel flag would have to be taught to all of them, and would be missed
    by the next reader somebody writes.

    Deliberately does NOT create an analysis row where none exists. A call
    nobody recorded has no analysis, is therefore already absent from every
    score aggregate, and fabricating a row would (a) invent an analysis
    artifact from a human tap and (b) be silently overwritten later by
    `analysis.ensure_record`, which get-or-creates on the same call_id.
    """
    excluded = True
    if call_log.audio_call_id:
        analysis = (
            db.query(LeadAnalysis)
            .filter(LeadAnalysis.call_id == call_log.audio_call_id)
            .first()
        )
        if analysis is not None and analysis.status != "not_relevant":
            if analysis.status in ("pending", "processing"):
                # Honest limitation: the pipeline writes the final status when
                # it lands and will overwrite this. Rare (a wrong number is
                # seconds long and usually carries no recording at all), and
                # the analyser's own relevance filter is the backstop.
                logger.warning(
                    "call_log.disposition wrong_number on call_id=%s while analysis is %s — "
                    "the pipeline may overwrite not_relevant",
                    call_log.audio_call_id, analysis.status,
                )
            analysis.status = "not_relevant"
            analysis.relevance_reason = (
                f"Marked wrong number by {actor.name} at the end of the call"
            )

    flagged = False
    if call_log.lead_id:
        lead = db.query(Lead).filter(Lead.id == call_log.lead_id).first()
        # There is no `leads.needs_review` column and adding one is a migration
        # this feature does not own. A timeline note carries the same meaning
        # where a human will actually see it, and `extra` keeps it queryable.
        record_touchpoint(
            db,
            org_id=call_log.org_id,
            lead_id=call_log.lead_id,
            kind=KIND_NOTE,
            user_id=actor.id,
            summary=f"Marked wrong number by {actor.name} — this lead needs review",
            extra={
                "reason": WRONG_NUMBER,
                "needs_review": True,
                "call_log_id": call_log.id,
                "phone": call_log.phone,
            },
        )
        add_notification(
            db,
            org_id=call_log.org_id,
            notification_type="lead_wrong_number",
            title="Wrong number reported",
            message=(
                f"{actor.name} reached a wrong number on "
                f"{(lead.name if lead and lead.name else None) or call_log.phone}. "
                "The lead needs review."
            ),
            severity="warning",
            entity_type="lead",
            entity_id=call_log.lead_id,
            actor_name=actor.name,
        )
        flagged = True
    return excluded, flagged


def apply_disposition(
    db: Session,
    *,
    call_log: CallLog,
    actor: User,
    disposition: str,
    follow_up_at: Optional[datetime] = None,
    note: Optional[str] = None,
) -> DispositionOutcome:
    """Record one outcome on one call and schedule whatever it implies.

    Stages everything on the caller's transaction and does not commit: the
    disposition, its retry and its notification must land together or not at
    all, or the founder gets an alert about a call whose outcome was never
    stored.
    """
    if disposition not in DISPOSITIONS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unknown disposition {disposition!r}",
        )
    if disposition == CALL_BACK and follow_up_at is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A call-back needs the time the lead asked to be called at",
        )

    # The re-tap guard. The stored disposition IS the idempotency key: the same
    # outcome on the same call is the same fact, however many times a flaky
    # connection replays it, and a second identical reminder in a telecaller's
    # list is how they learn to ignore the list.
    if call_log.disposition == disposition and call_log.disposition_at is not None:
        existing = _existing_auto_follow_up(db, call_log)
        if (
            disposition == CALL_BACK
            and existing is not None
            and follow_up_at is not None
            and _aware(existing.due_at) != _aware(follow_up_at)
        ):
            # The lead moved the appointment. Move the one reminder rather than
            # adding a second for the same call.
            existing.due_at = follow_up_at
        return DispositionOutcome(
            call_log=call_log, follow_up=existing, already_recorded=True
        )

    if call_log.disposition_at is not None:
        _withdraw_retry(db, call_log)
    call_log.disposition = disposition
    call_log.disposition_at = datetime.now(timezone.utc)
    complete_due_follow_ups(db, call_log)
    db.flush()

    if disposition == WRONG_NUMBER:
        excluded, flagged = _mark_wrong_number(db, call_log, actor)
        return DispositionOutcome(
            call_log=call_log,
            excluded_from_scoring=excluded,
            flagged_for_review=flagged,
        )

    if disposition == CONNECTED:
        # Nothing to schedule. The recording, its analysis and the memory
        # bubble are the follow-up here, and a reminder on top of them would be
        # noise on every single answered call.
        return DispositionOutcome(call_log=call_log)

    if disposition != CALL_BACK and _is_do_not_call(db, call_log):
        # Never schedule an automatic retry to someone who asked us to stop.
        return DispositionOutcome(call_log=call_log)

    # Counted from the call, not from when a phone with no signal got to report
    # it; never in the past, which would arrive already overdue.
    received = datetime.now(timezone.utc)
    now = min(_aware(call_log.called_at) or received, received)
    if disposition == NO_ANSWER:
        repeat = _no_answer_streak(db, call_log) > 1
        due_at = now + (REPEAT_NO_ANSWER_DELAY if repeat else FIRST_NO_ANSWER_DELAY)
        auto_note = _REPEAT_NO_ANSWER_NOTE if repeat else _FIRST_NO_ANSWER_NOTE
    elif disposition == CALL_BACK:
        due_at = follow_up_at
        auto_note = _NOTES[CALL_BACK]
    else:
        due_at = now + RETRY_DELAYS[disposition]
        auto_note = _NOTES[disposition]
    if disposition != CALL_BACK:
        due_at = max(due_at, received)

    if note:
        auto_note = f"{auto_note} — {note.strip()}"

    follow_up, created = _schedule_retry(db, call_log, due_at=due_at, note=auto_note)
    return DispositionOutcome(
        call_log=call_log, follow_up=follow_up, follow_up_created=created
    )
