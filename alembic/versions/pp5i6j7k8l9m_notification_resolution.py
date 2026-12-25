"""Escalations get a real closed state, separate from "read"

Revision ID: pp5i6j7k8l9m
Revises: oo4h5i6j7k8l
Create Date: 2026-12-26 00:00:00.000000

`notifications.read_at` used to double as "this escalation is closed", so
"mark all read" silently closed every open escalation and the next sweep
raised them all again. `resolved_at` is the closed state; `resolved_by` is set
only when a person closed it by hand.

Backfill: escalations already read were, under the old rule, closed.
"""

import sqlalchemy as sa

from alembic import op

revision = "pp5i6j7k8l9m"
down_revision = "oo4h5i6j7k8l"
branch_labels = None
depends_on = None

INDEX = "ix_notifications_org_type_resolved"


def _columns(bind):
    return {c["name"] for c in sa.inspect(bind).get_columns("notifications")}


def upgrade() -> None:
    bind = op.get_bind()
    cols = _columns(bind)
    if "resolved_at" not in cols:
        op.add_column("notifications", sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True))
    if "resolved_by" not in cols:
        op.add_column("notifications", sa.Column("resolved_by", sa.String(255), nullable=True))
    op.execute(
        "UPDATE notifications SET resolved_at = read_at "
        "WHERE type IN ('speed_to_lead','missed_call','rechurn_capped') "
        "AND read_at IS NOT NULL AND resolved_at IS NULL"
    )
    if INDEX not in {i["name"] for i in sa.inspect(bind).get_indexes("notifications")}:
        op.create_index(INDEX, "notifications", ["org_id", "type", "resolved_at"])


def downgrade() -> None:
    bind = op.get_bind()
    if INDEX in {i["name"] for i in sa.inspect(bind).get_indexes("notifications")}:
        op.drop_index(INDEX, table_name="notifications")
    cols = _columns(bind)
    for name in ("resolved_by", "resolved_at"):
        if name in cols:
            op.drop_column("notifications", name)
