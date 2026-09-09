"""add typed score + attribution columns to lead_analysis

Every dashboard aggregate used to load whole `lead_analysis` rows and pick
values out of the JSON blobs in Python (audit finding 6): un-indexable,
un-aggregatable in SQL, and impossible to filter on server-side. This adds a
typed projection of the blobs — verdict, the four BANT axes, the six agent
dimensions, the sentiment mean — plus the attribution of the run that
produced them (model, provider, prompt/rubric version, tokens, cost, latency),
and the (org_id, status) index the aggregates read through.

The JSON blobs stay: they remain the record of what the analyzer said, and
the columns are a derived view of them, written on every persist by
`app.services.analysis.write_outcome`.

The backfill below MIRRORS `app.services.analysis.columns_from_payload` — a
migration must not import application code that will keep changing under it.
`tests/test_w2_typed_columns.py::test_migration_backfill_matches_the_service`
asserts the two agree, so they cannot drift silently.

Only terminal, scored rows are backfilled. A `failed` row carries no score by
design, so its columns stay NULL. Attribution is not backfilled: the
`llm_generations` ledger only starts at ff5y6z7a8b9c, so historical runs have
nothing to attribute to.

Revision ID: hh7a8b9c0d1e
Revises: gg6z7a8b9c0d
Create Date: 2026-09-09
"""

import sqlalchemy as sa

from alembic import op

revision = "hh7a8b9c0d1e"
down_revision = "gg6z7a8b9c0d"
branch_labels = None
depends_on = None

BANT_AXES = ("budget", "authority", "need", "timeline")
AGENT_DIMENSIONS = ("opening", "discovery", "pitch", "objection_handling", "closing", "punctuality")

SCORE_COLUMNS = (
    "verdict", "bant_total", *(f"{a}_score" for a in BANT_AXES), "agent_total",
    *(f"{d}_score" for d in AGENT_DIMENSIONS), "sentiment_mean",
)
ATTRIBUTION_COLUMNS = (
    "model", "provider", "prompt_version", "rubric_version",
    "prompt_tokens", "completion_tokens", "cost_inr", "latency_ms",
)

#: Rows whose blobs hold a real analysis. `failed` is excluded on purpose.
BACKFILLED_STATUSES = ("completed", "not_relevant")

#: Rows read (and written) per transaction chunk. Small enough that the
#: UPDATEs never hold a long lock on a busy production table.
BATCH_SIZE = 500

