"""add_audio_call_lead_id

Revision ID: ee4x5y6z7a8b
Revises: cc2v3w4x5y6z
Create Date: 2026-09-08 00:00:00.000000

Finishes the contact-identity work that l5e6f7g8h9i0 started and abandoned:
a call gets a real foreign key to its lead, `audio_calls.lead_id`, instead of
a contact key regex-parsed from `call_id` at every read site.

Why an FK and not the `contact_key` column that migration added: contact_key
is a name-slug for every call that predates phone capture, so two different
leads called "Ramesh Kumar" share one key — and therefore one memory bubble.
The lead row is the identity; the slug is only how we find it once.

BACKFILL (Postgres): for every call with no lead_id, derive the key with the
same three regexes as `app.utils.memory_bubble.contact_key_from_call_id`
(reproduced below in `regexp_replace` form — keep the two in step) and match
`leads.org_id = audio_calls.org_id AND leads.contact_key = <key>`. The
(org_id, contact_key) pair is unique on leads, so a match is at most one row.
Archived leads are matched too: a restored lead must get its history back.
Calls with a NULL org_id are skipped — there is no tenant to scope the match
to, and matching a slug across every org is exactly the leak this FK exists
to end. Re-runnable: only NULL rows are touched. scripts/backfill_audio_call_lead_id.py
does the same from Python (with --dry-run) for re-runs after the fact.

Also re-stamps `lead_analysis.org_id` and `processing_jobs.org_id` from the
parent call where NULL. The tenant ORM hook (app/database.py) now scopes both
tables; a child row with no org_id would otherwise be invisible to its own
org. `_set_job` has never written processing_jobs.org_id (every row is NULL);
new rows get it from the tenant flush listener, old rows from this UPDATE.

On SQLite (the test DB) only the column and index are created; the backfills
are Postgres-only and logged as skipped.
"""

import logging

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "ee4x5y6z7a8b"
down_revision = "cc2v3w4x5y6z"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")

FK_NAME = "fk_audio_calls_lead_id_leads"
INDEX_NAME = "ix_audio_calls_lead_id"

# Mirror of contact_key_from_call_id, innermost first:
#   re.sub(r"^call_", "", s)            strip the prefix
#   re.sub(r"_[0-9a-f]{6,}$", "", s)    strip the trailing uuid fragment
#   re.sub(r"_\d+\.\d+$", "", s)        strip a version marker like _1.2
#   s or call_id                        never an empty key
CONTACT_KEY_SQL = r"""
    COALESCE(
        NULLIF(
            regexp_replace(
                regexp_replace(
                    regexp_replace(audio_calls.call_id, '^call_', ''),
                    '_[0-9a-f]{6,}$', ''
                ),
                '_\d+\.\d+$', ''
            ),
            ''
        ),
        audio_calls.call_id
    )
"""

BACKFILL_LEAD_ID_SQL = f"""
    UPDATE audio_calls
       SET lead_id = leads.id
      FROM leads
     WHERE audio_calls.lead_id IS NULL
       AND audio_calls.org_id IS NOT NULL
       AND leads.org_id = audio_calls.org_id
       AND leads.contact_key = {CONTACT_KEY_SQL}
"""

BACKFILL_CHILD_ORG_SQL = """
    UPDATE {table}
       SET org_id = audio_calls.org_id
      FROM audio_calls
     WHERE {table}.call_id = audio_calls.call_id
       AND {table}.org_id IS NULL
       AND audio_calls.org_id IS NOT NULL
"""


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    is_postgres = bind.dialect.name == "postgresql"

    if "lead_id" not in {c["name"] for c in inspector.get_columns("audio_calls")}:
        op.add_column("audio_calls", sa.Column("lead_id", sa.String(length=255), nullable=True))

    # SQLite cannot ALTER TABLE ... ADD CONSTRAINT; it does not enforce FKs by
    # default either, so the column alone is the equivalent there.
    if is_postgres and FK_NAME not in {
        fk["name"] for fk in sa.inspect(bind).get_foreign_keys("audio_calls")
    }:
        op.create_foreign_key(
            FK_NAME, "audio_calls", "leads", ["lead_id"], ["id"], ondelete="SET NULL"
        )

    if INDEX_NAME not in {i["name"] for i in sa.inspect(bind).get_indexes("audio_calls")}:
        op.create_index(INDEX_NAME, "audio_calls", ["lead_id"])

    if not is_postgres:
        log.info("ee4x5y6z7a8b: non-Postgres dialect (%s) — backfills skipped", bind.dialect.name)
        return

    for table in ("lead_analysis", "processing_jobs"):
        result = op.get_bind().execute(sa.text(BACKFILL_CHILD_ORG_SQL.format(table=table)))
        log.info("ee4x5y6z7a8b: %s.org_id backfilled on %s rows", table, result.rowcount)

    result = op.get_bind().execute(sa.text(BACKFILL_LEAD_ID_SQL))
    log.info("ee4x5y6z7a8b: audio_calls.lead_id backfilled on %s rows", result.rowcount)


def downgrade() -> None:
    bind = op.get_bind()
    if INDEX_NAME in {i["name"] for i in sa.inspect(bind).get_indexes("audio_calls")}:
        op.drop_index(INDEX_NAME, table_name="audio_calls")
    if bind.dialect.name == "postgresql":
        op.drop_constraint(FK_NAME, "audio_calls", type_="foreignkey")
    op.drop_column("audio_calls", "lead_id")
    # The org_id re-stamps on lead_analysis / processing_jobs are left in
    # place: they are correct data, not schema.
