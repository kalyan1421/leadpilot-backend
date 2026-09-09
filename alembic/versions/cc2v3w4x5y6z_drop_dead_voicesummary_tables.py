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

It is also guarded by a ROW COUNT. `call_extracted_data` in particular held
real extracted-call data before the Bolna integration was removed, and this
migration's downgrade cannot bring anything back. A table that still has rows
is therefore left alone and reported, so the cleanup can never be the reason
production data disappears; only provably empty tables are dropped. Re-run the
migration (or drop by hand) once the remaining rows have been reviewed and
exported.
"""

import logging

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

log = logging.getLogger("alembic.runtime.migration")


def _row_count(bind, table: str) -> int:
    return bind.execute(sa.text(f'SELECT COUNT(*) FROM "{table}"')).scalar_one()


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    present = [t for t in DEAD_TABLES if t in existing]

    # Never delete data. A table that still has rows stays, and so does anything
    # it points at — dropping a parent out from under a kept child would fail on
    # the foreign key and take the whole deploy down with it.
    kept = {t for t in present if _row_count(bind, t)}
    pending = sorted(kept)
    while pending:
        for fk in inspector.get_foreign_keys(pending.pop()):
            referred = fk.get("referred_table")
            if referred in present and referred not in kept:
                kept.add(referred)
                pending.append(referred)

    for table in present:  # children before parents, per DEAD_TABLES
        if table in kept:
            continue
        op.drop_table(table)
        log.info("cc2v3w4x5y6z: dropped %s (empty)", table)

    for table in present:
        if table not in kept:
            continue
        rows = _row_count(bind, table)
        log.warning(
            "cc2v3w4x5y6z: KEPT %s (%s row(s)). Nothing in the application reads it, "
            "but this migration does not delete data. Review or export it, then drop "
            "it by hand.", table, rows,
        )


def downgrade() -> None:
    """Intentionally a no-op.

    Nothing in the application reads or writes these tables, so there is no
    schema for the code to need back, and their original definitions live only
    in legacy migrations that cannot be replayed on their own. A downgrade that
    recreated empty shells of them would restore drift, not data.
    """
