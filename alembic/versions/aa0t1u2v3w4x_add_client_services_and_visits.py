"""add_client_services_and_visits

Revision ID: aa0t1u2v3w4x
Revises: z9s0t1u2v3w4
Create Date: 2026-09-06 00:00:00.000000

Client records for clinics. Once a lead converts (see `leads.client_since`),
the useful question stops being "will they buy?" and becomes "what have we done
for them, and when do we see them next?" — which nothing in the schema could
answer.

Three tables:

  * `org_services`          — the clinic's treatment list ("Hair PRP", "Botox").
                              Picked from, rather than typed per visit, so
                              per-treatment reporting stays possible: free text
                              makes "Hair PRP", "hair prp" and "PRP hair" three
                              different things that can never be totalled.
  * `client_visits`         — one appointment a client actually attended.
  * `client_visit_services` — the treatments given on that visit.

Deliberately NO "client" table: a client is a Lead with client_since set, and a
separate entity would strand their phone number, call history, memory bubble and
recordings on the other record.

`client_visit_services.service_name` duplicates the service's name on purpose.
It is a snapshot taken at the time, so renaming a service later cannot silently
rewrite what past visits say was done — the same reasoning as
`leads.created_by_role`.

Purely additive: no existing table is touched and no backfill is needed, so this
is safe to run before the application deploy.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "aa0t1u2v3w4x"
down_revision = "z9s0t1u2v3w4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Idempotent by necessity: app/main.py calls Base.metadata.create_all() at
    # startup, so on any environment where the API has already booted with these
    # models present the TABLES already exist while alembic_version does not
    # know it. Production hit exactly this on 2026-09-07 (DuplicateTable on
    # org_services). Same guard pattern as u4n5o6p7q8r9_add_capture_telemetry.
    bind = op.get_bind()

    def _has_table(name: str) -> bool:
        return name in sa.inspect(bind).get_table_names()

    def _index_missing(table: str, index: str) -> bool:
        return index not in {i["name"] for i in sa.inspect(bind).get_indexes(table)}

    if not _has_table("org_services"):
        op.create_table(
            "org_services",
            sa.Column("id", sa.String(length=255), nullable=False),
            sa.Column("org_id", sa.String(length=255), nullable=False),
            sa.Column("name", sa.String(length=160), nullable=False),
            sa.Column("default_price", sa.Integer(), nullable=True),
            sa.Column("category", sa.String(length=60), nullable=True),
            # Retire, don't delete — a discontinued treatment must stay readable on
            # the visits that recorded it.
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["org_id"], ["organizations.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("org_id", "name", name="uq_org_services_org_name"),
        )

    if _index_missing("org_services", "ix_org_services_id"):
        op.create_index("ix_org_services_id", "org_services", ["id"])
    if _index_missing("org_services", "ix_org_services_org_id"):
        op.create_index("ix_org_services_org_id", "org_services", ["org_id"])

    if not _has_table("client_visits"):
        op.create_table(
            "client_visits",
            sa.Column("id", sa.String(length=255), nullable=False),
            sa.Column("org_id", sa.String(length=255), nullable=False),
            sa.Column("lead_id", sa.String(length=255), nullable=False),
            sa.Column("visited_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("amount", sa.Integer(), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_by", sa.String(length=255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.ForeignKeyConstraint(["org_id"], ["organizations.id"]),
            sa.ForeignKeyConstraint(["lead_id"], ["leads.id"]),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"]),
            sa.PrimaryKeyConstraint("id"),
        )

    if _index_missing("client_visits", "ix_client_visits_id"):
        op.create_index("ix_client_visits_id", "client_visits", ["id"])
    if _index_missing("client_visits", "ix_client_visits_org_id"):
        op.create_index("ix_client_visits_org_id", "client_visits", ["org_id"])
    if _index_missing("client_visits", "ix_client_visits_lead_id"):
        op.create_index("ix_client_visits_lead_id", "client_visits", ["lead_id"])
    if _index_missing("client_visits", "ix_client_visits_visited_at"):
        op.create_index("ix_client_visits_visited_at", "client_visits", ["visited_at"])

    if not _has_table("client_visit_services"):
        op.create_table(
            "client_visit_services",
            sa.Column("id", sa.String(length=255), nullable=False),
            sa.Column("visit_id", sa.String(length=255), nullable=False),
            # Nullable so retiring (or one day deleting) a service can't take the
            # visit history with it.
            sa.Column("service_id", sa.String(length=255), nullable=True),
            sa.Column("service_name", sa.String(length=160), nullable=False),
            sa.Column("price", sa.Integer(), nullable=True),
            sa.ForeignKeyConstraint(["visit_id"], ["client_visits.id"]),
            sa.ForeignKeyConstraint(["service_id"], ["org_services.id"]),
            sa.PrimaryKeyConstraint("id"),
        )

    if _index_missing("client_visit_services", "ix_client_visit_services_id"):
        op.create_index("ix_client_visit_services_id", "client_visit_services", ["id"])
    if _index_missing("client_visit_services", "ix_client_visit_services_visit_id"):
        op.create_index("ix_client_visit_services_visit_id", "client_visit_services", ["visit_id"])
    if _index_missing("client_visit_services", "ix_client_visit_services_service_id"):
        op.create_index("ix_client_visit_services_service_id", "client_visit_services", ["service_id"])


def downgrade() -> None:
    # Children first — the FKs above make any other order fail.
    op.drop_table("client_visit_services")
    op.drop_table("client_visits")
    op.drop_table("org_services")
