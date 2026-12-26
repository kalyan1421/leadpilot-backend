"""Lead analysis: read/patch/run, the typed-column projection, the Score tab
payload and "chat with this call".

Owns:
  * `columns_from_payload` — the ONE derivation of the typed `lead_analysis`
    columns (verdict, BANT axes, agent dimensions, sentiment mean, attribution)
    from the analyzer's dict. `write_outcome` applies it; the migration
    `hh7a8b9c0d1e` mirrors it for the one-off backfill.
  * failure semantics (Phase 4): `run_analysis` wraps `analyze_call_strict`;
    on `AnalysisFailed` (or any exception) `write_outcome` leaves a row with
    `status='failed'`, the error, EMPTY JSON blobs and NULL score columns — no
    zero scores are ever persisted. The Score tab still renders such a row
    (`score_payload` substitutes the greyed placeholder at read time).
  * `run_lead_analysis` — POST /{call_id}/lead-analysis (manual re-run).
  * `score_payload`, `chat_answer`.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.ai import ledger
from app.db.tenancy import INCLUDE_ALL_TENANTS
from app.models import AudioCall, LeadAnalysis
from app.services import memory
from app.services.leads_intel import all_analyses_by_contact, contact_key_for, org_context
from app.utils.lead_analyzer import analyze_call_strict, empty_analysis
from app.utils.lead_intelligence import (
    call_score,
    mmss_to_seconds,
    score_trend,
    sentiment_score,
    sentiment_score_or_none,
    sentiment_timeline,
    telecaller_score,
)

logger = logging.getLogger(__name__)

#: Statuses the Score tab renders (a failed row renders the greyed placeholder).
SCORABLE = ("completed", "not_relevant", "failed")

JSON_FIELDS = (
    "bant_score", "bant_breakdown", "lead_verdict", "lead_verdict_reason", "relevance_reason",
    "sentiment_arc", "intent_tags", "entities", "call_summary", "key_points", "next_steps",
    "next_action", "agent_debrief",
)
BANT_AXES = ("budget", "authority", "need", "timeline")
AGENT_DIMENSIONS = ("opening", "discovery", "pitch", "objection_handling", "closing", "punctuality")
SCORE_COLUMNS = (
    "verdict", "bant_total", *(f"{a}_score" for a in BANT_AXES), "agent_total",
    *(f"{d}_score" for d in AGENT_DIMENSIONS), "sentiment_mean",
)
ATTRIBUTION_COLUMNS = (
    "model", "provider", "prompt_version", "rubric_version",
    "prompt_tokens", "completion_tokens", "cost_inr", "latency_ms",
)
TYPED_COLUMNS = SCORE_COLUMNS + ATTRIBUTION_COLUMNS

FAILED_DETAIL = "Lead analysis failed — check server logs"


# ---------------------------------------------------------------------------
# Typed-column projection
# ---------------------------------------------------------------------------

def _int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(round(value))


def _sentiment_mean(arc: Any) -> Optional[float]:
    if not isinstance(arc, list):
        return None
    scores = [
        float(item["score"]) for item in arc
        if isinstance(item, dict) and isinstance(item.get("score"), (int, float))
        and not isinstance(item.get("score"), bool)
    ]
    return round(sum(scores) / len(scores), 4) if scores else None


def columns_from_payload(payload: Dict[str, Any], attribution: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Typed `lead_analysis` columns from an analysis dict. Pure.

    Reads `lead_verdict`, `bant_score`, `bant_breakdown[axis].score`,
    `agent_debrief.total_score` / `<dim>_score`, the mean of
    `sentiment_arc[].score`, and `rubric_version` if the analyzer emits one.
    `attribution` (see `ledger_attribution`) supplies model/provider/prompt
    version/tokens/cost/latency; every column is None when unavailable.
    """
    breakdown = payload.get("bant_breakdown") if isinstance(payload.get("bant_breakdown"), dict) else {}
    debrief = payload.get("agent_debrief") if isinstance(payload.get("agent_debrief"), dict) else {}
    verdict = payload.get("lead_verdict")
    cols: Dict[str, Any] = {
        "verdict": verdict if isinstance(verdict, str) and verdict else None,
        "bant_total": _int_or_none(payload.get("bant_score")),
        "agent_total": _int_or_none(debrief.get("total_score")),
        "sentiment_mean": _sentiment_mean(payload.get("sentiment_arc")),
        "rubric_version": payload.get("rubric_version") or None,
    }
    for axis in BANT_AXES:
        entry = breakdown.get(axis)
        cols[f"{axis}_score"] = _int_or_none(entry.get("score")) if isinstance(entry, dict) else None
    for dim in AGENT_DIMENSIONS:
        cols[f"{dim}_score"] = _int_or_none(debrief.get(f"{dim}_score"))
    attribution = attribution or {}
    for name in ("model", "provider", "prompt_version", "prompt_tokens", "completion_tokens", "cost_inr", "latency_ms"):
        cols[name] = attribution.get(name)
    return cols


