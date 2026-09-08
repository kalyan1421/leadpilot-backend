"""add llm_generations ledger

One row per LLM generation attempt (stage, provider, model, prompt version +
hash, tokens, latency, cost, raw output) so analyses can be re-scored, costed
and attributed to a prompt or model change. Written by app.ai.gateway.

Revision ID: ff5y6z7a8b9c
Revises: dd3w4x5y6z7a
Create Date: 2026-09-08
"""
from alembic import op
import sqlalchemy as sa

revision = "ff5y6z7a8b9c"
down_revision = "dd3w4x5y6z7a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "llm_generations",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("org_id", sa.String(), nullable=True),
        sa.Column("call_id", sa.String(), nullable=True),
        sa.Column("stage", sa.String(length=40), nullable=False),
        sa.Column("provider", sa.String(length=20), nullable=False),
        sa.Column("model", sa.String(length=80), nullable=False),
        sa.Column("prompt_name", sa.String(length=40), nullable=False),
        sa.Column("prompt_version", sa.String(length=20), nullable=False),
        sa.Column("prompt_sha256", sa.String(length=64), nullable=False),
        sa.Column("temperature", sa.Float(), nullable=False),
        sa.Column("max_output_tokens", sa.Integer(), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("thinking_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("latency_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_inr", sa.Numeric(10, 4), nullable=False, server_default="0"),
        sa.Column("finish_reason", sa.String(length=10), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("raw_response", sa.Text(), nullable=False, server_default=""),
        sa.Column("error", sa.Text(), nullable=True),
    )
    op.create_index("ix_llm_generations_org_id", "llm_generations", ["org_id"])
    op.create_index("ix_llm_generations_call_id", "llm_generations", ["call_id"])
    op.create_index("ix_llm_generations_stage", "llm_generations", ["stage"])


def downgrade() -> None:
    op.drop_index("ix_llm_generations_stage", table_name="llm_generations")
    op.drop_index("ix_llm_generations_call_id", table_name="llm_generations")
    op.drop_index("ix_llm_generations_org_id", table_name="llm_generations")
    op.drop_table("llm_generations")
