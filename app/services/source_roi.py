"""R16 — speed-to-lead and source ROI (docs/PRD_P1_DIFFERENTIATORS.md §R16).

Two founder questions, answered from data the product already holds:

1. **How fast do we call a new lead?** Time from `Lead.assigned_at` (never
   `created_at`) to the first call attempt after it. A call counts whether it
   was placed in the app (AudioCall) or from the phone's own dialer (CallLog,
   matched by lead id or normalised phone) — the same evidence rule as P0 R4.
   Leads that were never assigned are excluded, not counted as slow.

2. **Which source is worth the money?** Spend comes ONLY through the
   `SpendSource` interface (decision D8). Today that is manual entry in
   `campaign_spend`; an ad-platform API adapter can replace it without a
   single change to the arithmetic below.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Protocol

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import AudioCall, CallLog, CampaignSpend, Lead, User
from app.utils.memory_bubble import normalize_phone

#: Fewer closed-won leads than this and cost-per-close is noise, so the page
#: says "not enough data" instead of a confident-looking number.
MIN_CLOSES_FOR_COST_PER_CLOSE = 3

#: How long after assignment we keep looking for the first call. A lead first
#: called a month later was not "slow", it was missed; it counts as uncalled.
FIRST_CALL_HORIZON = timedelta(days=14)

UNKNOWN_SOURCE = "Unknown"


def source_key(raw: Optional[str]) -> str:
    """Group 'Meta Ads', 'meta ads ' and 'META ADS' together."""
    value = (raw or "").strip()
    return value.lower() if value else UNKNOWN_SOURCE.lower()


# ---------------------------------------------------------------------------
# SpendSource
# ---------------------------------------------------------------------------

class SpendSource(Protocol):
    """Where ad spend comes from. The ROI maths reads this and nothing else."""

    name: str

    def spend_by_source(self, org_id: str, start: date, end: date) -> Dict[str, int]:
        """Total spend per source_key() for days in [start, end] inclusive."""
        ...


@dataclass
class ManualSpendSource:
    """Spend typed in by the founder (`campaign_spend`). A row covering a
    period that only partly overlaps the range is prorated by day, so a
    monthly figure read for one week contributes a week's worth."""

    db: Session
    name: str = "manual"

    def spend_by_source(self, org_id: str, start: date, end: date) -> Dict[str, int]:
        rows = (
            self.db.query(CampaignSpend)
            .filter(
                CampaignSpend.org_id == org_id,
                CampaignSpend.period_start <= end,
                CampaignSpend.period_end >= start,
            )
            .all()
        )
        totals: Dict[str, float] = {}
        for row in rows:
            days = (row.period_end - row.period_start).days + 1
            if days <= 0:
                continue
            overlap = (min(row.period_end, end) - max(row.period_start, start)).days + 1
            if overlap <= 0:
                continue
            key = source_key(row.source)
            totals[key] = totals.get(key, 0.0) + row.amount * overlap / days
        return {k: int(round(v)) for k, v in totals.items()}


def get_spend_source(db: Session) -> SpendSource:
    """The one place an API-backed adapter will be switched in."""
    return ManualSpendSource(db)


# ---------------------------------------------------------------------------
# Speed to lead
# ---------------------------------------------------------------------------

