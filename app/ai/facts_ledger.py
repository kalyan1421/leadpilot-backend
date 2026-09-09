"""Writes Stage A facts into `lead_facts` and reads them back for memory.

Supersession is deliberately simple:
  * a fact with the same (lead, category) and the same normalised text as an
    active row is a repeat — skipped, the earlier provenance stands;
  * a NEW fact in a BANT axis (budget/authority/need/timeline) with a
    different value replaces the axis: every older active row in that axis
    becomes `superseded` and points at the new row. "Budget 50L" in call 1
    and "budget 80L-1Cr" in call 2 leaves both rows, one active;
  * objections, commitments and preferences accumulate; nothing here decides
    that an objection was resolved — that is a later, explicit change.
`retracted` exists for a human correction and is never set by this module.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, List, Optional

from sqlalchemy.orm import Session

from app.ai.extract import BANT_AXES, CallFacts
from app.models_facts import LeadFact

logger = logging.getLogger(__name__)

# What a fact's `confidence` means: how directly it was said.
CONFIDENCE_EXPLICIT = 0.9
CONFIDENCE_WEAK = 0.6
CONFIDENCE_LISTED = 0.8      # objections / commitments the model listed verbatim
CONFIDENCE_NARRATIVE = 0.7   # location / product interest from the summary block


@dataclass(frozen=True)
class FactCandidate:
    category: str
    text: str
    turn: Optional[int]
    confidence: float


def normalise(text: str) -> str:
    """Key used to decide "same fact": case, whitespace and punctuation-insensitive."""
    return re.sub(r"[^\w\s]", "", (text or "").lower()).strip()


def candidates_from_facts(facts: CallFacts) -> List[FactCandidate]:
    """Pure: the ledger rows a fact sheet implies, before dedup."""
    out: List[FactCandidate] = []
    for axis in BANT_AXES:
        a = facts.axis(axis)
        if a.discussed and a.value and a.value.strip():
            conf = CONFIDENCE_EXPLICIT if a.strength == "explicit" else CONFIDENCE_WEAK
            out.append(FactCandidate(axis, a.value.strip(), a.evidence_turn, conf))
    for o in facts.objections:
        if o.text.strip():
            out.append(FactCandidate("objection", f"{o.category}: {o.text.strip()}", o.turn, CONFIDENCE_LISTED))
    for c in facts.commitments:
        if c.text.strip():
            out.append(FactCandidate("commitment", f"{c.by}: {c.text.strip()}", c.turn, CONFIDENCE_LISTED))
    n = facts.narrative
    if n.location and n.location.strip():
        out.append(FactCandidate("preference", f"location: {n.location.strip()}", None, CONFIDENCE_NARRATIVE))
    if n.product_interest and n.product_interest.strip():
        out.append(FactCandidate("preference", f"interested in: {n.product_interest.strip()}", None,
                                 CONFIDENCE_NARRATIVE))
    return out


def active_facts(db: Session, lead_id: str) -> List[LeadFact]:
    return (
        db.query(LeadFact)
        .filter(LeadFact.lead_id == lead_id, LeadFact.status == "active")
        .order_by(LeadFact.created_at.asc(), LeadFact.id.asc())
        .all()
    )


def record_facts(db: Session, call: Any, facts: CallFacts, *, lead_id: Optional[str] = None,
                 org_id: Optional[str] = None, commit: bool = True) -> List[LeadFact]:
    """Append this call's facts for its lead. `call` is the AudioCall row (or
    anything with call_id / lead_id / org_id); an explicit `lead_id` wins.
    Returns the rows that were actually inserted."""
    lead = lead_id or getattr(call, "lead_id", None)
    call_id = getattr(call, "call_id", None)
    if not lead:
        logger.info(f"facts ledger: call {call_id} has no lead_id — nothing recorded")
        return []
    org = org_id or getattr(call, "org_id", None)
    existing = active_facts(db, lead)
    inserted: List[LeadFact] = []
    for cand in candidates_from_facts(facts):
        key = normalise(cand.text)
        # Only an ACTIVE row makes this a repeat: "50 lakh" said again after
        # "80 lakh" superseded it is a new statement and takes the axis back.
        same = [f for f in existing
                if f.status == "active" and f.category == cand.category and normalise(f.text) == key]
        if same:
            continue
        row = LeadFact(org_id=org, lead_id=lead, call_id=call_id, category=cand.category, text=cand.text,
                       turn=cand.turn, confidence=cand.confidence, status="active")
        db.add(row)
        db.flush()
        if cand.category in BANT_AXES:
            for old in [f for f in existing if f.category == cand.category and f.status == "active"]:
                old.status = "superseded"
                old.superseded_by = row.id
        existing.append(row)
        inserted.append(row)
    if commit:
        db.commit()
    if inserted:
        logger.info(f"facts ledger: recorded {len(inserted)} fact(s) for lead {lead} from call {call_id}")
    return inserted


def record_analysis_facts(db: Session, call: Any, analysis: Optional[dict], *, lead_id: Optional[str] = None,
                          org_id: Optional[str] = None, commit: bool = True) -> List[LeadFact]:
    """`record_facts` for what `analyze_call` returns: reads the `facts`
    key a facts-mode analysis carries (an llm-mode or failed analysis has
    none — nothing is recorded, nothing raised). The one call the pipeline
    makes after persisting an analysis."""
    payload = (analysis or {}).get("facts")
    if not isinstance(payload, dict):
        return []
    facts = CallFacts.model_validate(payload)
    return record_facts(db, call, facts, lead_id=lead_id, org_id=org_id, commit=commit)


def facts_block(rows: List[LeadFact], *, call_index_by_id: Optional[dict] = None) -> str:
    """Render active facts for a prompt: one line each, with provenance."""
    lines = []
    for f in rows:
        idx = (call_index_by_id or {}).get(f.call_id)
        where = f"call {idx}" if idx else "an earlier call"
        if f.turn:
            where += f", turn {f.turn}"
        lines.append(f"- [{f.category}] {f.text} ({where}; confidence {f.confidence:.1f})")
    return "\n".join(lines) or "(no facts recorded yet)"


__all__ = [
    "CONFIDENCE_EXPLICIT", "CONFIDENCE_WEAK", "CONFIDENCE_LISTED", "CONFIDENCE_NARRATIVE",
    "FactCandidate", "normalise", "candidates_from_facts", "active_facts", "record_facts",
    "record_analysis_facts", "facts_block",
]
