"""drop_dead_voicesummary_tables

Revision ID: cc2v3w4x5y6z
Revises: bb1u2v3w4x5y
Create Date: 2026-09-08 00:00:00.000000

Removes the tables inherited from the upstream "voicesummary" project that
LeadPilot never modelled: no class in app/models.py maps to them, no query
touches them, and the only migrations that mention them are the five legacy
revisions at the root of this chain (001 .. 20c47af31c71), which assumed they
already existed. They survived on production because `Base.metadata.create_all`
used to run at startup with the old models present, and nothing since has had a
reason to look at them.

They are dropped now, as part of making Alembic the sole schema owner
(create_all no longer runs at boot — see app/main.py), so the live schema and
the model schema stop disagreeing about which tables exist.

Guarded by an inspector check, like every recent migration here, so it is a
no-op on a database that never had these tables (fresh CI databases, local
SQLite) and safe to re-run.
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "cc2v3w4x5y6z"
down_revision = "bb1u2v3w4x5y"
branch_labels = None
depends_on = None

# Children before parents: agent_comparison_aggregates and agent_comparison_runs
# both reference agent_comparisons (revision 003 / 002), and Postgres refuses to
# drop a table another one still points at. agent_comparison_runs is included
# for that reason even though it is not one of the three the audit named — it
# is equally model-less, and leaving it behind would make dropping its parent
# fail on any database that has both.
DEAD_TABLES = (
    "agent_comparison_aggregates",
    "agent_comparison_runs",
    "agent_comparisons",
    "call_extracted_data",
)


def upgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    for table in DEAD_TABLES:
        if table in existing:
            op.drop_table(table)


def downgrade() -> None:
    """Intentionally a no-op.

    Nothing in the application reads or writes these tables, so there is no
    schema for the code to need back, and their original definitions live only
    in legacy migrations that cannot be replayed on their own. A downgrade that
    recreated empty shells of them would restore drift, not data.
    """
