"""Phase 3 — contact identity: `audio_calls.lead_id`.

Covers: the upload endpoint links the new call to its lead; the backfill
script's derivation + matching (on SQLite — the migration's Postgres SQL was
verified by hand against the same Python function on every call_id in the
local DB, see docs/TENANCY.md); the migration files load with a coherent
revision chain; and the model-level indexes/FK materialise on SQLite.
"""

import importlib.util
import io
import os
import re
import sys
import types
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa

import app.utils.sarvam as sarvam
from app.models import AudioCall, Lead, Organization
from app.storage import backend_for_scheme
from app.utils.memory_bubble import contact_key_from_call_id

ROOT = Path(__file__).resolve().parent.parent
VERSIONS = ROOT / "alembic" / "versions"


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "backfill_audio_call_lead_id", ROOT / "scripts" / "backfill_audio_call_lead_id.py"
    )
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolves `from __future__ import annotations` strings via
    # sys.modules[cls.__module__]; an unregistered module makes that None.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _org(db, name):
    org = Organization(id=str(uuid.uuid4()), name=name, slug=f"{name.lower()}-{uuid.uuid4().hex[:8]}")
    db.add(org)
    db.flush()
    return org


def _lead(db, org_id, contact_key):
    lead = Lead(id=str(uuid.uuid4()), org_id=org_id, contact_key=contact_key, name=contact_key)
    db.add(lead)
    db.flush()
    return lead


def _call(db, org_id, call_id, lead_id=None):
    call = AudioCall(
        call_id=call_id, org_id=org_id, lead_id=lead_id,
        transcript={"turns": []}, audio_file_url="local://x",
    )
    db.add(call)
    db.flush()
    return call


# --------------------------------------------------------------------------
# upload sets lead_id
# --------------------------------------------------------------------------

