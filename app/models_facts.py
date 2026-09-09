"""The fact ledger: append-only, per-lead, with provenance.

`memory_bubble` used to discard the previous bubble and re-derive it from the
last 15 analyses, so a fact could silently mutate or vanish between rebuilds.
Every Stage A extraction now appends its facts here instead
(app.ai.facts_ledger.record_facts); a later fact that contradicts an earlier
one in the same BANT axis marks the earlier one `superseded` and points at
its replacement, never deletes it. Every row names the call and turn it came
from, so the founder can see WHY the app believes a lead has a 2 lakh budget.

Kept in its own module so the AI package owns its schema; app/models.py
imports it at the end so the table registers on `Base.metadata` alongside
everything else (same pattern as models_llm).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.sql import func

from app.database import Base

FACT_CATEGORIES: tuple[str, ...] = (
    "budget", "authority", "need", "timeline", "objection", "commitment", "preference", "other",
)
FACT_STATUSES: tuple[str, ...] = ("active", "superseded", "retracted")


class LeadFact(Base):
    __tablename__ = "lead_facts"

    id = Column(String(255), primary_key=True, default=lambda: str(uuid.uuid4()))
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=True, index=True)
    # CASCADE: a permanently deleted lead takes its facts with it — they have
    # no meaning without the person they describe (unlike its calls, which
    # keep their transcripts under SET NULL).
    lead_id = Column(String(255), ForeignKey("leads.id", ondelete="CASCADE"), nullable=False, index=True)
    # SET NULL: a call row can go while the fact it produced stays useful.
    call_id = Column(String(255), ForeignKey("audio_calls.call_id", ondelete="SET NULL"),
                     nullable=True, index=True)
    category = Column(String(20), nullable=False)      # one of FACT_CATEGORIES
    text = Column(Text, nullable=False)
    turn = Column(Integer, nullable=True)              # 1-based transcript turn; None from digests
    confidence = Column(Float, nullable=False, default=0.5)
    status = Column(String(12), nullable=False, default="active", index=True)   # one of FACT_STATUSES
    superseded_by = Column(String(255), ForeignKey("lead_facts.id", ondelete="SET NULL"), nullable=True)
    # Python-side default on purpose: the ledger is read in insertion order
    # (active_facts orders by created_at, then id) and one call inserts
    # several rows in one transaction. Postgres' now() is the TRANSACTION
    # start time and SQLite's CURRENT_TIMESTAMP has second resolution, so a
    # server default gives every row of a call the same stamp and the
    # tiebreak on a random uuid scrambles them. The server_default stays for
    # raw SQL inserts.
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc),
                        server_default=func.now(), nullable=False)

    __table_args__ = (
        # The memory bubble's one query: active facts for a lead, in order.
        Index("ix_lead_facts_lead_status_created", "lead_id", "status", "created_at"),
    )

    def __repr__(self) -> str:
        return f"<LeadFact(lead_id='{self.lead_id}', category='{self.category}', status='{self.status}')>"
