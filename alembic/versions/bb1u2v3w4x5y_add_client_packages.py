"""add_client_packages

Revision ID: bb1u2v3w4x5y
Revises: aa0t1u2v3w4x
Create Date: 2026-09-06 00:00:00.000000

Prepaid session blocks — "6 PRP sessions for ₹40,000" — which clinics sell
constantly and which do not fit the one-visit-one-payment shape.

The money is recorded ONCE on the package, at purchase. Each later session is a
visit line item pointing back at it (`client_visit_services.package_id`) with no
price of its own. That keeps two things true at the same time:

  * lifetime value counts the ₹40,000 exactly once — not six times (if each
    session repeated the amount) and not zero times (if later sessions looked
    free);
  * "how many sessions are left?" — the question reception is actually asked —
    is answerable, as total_sessions minus the line items referencing it. Derived
    rather than stored, so deleting a visit correctly hands the session back.

Purely additive apart from one nullable column on an existing table, so this is
safe to run before the application deploy.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "bb1u2v3w4x5y"
down_revision = "aa0t1u2v3w4x"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "client_packages",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("org_id", sa.String(length=255), nullable=False),
        sa.Column("lead_id", sa.String(length=255), nullable=False),
        sa.Column("service_id", sa.String(length=255), nullable=True),
        # Snapshot, like client_visit_services.service_name — renaming the
        # service must not rewrite what was sold.
        sa.Column("service_name", sa.String(length=160), nullable=False),
        sa.Column("total_sessions", sa.Integer(), nullable=False),
        sa.Column("amount", sa.Integer(), nullable=True),
        sa.Column("purchased_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"]),
        sa.ForeignKeyConstraint(["lead_id"], ["leads.id"]),
        sa.ForeignKeyConstraint(["service_id"], ["org_services.id"]),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_client_packages_id", "client_packages", ["id"])
    op.create_index("ix_client_packages_org_id", "client_packages", ["org_id"])
    op.create_index("ix_client_packages_lead_id", "client_packages", ["lead_id"])
    op.create_index("ix_client_packages_service_id", "client_packages", ["service_id"])
    op.create_index("ix_client_packages_purchased_at", "client_packages", ["purchased_at"])

    op.add_column(
        "client_visit_services",
        sa.Column("package_id", sa.String(length=255), nullable=True),
    )
    op.create_foreign_key(
        "fk_client_visit_services_package_id",
        "client_visit_services",
        "client_packages",
        ["package_id"],
        ["id"],
    )
    op.create_index(
        "ix_client_visit_services_package_id", "client_visit_services", ["package_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_client_visit_services_package_id", table_name="client_visit_services")
    op.drop_constraint(
        "fk_client_visit_services_package_id", "client_visit_services", type_="foreignkey"
    )
    op.drop_column("client_visit_services", "package_id")
    op.drop_table("client_packages")
