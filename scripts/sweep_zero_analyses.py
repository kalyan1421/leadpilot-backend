"""
Retire the zero-score analysis rows the OLD failure semantics left behind
(Phase 4, audit finding 9).

WHAT THIS FIXES
  Until this phase, an analysis that failed — provider 402, malformed JSON,
  a timeout — was persisted as a fully-shaped result with every score at 0
  (`lead_analyzer.empty_analysis`), so a failure was indistinguishable in the
  data from a call the telecaller genuinely handled badly. It now writes
  `status='failed'` with empty blobs and NULL score columns instead
  (app.services.analysis.write_outcome), but the historical rows are still
  there, still claiming scores nobody measured.

WHAT THIS DOES
  Finds rows that BOTH carry a failure (status='failed', or an `error`) AND
  hold no real score at all — every BANT axis, every agent dimension and the
  totals are 0 or absent, and the sentiment arc is empty — and rewrites them
  through the same `write_outcome` failure branch the pipeline uses now, so
  the two paths cannot diverge.

  Rows with any non-zero score are never touched. Neither is a row that
  simply scored zero without an error: "the lead never spoke on this call"
  is an honest all-zero result, not a failure, and `telecaller_score`
  already keeps it out of the performance average.

SAFETY / IDEMPOTENCY
  - DRY RUN BY DEFAULT. Pass --apply to write; --dry-run is accepted and is
    the default either way.
  - A second run is a no-op: a swept row has no blobs left to zero out.
  - Commits per batch (keyset-paged on id), so a failure partway keeps the
    batches already done and never holds a long lock.
  - Walks every org, so it opts out of the tenant filter explicitly rather
    than relying on "no tenant set", which raises under TENANCY_STRICT.

USAGE
  python scripts/sweep_zero_analyses.py             # report only
  python scripts/sweep_zero_analyses.py --apply
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import argparse
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, List

from sqlalchemy.orm import Session

from app.db.tenancy import INCLUDE_ALL_TENANTS
from app.models import LeadAnalysis
from app.services.analysis import AGENT_DIMENSIONS, BANT_AXES, AnalysisOutcome, write_outcome

logger = logging.getLogger("sweep_zero_analyses")

BATCH_SIZE = 500

#: Stamped on a swept row that had no error message of its own.
DEFAULT_REASON = "Analysis failed (retired by sweep_zero_analyses: scores were never measured)"

_ALL_TENANTS = {INCLUDE_ALL_TENANTS: True}


@dataclass
class SweepStats:
    scanned: int = 0
    swept: int = 0
    kept_scored: int = 0      # a failure that nonetheless holds real scores
    kept_no_failure: int = 0  # an honest all-zero result (nothing went wrong)


def _is_zero(value: Any) -> bool:
    """True for 'no score here': absent, or exactly zero."""
    if value is None:
        return True
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0


def _carries_no_score(record: LeadAnalysis) -> bool:
    """Every score the row could hold is 0 or absent, in the blobs and in the
    typed columns alike."""
    breakdown = record.bant_breakdown if isinstance(record.bant_breakdown, dict) else {}
    debrief = record.agent_debrief if isinstance(record.agent_debrief, dict) else {}
    values: List[Any] = [record.bant_score, record.bant_total, record.agent_total,
                         debrief.get("total_score")]
    for axis in BANT_AXES:
        entry = breakdown.get(axis)
        values.append(entry.get("score") if isinstance(entry, dict) else None)
        values.append(getattr(record, f"{axis}_score"))
    for dim in AGENT_DIMENSIONS:
        values.append(debrief.get(f"{dim}_score"))
        values.append(getattr(record, f"{dim}_score"))
    return all(_is_zero(v) for v in values) and not (record.sentiment_arc or [])


def _has_failed(record: LeadAnalysis) -> bool:
    return record.status == "failed" or bool(record.error)


def _already_swept(record: LeadAnalysis) -> bool:
    """Nothing left to clear — the new failure semantics are already in force."""
    return record.status == "failed" and record.agent_debrief is None and record.bant_breakdown is None


def classify(record: LeadAnalysis) -> str:
    """What this row needs: `sweep`, or why it is left alone —
    `kept_no_failure` (nothing went wrong), `kept_scored` (a failure that
    somehow holds real scores: reported, never overwritten), or `skip`
    (already at the new failure semantics)."""
    if not _has_failed(record):
        return "kept_no_failure"
    if not _carries_no_score(record):
        return "kept_scored"
    return "skip" if _already_swept(record) else "sweep"


def sweep(db: Session, *, apply: bool = False, batch_size: int = BATCH_SIZE) -> SweepStats:
    """Rewrite every zero-score failure row through the current failure
    branch. Reports without writing unless `apply`."""
    stats = SweepStats()
    after = ""
    while True:
        batch = (
            db.query(LeadAnalysis)
            .execution_options(**_ALL_TENANTS)
            .filter(LeadAnalysis.id > after)
            .order_by(LeadAnalysis.id)
            .limit(batch_size)
            .all()
        )
        if not batch:
            return stats
        after = batch[-1].id
        for record in batch:
            stats.scanned += 1
            verdict = classify(record)
            if verdict == "kept_scored":
                stats.kept_scored += 1
            elif verdict == "kept_no_failure":
                stats.kept_no_failure += 1
            elif verdict == "sweep":
                stats.swept += 1
                logger.info("  %s (status=%s, verdict=%s) -> failed, scores cleared",
                            record.call_id, record.status, record.lead_verdict)
                if apply:
                    write_outcome(db, record, AnalysisOutcome(
                        payload=None, error=(record.error or DEFAULT_REASON)[:500],
                        started_at=datetime.now(timezone.utc),
                    ))
        if apply:
            db.commit()
        else:
            db.rollback()
            db.expire_all()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    parser.add_argument("--dry-run", action="store_true",
                        help="report only — the default, accepted so it can be said out loud")
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    from app.database import SessionLocal

    db = SessionLocal()
    try:
        stats = sweep(db, apply=args.apply, batch_size=args.batch_size)
    finally:
        db.close()

    mode = "committed" if args.apply else "DRY RUN — nothing written"
    logger.info("%s: scanned=%d swept=%d kept(scored failures)=%d kept(no failure)=%d",
                mode, stats.scanned, stats.swept, stats.kept_scored, stats.kept_no_failure)
    if stats.swept and not args.apply:
        logger.info("re-run with --apply to write these %d rows", stats.swept)
    return 0


if __name__ == "__main__":
    sys.exit(main())
