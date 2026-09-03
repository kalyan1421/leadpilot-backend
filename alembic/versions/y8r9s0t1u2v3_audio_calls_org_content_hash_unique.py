"""audio_calls_org_content_hash_unique

Revision ID: y8r9s0t1u2v3
Revises: x7q8r9s0t1u2
Create Date: 2026-09-03 00:00:00.000000

Fixes a duplicate-upload race: `/api/calls/upload` checked "does a call with
this (org_id, content_hash) already exist?" and then INSERTed — with no DB-level
uniqueness in between. Two near-simultaneous uploads of the identical file
(double-tap, or an outbox retry racing a slow first attempt) could both pass
that check and both create a full `AudioCall` row, each dispatching its own
paid transcribe+analyse pipeline run.

This migration:
  1. Cleans up any existing duplicate (org_id, content_hash) groups first —
     the constraint below would otherwise fail outright if this exact race
     already happened in production. For each group, keeps the row the
     application's own duplicate check already treats as canonical (newest
     `created_at` — see the `.order_by(AudioCall.created_at.desc()).first()`
     tie-break in `upload_recording`), and deletes the losing rows' dependent
     `lead_analysis` + `processing_jobs` records before the `audio_calls` row
     itself (no DB-level cascade is configured on those FKs).
  2. Adds `uq_audio_calls_org_content_hash` on (org_id, content_hash), matching
     the `AudioCall.__table_args__` change in app/models.py. Rows with a NULL
     content_hash (pre-dating the column, or a client that failed to hash)
     are unaffected — Postgres treats each NULL as distinct for a unique
     constraint, same as the existing application-level check.

The application-level race fix (catch IntegrityError on the losing INSERT,
re-query and return the winner's call_id) lives in app/api/calls.py.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "y8r9s0t1u2v3"
down_revision = "x7q8r9s0t1u2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Losers: every row in an (org_id, content_hash) group except the newest.
    # NULL org_id/content_hash rows are excluded — a NULL never collides with
    # anything under the unique constraint we're about to add, so there's
    # nothing to clean up for them.
    losers_cte = """
        WITH dupes AS (
            SELECT call_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY org_id, content_hash
                       ORDER BY created_at DESC, call_id DESC
                   ) AS rn
            FROM audio_calls
            WHERE content_hash IS NOT NULL AND org_id IS NOT NULL
        )
        SELECT call_id FROM dupes WHERE rn > 1
    """

    op.execute(f"DELETE FROM lead_analysis WHERE call_id IN ({losers_cte})")
    op.execute(f"DELETE FROM processing_jobs WHERE call_id IN ({losers_cte})")
    op.execute(f"DELETE FROM audio_calls WHERE call_id IN ({losers_cte})")

    op.create_unique_constraint(
        "uq_audio_calls_org_content_hash", "audio_calls", ["org_id", "content_hash"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_audio_calls_org_content_hash", "audio_calls", type_="unique")
    # Deleted duplicate rows are not restored — this is a data cleanup, not a
    # schema-only change, so downgrade only reverses the constraint.
