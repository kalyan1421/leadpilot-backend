"""p0 capture, routing, dispositions and consent

Revision ID: kk0d1e2f3g4h
Revises: hh7a8b9c0d1e
Create Date: 2026-09-23 00:00:00.000000

The P0 schema from docs/PRD_P0_PARITY.md, in one revision because these tables
are meaningless apart: a lead source that cannot record an enquiry, or an
assignment rule with nowhere to log what it did, is half a feature.

Adds:
  lead_sources             R1  — configured inbound channels
  lead_enquiries           R2  — repeat enquiries against an existing lead
  automation_rules         R3  — ordered match/act rules (assignment AND automation)
  lead_assignment_changes  R4  — ownership audit trail
  org_dnd_entries          R24a— per-org do-not-call list
  whatsapp_templates       R8  — one-tap message bodies
  lead_touchpoints         R8  — non-call interactions for the unified timeline
  leads.assigned_at        R4  — when the current owner got it
  leads.ad_click_ids       R1  — fbclid/gclid captured at ingest
  leads.dnd                R24a
  call_logs.disposition    R7  — one-tap call outcome
  call_logs.disposition_at R7

TABLE NAMED `automation_rules`, NOT `assignment_rules`: the spec requires
assignment and founder automations to share one evaluator, and a table called
"assignment" that also fires notifications would mislead every future reader.
Assignment is the rule whose trigger is `lead_created` and action is `assign`.

BACKFILL — leads.assigned_at. Every already-assigned lead is stamped with its
`created_at`. This is the one genuinely dangerous step in the phase: the
re-churn sweep treats "assigned_at older than the SLA, never called" as a
breach, so leaving assigned_at NULL-or-now on an existing book would either
re-churn the entire database on the first sweep or exempt it forever.
created_at is the honest approximation — for the overwhelming majority of rows
assignment happened at creation (see leads_intel.default_assignee).

The re-churn beat task MUST stay disabled until this has run. That ordering is
a requirement, not a preference.

Idempotent throughout — but NOT for the reason the older migrations give.
z9s0t1u2v3w4 justifies its guards by saying app/main.py calls
Base.metadata.create_all() at startup. That is no longer true: the call was
REMOVED from the startup handler after the 2026-09-07 outage (see
app/main.py's startup_event docstring and Dockerfile:29-42), because
create_all raced the migration it was supposed to precede. Alembic is now the
sole owner of the schema.

The guards are kept anyway, for reasons that are still live:
  * the pytest fixtures build their schema with create_all, so a test database
    has these tables before a migration ever runs against it;
  * long-lived environments provisioned before that change still have tables
    create_all made, which alembic_version does not know about;
  * a re-run of a partially-applied migration should be safe on its own merits.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "kk0d1e2f3g4h"
down_revision = "hh7a8b9c0d1e"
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

    # ---------------- lead_sources (R1) ----------------
    if "lead_sources" not in existing:
        op.create_table(
            "lead_sources",
            sa.Column("id", sa.String(255), primary_key=True),
            sa.Column("org_id", sa.String(255), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("kind", sa.String(40), nullable=False),
            sa.Column("label", sa.String(160), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("config", sa.JSON(), nullable=True),
            sa.Column("secret_hash", sa.String(255), nullable=True),
            sa.Column("ingest_token", sa.String(64), nullable=True),
            sa.Column("field_map", sa.JSON(), nullable=True),
            sa.Column("last_sync_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("sync_cursor", sa.String(255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_lead_sources_id", "lead_sources", ["id"])
        op.create_index("ix_lead_sources_org_id", "lead_sources", ["org_id"])
        op.create_index("ix_lead_sources_ingest_token", "lead_sources", ["ingest_token"], unique=True)
        op.create_index("ix_lead_sources_org_kind", "lead_sources", ["org_id", "kind"])

    # ---------------- lead_enquiries (R2) ----------------
    if "lead_enquiries" not in existing:
        op.create_table(
            "lead_enquiries",
            sa.Column("id", sa.String(255), primary_key=True),
            sa.Column("org_id", sa.String(255), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("lead_id", sa.String(255), sa.ForeignKey("leads.id"), nullable=False),
            sa.Column("source_id", sa.String(255), sa.ForeignKey("lead_sources.id"), nullable=True),
            sa.Column("source", sa.String(50), nullable=True),
            sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("payload", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_lead_enquiries_id", "lead_enquiries", ["id"])
        op.create_index("ix_lead_enquiries_org_id", "lead_enquiries", ["org_id"])
        op.create_index("ix_lead_enquiries_lead_id", "lead_enquiries", ["lead_id"])
        op.create_index("ix_lead_enquiries_source_id", "lead_enquiries", ["source_id"])
        op.create_index("ix_lead_enquiries_received_at", "lead_enquiries", ["received_at"])
        op.create_index("ix_lead_enquiries_lead_received", "lead_enquiries", ["lead_id", "received_at"])

    # ---------------- automation_rules (R3 + R18) ----------------
    if "automation_rules" not in existing:
        op.create_table(
            "automation_rules",
            sa.Column("id", sa.String(255), primary_key=True),
            sa.Column("org_id", sa.String(255), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("name", sa.String(160), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("trigger", sa.String(40), nullable=False, server_default="lead_created"),
            sa.Column("match", sa.JSON(), nullable=True),
            sa.Column("action", sa.JSON(), nullable=False),
            sa.Column("guards", sa.JSON(), nullable=True),
            sa.Column("created_by", sa.String(255), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_automation_rules_id", "automation_rules", ["id"])
        op.create_index("ix_automation_rules_org_id", "automation_rules", ["org_id"])
        op.create_index(
            "ix_automation_rules_org_trigger_position",
            "automation_rules", ["org_id", "trigger", "position"],
        )

    # ---------------- lead_assignment_changes (R4) ----------------
    if "lead_assignment_changes" not in existing:
        op.create_table(
            "lead_assignment_changes",
            sa.Column("id", sa.String(255), primary_key=True),
            sa.Column("org_id", sa.String(255), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("lead_id", sa.String(255), sa.ForeignKey("leads.id"), nullable=False),
            sa.Column("from_user_id", sa.String(255), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("to_user_id", sa.String(255), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("reason", sa.String(30), nullable=False),
            sa.Column("rule_id", sa.String(255), sa.ForeignKey("automation_rules.id"), nullable=True),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_lead_assignment_changes_id", "lead_assignment_changes", ["id"])
        op.create_index("ix_lead_assignment_changes_org_id", "lead_assignment_changes", ["org_id"])
        op.create_index("ix_lead_assignment_changes_lead_id", "lead_assignment_changes", ["lead_id"])
        op.create_index(
            "ix_lead_assignment_changes_lead_created",
            "lead_assignment_changes", ["lead_id", "created_at"],
        )

    # ---------------- org_dnd_entries (R24a) ----------------
    if "org_dnd_entries" not in existing:
        op.create_table(
            "org_dnd_entries",
            sa.Column("id", sa.String(255), primary_key=True),
            sa.Column("org_id", sa.String(255), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("phone", sa.String(40), nullable=False),
            sa.Column("reason", sa.String(160), nullable=True),
            sa.Column("source", sa.String(40), nullable=True),
            sa.Column("created_by", sa.String(255), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("org_id", "phone", name="uq_org_dnd_org_phone"),
        )
        op.create_index("ix_org_dnd_entries_id", "org_dnd_entries", ["id"])
        op.create_index("ix_org_dnd_entries_org_id", "org_dnd_entries", ["org_id"])
        op.create_index("ix_org_dnd_entries_phone", "org_dnd_entries", ["phone"])

    # ---------------- whatsapp_templates (R8) ----------------
    if "whatsapp_templates" not in existing:
        op.create_table(
            "whatsapp_templates",
            sa.Column("id", sa.String(255), primary_key=True),
            sa.Column("org_id", sa.String(255), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("name", sa.String(160), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("attachment_url", sa.Text(), nullable=True),
            sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_by", sa.String(255), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_whatsapp_templates_id", "whatsapp_templates", ["id"])
        op.create_index("ix_whatsapp_templates_org_id", "whatsapp_templates", ["org_id"])

    # ---------------- lead_touchpoints (R8) ----------------
    if "lead_touchpoints" not in existing:
        op.create_table(
            "lead_touchpoints",
            sa.Column("id", sa.String(255), primary_key=True),
            sa.Column("org_id", sa.String(255), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("lead_id", sa.String(255), sa.ForeignKey("leads.id"), nullable=False),
            sa.Column("user_id", sa.String(255), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("kind", sa.String(40), nullable=False),
            sa.Column("channel", sa.String(20), nullable=True),
            sa.Column("summary", sa.Text(), nullable=True),
            sa.Column("extra", sa.JSON(), nullable=True),
            sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("template_id", sa.String(255), sa.ForeignKey("whatsapp_templates.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_lead_touchpoints_id", "lead_touchpoints", ["id"])
        op.create_index("ix_lead_touchpoints_org_id", "lead_touchpoints", ["org_id"])
        op.create_index("ix_lead_touchpoints_lead_id", "lead_touchpoints", ["lead_id"])
        op.create_index("ix_lead_touchpoints_user_id", "lead_touchpoints", ["user_id"])
        op.create_index("ix_lead_touchpoints_occurred_at", "lead_touchpoints", ["occurred_at"])
        op.create_index("ix_lead_touchpoints_lead_occurred", "lead_touchpoints", ["lead_id", "occurred_at"])

    # ---------------- leads: assigned_at / ad_click_ids / dnd ----------------
    lead_cols = _columns(bind, "leads")
    if "assigned_at" not in lead_cols:
        op.add_column("leads", sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=True))
    if "ad_click_ids" not in lead_cols:
        op.add_column("leads", sa.Column("ad_click_ids", sa.JSON(), nullable=True))
    if "dnd" not in lead_cols:
        op.add_column(
            "leads",
            sa.Column("dnd", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    if "ix_leads_assigned_at" not in _indexes(bind, "leads"):
        op.create_index("ix_leads_assigned_at", "leads", ["assigned_at"])

    # THE BACKFILL. See the module docstring — this must run before the
    # re-churn beat task is ever enabled.
    op.execute(
        """
        UPDATE leads
           SET assigned_at = created_at
         WHERE assigned_to IS NOT NULL
           AND assigned_at IS NULL
        """
    )

    # ---------------- call_logs: disposition (R7) ----------------
    call_cols = _columns(bind, "call_logs")
    if "disposition" not in call_cols:
        op.add_column("call_logs", sa.Column("disposition", sa.String(30), nullable=True))
    if "disposition_at" not in call_cols:
        op.add_column("call_logs", sa.Column("disposition_at", sa.DateTime(timezone=True), nullable=True))
    if "ix_call_logs_disposition" not in _indexes(bind, "call_logs"):
        op.create_index("ix_call_logs_disposition", "call_logs", ["disposition"])
    # Deliberately NOT back-filled: the vast majority of existing rows predate
    # the concept, and inventing an outcome for them would be a guess dressed
    # as data. NULL honestly means "nobody said".


def downgrade() -> None:
    bind = op.get_bind()

    if "ix_call_logs_disposition" in _indexes(bind, "call_logs"):
        op.drop_index("ix_call_logs_disposition", table_name="call_logs")
    call_cols = _columns(bind, "call_logs")
    if "disposition_at" in call_cols:
        op.drop_column("call_logs", "disposition_at")
    if "disposition" in call_cols:
        op.drop_column("call_logs", "disposition")

    if "ix_leads_assigned_at" in _indexes(bind, "leads"):
        op.drop_index("ix_leads_assigned_at", table_name="leads")
    lead_cols = _columns(bind, "leads")
    for col in ("dnd", "ad_click_ids", "assigned_at"):
        if col in lead_cols:
            op.drop_column("leads", col)

    existing = _tables(bind)
    for table in (
        "lead_touchpoints",
        "whatsapp_templates",
        "org_dnd_entries",
        "lead_assignment_changes",
        "automation_rules",
        "lead_enquiries",
        "lead_sources",
    ):
        if table in existing:
            op.drop_table(table)
