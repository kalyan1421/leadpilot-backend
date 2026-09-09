"""The service layer's own contract (Phase 4): what the routers stopped
guaranteeing when the logic moved out from under them.

  * every handler is a plain `def`, and the tenant ContextVar the async auth
    dependency sets still reaches it through FastAPI's threadpool;
  * the pipeline runs every stage as the call's tenant, so a worker can run
    with TENANCY_STRICT=1;
  * a failed analysis leaves a `failed` row with NULL scores, not zeros;
  * upload writes bytes straight through the storage protocol (no temp file)
    and the pipeline reads back through `resolve`;
  * contact identity comes from the `audio_calls.lead_id` join, with the
    call_id regex only as the fallback for rows that have none;
  * the deprecated re-exports the modules outside this phase import from
    `app.api.calls` are all still there.
"""

import ast
import inspect
import os
import re
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

import app.utils.sarvam as sarvam
from app.db.tenancy import INCLUDE_ALL_TENANTS, tenant
from app.models import AudioCall, Lead, LeadAnalysis, Organization, ProcessingJob
from app.services import leads_intel, pipeline
from app.storage import backend_for_scheme
from test_upload_pipeline_integration import (
    _GOOD_TRANSCRIPT,
    _canned_sarvam_extract,
    _redirect_local_storage,
    _register_founder,
    _upload,
)

ROOT = Path(__file__).resolve().parent.parent


def _job(db, call_id):
    """`processing_jobs` is a system projection keyed by call_id, written from
    contexts that may have no tenant — so it is read with the filter off."""
    return (
        db.query(ProcessingJob)
        .execution_options(**{INCLUDE_ALL_TENANTS: True})
        .filter(ProcessingJob.call_id == call_id)
        .one()
    )


# ---------------------------------------------------------------------------
# Handlers are sync, and the tenant reaches them
# ---------------------------------------------------------------------------

def test_no_route_handler_is_a_coroutine():
    """Finding 1: the handlers used to be `async def` wrapping
    `asyncio.to_thread`, which pays for a threadpool hop twice. They are plain
    `def` now — FastAPI does the offload itself. Auth dependencies stay async."""
    from app.api.calls import intel_router, router

    offenders = [
        f"{sorted(route.methods)} {route.path}"
        for rt in (router, intel_router) for route in rt.routes
        if inspect.iscoroutinefunction(route.endpoint)
    ]
    assert offenders == []


def test_the_tenant_set_by_auth_reaches_a_sync_handler(client, db_session, monkeypatch):
    """The auth dependency is async and sets a ContextVar; the handler runs in
    a worker thread. Under TENANCY_STRICT an org-scoped query with no tenant
    raises, so a 200 with the right count proves the value made the hop."""
    monkeypatch.setenv("TENANCY_STRICT", "1")
    mine = _register_founder(client, email="mine@example.com", org_name="Mine")
    theirs = _register_founder(client, email="theirs@example.com", org_name="Theirs")

    for org_id, call_id in ((mine["user"]["org_id"], "call_mine_0001"),
                            (theirs["user"]["org_id"], "call_theirs_0001")):
        with tenant(org_id):
            db_session.add(AudioCall(call_id=call_id, org_id=org_id,
                                     audio_file_url=f"local://{call_id}.mp3",
                                     transcript={"turns": []}))
            db_session.commit()

    res = client.get("/api/calls/count", headers={"Authorization": f"Bearer {mine['access_token']}"})
    assert res.status_code == 200, res.text
    assert res.json() == {"total": 1}


# ---------------------------------------------------------------------------
# The pipeline, as a tenant
# ---------------------------------------------------------------------------

@pytest.fixture()
def seeded_call(db_session, monkeypatch, tmp_path):
    """An org with one stored recording, ready for `run_pipeline`. Returns
    (org_id, call_id, audio_url)."""
    _redirect_local_storage(monkeypatch, tmp_path)
    org_id, call_id = str(uuid.uuid4()), "call_priya_0000abcd"
    audio_url = backend_for_scheme("local").put(call_id, b"ID3fake", ext="mp3",
                                                content_type="audio/mpeg")
    db_session.add(Organization(id=org_id, name="Acme", slug=f"acme-{org_id[:8]}"))
    db_session.add(Lead(id=str(uuid.uuid4()), org_id=org_id, contact_key="priya", name="Priya"))
    db_session.commit()
    lead = db_session.query(Lead).filter(Lead.org_id == org_id).one()
    db_session.add(AudioCall(call_id=call_id, org_id=org_id, lead_id=lead.id,
                             audio_file_url=audio_url, transcript={"turns": []}))
    db_session.commit()
    return org_id, call_id, audio_url