def ledger_attribution(call_id: str, since: datetime) -> Optional[Dict[str, Any]]:
    """Model/provider/prompt version and the summed tokens, cost and latency of
    every `llm_generations` row this call accrued since `since` (the run that
    produced the analysis). None when the ledger is off or wrote nothing."""
    if not ledger.enabled():
        return None
    from app.database import SessionLocal
    from app.models_llm import LlmGeneration

    db = SessionLocal()
    try:
        # Keyed by call_id (unique per call) and read by workers that may run
        # org-less legacy rows: a system read, not a tenant read.
        rows = (
            db.query(LlmGeneration)
            .execution_options(**{INCLUDE_ALL_TENANTS: True})
            .filter(LlmGeneration.call_id == call_id, LlmGeneration.created_at >= since)
            .order_by(LlmGeneration.created_at.asc())
            .all()
        )
        if not rows:
            return None
        lead = next((r for r in rows if r.stage == "score"), rows[-1])
        return {
            "model": lead.model,
            "provider": lead.provider,
            "prompt_version": lead.prompt_version,
            "prompt_tokens": sum(r.prompt_tokens or 0 for r in rows),
            "completion_tokens": sum(r.completion_tokens or 0 for r in rows),
            "cost_inr": sum((r.cost_inr or Decimal(0)) for r in rows),
            "latency_ms": sum(r.latency_ms or 0 for r in rows),
        }
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Run + persist
# ---------------------------------------------------------------------------

@dataclass
class AnalysisOutcome:
    payload: Optional[Dict[str, Any]]
    error: Optional[str]
    started_at: datetime

    @property
    def ok(self) -> bool:
        return self.payload is not None


def run_analysis(transcript: Dict[str, Any], org_ctx: Optional[Dict[str, Any]], *,
                 call_id: str, org_id: Optional[str]) -> AnalysisOutcome:
    """`analyze_call_strict` with every failure turned into an outcome. Holds
    no DB session — this is the slow, network-bound part."""
    started_at = datetime.now(timezone.utc)
    try:
        payload = analyze_call_strict(transcript, org_ctx, call_id=call_id, org_id=org_id)
    except Exception as e:  # noqa: BLE001 — AnalysisFailed and anything the gateway let through
        reason = getattr(e, "reason", None) or f"{type(e).__name__}: {str(e)[:200]}"
        logger.error("Lead analysis failed for %s: %s", call_id, reason, exc_info=getattr(e, "cause", e))
        return AnalysisOutcome(payload=None, error=reason, started_at=started_at)
    return AnalysisOutcome(payload=payload, error=None, started_at=started_at)


