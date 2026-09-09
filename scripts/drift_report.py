"""
Drift report by hand — the same computation the weekly Celery task runs
(app/workers/tasks_ops.py) and GET /api/admin/ai/drift serves.

Compares the last 7 days of completed analyses against the trailing 8 weeks:
verdict shares (Hot/Warm/Cold/Junk) and mean BANT, flagged when a share moves
more than 15 points or mean BANT more than 10. Reads only; never calls a
provider. Use --notify to also write the founder notification the weekly
job would write.

Usage:
  python scripts/drift_report.py --org <org_id>
  python scripts/drift_report.py --all
  python scripts/drift_report.py --org <org_id> --json
  python scripts/drift_report.py --all --notify          # what the beat job does

Exit code: 0 always (drift is information, not a failure) unless the
database is unreachable.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import argparse
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)


def _print_report(org_id: str, report: Dict[str, Any]) -> None:
    r, b = report["recent"], report["baseline"]
    print("=" * 72)
    print(f"org {org_id}   {'DRIFTED' if report['drifted'] else 'stable'}"
          f"{'   (insufficient data)' if report.get('insufficient_data') else ''}")
    print("-" * 72)
    print(f"{'':10} {'recent 7d':>12} {'trailing 8w':>12} {'delta':>8}")
    for v, share in r["shares"].items():
        print(f"{v:10} {share:>11.1f}% {b['shares'][v]:>11.1f}% {report['deltas']['shares'][v]:>+8.1f}")
    mb_r = f"{r['mean_bant']:.1f}" if r["mean_bant"] is not None else "-"
    mb_b = f"{b['mean_bant']:.1f}" if b["mean_bant"] is not None else "-"
    mb_d = f"{report['deltas']['mean_bant']:+.1f}" if report["deltas"]["mean_bant"] is not None else "-"
    print(f"{'mean BANT':10} {mb_r:>12} {mb_b:>12} {mb_d:>8}")
    print(f"{'n':10} {r['n']:>12} {b['n']:>12}")
    print()
    print(report["message"])


def run(argv: Optional[List[str]] = None, db=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    target = ap.add_mutually_exclusive_group(required=True)
    target.add_argument("--org", help="organisation id")
    target.add_argument("--all", action="store_true", help="every organisation")
    ap.add_argument("--json", action="store_true", help="print the raw report(s) as JSON")
    ap.add_argument("--notify", action="store_true",
                    help="write the founder notification for drifted orgs (what the weekly job does)")
    ap.add_argument("--now", help="ISO timestamp to evaluate as of (default: now, UTC)")
    args = ap.parse_args(argv)

    from app.db.tenancy import tenant
    from app.services import ai_metrics
    from app.workers.tasks_ops import run_drift_report

    now = datetime.fromisoformat(args.now) if args.now else None
    own_session = db is None
    if own_session:
        from app.database import SessionLocal
        db = SessionLocal()
    try:
        if args.all:
            summary = run_drift_report(db, now=now, notify=args.notify)
            reports = summary["reports"]
        else:
            with tenant(args.org):
                report = ai_metrics.drift(db, args.org, now)
                report["message"] = ai_metrics.drift_message(report)
            reports = {args.org: report}
            if args.notify and report["drifted"]:
                from app.utils.notifications import add_notification
                from app.workers.tasks_ops import DRIFT_NOTIFICATION_TYPE
                add_notification(db, org_id=args.org, notification_type=DRIFT_NOTIFICATION_TYPE,
                                 title="AI scoring drift detected this week", message=report["message"],
                                 severity="warning", entity_type="organization", entity_id=args.org,
                                 actor_name="LeadPilot")
                db.commit()
        if args.json:
            print(json.dumps(reports, indent=2, ensure_ascii=False))
        else:
            for org_id, report in reports.items():
                _print_report(org_id, report)
            if not reports:
                print("No organisations found.")
        return 0
    finally:
        if own_session:
            db.close()


if __name__ == "__main__":
    sys.exit(run())
