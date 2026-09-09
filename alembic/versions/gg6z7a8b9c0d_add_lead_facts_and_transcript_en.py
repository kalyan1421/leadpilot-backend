"""add lead_facts ledger + audio_calls.transcript_en

Phase 5 (facts-then-rubric scoring). `lead_facts` is the append-only fact
ledger every Stage A extraction writes to (app.ai.facts_ledger); the memory
bubble reads its active rows. `audio_calls.transcript_en` holds the
once-persisted English translation so "View English" is a cache hit.

Revision ID: gg6z7a8b9c0d
Revises: ii8b9c0d1e2f
Create Date: 2026-09-09
"""
from alembic import op
import sqlalchemy as sa

revision = "gg6z7a8b9c0d"
down_revision = "ii8b9c0d1e2f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Idempotent by necessity, like every recent migration here: app/main.py
    # called Base.metadata.create_all() at startup for months, so on any
    # database where the API booted with these models present the table and
    # column already exist while alembic_version does not know it. Production
    # hit exactly this on 2026-09-07 (DuplicateTable on org_services), and CI
    # reproduces the same shape on purpose. The two halves are guarded
    # separately: a database can have one without the other.
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if "transcript_en" not in {c["name"] for c in inspector.get_columns("audio_calls")}:
        op.add_column("audio_calls", sa.Column("transcript_en", sa.JSON(), nullable=True))

    if "lead_facts" in inspector.get_table_names():
        return

    op.create_table(
        "lead_facts",
        sa.Column("id", sa.String(length=255), primary_key=True),
        sa.Column("org_id", sa.String(length=255), sa.ForeignKey("organizations.id"), nullable=True),
        sa.Column("lead_id", sa.String(length=255), sa.ForeignKey("leads.id", ondelete="CASCADE"), nullable=False),
        sa.Column("call_id", sa.String(length=255), sa.ForeignKey("audio_calls.call_id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("category", sa.String(length=20), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("turn", sa.Integer(), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=False, server_default="0.5"),
        sa.Column("status", sa.String(length=12), nullable=False, server_default="active"),
        sa.Column("superseded_by", sa.String(length=255), sa.ForeignKey("lead_facts.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    )
    op.create_index("ix_lead_facts_org_id", "lead_facts", ["org_id"])
    op.create_index("ix_lead_facts_lead_id", "lead_facts", ["lead_id"])
    op.create_index("ix_lead_facts_call_id", "lead_facts", ["call_id"])
    op.create_index("ix_lead_facts_status", "lead_facts", ["status"])
    op.create_index("ix_lead_facts_lead_status_created", "lead_facts", ["lead_id", "status", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_lead_facts_lead_status_created", table_name="lead_facts")
    op.drop_index("ix_lead_facts_status", table_name="lead_facts")
    op.drop_index("ix_lead_facts_call_id", table_name="lead_facts")
    op.drop_index("ix_lead_facts_lead_id", table_name="lead_facts")
    op.drop_index("ix_lead_facts_org_id", table_name="lead_facts")
    op.drop_table("lead_facts")
    op.drop_column("audio_calls", "transcript_en")
