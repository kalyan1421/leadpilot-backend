"""
Backfill `audio_calls.lead_id` for calls that predate the FK (Phase 3,
contact identity). Same matching rule as migration ee4x5y6z7a8b, from Python,
so it can be re-run any time — e.g. after a lead that had no row at migration
time is created and its older calls should attach to it.

WHAT THIS DOES
  For every AudioCall with lead_id IS NULL and an org_id, derives the contact
  key the way every read site still does today (`contact_key_from_call_id`,
  the call_id regex) and looks for the lead with that (org_id, contact_key).
  One match — that pair is unique on leads — sets lead_id. No match leaves the
  row NULL; nothing is guessed across orgs. Archived (soft-deleted) leads are
  matched: a restored lead must get its history back.

SAFETY / IDEMPOTENCY
  - Only ever moves lead_id from NULL to a lead in the SAME org. Never
    overwrites a lead_id that is already set, so a second run is a no-op.
  - Commits per batch of 500 (keyset-paged on call_id), so a failure partway
    keeps the batches already done and never holds a long lock.
  - --dry-run reports what WOULD change and commits nothing.

USAGE
  python scripts/backfill_audio_call_lead_id.py --dry-run
  python scripts/backfill_audio_call_lead_id.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import argparse
import logging
from dataclasses import dataclass, field
from typing import Dict, Iterable, List

from sqlalchemy.orm import Session

from app.database import INCLUDE_ARCHIVED_LEADS
from app.db.tenancy import INCLUDE_ALL_TENANTS
from app.models import AudioCall, Lead
from app.utils.memory_bubble import contact_key_from_call_id

logger = logging.getLogger("backfill_audio_call_lead_id")

BATCH_SIZE = 500

# This script walks every org, so it opts out of the tenant filter explicitly
# rather than relying on "no tenant set" — which raises under TENANCY_STRICT.
_ALL_TENANTS = {INCLUDE_ALL_TENANTS: True}
# The lead lookup must also see ARCHIVED leads (the migration's raw SQL does):
# a restored lead has to get its history back, and the archive hook would
# otherwise silently leave every call to an archived lead unmatched.
_ALL_LEADS = {INCLUDE_ALL_TENANTS: True, INCLUDE_ARCHIVED_LEADS: True}


@dataclass
class BackfillStats:
    scanned: int = 0
    matched: int = 0
    unmatched: int = 0
    unmatched_keys: List[str] = field(default_factory=list)


def resolve_lead_ids(db: Session, calls: Iterable[AudioCall]) -> Dict[str, str]:
    """call_id -> lead_id for every call whose derived (org_id, contact_key)
    names a lead. One IN query per batch instead of one per call."""
    wanted: Dict[tuple, List[str]] = {}
    for call in calls:
        if call.org_id is None:
            continue
        wanted.setdefault((call.org_id, contact_key_from_call_id(call.call_id)), []).append(call.call_id)
    if not wanted:
        return {}

    org_ids = {org for org, _ in wanted}
    keys = {key for _, key in wanted}
    leads = (
        db.query(Lead.id, Lead.org_id, Lead.contact_key)
        .execution_options(**_ALL_LEADS)
        .filter(Lead.org_id.in_(org_ids), Lead.contact_key.in_(keys))
        .all()
    )
    by_pair = {(org_id, contact_key): lead_id for lead_id, org_id, contact_key in leads}

    out: Dict[str, str] = {}
    for pair, call_ids in wanted.items():
        lead_id = by_pair.get(pair)
        if lead_id is not None:
            for call_id in call_ids:
                out[call_id] = lead_id
    return out


def backfill(db: Session, *, dry_run: bool = False, batch_size: int = BATCH_SIZE) -> BackfillStats:
    stats = BackfillStats()
    last_call_id = ""
    while True:
        batch = (
            db.query(AudioCall)
            .execution_options(**_ALL_TENANTS)
            .filter(
                AudioCall.lead_id.is_(None),
                AudioCall.org_id.isnot(None),
                AudioCall.call_id > last_call_id,
            )
            .order_by(AudioCall.call_id)
            .limit(batch_size)
            .all()
        )
        if not batch:
            break
        last_call_id = batch[-1].call_id
        stats.scanned += len(batch)

        resolved = resolve_lead_ids(db, batch)
        for call in batch:
            lead_id = resolved.get(call.call_id)
            if lead_id is None:
                stats.unmatched += 1
                stats.unmatched_keys.append(contact_key_from_call_id(call.call_id))
                continue
            stats.matched += 1
            if not dry_run:
                call.lead_id = lead_id
        if dry_run:
            db.expire_all()
        else:
            db.commit()
    return stats


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="report only; commit nothing")
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    from app.database import SessionLocal

    db = SessionLocal()
    try:
        stats = backfill(db, dry_run=args.dry_run, batch_size=args.batch_size)
    finally:
        db.close()

    mode = "DRY RUN — nothing written" if args.dry_run else "committed"
    logger.info(
        "%s: scanned=%d matched=%d unmatched=%d", mode, stats.scanned, stats.matched, stats.unmatched
    )
    if stats.unmatched_keys:
        sample = sorted(set(stats.unmatched_keys))[:20]
        logger.info("unmatched contact keys (first %d distinct): %s", len(sample), ", ".join(sample))
    return 0


if __name__ == "__main__":
    sys.exit(main())
