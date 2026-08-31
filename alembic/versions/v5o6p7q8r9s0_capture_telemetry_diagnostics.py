"""capture_telemetry_diagnostics

Revision ID: v5o6p7q8r9s0
Revises: u4n5o6p7q8r9
Create Date: 2026-08-31 00:00:00.000000

Widens capture_telemetry so a capture attempt carries enough evidence to
explain ITSELF, rather than only counting outcomes:

  source        — "auto" (real post-call attempt) vs "diagnostic" (the user
                  ran the in-app Recording Check), so support runs don't
                  distort the real-world failure rate.
  sdk_int       — Android API level. The storage-permission rules change at
                  29/30/33, and the OS display name doesn't identify them.
  access_level  — what storage access the app actually got (all_files /
                  media_audio / legacy / none). "Scan found nothing" means
                  something different at each level.
  details       — folder-by-folder probe snapshot (existed / readable / held
                  audio) plus permission states. No filenames: OEM dialers
                  embed the contact's name and number in them and this table
                  is documented as PII-free.

Existing rows get source='auto' (they predate the diagnostics screen, so
every one of them is a real capture attempt) and NULL for the rest.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "v5o6p7q8r9s0"
down_revision = "u4n5o6p7q8r9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "capture_telemetry",
        sa.Column("source", sa.String(length=20), nullable=False, server_default="auto"),
    )
    op.add_column("capture_telemetry", sa.Column("sdk_int", sa.Integer(), nullable=True))
    op.add_column("capture_telemetry", sa.Column("access_level", sa.String(length=20), nullable=True))
    op.add_column("capture_telemetry", sa.Column("details", sa.JSON(), nullable=True))
    op.create_index(op.f("ix_capture_telemetry_source"), "capture_telemetry", ["source"])
    op.create_index(op.f("ix_capture_telemetry_sdk_int"), "capture_telemetry", ["sdk_int"])
    op.create_index(op.f("ix_capture_telemetry_access_level"), "capture_telemetry", ["access_level"])


def downgrade() -> None:
    op.drop_index(op.f("ix_capture_telemetry_access_level"), table_name="capture_telemetry")
    op.drop_index(op.f("ix_capture_telemetry_sdk_int"), table_name="capture_telemetry")
    op.drop_index(op.f("ix_capture_telemetry_source"), table_name="capture_telemetry")
    op.drop_column("capture_telemetry", "details")
    op.drop_column("capture_telemetry", "access_level")
    op.drop_column("capture_telemetry", "sdk_int")
    op.drop_column("capture_telemetry", "source")