def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _percentile(values: List[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    k = (len(ordered) - 1) * pct
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def _summary(minutes: List[float], uncalled: int) -> Dict[str, Optional[float]]:
    return {
        "leads": len(minutes) + uncalled,
        "called": len(minutes),
        "uncalled": uncalled,
        "median_minutes": round(statistics.median(minutes), 1) if minutes else None,
        "p90_minutes": round(_percentile(minutes, 0.9), 1) if minutes else None,
    }


def first_call_minutes(db: Session, org_id: str, leads: List[Lead]) -> Dict[str, Optional[float]]:
    """{lead_id: minutes from assigned_at to first call, or None if uncalled}."""
    if not leads:
        return {}
    floor = min(_aware(l.assigned_at) for l in leads)
    ceiling = max(_aware(l.assigned_at) for l in leads) + FIRST_CALL_HORIZON

    by_lead: Dict[str, List[datetime]] = {}
    by_phone: Dict[str, List[datetime]] = {}
    for row in db.query(CallLog.lead_id, CallLog.phone, CallLog.called_at).filter(
        CallLog.org_id == org_id, CallLog.called_at >= floor, CallLog.called_at <= ceiling
    ):
        when = _aware(row.called_at)
        if row.lead_id:
            by_lead.setdefault(row.lead_id, []).append(when)
        key = normalize_phone(row.phone)
        if key:
            by_phone.setdefault(key, []).append(when)
    for row in db.query(AudioCall.lead_id, AudioCall.timestamp).filter(
        AudioCall.org_id == org_id,
        AudioCall.lead_id.isnot(None),
        AudioCall.timestamp >= floor,
        AudioCall.timestamp <= ceiling,
    ):
        by_lead.setdefault(row.lead_id, []).append(_aware(row.timestamp))

    out: Dict[str, Optional[float]] = {}
    for lead in leads:
        start = _aware(lead.assigned_at)
        stop = start + FIRST_CALL_HORIZON
        candidates = by_lead.get(lead.id, []) + by_phone.get(normalize_phone(lead.phone) or "", [])
        after = [c for c in candidates if start <= c <= stop]
        out[lead.id] = round((min(after) - start).total_seconds() / 60, 1) if after else None
    return out


def speed_to_lead(db: Session, org_id: str, start: datetime, end: datetime) -> Dict:
    leads = (
        db.query(Lead)
        .filter(
            Lead.org_id == org_id,
            Lead.assigned_at.isnot(None),
            Lead.assigned_at >= start,
            Lead.assigned_at < end,
        )
        .all()
    )
    minutes = first_call_minutes(db, org_id, leads)

    def group(key_fn) -> Dict[str, Dict]:
        buckets: Dict[str, List[Lead]] = {}
        for lead in leads:
            buckets.setdefault(key_fn(lead), []).append(lead)
        return {
            k: _summary(
                [minutes[l.id] for l in ls if minutes[l.id] is not None],
                sum(1 for l in ls if minutes[l.id] is None),
            )
            for k, ls in buckets.items()
        }

    names = dict(db.query(User.id, User.name).filter(User.org_id == org_id))
    overall = _summary([m for m in minutes.values() if m is not None], sum(1 for m in minutes.values() if m is None))
    by_source = group(lambda l: (l.source or "").strip() or UNKNOWN_SOURCE)
    by_tc = group(lambda l: l.assigned_to or "")
    return {
        "overall": overall,
        "by_source": [{"source": k, **v} for k, v in sorted(by_source.items())],
        "by_telecaller": [
            {"telecaller_id": k or None, "name": names.get(k, "Unassigned"), **v}
            for k, v in sorted(by_tc.items(), key=lambda kv: names.get(kv[0], ""))
        ],
    }


# ---------------------------------------------------------------------------
# Source ROI
# ---------------------------------------------------------------------------

def source_roi(db: Session, org_id: str, start: date, end: date, spend: Optional[SpendSource] = None) -> Dict:
    """Per source for days [start, end]: leads in, closed-won, revenue,
    spend, cost per lead, cost per close (only with enough closes), ROAS."""
    spend = spend or get_spend_source(db)
    lo = datetime.combine(start, time.min, tzinfo=timezone.utc)
    hi = datetime.combine(end + timedelta(days=1), time.min, tzinfo=timezone.utc)

    labels: Dict[str, str] = {}
    leads_in: Dict[str, int] = {}
    for raw, count in (
        db.query(Lead.source, func.count(Lead.id))
        .filter(Lead.org_id == org_id, Lead.created_at >= lo, Lead.created_at < hi)
        .group_by(Lead.source)
    ):
        key = source_key(raw)
        labels.setdefault(key, (raw or "").strip() or UNKNOWN_SOURCE)
        leads_in[key] = leads_in.get(key, 0) + count

    closes: Dict[str, int] = {}
    revenue: Dict[str, int] = {}
    for raw, count, total in (
        db.query(Lead.source, func.count(Lead.id), func.coalesce(func.sum(Lead.deal_value), 0))
        .filter(
            Lead.org_id == org_id,
            Lead.pipeline_stage == "Closed Won",
            Lead.closed_at >= lo,
            Lead.closed_at < hi,
        )
        .group_by(Lead.source)
    ):
        key = source_key(raw)
        labels.setdefault(key, (raw or "").strip() or UNKNOWN_SOURCE)
        closes[key] = closes.get(key, 0) + count
        revenue[key] = revenue.get(key, 0) + int(total or 0)

    spent = spend.spend_by_source(org_id, start, end)
    for key in spent:
        labels.setdefault(key, key.title())

    rows = []
    for key in sorted(labels, key=lambda k: -(spent.get(k, 0) or revenue.get(k, 0))):
        n_leads, n_close, rev, cost = leads_in.get(key, 0), closes.get(key, 0), revenue.get(key, 0), spent.get(key)
        enough = n_close >= MIN_CLOSES_FOR_COST_PER_CLOSE
        rows.append({
            "source": labels[key],
            "leads": n_leads,
            "closed_won": n_close,
            "revenue": rev,
            "spend": cost,
            "cost_per_lead": round(cost / n_leads) if cost and n_leads else None,
            "cost_per_close": round(cost / n_close) if cost and enough else None,
            "cost_per_close_status": "ok" if enough else "not_enough_data",
            "roas": round(rev / cost, 2) if cost else None,
        })
    totals_spend = sum(v for v in spent.values())
    totals_rev = sum(revenue.values())
    return {
        "spend_source": spend.name,
        "min_closes_for_cost_per_close": MIN_CLOSES_FOR_COST_PER_CLOSE,
        "sources": rows,
        "totals": {
            "leads": sum(leads_in.values()),
            "closed_won": sum(closes.values()),
            "revenue": totals_rev,
            "spend": totals_spend,
            "roas": round(totals_rev / totals_spend, 2) if totals_spend else None,
        },
    }


def known_sources(db: Session, org_id: str) -> List[str]:
    """Distinct lead sources, for the spend form's picker."""
    seen: Dict[str, str] = {}
    rows: Iterable = db.query(Lead.source).filter(Lead.org_id == org_id, Lead.source.isnot(None)).distinct()
    for (raw,) in rows:
        if raw and raw.strip():
            seen.setdefault(source_key(raw), raw.strip())
    return sorted(seen.values())
