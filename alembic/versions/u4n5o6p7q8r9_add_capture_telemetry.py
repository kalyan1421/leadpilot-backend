"""add_capture_telemetry

Revision ID: u4n5o6p7q8r9
Revises: t3m4n5o6p7q8
Create Date: 2026-08-24 00:00:00.000000

Adds capture_telemetry — one row per on-device call-recording capture
attempt (found/not-found/permission-denied/etc.), tagged with the reporting
device's manufacturer/model/OS version, so failure rate can be broken down
by device/OEM. See app/models.py's CaptureTelemetry docstring for why.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "u4n5o6p7q8r9"
down_revision = "t3m4n5o6p7q8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "capture_telemetry",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("org_id", sa.String(length=255), nullable=False),
        sa.Column("telecaller_id", sa.String(length=255), nullable=True),
        sa.Column("outcome", sa.String(length=30), nullable=False),
        sa.Column("device_manufacturer", sa.String(length=100), nullable=True),
        sa.Column("device_model", sa.String(length=150), nullable=True),
        sa.Column("os_version", sa.String(length=50), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"]),
        sa.ForeignKeyConstraint(["telecaller_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_capture_telemetry_org_id"), "capture_telemetry", ["org_id"])
    op.create_index(op.f("ix_capture_telemetry_telecaller_id"), "capture_telemetry", ["telecaller_id"])
    op.create_index(op.f("ix_capture_telemetry_outcome"), "capture_telemetry", ["outcome"])
    op.create_index(
        op.f("ix_capture_telemetry_device_manufacturer"), "capture_telemetry", ["device_manufacturer"]
    )
    op.create_index(op.f("ix_capture_telemetry_created_at"), "capture_telemetry", ["created_at"])


def downgrade() -> None:
    op.drop_table("capture_telemetry")
