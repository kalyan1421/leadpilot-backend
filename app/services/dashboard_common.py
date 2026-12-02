"""Helpers shared by the founder-dashboard services (leads_board, telecallers,
insights, reports, notifications).

Owns:
  - the kanban stage vocabulary (`KANBAN_STAGES`, `TERMINAL_STAGES`);
  - timezone normalisation for DB-sourced datetimes (`aware`, `utc_date`);
  - calendar-month bounds for the revenue/goal figures;
  - the per-org alert thresholds merged over built-in defaults
    (`alert_config`, `merge_alert_config`);
  - the `YYYY-MM-DD` query-param parser and the inclusive-dates → half-open
    `[start, end)` conversion every ranged endpoint uses (`date_range`).

Queries: only `alert_config`'s primary-key lookup on `organizations`. Prefer
`merge_alert_config(org.alert_config)` when the caller already holds the
Organization row (`current_user.organization`) — that saves the round trip.

Services raise `HTTPException` for caller errors (404/422): the routers are
thin enough that translating a domain error type would add a layer with no
second consumer.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.models import Organization

KANBAN_STAGES = [
    "New", "Assigned", "Contacted", "Interested", "Proposal Sent",
    "Negotiation", "Closed Won", "Closed Lost", "Junk",
]
TERMINAL_STAGES = ["Closed Won", "Closed Lost", "Junk"]

# Built-in alert/status thresholds — used when an org hasn't set its own
# alert_config (settings → Alert Configuration). The original keys mirror
# schemas_auth.AlertConfig; the R4/R5 routing keys at the bottom do not yet
# (see the comment there), so they are engine defaults until that schema
# catches up.
ALERT_DEFAULTS: Dict[str, int] = {
    "wastage_days": 3,
    "zombie_days": 7,
    "performance_gap": 15,
    "quality_floor": 40,
    "break_threshold_min": 15,
    "inactive_threshold_min": 45,
    # ~3 months without a visit before a client is due a recall. A starting
    # point for a clinic, tunable per org — hair and skin treatment cycles
    # differ a lot.
    "recall_days": 90,

    # --- Routing SLA, re-churn and escalations (PRD_P0_PARITY R4/R5) -------
    #
    # Every value below is minutes-or-count and merges through
    # `merge_alert_config` like the rest, so an org tunes them in the same
    # blob. They do NOT yet appear on `schemas_auth.AlertConfig`, which means
    # the settings PATCH silently drops them — until that schema gains the
    # fields, these are engine defaults, not founder-editable. Stated here
    # rather than discovered later by a founder whose saved value vanished.

    # How long a lead may sit with its owner, uncalled, before the re-churn
    # sweep takes it off them. 60 is a starting number, not a client-agreed
    # one (PRD open question 4) — it is deliberately generous, because the
    # cost of re-churning too eagerly is a telecaller losing a lead they were
    # about to call.
    "first_call_sla_minutes": 60,

    # How many times ONE lead may be taken off someone before the sweep stops
    # circulating it and escalates to the founder instead. Without a cap a
    # lead nobody wants to call tours the floor forever, generating a push per
    # lap.
    "rechurn_max_cycles": 2,

    # PER-ORG KILL SWITCH for the re-churn sweep. 0 = off, and off is the
    # default deliberately: the sweep un-assigns leads, and the migration that
    # backfills `leads.assigned_at` must have run against an org's data before
    # it is pointed at that org. The backfill ships in kk0d1e2f3g4h, so this is
    # belt and braces — but the failure it guards against (re-churning an
    # entire existing book on deploy day) is not one you can undo.
    "rechurn_enabled": 0,

    # Speed-to-lead: minutes from arrival to first call attempt before the
    # founder is told. 0 disables the escalation entirely.
    "speed_to_lead_minutes": 30,

    # Minutes a missed inbound call may go un-returned before the founder is
    # told. 0 disables it.
    "missed_call_minutes": 15,

    # Hard ceiling on escalations raised for one org in one hour. Importing
    # 500 uncalled leads must not emit 500 pushes — past this many, the sweep
    # stops raising and says so in its summary rather than quietly flooding a
    # phone.
    "escalation_hourly_max": 20,
}

# Default bound on the call-derived aggregates that still have to read a JSON
# column (agent_debrief / transcript) in Python. Overridable per request with
# `?days=`; goes away once the typed analysis columns land.
DEFAULT_WINDOW_DAYS = 90


def aware(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize a DB-sourced datetime to UTC-aware before it's subtracted
    from `datetime.now(timezone.utc)`. Postgres' DateTime(timezone=True)
    columns round-trip aware datetimes in production, but SQLite (the test
    DB) silently drops tzinfo — without this every `days_stuck` /
    `idle_minutes`-style calculation raises `TypeError: can't subtract
    offset-naive and offset-aware datetimes` the moment it hits a naive
    value."""
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def utc_date(dt: datetime) -> date:
    """dt.date() alone is wrong for a tz-aware datetime unless dt is already in
    UTC — psycopg2 returns timestamptz values in the connection's local
    timezone (IST here), not UTC, so `.date()` can disagree with the UTC
    calendar day used everywhere else (worst around the UTC/IST midnight
    boundary, a ~5.5h window every day)."""
    return aware(dt).astimezone(timezone.utc).date()


def month_bounds(d: date) -> Tuple[datetime, datetime, int]:
    start = datetime(d.year, d.month, 1, tzinfo=timezone.utc)
    days_in_month = calendar.monthrange(d.year, d.month)[1]
    return start, start + timedelta(days=days_in_month), days_in_month


def prev_month_bounds(month_start: datetime) -> Tuple[datetime, datetime, int]:
    return month_bounds((month_start - timedelta(days=1)).date())


def merge_alert_config(raw: Any) -> Dict[str, int]:
    """Merge an org's saved alert thresholds over the built-in defaults, keeping
    only sane numeric overrides so a malformed blob can't break the engine."""
    cfg = dict(ALERT_DEFAULTS)
    if isinstance(raw, dict):
        for key in ALERT_DEFAULTS:
            val = raw.get(key)
            if isinstance(val, (int, float)) and val >= 0:
                cfg[key] = int(val)
    return cfg


def alert_config(db: Session, org_id: str) -> Dict[str, int]:
    org = db.query(Organization).filter(Organization.id == org_id).first()
    return merge_alert_config(org.alert_config if org else None)


def parse_date(value: Optional[str], *, field: str) -> Optional[datetime]:
    """Parse a YYYY-MM-DD query param to a UTC midnight datetime, or None."""
    if not value:
        return None
    try:
        d = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{field} must be a YYYY-MM-DD date",
        )
    return datetime.combine(d, datetime.min.time(), tzinfo=timezone.utc)


def date_range(start: Optional[str], end: Optional[str]) -> Tuple[Optional[datetime], Optional[datetime]]:
    """Inclusive `start`/`end` dates → half-open UTC `[s, e)` bounds, either of
    which may be None. The convention every ranged dashboard endpoint shares."""
    s = parse_date(start, field="start")
    e = parse_date(end, field="end")
    if e is not None:
        e = e + timedelta(days=1)  # inclusive end date -> exclusive next-day bound
    if s is not None and e is not None and e <= s:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="end must be on or after start")
    return s, e


def window_floor(start: Optional[datetime], days: Optional[int]) -> Optional[datetime]:
    """The lower time bound for a call-derived aggregate: an explicit `start`
    wins; otherwise the trailing `days` window; None means unbounded."""
    if start is not None:
        return start
    if days is None:
        return None
    return datetime.now(timezone.utc) - timedelta(days=days)
