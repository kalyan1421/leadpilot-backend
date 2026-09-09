"""Typed `lead_analysis` columns (Phase 4, audit finding 6).

Covers the three things that can go wrong with a derived column: the
derivation itself, the one-off backfill drifting from it, and the writer
forgetting to fill it.
"""

import importlib.util
import json
import os
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool

from app.models import AudioCall, LeadAnalysis
from app.services import analysis as analysis_service

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIGRATION_PATH = os.path.join(
    REPO_ROOT, "alembic", "versions", "hh7a8b9c0d1e_add_lead_analysis_typed_columns.py",
)


@contextmanager
def _real_alembic():
    """The repo's own top-level `alembic/` package shadows the installed
    library whenever the repo root is on sys.path — which it is under pytest,
    but not under the `alembic` console script, so this only bites here.
    Drop the root for the duration of the import."""
    shadowed = {k: v for k, v in sys.modules.items() if k == "alembic" or k.startswith("alembic.")}
    for key in shadowed:
        del sys.modules[key]
    saved_path = list(sys.path)
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != REPO_ROOT]
    try:
        import alembic.migration  # noqa: F401  (registers the real package)
        import alembic.operations  # noqa: F401

        yield
    finally:
        sys.path[:] = saved_path
        for key in [k for k in sys.modules if k == "alembic" or k.startswith("alembic.")]:
            del sys.modules[key]
        sys.modules.update(shadowed)

PAYLOADS = [
    # A full, ordinary analysis.
    {
        "lead_verdict": "Hot",
        "bant_score": 78.4,
        "bant_breakdown": {
            "budget": {"score": 80, "reason": "quoted"},
            "authority": {"score": 60, "reason": "decision maker"},
            "need": {"score": 90, "reason": "urgent"},
            "timeline": {"score": 70, "reason": "this month"},
        },
        "agent_debrief": {
            "total_score": 71, "opening_score": 15, "discovery_score": 12, "pitch_score": 14,
            "objection_handling_score": 11, "closing_score": 13, "punctuality_score": 6,
        },
        "sentiment_arc": [{"turn": 1, "score": 0.2}, {"turn": 2, "score": 0.6}],
        "rubric_version": "v3",
    },
    # Blobs of the wrong shape must not raise — they project to NULL.
    {
        "lead_verdict": "",
        "bant_score": None,
        "bant_breakdown": ["not", "a", "dict"],
        "agent_debrief": None,
        "sentiment_arc": "nonsense",
    },
    # Booleans are not scores, and an arc with no numeric scores has no mean.
    {
        "lead_verdict": "Cold",
        "bant_score": True,
        "bant_breakdown": {"budget": {"score": True}, "need": {}},
        "agent_debrief": {"total_score": 0, "opening_score": 0},
        "sentiment_arc": [{"turn": 1, "score": True}, {"turn": 2}],
    },
    {},
]