def test_upload_links_the_new_call_to_its_lead(client, db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(backend_for_scheme("local"), "storage_path", str(tmp_path))
    os.makedirs(str(tmp_path), exist_ok=True)
    res = client.post(
        "/api/auth/register",
        json={"org_name": "Acme", "name": "F", "email": "f@example.com", "password": "FounderPass123!"},
    )
    token = res.json()["access_token"]

    # The background pipeline runs inside the request; STT/LLM are stubbed to
    # fail fast — this test is about the row the endpoint writes, not the run.
    with patch.object(sarvam, "transcribe_file", side_effect=RuntimeError("stt stubbed")), \
         patch.object(sarvam, "sarvam_extract", side_effect=RuntimeError("llm stubbed")):
        res = client.post(
            "/api/calls/upload",
            headers={"Authorization": f"Bearer {token}"},
            files={"file": ("call.mp3", io.BytesIO(b"ID3fake mp3 bytes"), "audio/mpeg")},
            data={"name": "Priya", "phone": "+919876500001", "source": "manual"},
        )
    assert res.status_code == 202, res.text

    call = db_session.query(AudioCall).filter(AudioCall.call_id == res.json()["call_id"]).one()
    lead = db_session.query(Lead).filter(Lead.contact_key == "9876500001").one()
    assert call.lead_id == lead.id
    assert call.org_id == lead.org_id


# --------------------------------------------------------------------------
# backfill script
# --------------------------------------------------------------------------

def test_contact_key_derivation_matches_the_documented_examples():
    assert contact_key_from_call_id("call_abdul_latif_02ce678a") == "abdul_latif"
    assert contact_key_from_call_id("call_nitish_1.2_0ec60fcd") == "nitish"
    assert contact_key_from_call_id("call_nitish_b1043aec") == "nitish"
    assert contact_key_from_call_id("call_") == "call_"  # never an empty key


def test_backfill_matches_within_org_only_and_is_idempotent(db_session):
    script = _load_script()
    org_a, org_b = _org(db_session, "A"), _org(db_session, "B")
    abdul_a = _lead(db_session, org_a.id, "abdul_latif")
    nitish_a = _lead(db_session, org_a.id, "nitish")
    abdul_b = _lead(db_session, org_b.id, "abdul_latif")
    already = _lead(db_session, org_a.id, "already")

    _call(db_session, org_a.id, "call_abdul_latif_02ce678a")
    _call(db_session, org_a.id, "call_nitish_1.2_0ec60fcd")
    _call(db_session, org_a.id, "call_nitish_b1043aec")
    _call(db_session, org_a.id, "call_nobody_here_aaaaaaaa")      # no such lead
    _call(db_session, org_b.id, "call_abdul_latif_11111111")      # B's abdul, not A's
    _call(db_session, None, "call_abdul_latif_ffffffff")          # no org: never guessed
    _call(db_session, org_a.id, "call_already_deadbeef", lead_id=already.id)
    db_session.commit()

    dry = script.backfill(db_session, dry_run=True, batch_size=2)
    assert (dry.scanned, dry.matched, dry.unmatched) == (5, 4, 1)
    assert dry.unmatched_keys == ["nobody_here"]
    assert db_session.query(AudioCall).filter(AudioCall.lead_id.isnot(None)).count() == 1

    real = script.backfill(db_session, dry_run=False, batch_size=2)
    assert (real.scanned, real.matched, real.unmatched) == (5, 4, 1)

    by_id = {c.call_id: c.lead_id for c in db_session.query(AudioCall).all()}
    assert by_id["call_abdul_latif_02ce678a"] == abdul_a.id
    assert by_id["call_nitish_1.2_0ec60fcd"] == nitish_a.id
    assert by_id["call_nitish_b1043aec"] == nitish_a.id
    assert by_id["call_abdul_latif_11111111"] == abdul_b.id
    assert by_id["call_nobody_here_aaaaaaaa"] is None
    assert by_id["call_abdul_latif_ffffffff"] is None
    assert by_id["call_already_deadbeef"] == already.id

    again = script.backfill(db_session, dry_run=False)
    assert (again.scanned, again.matched) == (1, 0)


def test_backfill_matches_archived_leads(db_session):
    """A restored lead must get its call history back, so archived leads are
    matched — the archive ORM hook is bypassed for this lookup."""
    import datetime as dt

    script = _load_script()
    org = _org(db_session, "A")
    lead = _lead(db_session, org.id, "gone")
    lead.deleted_at = dt.datetime.now(dt.timezone.utc)
    call = _call(db_session, org.id, "call_gone_abcdef12")
    db_session.commit()

    script.backfill(db_session)
    db_session.refresh(call)
    assert call.lead_id == lead.id


# --------------------------------------------------------------------------
# migrations
# --------------------------------------------------------------------------

def _load_migration(name, monkeypatch):
    # The repo's own alembic/ directory shadows the alembic library when cwd
    # is on sys.path (as under pytest), so `from alembic import op` is served
    # a stub here — enough to import the module and read its identifiers.
    stub = types.ModuleType("alembic")
    stub.op = object()
    monkeypatch.setitem(sys.modules, "alembic", stub)
    spec = importlib.util.spec_from_file_location(name, VERSIONS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _revision_graph():
    graph = {}
    for path in VERSIONS.glob("*.py"):
        text = path.read_text()
        rev = re.search(r'^revision\s*=\s*["\']([^"\']+)["\']', text, re.M)
        down = re.search(r'^down_revision\s*=\s*(["\']([^"\']+)["\']|None)', text, re.M)
        assert rev and down, path.name
        graph[rev.group(1)] = down.group(2)
    return graph


def test_phase3_migrations_import_and_chain_onto_the_existing_graph(monkeypatch):
    lead_id = _load_migration("ee4x5y6z7a8b_add_audio_call_lead_id", monkeypatch)
    indexes = _load_migration("dd3w4x5y6z7a_add_tenant_composite_indexes", monkeypatch)
    graph = _revision_graph()

    assert lead_id.revision == "ee4x5y6z7a8b"
    assert lead_id.down_revision in graph, "lead_id migration must chain onto a known revision"
    assert indexes.revision == "dd3w4x5y6z7a"
    assert indexes.down_revision == lead_id.revision
    assert callable(lead_id.upgrade) and callable(lead_id.downgrade)
    assert callable(indexes.upgrade) and callable(indexes.downgrade)

    # One linear chain, still passing through the phase-2 ledger revision.
    # The head itself is NOT pinned — each wave adds a revision on top of it,
    # and pinning it here would just make every one of them edit this test.
    heads = set(graph) - {d for d in graph.values() if d}
    assert len(heads) == 1, f"expected a single head, got {heads}"
    ancestors, cursor = set(), next(iter(heads))
    while cursor:
        assert cursor not in ancestors, f"cycle in the revision graph at {cursor}"
        ancestors.add(cursor)
        cursor = graph[cursor]
    assert {"ff5y6z7a8b9c", indexes.revision, lead_id.revision} <= ancestors

    # The migration's index list and the models' __table_args__ must agree.
    model_indexes = {
        idx.name for table in ("audio_calls", "leads", "follow_ups", "call_logs")
        for idx in sa.inspect(AudioCall).local_table.metadata.tables[table].indexes
    }
    assert {name for name, _, _ in indexes.INDEXES} <= model_indexes


def test_backfill_sql_mirrors_the_python_regex_textually(monkeypatch):
    """Postgres-only SQL can't run on SQLite; pin the three patterns so a
    change to contact_key_from_call_id has to be made in both places."""
    migration = _load_migration("ee4x5y6z7a8b_add_audio_call_lead_id", monkeypatch)
    for pattern in ("'^call_'", "'_[0-9a-f]{6,}$'", r"'_\d+\.\d+$'"):
        assert pattern in migration.CONTACT_KEY_SQL


# --------------------------------------------------------------------------
# schema
# --------------------------------------------------------------------------

def test_lead_id_column_matches_leads_pk_and_indexes_materialise(db_session):
    lead_id = AudioCall.__table__.c.lead_id
    assert isinstance(lead_id.type, sa.String) and lead_id.type.length == Lead.__table__.c.id.type.length
    fk = next(iter(lead_id.foreign_keys))
    assert fk.target_fullname == "leads.id" and fk.ondelete == "SET NULL"

    inspector = sa.inspect(db_session.get_bind())
    names = {
        table: {i["name"] for i in inspector.get_indexes(table)}
        for table in ("audio_calls", "leads", "follow_ups", "call_logs")
    }
    assert {"ix_audio_calls_lead_id", "ix_audio_calls_org_created_at", "ix_audio_calls_org_lead_id"} <= names["audio_calls"]
    assert {"ix_leads_org_pipeline_stage", "ix_leads_org_assigned_to"} <= names["leads"]
    assert "ix_follow_ups_org_due_at" in names["follow_ups"]
    assert "ix_call_logs_org_telecaller_called_at" in names["call_logs"]
    assert any(
        fk["referred_table"] == "leads" and fk["constrained_columns"] == ["lead_id"]
        for fk in inspector.get_foreign_keys("audio_calls")
    )
