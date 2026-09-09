"""add_tenant_composite_indexes

Revision ID: dd3w4x5y6z7a
Revises: ee4x5y6z7a8b
Create Date: 2026-09-08 00:00:00.000000

Composite (org_id, ...) indexes matching the `Index(...)` entries added to
`__table_args__` in app/models.py. Every hot query is "this org, then by
something": the dashboard lists calls by date and by lead, the kanban board
groups leads by stage, the inbox filters by owner, the follow-up reminder
sweep orders by due time, and the call-log sync is per telecaller per day.
Each of those had only the single-column `ix_<table>_org_id` to work with,
leaving the second predicate as a filter or sort over the whole org.

`lead_analysis(call_id)` was on the list too and is deliberately absent: the
column is already `unique=True, index=True` (ix_lead_analysis_call_id).

Every CREATE is guarded on the index name, in the same style as
z9s0t1u2v3w4, so this survives an environment where create_all() already
materialised the model's indexes.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "dd3w4x5y6z7a"
down_revision = "ee4x5y6z7a8b"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_audio_calls_org_created_at", "audio_calls", ["org_id", "created_at"]),
    ("ix_audio_calls_org_lead_id", "audio_calls", ["org_id", "lead_id"]),
    ("ix_leads_org_pipeline_stage", "leads", ["org_id", "pipeline_stage"]),
    ("ix_leads_org_assigned_to", "leads", ["org_id", "assigned_to"]),
    ("ix_follow_ups_org_due_at", "follow_ups", ["org_id", "due_at"]),
    ("ix_call_logs_org_telecaller_called_at", "call_logs", ["org_id", "telecaller_id", "called_at"]),
)


def _existing(table: str) -> set:
    return {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    for name, table, columns in INDEXES:
        if name not in _existing(table):
            op.create_index(name, table, columns)


def downgrade() -> None:
    for name, table, _columns in reversed(INDEXES):
        if name in _existing(table):
            op.drop_index(name, table_name=table)