@pytest.fixture(scope="module")
def migration():
    """The revision module, loaded by path — it is not importable as a package."""
    spec = importlib.util.spec_from_file_location("w2_migration_hh7a8b9c0d1e", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    with _real_alembic():
        spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# The derivation
# ---------------------------------------------------------------------------

def test_columns_from_payload_projects_every_score():
    cols = analysis_service.columns_from_payload(PAYLOADS[0])
    assert cols["verdict"] == "Hot"
    assert cols["bant_total"] == 78          # rounded, not truncated
    assert cols["budget_score"] == 80
    assert cols["timeline_score"] == 70
    assert cols["agent_total"] == 71
    assert cols["objection_handling_score"] == 11
    assert cols["punctuality_score"] == 6
    assert cols["sentiment_mean"] == pytest.approx(0.4)
    assert cols["rubric_version"] == "v3"


def test_columns_from_payload_tolerates_malformed_blobs():
    """A blob of the wrong shape is a NULL column, never an exception — the
    projection runs inside the persist path of every analysis."""
    for payload in PAYLOADS[1:]:
        cols = analysis_service.columns_from_payload(payload)
        assert cols["bant_total"] is None, payload
        assert cols["budget_score"] is None, payload
        assert cols["sentiment_mean"] is None, payload
    assert analysis_service.columns_from_payload(PAYLOADS[1])["verdict"] is None  # "" is not a verdict


def test_attribution_columns_come_from_the_ledger_not_the_payload():
    cols = analysis_service.columns_from_payload(PAYLOADS[0], {"model": "gemini-flash-lite",
                                                              "provider": "gemini",
                                                              "prompt_tokens": 900})
    assert cols["model"] == "gemini-flash-lite"
    assert cols["provider"] == "gemini"
    assert cols["prompt_tokens"] == 900
    assert cols["latency_ms"] is None
    assert analysis_service.columns_from_payload(PAYLOADS[0])["model"] is None


def test_migration_backfill_matches_the_service(migration):
    """The migration carries its own copy of the projection so it never
    imports app code that changes under it. This is the guard against the two
    drifting apart."""
    for payload in PAYLOADS:
        expected = analysis_service.columns_from_payload(payload)
        got = migration.score_columns(payload)
        assert got == {k: expected[k] for k in got}, payload


# ---------------------------------------------------------------------------
# The migration
# ---------------------------------------------------------------------------

PRE_MIGRATION_SCHEMA = """
CREATE TABLE lead_analysis (
    id VARCHAR PRIMARY KEY,
    call_id VARCHAR,
    org_id VARCHAR,
    bant_score FLOAT,
    bant_breakdown JSON,
    lead_verdict VARCHAR(20),
    sentiment_arc JSON,
    agent_debrief JSON,
    status VARCHAR(20),
    error TEXT
)
"""


def _run_migration(migration, connection):
    """Drive the revision's `upgrade()` against a live connection by swapping
    the module's `op` proxy for one bound to it."""
    with _operations(migration, connection):
        migration.upgrade()


@contextmanager
def _operations(migration, connection):
    """Swap the revision module's `op` proxy for one bound to `connection`."""
    with _real_alembic():
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        original = migration.op
        migration.op = Operations(MigrationContext.configure(connection))
        try:
            yield
        finally:
            migration.op = original


@pytest.fixture()
def migrated(migration):
    """A SQLite DB at the pre-migration schema, seeded, then upgraded."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    with engine.begin() as conn:
        conn.execute(text(PRE_MIGRATION_SCHEMA))
        rows = [
            ("a-completed", "completed", PAYLOADS[0]),
            ("b-not-relevant", "not_relevant", PAYLOADS[2]),
            ("c-failed", "failed", PAYLOADS[0]),        # scored blobs, but failed: stays NULL
            ("d-malformed", "completed", PAYLOADS[1]),
        ]
        for row_id, status, payload in rows:
            conn.execute(
                text("INSERT INTO lead_analysis (id, call_id, org_id, status, bant_score, "
                     "bant_breakdown, lead_verdict, sentiment_arc, agent_debrief) "
                     "VALUES (:id, :call_id, 'org-1', :status, :bant_score, :bant_breakdown, "
                     ":lead_verdict, :sentiment_arc, :agent_debrief)"),
                {
                    "id": row_id, "call_id": f"call_{row_id}", "status": status,
                    "bant_score": payload.get("bant_score") if not isinstance(
                        payload.get("bant_score"), bool) else None,
                    "bant_breakdown": json.dumps(payload.get("bant_breakdown")),
                    "lead_verdict": payload.get("lead_verdict"),
                    "sentiment_arc": json.dumps(payload.get("sentiment_arc")),
                    "agent_debrief": json.dumps(payload.get("agent_debrief")),
                },
            )
    with engine.begin() as conn:
        _run_migration(migration, conn)
    yield engine
    engine.dispose()


def test_migration_adds_every_typed_column_and_both_indexes(migrated):
    inspector = inspect(migrated)
    columns = {c["name"] for c in inspector.get_columns("lead_analysis")}
    expected = set(analysis_service.SCORE_COLUMNS) | set(analysis_service.ATTRIBUTION_COLUMNS)
    assert expected <= columns
    indexes = {i["name"] for i in inspector.get_indexes("lead_analysis")}
    assert {"ix_lead_analysis_verdict", "ix_lead_analysis_org_status"} <= indexes


def test_migration_backfills_scored_rows_and_leaves_failed_rows_null(migrated):
    with migrated.connect() as conn:
        by_id = {
            r.id: r for r in conn.execute(text(
                "SELECT id, verdict, bant_total, budget_score, agent_total, sentiment_mean, "
                "rubric_version, model FROM lead_analysis"
            ))
        }

    good = by_id["a-completed"]
    assert (good.verdict, good.bant_total, good.budget_score, good.agent_total) == ("Hot", 78, 80, 71)
    assert good.sentiment_mean == pytest.approx(0.4)
    # `rubric_version` and the attribution columns cannot be backfilled: the
    # rubric version was never persisted in the blobs, and the llm_generations
    # ledger only starts one revision earlier, so historical runs have nothing
    # to attribute to. Both fill in from the next re-run of the analysis.
    assert good.rubric_version is None
    assert good.model is None

    assert by_id["b-not-relevant"].verdict == "Cold"      # not_relevant rows are scored rows
    assert by_id["d-malformed"].bant_total is None        # projected, but to NULL

    failed = by_id["c-failed"]
    assert failed.verdict is None and failed.bant_total is None and failed.sentiment_mean is None


def test_migration_downgrade_removes_the_columns(migration, migrated):
    with migrated.begin() as conn, _operations(migration, conn):
        migration.downgrade()
    columns = {c["name"] for c in inspect(migrated).get_columns("lead_analysis")}
    assert not (set(analysis_service.SCORE_COLUMNS) & columns)


# ---------------------------------------------------------------------------
# The writer
# ---------------------------------------------------------------------------

def _seed_call(db_session, call_id="call_typed_1"):
    call = AudioCall(call_id=call_id, org_id="org-1", telecaller_id="tc-1",
                     audio_file_url=f"local://{call_id}.mp3",
                     transcript={"turns": [{"role": "AGENT", "content": "hi"}]})
    db_session.add(call)
    db_session.commit()
    return call


def test_write_outcome_fills_the_typed_columns(db_session):
    call = _seed_call(db_session)
    record = analysis_service.ensure_record(db_session, call.call_id, "org-1")
    outcome = analysis_service.AnalysisOutcome(
        payload={**PAYLOADS[0], "is_relevant": True}, error=None,
        started_at=datetime.now(timezone.utc),
    )
    analysis_service.write_outcome(db_session, record, outcome)

    assert record.status == "completed"
    assert record.verdict == "Hot" and record.lead_verdict == "Hot"   # the blob still holds it too
    assert record.bant_total == 78
    assert record.discovery_score == 12
    assert record.sentiment_mean == pytest.approx(0.4)


def test_a_failed_analysis_persists_no_scores_at_all(db_session):
    """Finding 9: a failed run used to be stored as a complete analysis with
    every score at zero, which then dragged the telecaller's average down."""
    call = _seed_call(db_session, "call_typed_failed")
    record = analysis_service.ensure_record(db_session, call.call_id, "org-1")
    analysis_service.write_outcome(db_session, record, analysis_service.AnalysisOutcome(
        payload=None, error="provider returned 402",
        started_at=datetime.now(timezone.utc),
    ))

    assert record.status == "failed"
    assert record.error == "provider returned 402"
    for name in analysis_service.TYPED_COLUMNS:
        assert getattr(record, name) is None, name
    for name in analysis_service.JSON_FIELDS:
        assert getattr(record, name) is None, name


def test_a_failed_analysis_is_excluded_from_the_telecaller_score(db_session):
    """The aggregates read `status == 'completed'`, so a failed row cannot
    reach `telecaller_score` — with or without score columns."""
    from app.services.leads_intel import all_analyses_by_contact

    for call_id, status, payload in (
        ("call_ok_a1b2c3d4", "completed", PAYLOADS[0]),
        ("call_bad_e5f6a7b8", "failed", None),
    ):
        db_session.add(AudioCall(call_id=call_id, org_id="org-1", telecaller_id="tc-1",
                                 audio_file_url=f"local://{call_id}.mp3",
                                 transcript={"turns": []}))
        record = LeadAnalysis(id=str(uuid.uuid4()), call_id=call_id, org_id="org-1", status=status)
        if payload:
            record.agent_debrief = payload["agent_debrief"]
            record.bant_score = payload["bant_score"]
        db_session.add(record)
    db_session.commit()

    scored = [row for rows in all_analyses_by_contact(db_session, "org-1").values() for row in rows]
    assert [row["call_id"] for row in scored] == ["call_ok_a1b2c3d4"]
