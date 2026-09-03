"""add_lead_audit_and_soft_delete

Revision ID: x7q8r9s0t1u2
Revises: w6p7q8r9s0t1
Create Date: 2026-09-03 00:00:00.000000

Two additions to `leads`, both requested together as "lead add-into-system audit":

1. Provenance — `created_by` / `created_by_role`. `assigned_to` already records
   who OWNS a lead, but nothing recorded who PUT IT IN. Those diverge the moment
   a founder adds a lead and hands it to a telecaller, which is exactly the flow
   being added alongside this migration, so "who added this?" was unanswerable.
   `created_by_role` is a snapshot, not a join: a telecaller later promoted (or
   deactivated) must not retroactively rewrite the history of leads they added.

2. Soft delete — `deleted_at` / `deleted_by`. A founder deleting a lead should
   not vaporise its calls, transcripts, analysis or closed-won revenue, all of
   which key off the lead's contact_key. Archiving hides it from every list while
   leaving that history joinable; permanent deletion stays available as a
   separate, explicit action at the API layer.

All four columns are nullable with no backfill — a NULL `created_by` honestly
means "created before provenance was tracked", which is better than guessing
`assigned_to` and inventing an audit trail that was never observed.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "x7q8r9s0t1u2"
down_revision = "w6p7q8r9s0t1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("leads", sa.Column("created_by", sa.String(length=255), nullable=True))
    op.add_column("leads", sa.Column("created_by_role", sa.String(length=20), nullable=True))
    op.add_column("leads", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("leads", sa.Column("deleted_by", sa.String(length=255), nullable=True))

    op.create_index(op.f("ix_leads_created_by"), "leads", ["created_by"])
    op.create_index(op.f("ix_leads_deleted_at"), "leads", ["deleted_at"])

    op.create_foreign_key(
        "fk_leads_created_by_users", "leads", "users", ["created_by"], ["id"], ondelete="SET NULL"
    )
    op.create_foreign_key(
        "fk_leads_deleted_by_users", "leads", "users", ["deleted_by"], ["id"], ondelete="SET NULL"
    )


def downgrade() -> None:
    op.drop_constraint("fk_leads_deleted_by_users", "leads", type_="foreignkey")
    op.drop_constraint("fk_leads_created_by_users", "leads", type_="foreignkey")
    op.drop_index(op.f("ix_leads_deleted_at"), table_name="leads")
    op.drop_index(op.f("ix_leads_created_by"), table_name="leads")
    op.drop_column("leads", "deleted_by")
    op.drop_column("leads", "deleted_at")
    op.drop_column("leads", "created_by_role")
    op.drop_column("leads", "created_by")
