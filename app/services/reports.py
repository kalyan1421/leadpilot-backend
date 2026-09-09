"""Report previews — the four founder reports, each assembled from the SAME
services the corresponding dashboard page uses.

That reuse is the point: a preview that recomputed its own figures would be
free to disagree with the page the founder just came from. Nothing is
persisted or scheduled here; this is a read-only preview of what a report
would contain right now.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.services import insights as insights_service
from app.services import telecallers as telecallers_service
from app.services.dashboard_common import DEFAULT_WINDOW_DAYS, alert_config

REPORT_TYPES = ["weekly_summary", "telecaller_performance", "lead_quality", "leakage"]


def preview(db: Session, org_id: str, report_type: str, *, days: Optional[int] = DEFAULT_WINDOW_DAYS) -> Dict[str, Any]:
    if report_type not in REPORT_TYPES:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"report_type must be one of {REPORT_TYPES}",
        )

    if report_type == "weekly_summary":
        cfg = alert_config(db, org_id)
        data = insights_service.snapshot(db, org_id, days=days)
        data["zombie_count"] = len(insights_service.zombie_leads(db, org_id, cfg["zombie_days"]))
        data["wastage_count"] = len(insights_service.wasted_leads(db, org_id, cfg["wastage_days"]))
    elif report_type == "telecaller_performance":
        data = telecallers_service.performance(db, org_id, days=days)
    elif report_type == "lead_quality":
        data = insights_service.lead_quality(db, org_id, days=days)
    else:  # leakage
        cfg = alert_config(db, org_id)
        data = {
            "wastage_threshold_days": cfg["wastage_days"],
            "zombie_threshold_days": cfg["zombie_days"],
            "wasted_leads": insights_service.wasted_leads(db, org_id, cfg["wastage_days"]),
            "zombie_leads": insights_service.zombie_leads(db, org_id, cfg["zombie_days"]),
        }

    return {
        "report_type": report_type,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "data": data,
    }