def _run_pipeline_with_stubs(monkeypatch, call_id, audio_url, *, analyzer=None):
    """`run_pipeline` with STT and the reasoning provider stubbed, and the
    follow-on memory/translation enqueues captured instead of dispatched."""
    enqueued = []
    monkeypatch.setattr(pipeline, "enqueue", lambda task, *a, **kw: enqueued.append((task.name, a)))
    extract = analyzer or _canned_sarvam_extract
    with patch.object(sarvam, "transcribe_file", return_value=dict(_GOOD_TRANSCRIPT)), \
         patch.object(sarvam, "sarvam_extract", side_effect=extract):
        pipeline.run_pipeline(call_id, audio_url)
    return enqueued


def test_the_pipeline_runs_end_to_end_under_tenancy_strict(db_session, monkeypatch, seeded_call):
    """Every stage runs inside `tenant(org_id)`, so nothing in the pipeline
    depends on the unfiltered "no tenant set" behaviour a web request never
    has (plan section 4.3, Concurrency)."""
    monkeypatch.setenv("TENANCY_STRICT", "1")
    org_id, call_id, audio_url = seeded_call

    enqueued = _run_pipeline_with_stubs(monkeypatch, call_id, audio_url)

    with tenant(org_id):
        record = db_session.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).one()
        assert record.status == "completed"
        assert record.verdict == "Hot" and record.bant_total == 20 + 18 + 20 + 17
        assert record.opening_score == 18 and record.sentiment_mean is not None
        call = db_session.query(AudioCall).filter(AudioCall.call_id == call_id).one()
        assert call.transcript["turns"]

    job = _job(db_session, call_id)
    assert (job.stage, job.status) == ("done", "done")
    # Both follow-ups are enqueued as their own tasks, off the critical path:
    # the memory rebuild, and the English translation the Phase-5 work moved
    # into the pipeline so "View English" is a cache hit rather than ~99
    # sequential calls on every tap.
    assert sorted(name for name, _ in enqueued) == [
        "leadpilot.persist_translation",
        "leadpilot.rebuild_memory",
    ]


def test_a_failed_analysis_fails_the_job_and_stores_no_scores(db_session, monkeypatch, seeded_call):
    """Finding 9: the pipeline used to persist `empty_analysis` — a complete
    result with every score at 0 — for a failed run."""
    monkeypatch.setenv("TENANCY_STRICT", "1")
    org_id, call_id, audio_url = seeded_call

    def _always_fails(*a, **kw):
        raise RuntimeError("provider 402: no credits")

    enqueued = _run_pipeline_with_stubs(monkeypatch, call_id, audio_url, analyzer=_always_fails)

    with tenant(org_id):
        record = db_session.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).one()
        assert record.status == "failed"
        assert "402" in record.error
        assert record.agent_debrief is None and record.bant_breakdown is None
        assert record.bant_total is None and record.agent_total is None and record.verdict is None

    job = _job(db_session, call_id)
    assert (job.stage, job.status) == ("analyse", "failed")
    assert "analysis failed" in job.error
    assert enqueued == [], "a failed analysis must not trigger a memory rebuild"


def test_the_pipeline_is_idempotent_for_an_already_analysed_call(db_session, monkeypatch, seeded_call):
    """An at-least-once redelivery must not re-bill STT and the LLM."""
    org_id, call_id, audio_url = seeded_call
    _run_pipeline_with_stubs(monkeypatch, call_id, audio_url)

    def _must_not_run(*a, **kw):
        raise AssertionError("a completed call was re-analysed")

    monkeypatch.setattr(pipeline, "enqueue", lambda *a, **kw: None)
    with patch.object(sarvam, "transcribe_file", side_effect=_must_not_run):
        pipeline.run_pipeline(call_id, audio_url)

    job = _job(db_session, call_id)
    assert (job.stage, job.status) == ("done", "done")


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def test_upload_writes_the_bytes_straight_through_the_storage_protocol(
    client, db_session, monkeypatch, tmp_path,
):
    """Upload used to write the UploadFile to a NamedTemporaryFile and hand
    the legacy manager a path. It puts the bytes now — one copy, no temp file."""
    _redirect_local_storage(monkeypatch, tmp_path)
    token = _register_founder(client)["access_token"]
    backend = backend_for_scheme("local")
    seen = []
    original_put = backend.put

    def _spy(call_id, data, *, ext, content_type):
        seen.append((call_id, bytes(data), ext, content_type))
        return original_put(call_id, data, ext=ext, content_type=content_type)

    monkeypatch.setattr(backend, "put", _spy)
    payload = b"ID3exactly these bytes"
    with patch.object(sarvam, "transcribe_file", return_value={"turns": [], "error": "silence"}):
        res = _upload(client, token, content=payload)

    assert res.status_code == 202, res.text
    assert len(seen) == 1
    call_id, data, ext, content_type = seen[0]
    assert data == payload and ext == "mp3" and content_type == "audio/mpeg"

    stored = db_session.query(AudioCall).filter(AudioCall.call_id == call_id).one()
    assert stored.audio_file_url.startswith("local://")
    assert not [p for p in os.listdir(tmp_path) if p.startswith("tmp")], "no temp file left behind"


