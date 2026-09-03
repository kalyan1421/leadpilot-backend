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
    # The API calls Base.metadata.create_all() at startup (see
    # t3m4n5o6p7q8's identical guard, added for the same reason): on an
    # environment where the app has already booted once with the
    # CaptureTelemetry model present, the table (and its column-level
    # `index=True` indexes) is already there with the same shape this
    # migration would otherwise try to create — reconcile harmlessly
    # instead of failing with DuplicateTable/DuplicateObject.
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if "capture_telemetry" not in inspector.get_table_names():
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
    else:
        columns = {column["name"] for column in inspector.get_columns("capture_telemetry")}
        required = {
            "id", "org_id", "telecaller_id", "outcome", "device_manufacturer",
            "device_model", "os_version", "created_at",
        }
        missing = required - columns
        if missing:
            raise RuntimeError(f"capture_telemetry table is missing required columns: {sorted(missing)}")

    existing_indexes = {index["name"] for index in sa.inspect(bind).get_indexes("capture_telemetry")}
    for index_name, column_name in (
        (op.f("ix_capture_telemetry_org_id"), "org_id"),
        (op.f("ix_capture_telemetry_telecaller_id"), "telecaller_id"),
        (op.f("ix_capture_telemetry_outcome"), "outcome"),
        (op.f("ix_capture_telemetry_device_manufacturer"), "device_manufacturer"),
        (op.f("ix_capture_telemetry_created_at"), "created_at"),
    ):
        if index_name not in existing_indexes:
            op.create_index(index_name, "capture_telemetry", [column_name])


def downgrade() -> None:
    op.drop_table("capture_telemetry")
