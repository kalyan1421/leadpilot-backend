"""Sequential lead and client numbers, and per-org ID format

Revision ID: oo4h5i6j7k8l
Revises: nn3g4h5i6j7k
Create Date: 2026-12-02 00:00:00.000000

Display IDs were ORG-SLUG-<first 8 hex of the uuid>, e.g. VELVO-MEDIA-A1CEFC1C.
They become <prefix>-<zero-padded sequence>, e.g. VELVO-00001 for leads and
VELVO-C-00001 for clients, with the prefixes and digit count set per org.

Backfill: every existing lead is numbered per org by created_at; every lead
that is already a client is numbered by client_since. The per-org counters
start after the highest number used. The UUID stays the real key everywhere.
"""

import sqlalchemy as sa

from alembic import op

revision = "oo4h5i6j7k8l"
down_revision = "nn3g4h5i6j7k"
branch_labels = None
depends_on = None


def _columns(bind, table):
    insp = sa.inspect(bind)
    return {c["name"] for c in insp.get_columns(table)} if table in insp.get_table_names() else set()


def upgrade() -> None:
    bind = op.get_bind()
    org_cols = _columns(bind, "organizations")
    for name, col in (
        ("lead_id_prefix", sa.Column("lead_id_prefix", sa.String(20), nullable=True)),
        ("client_id_prefix", sa.Column("client_id_prefix", sa.String(20), nullable=True)),
        ("id_digits", sa.Column("id_digits", sa.Integer(), nullable=True)),
        ("next_lead_number", sa.Column("next_lead_number", sa.Integer(), nullable=False, server_default="1")),
        ("next_client_number", sa.Column("next_client_number", sa.Integer(), nullable=False, server_default="1")),
    ):
        if name not in org_cols:
            op.add_column("organizations", col)

    lead_cols = _columns(bind, "leads")
    if "lead_number" not in lead_cols:
        op.add_column("leads", sa.Column("lead_number", sa.Integer(), nullable=True))
    if "client_number" not in lead_cols:
        op.add_column("leads", sa.Column("client_number", sa.Integer(), nullable=True))

    # Backfill in creation order, per org.
    op.execute(
        """
        UPDATE leads SET lead_number = n.rn
        FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY org_id ORDER BY created_at, id) AS rn
              FROM leads WHERE org_id IS NOT NULL) n
        WHERE leads.id = n.id AND leads.lead_number IS NULL
        """
    )
    op.execute(
        """
        UPDATE leads SET client_number = n.rn
        FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY org_id ORDER BY client_since, created_at, id) AS rn
              FROM leads WHERE org_id IS NOT NULL AND client_since IS NOT NULL) n
        WHERE leads.id = n.id AND leads.client_number IS NULL
        """
    )
    op.execute(
        """
        UPDATE organizations o SET
          next_lead_number = COALESCE((SELECT MAX(lead_number) FROM leads l WHERE l.org_id = o.id), 0) + 1,
          next_client_number = COALESCE((SELECT MAX(client_number) FROM leads l WHERE l.org_id = o.id), 0) + 1
        """
    )
    op.create_unique_constraint("uq_leads_org_lead_number", "leads", ["org_id", "lead_number"])
    op.create_unique_constraint("uq_leads_org_client_number", "leads", ["org_id", "client_number"])


def downgrade() -> None:
    op.drop_constraint("uq_leads_org_client_number", "leads", type_="unique")
    op.drop_constraint("uq_leads_org_lead_number", "leads", type_="unique")
    for col in ("client_number", "lead_number"):
        op.drop_column("leads", col)
    for col in ("next_client_number", "next_lead_number", "id_digits", "client_id_prefix", "lead_id_prefix"):
        op.drop_column("organizations", col)
