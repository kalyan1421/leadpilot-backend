"""add_audio_call_capture_source

Revision ID: w6p7q8r9s0t1
Revises: v5o6p7q8r9s0
Create Date: 2026-09-03 00:00:00.000000

Records how a recording reached us, now that a call can be captured without
the telecaller ever opening the app: "app_call", "auto_detected_realtime",
"auto_detected_backfill", "manual_upload".

Nullable with no backfill: every existing row predates auto-detection, but
"app_call" would be a guess for any that came from a manual upload, and the
distinction only matters going forward.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "w6p7q8r9s0t1"
down_revision = "v5o6p7q8r9s0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "audio_calls",
        sa.Column("capture_source", sa.String(length=32), nullable=True),
    )
    op.create_index(
        op.f("ix_audio_calls_capture_source"), "audio_calls", ["capture_source"]
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_audio_calls_capture_source"), table_name="audio_calls")
    op.drop_column("audio_calls", "capture_source")
