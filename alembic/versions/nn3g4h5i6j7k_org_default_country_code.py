"""organizations.default_country_code

Revision ID: nn3g4h5i6j7k
Revises: mm2f3g4h5i6j
Create Date: 2026-12-02 00:00:00.000000

A bare 10-digit number from a sheet, webhook or import is read in the org's
own country. NULL means India (91), which is what every org before this was
implicitly using, so no existing org changes behaviour.
"""

import sqlalchemy as sa

from alembic import op

revision = "nn3g4h5i6j7k"
down_revision = "mm2f3g4h5i6j"
branch_labels = None
depends_on = None


def _columns(bind, table):
    insp = sa.inspect(bind)
    return {c["name"] for c in insp.get_columns(table)} if table in insp.get_table_names() else set()


def upgrade() -> None:
    if "default_country_code" not in _columns(op.get_bind(), "organizations"):
        op.add_column("organizations", sa.Column("default_country_code", sa.String(4), nullable=True))


def downgrade() -> None:
    if "default_country_code" in _columns(op.get_bind(), "organizations"):
        op.drop_column("organizations", "default_country_code")