def new_columns() -> list:
    """Fresh Column objects. `op.add_column` binds each one to a Table, so
    they cannot be module-level constants shared with `downgrade`."""
    return [
        sa.Column("verdict", sa.String(length=20), nullable=True),
        sa.Column("bant_total", sa.Integer(), nullable=True),
        *(sa.Column(f"{axis}_score", sa.Integer(), nullable=True) for axis in BANT_AXES),
        sa.Column("agent_total", sa.Integer(), nullable=True),
        *(sa.Column(f"{dim}_score", sa.Integer(), nullable=True) for dim in AGENT_DIMENSIONS),
        sa.Column("sentiment_mean", sa.Float(), nullable=True),
        sa.Column("model", sa.String(length=80), nullable=True),
        sa.Column("provider", sa.String(length=20), nullable=True),
        sa.Column("prompt_version", sa.String(length=20), nullable=True),
        sa.Column("rubric_version", sa.String(length=20), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("cost_inr", sa.Numeric(10, 4), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
    ]


# ---------------------------------------------------------------------------
# The projection (mirror of app.services.analysis.columns_from_payload)
# ---------------------------------------------------------------------------

def _int_or_none(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(round(value))


def _sentiment_mean(arc):
    if not isinstance(arc, list):
        return None
    scores = [
        float(item["score"]) for item in arc
        if isinstance(item, dict) and isinstance(item.get("score"), (int, float))
        and not isinstance(item.get("score"), bool)
    ]
    return round(sum(scores) / len(scores), 4) if scores else None


def score_columns(payload):
    """Typed score columns for one analysis blob-set. Pure; see the module
    docstring on why this is a copy rather than an import."""
    breakdown = payload.get("bant_breakdown") if isinstance(payload.get("bant_breakdown"), dict) else {}
    debrief = payload.get("agent_debrief") if isinstance(payload.get("agent_debrief"), dict) else {}
    verdict = payload.get("lead_verdict")
    cols = {
        "verdict": verdict if isinstance(verdict, str) and verdict else None,
        "bant_total": _int_or_none(payload.get("bant_score")),
        "agent_total": _int_or_none(debrief.get("total_score")),
        "sentiment_mean": _sentiment_mean(payload.get("sentiment_arc")),
        "rubric_version": payload.get("rubric_version") or None,
    }
    for axis in BANT_AXES:
        entry = breakdown.get(axis)
        cols[f"{axis}_score"] = _int_or_none(entry.get("score")) if isinstance(entry, dict) else None
    for dim in AGENT_DIMENSIONS:
        cols[f"{dim}_score"] = _int_or_none(debrief.get(f"{dim}_score"))
    return cols


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------

def _source_table() -> sa.Table:
    """Just the columns the backfill reads, typed so both drivers deserialize
    the JSON for us (psycopg2 hands back dicts, SQLite hands back text)."""
    return sa.table(
        "lead_analysis",
        sa.column("id", sa.String()),
        sa.column("status", sa.String()),
        sa.column("bant_score", sa.Float()),
        sa.column("bant_breakdown", sa.JSON()),
        sa.column("lead_verdict", sa.String()),
        sa.column("sentiment_arc", sa.JSON()),
        sa.column("agent_debrief", sa.JSON()),
        # The projection target, read only as the "already done" sentinel.
        sa.column("verdict", sa.String()),
    )


def _backfill(connection) -> int:
    """Project the blobs of every scored row onto the new columns, in batches
    keyed on `id` so a large table is never read or locked whole. Returns the
    number of rows written."""
    src = _source_table()
    # `rubric_version` is in the statement for completeness — no historical
    # blob carries one, so it backfills as NULL and fills in on the next re-run.
    update = sa.text(
        "UPDATE lead_analysis SET "
        + ", ".join(f"{name} = :{name}" for name in SCORE_COLUMNS + ("rubric_version",))
        + " WHERE id = :row_id"
    )

    written = 0
    after = ""
    while True:
        rows = connection.execute(
            sa.select(src.c.id, src.c.bant_score, src.c.bant_breakdown, src.c.lead_verdict,
                      src.c.sentiment_arc, src.c.agent_debrief)
            .where(src.c.status.in_(BACKFILLED_STATUSES), src.c.id > after,
                   # Only rows this migration has not projected yet. Without
                   # this a re-run would rewrite rows the application has since
                   # scored, and blank their rubric_version — the blobs carry
                   # no rubric, so it is only ever written by the app.
                   src.c.verdict.is_(None))
            .order_by(src.c.id)
            .limit(BATCH_SIZE)
        ).fetchall()
        if not rows:
            return written
        for row in rows:
            payload = {
                "bant_score": row.bant_score,
                "bant_breakdown": row.bant_breakdown,
                "lead_verdict": row.lead_verdict,
                "sentiment_arc": row.sentiment_arc,
                "agent_debrief": row.agent_debrief,
            }
            connection.execute(update, {"row_id": row.id, **score_columns(payload)})
            written += 1
        after = rows[-1].id


def upgrade() -> None:
    # Idempotent by necessity, like every recent migration here: app/main.py
    # called Base.metadata.create_all() at startup for months, so on any
    # database where the API booted with these models present the columns and
    # indexes already exist while alembic_version does not know it. Production
    # hit exactly this on 2026-09-07 (DuplicateTable on org_services), and CI
    # reproduces the same shape on purpose.
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_columns = {c["name"] for c in inspector.get_columns("lead_analysis")}
    existing_indexes = {i["name"] for i in inspector.get_indexes("lead_analysis")}

    for column in new_columns():
        if column.name not in existing_columns:
            op.add_column("lead_analysis", column)
    if "ix_lead_analysis_verdict" not in existing_indexes:
        op.create_index("ix_lead_analysis_verdict", "lead_analysis", ["verdict"])
    if "ix_lead_analysis_org_status" not in existing_indexes:
        op.create_index("ix_lead_analysis_org_status", "lead_analysis", ["org_id", "status"])

    # Safe whether the columns arrived here or via create_all: the backfill
    # skips any row it has already projected (see _backfill).
    _backfill(bind)


def downgrade() -> None:
    op.drop_index("ix_lead_analysis_org_status", table_name="lead_analysis")
    op.drop_index("ix_lead_analysis_verdict", table_name="lead_analysis")
    for column in reversed(new_columns()):
        op.drop_column("lead_analysis", column.name)
