"""p1 file sharing, ad spend, conversion uploads and visit scheduling

Revision ID: ll1e2f3g4h5i
Revises: kk0d1e2f3g4h
Create Date: 2026-09-23 00:00:00.000000

The P1 schema from docs/PRD_P1_DIFFERENTIATORS.md.

Adds:
  org_files                R13 — brochures / price lists / location pins
  file_shares              R13 — one tracked token per (file, lead)
  campaign_spend           R16 — manually entered ad spend
  conversion_uploads       R17 — closed-won reported back to Meta / Google
  client_visits.status     R14 — scheduled|confirmed|attended|no_show|cancelled
  client_visits.scheduled_at R14

============================================================================
THE DANGEROUS PART: client_visits.status
============================================================================
`client_visits` has meant exactly one thing since it was created — "a visit
that happened, and was paid for". R14 puts BOOKINGS in the same table, which
silently changes what every existing reader returns.

The backfill sets every existing row to 'attended', so the legacy meaning of
current data is preserved byte for byte. Only NEW rows can carry another
status. That is what makes this safe to deploy.

What it does NOT make safe is the readers. Before any UI can write
`scheduled_at`, these must filter to status='attended':

  app/services/leads_board.py:~244  money-per-lead subquery
      Feeds BOTH `lifetime_value` (SUM of amount) and `last_visit_at`
      (MAX of visited_at). An unfiltered scheduled visit would inflate
      revenue AND push last_visit_at into the FUTURE — which silences the
      recall engine for that client, because they look recently seen.
      The docstring directly above that query already defends against
      precisely this failure mode for packages.

  app/api/client_records.py:~294    visit history listing
  app/api/client_records.py:~250    _visit_json serializer (must emit status)
  app/api/client_records.py:~480/510 update/delete (must reject illegal
      status transitions, e.g. cancelled -> attended)

A test asserting that a scheduled future visit changes neither
lifetime_value nor last_visit_at is mandatory, not optional.

Idempotent throughout, same reasoning as kk0d1e2f3g4h (which corrects the
stale create_all justification the older migrations carry).
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "ll1e2f3g4h5i"
down_revision = "kk0d1e2f3g4h"
branch_labels = None
depends_on = None


def _tables(bind):
    return set(sa.inspect(bind).get_table_names())


def _columns(bind, table):
    insp = sa.inspect(bind)
    if table not in set(insp.get_table_names()):
        return set()
    return {c["name"] for c in insp.get_columns(table)}


def _indexes(bind, table):
    insp = sa.inspect(bind)
    if table not in set(insp.get_table_names()):
        return set()
    return {i["name"] for i in insp.get_indexes(table)}


def upgrade() -> None:
    bind = op.get_bind()
    existing = _tables(bind)

    # ---------------- org_files (R13) ----------------
    if "org_files" not in existing:
        op.create_table(
            "org_files",
            sa.Column("id", sa.String(255), primary_key=True),
            sa.Column("org_id", sa.String(255), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("label", sa.String(160), nullable=False),
            sa.Column("kind", sa.String(40), nullable=True),
            sa.Column("url", sa.Text(), nullable=False),
            sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_by", sa.String(255), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_org_files_id", "org_files", ["id"])
        op.create_index("ix_org_files_org_id", "org_files", ["org_id"])

    # ---------------- file_shares (R13) ----------------
    if "file_shares" not in existing:
        op.create_table(
            "file_shares",
            sa.Column("id", sa.String(255), primary_key=True),
            sa.Column("org_id", sa.String(255), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("lead_id", sa.String(255), sa.ForeignKey("leads.id"), nullable=False),
            sa.Column("file_id", sa.String(255), sa.ForeignKey("org_files.id"), nullable=False),
            sa.Column("telecaller_id", sa.String(255), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("token", sa.String(64), nullable=False),
            sa.Column("shared_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("first_opened_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_opened_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("open_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_file_shares_id", "file_shares", ["id"])
        op.create_index("ix_file_shares_org_id", "file_shares", ["org_id"])
        op.create_index("ix_file_shares_lead_id", "file_shares", ["lead_id"])
        op.create_index("ix_file_shares_file_id", "file_shares", ["file_id"])
        op.create_index("ix_file_shares_telecaller_id", "file_shares", ["telecaller_id"])
        op.create_index("ix_file_shares_shared_at", "file_shares", ["shared_at"])
        # Unique: the token IS the identity of a share. A collision would
        # attribute one person's brochure open to another lead entirely.
        op.create_index("ix_file_shares_token", "file_shares", ["token"], unique=True)

    # ---------------- campaign_spend (R16) ----------------
    if "campaign_spend" not in existing:
        op.create_table(
            "campaign_spend",
            sa.Column("id", sa.String(255), primary_key=True),
            sa.Column("org_id", sa.String(255), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("source", sa.String(50), nullable=False),
            sa.Column("campaign_label", sa.String(160), nullable=True),
            sa.Column("period_start", sa.Date(), nullable=False),
            sa.Column("period_end", sa.Date(), nullable=False),
            sa.Column("amount", sa.Integer(), nullable=False),
            sa.Column("currency", sa.String(8), nullable=False, server_default="INR"),
            sa.Column("entered_by", sa.String(255), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_campaign_spend_id", "campaign_spend", ["id"])
        op.create_index("ix_campaign_spend_org_id", "campaign_spend", ["org_id"])
        op.create_index("ix_campaign_spend_source", "campaign_spend", ["source"])
        op.create_index("ix_campaign_spend_period_start", "campaign_spend", ["period_start"])
        op.create_index(
            "ix_campaign_spend_org_source_period",
            "campaign_spend", ["org_id", "source", "period_start"],
        )

    # ---------------- conversion_uploads (R17) ----------------
    if "conversion_uploads" not in existing:
        op.create_table(
            "conversion_uploads",
            sa.Column("id", sa.String(255), primary_key=True),
            sa.Column("org_id", sa.String(255), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("lead_id", sa.String(255), sa.ForeignKey("leads.id"), nullable=False),
            sa.Column("platform", sa.String(20), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
            sa.Column("matched_by", sa.String(20), nullable=True),
            sa.Column("skip_reason", sa.String(60), nullable=True),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("payload_hash", sa.String(64), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            # Idempotency: reopening and re-closing a lead must never
            # double-report the same conversion to the same platform.
            sa.UniqueConstraint(
                "lead_id", "platform", "payload_hash",
                name="uq_conversion_lead_platform_payload",
            ),
        )
        op.create_index("ix_conversion_uploads_id", "conversion_uploads", ["id"])
        op.create_index("ix_conversion_uploads_org_id", "conversion_uploads", ["org_id"])
        op.create_index("ix_conversion_uploads_lead_id", "conversion_uploads", ["lead_id"])
        op.create_index("ix_conversion_uploads_payload_hash", "conversion_uploads", ["payload_hash"])

    # ---------------- client_visits: status + scheduled_at (R14) ----------------
    visit_cols = _columns(bind, "client_visits")
    if "status" not in visit_cols:
        op.add_column(
            "client_visits",
            sa.Column("status", sa.String(20), nullable=False, server_default="attended"),
        )
    if "scheduled_at" not in visit_cols:
        op.add_column(
            "client_visits",
            sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=True),
        )
    visit_idx = _indexes(bind, "client_visits")
    if "ix_client_visits_status" not in visit_idx:
        op.create_index("ix_client_visits_status", "client_visits", ["status"])
    if "ix_client_visits_scheduled_at" not in visit_idx:
        op.create_index("ix_client_visits_scheduled_at", "client_visits", ["scheduled_at"])

    # Belt and braces alongside the server_default: any row that somehow
    # arrived NULL is an attended visit, because that is the only thing this
    # table could previously hold.
    op.execute("UPDATE client_visits SET status = 'attended' WHERE status IS NULL")


def downgrade() -> None:
    bind = op.get_bind()

    visit_idx = _indexes(bind, "client_visits")
    if "ix_client_visits_scheduled_at" in visit_idx:
        op.drop_index("ix_client_visits_scheduled_at", table_name="client_visits")
    if "ix_client_visits_status" in visit_idx:
        op.drop_index("ix_client_visits_status", table_name="client_visits")
    visit_cols = _columns(bind, "client_visits")
    if "scheduled_at" in visit_cols:
        op.drop_column("client_visits", "scheduled_at")
    if "status" in visit_cols:
        op.drop_column("client_visits", "status")

    existing = _tables(bind)
    for table in ("conversion_uploads", "campaign_spend", "file_shares", "org_files"):
        if table in existing:
            op.drop_table(table)