def ensure_record(db: Session, call_id: str, org_id: Optional[str]) -> LeadAnalysis:
    """The call's LeadAnalysis row, created (or re-stamped with org_id) and
    marked `processing`. Committed."""
    import uuid

    record = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
    if not record:
        record = LeadAnalysis(id=str(uuid.uuid4()), call_id=call_id, org_id=org_id)
        db.add(record)
    elif not record.org_id:
        record.org_id = org_id
    record.status = "processing"
    db.commit()
    return record


def write_outcome(db: Session, record: LeadAnalysis, outcome: AnalysisOutcome) -> LeadAnalysis:
    """Persist an outcome: JSON blobs + typed columns on success; on failure
    the blobs are emptied and every score column is NULL. Committed."""
    previous = record.lead_verdict
    if outcome.ok:
        payload = outcome.payload
        for field in JSON_FIELDS:
            setattr(record, field, payload.get(field))
        for name, value in columns_from_payload(
            payload, ledger_attribution(record.call_id, outcome.started_at)
        ).items():
            setattr(record, name, value)
        record.status = "completed" if payload.get("is_relevant", True) else "not_relevant"
        record.error = None
    else:
        for field in JSON_FIELDS + TYPED_COLUMNS:
            setattr(record, field, None)
        record.status = "failed"
        record.error = outcome.error or "Automatic analysis failed"
    db.commit()
    if outcome.ok:
        from app.services import automation_run  # local: avoids an import cycle

        automation_run.verdict_written(db, record, previous)
    return record


def persist_analysis(db: Session, call: AudioCall, transcript: Dict[str, Any],
                     org_ctx: Optional[Dict[str, Any]]) -> LeadAnalysis:
    """Ensure the row, run, write — on one session (the request path; the
    pipeline splits the three so no session is held across the LLM call)."""
    record = ensure_record(db, call.call_id, call.org_id)
    outcome = run_analysis(transcript, org_ctx, call_id=call.call_id, org_id=call.org_id)
    return write_outcome(db, record, outcome)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

def _record_or_404(db: Session, call_id: str) -> LeadAnalysis:
    record = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
    if not record:
        raise HTTPException(status_code=404, detail=f"No lead analysis found for call {call_id}")
    return record


def get_lead_analysis(db: Session, call_id: str) -> Dict[str, Any]:
    record = _record_or_404(db, call_id)
    return {
        "call_id": record.call_id,
        "status": record.status,
        "bant_score": record.bant_score,
        "bant_breakdown": record.bant_breakdown,
        "lead_verdict": record.lead_verdict,
        "lead_verdict_reason": record.lead_verdict_reason,
        "relevance_reason": record.relevance_reason,
        "sentiment_arc": record.sentiment_arc,
        "intent_tags": record.intent_tags,
        "entities": record.entities,
        "call_summary": record.call_summary,
        "key_points": record.key_points,
        "next_steps": record.next_steps,
        "next_action": record.next_action,
        "agent_debrief": record.agent_debrief,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "updated_at": record.updated_at.isoformat() if record.updated_at else None,
    }


def patch_lead_analysis(db: Session, call_id: str, update_data: Dict[str, Any]) -> Dict[str, Any]:
    """Telecaller correction (key points today). Deliberately does NOT
    trigger a memory rebuild — a manual correction must not cascade."""
    record = _record_or_404(db, call_id)
    for field, value in update_data.items():
        setattr(record, field, value)
    try:
        db.commit()
        db.refresh(record)
    except Exception as e:  # noqa: BLE001 — surfaced as the 500 the client always got
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to update lead analysis: {str(e)}")
    return {
        "call_id": record.call_id,
        "key_points": record.key_points,
        "updated_at": record.updated_at.isoformat() if record.updated_at else None,
    }


