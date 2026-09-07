"""add_lead_client_since

Revision ID: z9s0t1u2v3w4
Revises: y8r9s0t1u2v3
Create Date: 2026-09-05 00:00:00.000000

Adds `leads.client_since` — when a lead became a CUSTOMER, as distinct from
both its pipeline stage and its won-deal timestamp.

Why a column and not a 10th kanban stage: every revenue, monthly-goal,
leakage and zombie query in app/api/dashboard.py tests
`pipeline_stage == "Closed Won"`. A lead moved onward into a "Client" stage
would silently stop counting toward revenue — the reporting regression this
design exists to avoid.

Why not reuse `closed_at`: that tracks a won DEAL and is deliberately cleared
when a lead is reopened (see `_apply_stage_update`), so revenue never
double-counts. Being a customer is not undone by reopening a deal, so
`client_since` survives a move out of Closed Won and is only ever cleared by
an explicit un-mark.

BACKFILL: leads already sitting in Closed Won are marked as clients using
their existing `closed_at` (falling back to `updated_at` for older rows that
predate closed_at). Without this, an org's entire existing customer list would
read as "no clients yet" the moment this ships, and the only way to fix it
would be re-closing every won deal by hand.

Nullable with no server default: NULL means "not a client", which is the
correct state for every lead this backfill doesn't touch.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "z9s0t1u2v3w4"
down_revision = "y8r9s0t1u2v3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Idempotent by necessity: app/main.py calls Base.metadata.create_all() at
    # startup, so on any environment where the API has already booted with these
    # models present, the TABLES exist while alembic_version does not know it.
    # (create_all creates tables but never ALTERs an existing one, which is
    # exactly why leads.client_since was missing in production on 2026-09-07
    # while org_services already existed.) Same guard pattern as
    # u4n5o6p7q8r9_add_capture_telemetry.
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if "client_since" not in {c["name"] for c in inspector.get_columns("leads")}:
        op.add_column("leads", sa.Column("client_since", sa.DateTime(timezone=True), nullable=True))

    if "ix_leads_client_since" not in {i["name"] for i in sa.inspect(bind).get_indexes("leads")}:
        op.create_index("ix_leads_client_since", "leads", ["client_since"])

    # COALESCE order matters: closed_at is the honest "when the deal was won"
    # timestamp; updated_at is only a fallback for rows closed before closed_at
    # was tracked. Archived (soft-deleted) leads are backfilled too — restoring
    # one must not silently lose the fact that they were a customer.
    # Safe to re-run: the WHERE clause skips rows already set.
    op.execute(
        """
        UPDATE leads
           SET client_since = COALESCE(closed_at, updated_at, created_at)
         WHERE pipeline_stage = 'Closed Won'
           AND client_since IS NULL
        """
    )

def downgrade() -> None:
    op.drop_index("ix_leads_client_since", table_name="leads")
    op.drop_column("leads", "client_since")
