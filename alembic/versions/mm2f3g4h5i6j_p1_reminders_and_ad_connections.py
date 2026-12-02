"""p1 visit reminders and ad-platform connections

Revision ID: mm2f3g4h5i6j
Revises: ll1e2f3g4h5i
Create Date: 2026-12-02 00:00:00.000000

Adds:
  client_visits.reminder_24h_sent_at   R14 — T-24h reminder fired (once)
  client_visits.reminder_2h_sent_at    R14 — T-2h reminder fired (once)
  ad_platform_connections              R17 — per-org, per-platform switch,
                                       non-secret ids, and an ENCRYPTED token

The reminder stamps are what make "fires once each" true across beat
restarts and overlapping runs: the sweep claims a row by setting its stamp
in the same UPDATE that selects it.

Idempotent, like ll1e2f3g4h5i.
"""

import sqlalchemy as sa

from alembic import op

revision = "mm2f3g4h5i6j"
down_revision = "ll1e2f3g4h5i"
branch_labels = None
depends_on = None


def _tables(bind):
    return set(sa.inspect(bind).get_table_names())


def _columns(bind, table):
    insp = sa.inspect(bind)
    if table not in set(insp.get_table_names()):
        return set()
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()

    visit_cols = _columns(bind, "client_visits")
    for col in ("reminder_24h_sent_at", "reminder_2h_sent_at"):
        if col not in visit_cols:
            op.add_column("client_visits", sa.Column(col, sa.DateTime(timezone=True), nullable=True))

    if "ad_platform_connections" not in _tables(bind):
        op.create_table(
            "ad_platform_connections",
            sa.Column("id", sa.String(255), primary_key=True),
            sa.Column("org_id", sa.String(255), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("platform", sa.String(20), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("config", sa.JSON(), nullable=True),
            sa.Column("secret_encrypted", sa.Text(), nullable=True),
            sa.Column("updated_by", sa.String(255), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("org_id", "platform", name="uq_ad_platform_connections_org_platform"),
        )
        op.create_index("ix_ad_platform_connections_id", "ad_platform_connections", ["id"])
        op.create_index("ix_ad_platform_connections_org_id", "ad_platform_connections", ["org_id"])


def downgrade() -> None:
    bind = op.get_bind()
    if "ad_platform_connections" in _tables(bind):
        op.drop_table("ad_platform_connections")
    visit_cols = _columns(bind, "client_visits")
    for col in ("reminder_2h_sent_at", "reminder_24h_sent_at"):
        if col in visit_cols:
            op.drop_column("client_visits", col)