def run_lead_analysis(db: Session, call: AudioCall, current_user) -> Dict[str, Any]:
    """POST /{call_id}/lead-analysis: (re-)run the full scoring pass, persist
    it, rebuild the contact's memory, return the analysis. 500 on failure."""
    record = ensure_record(db, call.call_id, current_user.org_id)
    outcome = run_analysis(
        call.transcript or {"turns": []}, org_context(db, call.org_id),
        call_id=call.call_id, org_id=call.org_id,
    )
    write_outcome(db, record, outcome)
    if not outcome.ok:
        raise HTTPException(status_code=500, detail=FAILED_DETAIL)
    try:
        memory.rebuild_memory_for_call(call.call_id, db)
    except Exception as mem_err:  # noqa: BLE001 — memory is bookkeeping, never the request's failure
        logger.warning("Memory bubble rebuild skipped for %s: %s", call.call_id, mem_err)
    return {"call_id": call.call_id, "status": "completed", **outcome.payload}


# ---------------------------------------------------------------------------
# Score tab
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def dimension_status() -> Dict[str, str]:
    """Per-dimension trust status (validated|beta|hidden) from
    config/score_dimensions.json — the gold-set gate. Parsed once."""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    try:
        with open(os.path.join(root, "config", "score_dimensions.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        logger.warning("config/score_dimensions.json unreadable (%s) — every dimension is beta", e)
        return {}
    return {k: v for k, v in data.items() if not k.startswith("_")}


DIMENSIONS = [
    ("opening", "Opening", 20),
    ("discovery", "Discovery", 20),
    ("pitch", "Pitch", 20),
    ("objection_handling", "Objection Handling", 20),
    ("closing", "Closing", 20),
    ("punctuality", "Punctuality", 10),  # additive, smaller scale (PRD weight)
]


def _breakdown(debrief: Dict[str, Any]) -> List[Dict[str, Any]]:
    statuses = dimension_status()
    return [
        {
            "key": key,
            "label": label,
            "score": debrief.get(f"{key}_score") or 0,
            "max": max_score,
            "note": debrief.get(f"{key}_note") or "",
            "evidence": debrief.get(f"{key}_evidence") or [],
            "status": statuses.get(key, "beta"),
        }
        for key, label, max_score in DIMENSIONS
        if statuses.get(key, "beta") != "hidden"
    ]


def _debrief_for_display(la: LeadAnalysis) -> Dict[str, Any]:
    """A failed analysis stores no debrief (Phase 4); the Score tab still
    renders all 6 dimensions greyed at 0 with the error banner, so the
    placeholder is produced at read time instead of persisted."""
    if la.agent_debrief:
        return la.agent_debrief
    if la.status == "failed":
        return empty_analysis(la.error or "Automatic analysis failed")["agent_debrief"]
    return {}


def score_payload(db: Session, call: AudioCall, window_days: int = 7) -> Dict[str, Any]:
    """Everything the Score screen needs in ONE request: hero ring, the four
    rings with trends, the dimension breakdown, the sentiment timeline."""
    window_days = max(1, window_days)
    call_id = call.call_id
    la = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
    if not la or la.status not in SCORABLE:
        raise HTTPException(
            status_code=404,
            detail=f"No completed analysis for call {call_id}. "
                   f"Run POST /api/calls/{call_id}/lead-analysis first.",
        )

    debrief = _debrief_for_display(la)
    overall = debrief.get("total_score")
    lead_quality = round(la.bant_score) if isinstance(la.bant_score, (int, float)) else None

    arc = la.sentiment_arc or []
    transcript = call.transcript or {}
    turns = transcript.get("turns", []) if isinstance(transcript, dict) else []
    turn_seconds = {i: sec for i, t in enumerate(turns, 1) if (sec := mmss_to_seconds(t.get("timestamp"))) is not None}
    sentiment = sentiment_score(arc)
    timeline = sentiment_timeline(arc, turn_seconds=turn_seconds or None)
    hero = call_score(overall, lead_quality, sentiment_score_or_none(arc))

    # ONE grouped scan powers both the telecaller rolling score and this
    # contact's previous-call trend.
    grouped = all_analyses_by_contact(db, call.org_id)
    all_calls = [a for analyses in grouped.values() for a in analyses]
    tele_calls = (
        [a for a in all_calls if a.get("telecaller_id") == call.telecaller_id]
        if call.telecaller_id else all_calls
    )
    tele = telecaller_score(tele_calls, window_days=window_days)

    series = [
        {"call_id": a["call_id"], "overall": a.get("agent_total_score"),
         "lead_quality": round(a["bant_score"]) if isinstance(a.get("bant_score"), (int, float)) else None,
         "sentiment": a.get("sentiment_score")}
        for a in grouped.get(contact_key_for(db, call), [])
    ]
    prev: Optional[Dict[str, Any]] = None
    for idx, row in enumerate(series):
        if row["call_id"] == call_id:
            prev = series[idx - 1] if idx > 0 else None
            break

    return {
        "call_id": call_id,
        "call_score": hero,
        "rings": {
            "overall": {"value": overall or 0, "max": 100,
                        "trend": score_trend(overall, prev["overall"]) if prev else None},
            "telecaller": {"value": round(tele.get("telecaller_score") or 0), "max": 100,
                           "trend": (round(tele["trend"]) if tele.get("trend") is not None else None)},
            "lead_quality": {"value": lead_quality or 0, "max": 100,
                             "trend": score_trend(lead_quality, prev["lead_quality"]) if prev else None},
            "sentiment": {"value": sentiment, "max": 100,
                          "trend": score_trend(sentiment, prev["sentiment"]) if prev else None},
        },
        "verdict": la.lead_verdict,
        "relevance_reason": la.relevance_reason,
        "transcript_quality": (transcript.get("quality") if isinstance(transcript, dict) else None) or "ok",
        "breakdown": _breakdown(debrief),
        "script_compliance": debrief.get("script_compliance") or [],
        "strengths": debrief.get("strengths") or [],
        "improvements": debrief.get("improvements") or [],
        "sentiment_timeline": timeline,
        "analysis_status": la.status,
        "analysis_error": la.error,
    }


# ---------------------------------------------------------------------------
# Chat with this call
# ---------------------------------------------------------------------------

def chat_answer(db: Session, call: AudioCall, question: str) -> str:
    """Free-form Q&A grounded in one call's transcript + stored analysis."""
    from app.utils.sarvam import sarvam_chat

    transcript = call.transcript or {}
    turns = transcript.get("turns", []) if isinstance(transcript, dict) else []
    if not turns:
        raise HTTPException(status_code=404, detail="No transcript available for this call yet")

    transcript_text = "\n".join(
        f"Turn {i} [{t.get('role', 'USER')} @ {t.get('timestamp', '?')}]: {t.get('content', '')}"
        for i, t in enumerate(turns, 1)
    )
    la = db.query(LeadAnalysis).filter(LeadAnalysis.call_id == call.call_id).first()
    analysis_text = "No AI analysis available for this call yet."
    if la and la.status in ("completed", "not_relevant"):
        summary = la.call_summary or {}
        debrief = la.agent_debrief or {}
        analysis_text = (
            f"Verdict: {la.lead_verdict or 'unknown'}\n"
            f"Summary: {summary.get('headline', '')}\n"
            f"Key points: {', '.join(la.key_points or [])}\n"
            f"Objections raised: {', '.join(summary.get('objections_raised') or [])}\n"
            f"Telecaller strengths: {', '.join(debrief.get('strengths') or [])}\n"
            f"Telecaller improvements: {', '.join(debrief.get('improvements') or [])}"
        )
    system_prompt = (
        "You are answering questions about ONE specific sales call for a telecalling team. "
        "Answer ONLY from the transcript and analysis provided below — if the answer isn't "
        "in there, say so plainly rather than guessing. Keep answers concise (2-4 sentences "
        "unless the question needs a list).\n\n"
        f"TRANSCRIPT:\n{transcript_text}\n\nAI ANALYSIS:\n{analysis_text}"
    )
    return sarvam_chat([
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": question},
    ])
