"""The LLM ledger: one row per model generation (including failed attempts).

Kept in its own module so the AI package owns its schema; `app/models.py`
imports it at the end so the table registers on `Base.metadata` alongside
everything else. Rows are written by `app.ai.ledger.record_generation` from
the gateway; nothing in the request path reads them yet — they exist so
history can be re-scored after a prompt fix, costs can be reported per stage
from real traffic, and a model-vs-prompt change can be attributed.
"""

from __future__ import annotations

import uuid

from sqlalchemy import Column, DateTime, Float, Integer, Numeric, String, Text
from sqlalchemy.sql import func

from app.database import Base


class LlmGeneration(Base):
    __tablename__ = "llm_generations"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    org_id = Column(String, nullable=True, index=True)
    call_id = Column(String, nullable=True, index=True)
    stage = Column(String(40), nullable=False, index=True)      # score | sentiment | digest | memory | brief | role_classify
    provider = Column(String(20), nullable=False)
    model = Column(String(80), nullable=False)
    prompt_name = Column(String(40), nullable=False)
    prompt_version = Column(String(20), nullable=False)
    prompt_sha256 = Column(String(64), nullable=False)
    temperature = Column(Float, nullable=False)
    max_output_tokens = Column(Integer, nullable=False)
    prompt_tokens = Column(Integer, nullable=False, default=0)
    completion_tokens = Column(Integer, nullable=False, default=0)
    thinking_tokens = Column(Integer, nullable=False, default=0)
    latency_ms = Column(Integer, nullable=False, default=0)
    cost_inr = Column(Numeric(10, 4), nullable=False, default=0)
    finish_reason = Column(String(10), nullable=False)          # stop | length | error
    attempt = Column(Integer, nullable=False, default=1)
    raw_response = Column(Text, nullable=False, default="")     # the model's raw output, so history can be re-scored
    error = Column(Text, nullable=True)

    def __repr__(self) -> str:
        return (f"<LlmGeneration(stage='{self.stage}', provider='{self.provider}', "
                f"model='{self.model}', call_id='{self.call_id}', finish='{self.finish_reason}')>")