def test_the_pipeline_reads_the_audio_back_through_the_storage_url(monkeypatch, seeded_call):
    """The pipeline works from the durable storage URL, not a local path — a
    worker may be a different container from the one that took the upload."""
    org_id, call_id, audio_url = seeded_call
    assert audio_url.startswith("local://")

    with pipeline.local_audio(audio_url) as path:
        assert os.path.exists(path)
        with open(path, "rb") as fh:
            assert fh.read() == b"ID3fake"


def test_an_unresolvable_audio_url_fails_the_job_instead_of_raising(db_session, seeded_call):
    org_id, call_id, _ = seeded_call
    pipeline.run_pipeline(call_id, "gs://nope/missing.mp3")
    assert _job(db_session, call_id).status == "failed"


# ---------------------------------------------------------------------------
# Contact identity
# ---------------------------------------------------------------------------

def test_contact_identity_follows_the_lead_fk_not_the_call_id(db_session):
    """A lead renamed after its calls were recorded keeps its history: the key
    comes from the joined lead, and the call_id regex would say otherwise."""
    org_id = str(uuid.uuid4())
    db_session.add(Organization(id=org_id, name="Acme", slug=f"acme-{org_id[:8]}"))
    lead = Lead(id=str(uuid.uuid4()), org_id=org_id, contact_key="919876500001", name="Priya")
    db_session.add(lead)
    db_session.commit()

    linked = AudioCall(call_id="call_priya_old_name_a1b2c3d4", org_id=org_id, lead_id=lead.id,
                       audio_file_url="local://x.mp3", transcript={"turns": []})
    orphan = AudioCall(call_id="call_rakesh_sharma_e5f6a7b8", org_id=org_id,
                       audio_file_url="local://y.mp3", transcript={"turns": []})
    db_session.add_all([linked, orphan])
    db_session.commit()

    assert leads_intel.contact_key_for(db_session, linked) == "919876500001"
    # No lead_id: the pre-Phase-3 regex, and only then.
    assert leads_intel.contact_key_for(db_session, orphan) == "rakesh_sharma"
    assert leads_intel.contact_keys_for(db_session, [linked, orphan]) == {
        linked.call_id: "919876500001", orphan.call_id: "rakesh_sharma",
    }


def test_contact_key_from_call_id_is_still_defined():
    """Other modules (dashboard, the backfill script) still call it; the
    fallback is only dead once the backfill reports zero unmatched rows."""
    from app.utils.memory_bubble import contact_key_from_call_id

    assert contact_key_from_call_id("call_abdul_latif_02ce678a") == "abdul_latif"


# ---------------------------------------------------------------------------
# The deprecated re-exports
# ---------------------------------------------------------------------------

IMPORTERS = [
    "app/main.py", "app/api/dashboard.py", "app/api/lead_import.py", "app/api/client_records.py",
    "scripts/reprocess_all.py", "scripts/reprocess_not_relevant.py", "scripts/retranscribe_all.py",
]


def _names_imported_from_calls(path: Path) -> set:
    """Every name any module imports from `app.api.calls`, top-level or inside
    a function — read from the source, so this test cannot go stale."""
    tree = ast.parse(path.read_text())
    return {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "app.api.calls"
        for alias in node.names
    }


def test_every_name_another_module_imports_from_calls_is_still_exported():
    """app/api/calls.py is 325 lines of routes now, but four modules and three
    scripts outside this phase's ownership still import helpers from it. Each
    alias stays until its last importer moves."""
    from app.api import calls

    missing = {}
    for relative in IMPORTERS:
        for name in _names_imported_from_calls(ROOT / relative):
            if not hasattr(calls, name):
                missing.setdefault(relative, []).append(name)
    assert missing == {}


def test_the_re_export_block_is_marked_deprecated():
    """A future reader must not mistake the tail of calls.py for the module's
    own API."""
    source = (ROOT / "app" / "api" / "calls.py").read_text()
    block = source[source.index("# DEPRECATED re-exports"):]
    assert "DEPRECATED" in block
    assert re.search(r"from app\.services\.\w+ import", block)
