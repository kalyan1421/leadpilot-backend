"""End-to-end coverage for POST /api/calls/upload -> background pipeline
(_process_uploaded_recording) -> GET /{call_id}/score.

This path previously had ZERO test coverage: no test drove a real upload
through transcribe -> analyse -> score. The Sarvam STT SDK call
(app.utils.sarvam.transcribe_file) and the reasoning-provider structured-output
call (app.utils.lead_analyzer's imported sarvam_extract — REASONING_PROVIDER
defaults to "sarvam") are mocked at that boundary; everything above it
(upload endpoint, _process_uploaded_recording orchestration, LeadAnalyzer
assembly, the /score endpoint) runs for real against the isolated in-memory
test DB.

Two things this specifically exercises that nothing else covers:
  - the transient-STT-failure retry loop in _process_uploaded_recording
    (~calls.py:2151-2165): first attempt errors, second succeeds.
  - the "0 turns -> skip analysis entirely" guard (~calls.py:2181-2189): a
    transcript with no turns must NOT get a fake/zeroed analysis; it must be
    left with no LeadAnalysis row and a failed processing-job stage instead.

Background tasks: FastAPI's TestClient drives the ASGI app in-process and
BackgroundTasks are awaited as part of the response send, so by the time
`client.post(...)` returns, _process_uploaded_recording has already run to
completion (single-threaded, synchronous from the test's point of view).

Storage: the upload endpoint's local-storage manager is a process-wide
singleton (app.utils.local_storage.local_storage_manager) whose storage_path
defaults to the real repo's ./local_storage directory — redirected to a
pytest tmp_path for every test here so nothing is written into the real
project tree.
"""

import io
import os
from unittest.mock import patch

import app.utils.lead_analyzer as lead_analyzer
import app.utils.sarvam as sarvam
from app.models import AudioCall, LeadAnalysis, ProcessingJob
from app.utils.local_storage import local_storage_manager


def _register_founder(client, email="founder@example.com", org_name="Acme"):
    res = client.post(
        "/api/auth/register",
        json={"org_name": org_name, "name": "Founder", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _upload(client, token, *, content=b"ID3fake mp3 bytes", filename="call.mp3", phone="+919876500001"):
    return client.post(
        "/api/calls/upload",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": (filename, io.BytesIO(content), "audio/mpeg")},
        data={"name": "Priya", "phone": phone, "source": "manual"},
    )


_GOOD_TRANSCRIPT = {
    "turns": [
        {"role": "AGENT", "content": "Hello, this is Raj calling from Acme Corp.", "timestamp": "00:00", "speaker_id": "s1"},
        {"role": "USER", "content": "Hi, yes I'm interested in your premium plan.", "timestamp": "00:05", "speaker_id": "s2"},
        {"role": "AGENT", "content": "Great — can I ask about your budget and timeline?", "timestamp": "00:12", "speaker_id": "s1"},
        {"role": "USER", "content": "We have about 5 lakhs and want to start next month.", "timestamp": "00:20", "speaker_id": "s2"},
    ],
    "full_text": "Hello... interested... budget... next month.",
    "language": "en",
    "quality": "ok",
    "role_mapping": "semantic_v1",
}

_ANALYSIS_ANSWER = {
    "lead_verdict": "Hot",
    "lead_verdict_reason": "Clear budget and timeline stated.",
    "budget_score": 20, "budget_reason": "5 lakhs confirmed",
    "authority_score": 18, "authority_reason": "sounds like the decision maker",
    "need_score": 20, "need_reason": "explicitly interested in premium plan",
    "timeline_score": 17, "timeline_reason": "wants to start next month",
    "opening_score": 18, "opening_note": "Clear intro",
    "discovery_score": 16, "discovery_note": "Asked budget + timeline",
    "pitch_score": 17, "pitch_note": "Pitched premium plan",
    "objection_handling_score": 15, "objection_handling_note": "No objections raised",
    "closing_score": 14, "closing_note": "No firm close yet",
    "punctuality_score": 8, "punctuality_note": "Good pacing",
    "punctuality_evidence_turns": [1],
    "opening_evidence_turns": [1], "discovery_evidence_turns": [3],
    "pitch_evidence_turns": [2], "objection_handling_evidence_turns": [],
    "closing_evidence_turns": [4],
    "script_compliance": [
        {"step": "opening", "status": "followed", "note": ""},
        {"step": "discovery", "status": "followed", "note": ""},
        {"step": "pitch", "status": "followed", "note": ""},
        {"step": "objection_handling", "status": "skipped", "note": "none raised"},
        {"step": "closing", "status": "too_early", "note": "no ask yet"},
    ],
    "strengths": ["Clear intro"], "improvements": ["Ask for the close"],
    "headline": "Hot lead, budget + timeline confirmed",
    "key_moments": ["Budget stated"], "objections_raised": [], "commitments_made": [],
    "overall_tone": "positive",
    "key_points": ["Budget: 5L", "Timeline: next month"],
    "next_steps": [{"text": "Send pricing brochure", "action_type": "send_whatsapp"}],
    "recommended_action": "call_back", "channel": "whatsapp", "urgency": "immediate",
    "entity_budget": "5 lakhs", "entity_authority": None, "entity_need": "premium plan",
    "entity_timeline": "next month", "entity_location": None, "entity_product_interest": "premium plan",
    "objections": [],
    "is_relevant": True, "relevance_reason": "",
}

_SENTIMENT_ANSWER = {
    "arc": [
        {"turn": 1, "role": "AGENT", "score": 0.2, "label": "neutral"},
        {"turn": 2, "role": "USER", "score": 0.6, "label": "interested"},
        {"turn": 3, "role": "AGENT", "score": 0.2, "label": "neutral"},
        {"turn": 4, "role": "USER", "score": 0.7, "label": "interested"},
    ],
    "intent": [
        {"turn": 1, "role": "AGENT", "intent": "introduction"},
        {"turn": 2, "role": "USER", "intent": "buy_signal"},
        {"turn": 3, "role": "AGENT", "intent": "discovery"},
        {"turn": 4, "role": "USER", "intent": "buy_signal"},
    ],
}


def _canned_sarvam_extract(messages, *, schema, tool_name, model=None, max_tokens=None, **kw):
    if tool_name == "record_analysis":
        return dict(_ANALYSIS_ANSWER)
    if tool_name == "record_sentiment":
        return dict(_SENTIMENT_ANSWER)
    raise AssertionError(f"unexpected tool_name in test: {tool_name}")


def _redirect_local_storage(monkeypatch, tmp_path):
    """Point the process-wide local storage singleton at a throwaway tmp dir
    for the duration of one test, instead of the real repo's ./local_storage."""
    monkeypatch.setattr(local_storage_manager, "storage_path", str(tmp_path))
    os.makedirs(str(tmp_path), exist_ok=True)


def test_upload_pipeline_completes_end_to_end_and_scores(client, db_session, monkeypatch, tmp_path):
    _redirect_local_storage(monkeypatch, tmp_path)
    founder = _register_founder(client)
    token = founder["access_token"]

    with patch.object(sarvam, "transcribe_file", return_value=dict(_GOOD_TRANSCRIPT)), \
         patch.object(lead_analyzer, "sarvam_extract", side_effect=_canned_sarvam_extract):
        res = _upload(client, token)

    assert res.status_code == 202, res.text
    call_id = res.json()["call_id"]

    call = db_session.query(AudioCall).filter(AudioCall.call_id == call_id).first()
    assert call is not None
    assert call.transcript["turns"], "transcript should have been persisted"

    job = db_session.query(ProcessingJob).filter(ProcessingJob.call_id == call_id).first()
    assert job is not None
    assert job.stage == "done" and job.status == "done", (job.stage, job.status, job.error)

    la = db_session.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
    assert la is not None
    assert la.status == "completed"
    assert la.lead_verdict == "Hot"
    assert la.bant_score == 20 + 18 + 20 + 17  # sum of the 4 BANT dims, clamped 0-25 each

    score_res = client.get(f"/api/calls/{call_id}/score", headers={"Authorization": f"Bearer {token}"})
    assert score_res.status_code == 200, score_res.text
    body = score_res.json()
    assert body["breakdown"]
    opening = next(row for row in body["breakdown"] if row["key"] == "opening")
    assert opening["score"] == 18
    assert body["rings"]


def test_transient_stt_failure_retries_and_succeeds(client, db_session, monkeypatch, tmp_path):
    """The retry loop in _process_uploaded_recording (calls.py ~2151-2165) must
    retry a transient Sarvam failure instead of giving up on the first error."""
    _redirect_local_storage(monkeypatch, tmp_path)
    founder = _register_founder(client)
    token = founder["access_token"]

    call_count = 0

    def _flaky_transcribe_file(audio_path, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("Sarvam 503 — transient")
        return dict(_GOOD_TRANSCRIPT)

    with patch.object(sarvam, "transcribe_file", side_effect=_flaky_transcribe_file), \
         patch.object(lead_analyzer, "sarvam_extract", side_effect=_canned_sarvam_extract), \
         patch("time.sleep", return_value=None):
        res = _upload(client, token, content=b"ID3flaky bytes", phone="+919876500002")

    assert res.status_code == 202, res.text
    call_id = res.json()["call_id"]

    # First call failed, second (retry) succeeded — the orchestrator must have
    # called transcribe_file more than once for this to have worked at all.
    assert call_count == 2, "expected exactly one retry after the transient failure"

    la = db_session.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
    assert la is not None
    assert la.status == "completed"

    call = db_session.query(AudioCall).filter(AudioCall.call_id == call_id).first()
    assert call.transcript["turns"], "the RETRY's successful transcript should be what got persisted"


def test_empty_transcript_skips_analysis_entirely(client, db_session, monkeypatch, tmp_path):
    """A 0-turn transcription result must not be fake-scored — no LeadAnalysis
    row should be created at all, and the job must end up failed at the
    transcribe stage (calls.py ~2181-2189)."""
    _redirect_local_storage(monkeypatch, tmp_path)
    founder = _register_founder(client)
    token = founder["access_token"]

    empty_result = {"turns": [], "full_text": "", "language": "unknown", "quality": "failed", "error": "silence detected"}

    analysis_calls = []

    def _tracking_extract(*args, **kwargs):
        analysis_calls.append(kwargs.get("tool_name"))
        return _canned_sarvam_extract(*args, **kwargs)

    with patch.object(sarvam, "transcribe_file", return_value=dict(empty_result)), \
         patch.object(lead_analyzer, "sarvam_extract", side_effect=_tracking_extract), \
         patch("time.sleep", return_value=None):
        res = _upload(client, token, content=b"ID3silent recording", phone="+919876500003")

    assert res.status_code == 202, res.text
    call_id = res.json()["call_id"]

    assert not analysis_calls, "analysis must be SKIPPED for a 0-turn transcript, not fake-scored"

    la = db_session.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
    assert la is None, "no LeadAnalysis row should exist for an empty transcript"

    job = db_session.query(ProcessingJob).filter(ProcessingJob.call_id == call_id).first()
    assert job is not None
    assert job.stage == "transcribe" and job.status == "failed"

    # The Score tab must 404 rather than show a fabricated score.
    score_res = client.get(f"/api/calls/{call_id}/score", headers={"Authorization": f"Bearer {token}"})
    assert score_res.status_code == 404


def _upload_with_source(client, token, capture_source, *, phone, content):
    data = {"name": "Priya", "phone": phone, "source": "manual"}
    if capture_source is not None:
        data["capture_source"] = capture_source
    return client.post(
        "/api/calls/upload",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": ("call.mp3", io.BytesIO(content), "audio/mpeg")},
        data=data,
    )


def test_upload_persists_capture_source(client, db_session, monkeypatch, tmp_path):
    """A call auto-detected outside the app must be distinguishable from one
    placed through the app's Call button."""
    _redirect_local_storage(monkeypatch, tmp_path)
    token = _register_founder(client)["access_token"]

    with patch.object(sarvam, "transcribe_file", return_value=dict(_GOOD_TRANSCRIPT)), \
         patch.object(lead_analyzer, "sarvam_extract", side_effect=_canned_sarvam_extract), \
         patch("time.sleep", return_value=None):
        res = _upload_with_source(
            client, token, "auto_detected_realtime",
            phone="+919876500010", content=b"ID3auto detected call",
        )

    assert res.status_code == 202, res.text
    call = db_session.query(AudioCall).filter(AudioCall.call_id == res.json()["call_id"]).first()
    assert call.capture_source == "auto_detected_realtime"


def test_upload_without_capture_source_stores_null(client, db_session, monkeypatch, tmp_path):
    _redirect_local_storage(monkeypatch, tmp_path)
    token = _register_founder(client)["access_token"]

    with patch.object(sarvam, "transcribe_file", return_value=dict(_GOOD_TRANSCRIPT)), \
         patch.object(lead_analyzer, "sarvam_extract", side_effect=_canned_sarvam_extract), \
         patch("time.sleep", return_value=None):
        res = _upload_with_source(client, token, None, phone="+919876500011", content=b"ID3legacy client call")

    assert res.status_code == 202, res.text
    call = db_session.query(AudioCall).filter(AudioCall.call_id == res.json()["call_id"]).first()
    assert call.capture_source is None


def test_unknown_capture_source_is_stored_as_null_not_rejected(client, db_session, monkeypatch, tmp_path):
    """An unrecognised label is an analytics concern, not a reason to refuse to
    transcribe the telecaller's call."""
    _redirect_local_storage(monkeypatch, tmp_path)
    token = _register_founder(client)["access_token"]

    with patch.object(sarvam, "transcribe_file", return_value=dict(_GOOD_TRANSCRIPT)), \
         patch.object(lead_analyzer, "sarvam_extract", side_effect=_canned_sarvam_extract), \
         patch("time.sleep", return_value=None):
        res = _upload_with_source(
            client, token, "something_new", phone="+919876500012", content=b"ID3unknown source call",
        )

    assert res.status_code == 202, res.text
    call = db_session.query(AudioCall).filter(AudioCall.call_id == res.json()["call_id"]).first()
    assert call.capture_source is None


def test_recovery_caps_concurrent_pipeline_dispatches(db_session, monkeypatch):
    """Crash-recovery used to spin up one unmanaged raw thread per stuck job
    with no cap — a deploy that catches a large batch of orgs mid-upload
    could fire off dozens of concurrent transcribe+analyse pipelines at once,
    right when the app is cold-starting. It must never exceed
    _RECOVERY_MAX_CONCURRENT jobs running at the same time."""
    import threading
    import time as time_module

    import app.api.calls as calls_module
    from app.models import ProcessingJob

    concurrent_now = {"n": 0}
    peak = {"n": 0}
    lock = threading.Lock()

    def fake_process(call_id, audio_path):
        with lock:
            concurrent_now["n"] += 1
            peak["n"] = max(peak["n"], concurrent_now["n"])
        time_module.sleep(0.15)
        with lock:
            concurrent_now["n"] -= 1

    monkeypatch.setattr(calls_module, "_process_uploaded_recording", fake_process)

    # More stuck jobs than _RECOVERY_MAX_CONCURRENT, so the cap is actually
    # exercised rather than trivially satisfied by having too few jobs.
    n_jobs = calls_module._RECOVERY_MAX_CONCURRENT + 4
    for i in range(n_jobs):
        db_session.add(ProcessingJob(
            id=f"job-{i}", call_id=f"call-recovery-{i}", audio_path=f"/tmp/rec-{i}.mp3",
            stage="transcribe", status="running", attempts=1, max_attempts=3,
        ))
    db_session.commit()

    recovered = calls_module.recover_stuck_jobs()
    assert recovered == n_jobs

    # Give the bounded executor's workers time to actually run (and re-run,
    # since the pool is smaller than n_jobs) to completion.
    time_module.sleep(2.0)

    assert peak["n"] <= calls_module._RECOVERY_MAX_CONCURRENT, (
        f"peak concurrent dispatches was {peak['n']}, expected <= "
        f"{calls_module._RECOVERY_MAX_CONCURRENT}"
    )
    assert peak["n"] > 1, "test is meaningless if nothing ever ran concurrently"


def test_supabase_resolution_timeout_fails_gracefully_not_indefinitely(
    db_session, monkeypatch,
):
    """get_audio_file_path (Supabase mode) is a blocking SDK call with no
    timeout of its own. A hung/slow Storage response must fail the job into a
    retryable state within the configured bound, not block the pipeline
    thread indefinitely."""
    import time as time_module

    import app.api.calls as calls_module
    from app.models import ProcessingJob

    monkeypatch.setattr(calls_module, "_SUPABASE_RESOLVE_TIMEOUT_SECONDS", 0.05)

    def hangs_forever(_call_id):
        time_module.sleep(2)  # far longer than the patched 0.05s timeout
        return "/tmp/should-never-be-reached.mp3"

    class _HungManager:
        get_audio_file_path = staticmethod(hangs_forever)

    monkeypatch.setattr("app.utils.s3.get_storage_manager", lambda: _HungManager())

    call_id = "call_supabase_timeout_0001"
    db_session.add(AudioCall(
        call_id=call_id, org_id="org-1", transcript={"turns": []},
        audio_file_url="supabase://calls/call_supabase_timeout_0001/audio.mp3",
    ))
    db_session.commit()

    started = time_module.monotonic()
    calls_module._process_uploaded_recording(
        call_id, "supabase://calls/call_supabase_timeout_0001/audio.mp3",
    )
    elapsed = time_module.monotonic() - started

    assert elapsed < 1.5, (
        f"took {elapsed:.2f}s — the hung resolution must not be waited out"
    )
    job = db_session.query(ProcessingJob).filter(ProcessingJob.call_id == call_id).first()
    assert job is not None
    assert job.stage == "failed" and job.status == "failed"
    assert "Supabase Storage" in (job.error or "")


def test_empty_upload_is_rejected_with_400(client, db_session, monkeypatch, tmp_path):
    """A 0-byte upload (client crash mid-write, an empty picker result) must
    be rejected outright — previously it stored fine and only failed deep
    inside transcription, and every SUBSEQUENT 0-byte upload from the same
    org silently "deduplicated" against it forever (sha256(b"") is a fixed
    digest), permanently masking a client-side recording bug."""
    _redirect_local_storage(monkeypatch, tmp_path)
    token = _register_founder(client)["access_token"]

    res = _upload(client, token, content=b"", phone="+919876500022")

    assert res.status_code == 400, res.text
    assert db_session.query(AudioCall).count() == 0


def test_a_renamed_non_audio_file_is_rejected_before_entering_the_pipeline(
    client, db_session, monkeypatch, tmp_path
):
    """A file with an audio extension but a body that isn't actually that
    format (e.g. a screenshot renamed to "recording.mp3") used to sail past
    the extension check and fail only deep inside transcription, minutes
    later — now it's caught by a magic-byte sniff up front."""
    _redirect_local_storage(monkeypatch, tmp_path)
    token = _register_founder(client)["access_token"]

    res = _upload(client, token, content=b"\x89PNG\r\n\x1a\nnot actually audio", phone="+919876500023")

    assert res.status_code == 400, res.text
    assert "doesn't look like" in res.json()["detail"]
    assert db_session.query(AudioCall).count() == 0


def test_a_genuinely_valid_wav_recording_is_accepted(client, db_session, monkeypatch, tmp_path):
    """Guard against over-triggering: a real WAV header must not be rejected
    by the new magic-byte check."""
    _redirect_local_storage(monkeypatch, tmp_path)
    token = _register_founder(client)["access_token"]
    wav_bytes = b"RIFF" + b"\x00\x00\x00\x00" + b"WAVE" + b"fake pcm data follows"

    with patch.object(sarvam, "transcribe_file", return_value=dict(_GOOD_TRANSCRIPT)), \
         patch.object(lead_analyzer, "sarvam_extract", side_effect=_canned_sarvam_extract), \
         patch("time.sleep", return_value=None):
        res = _upload(client, token, content=wav_bytes, filename="call.wav", phone="+919876500024")

    assert res.status_code == 202, res.text


def test_duplicate_upload_reflects_the_original_calls_actual_status(client, db_session, monkeypatch, tmp_path):
    """A duplicate re-upload of a recording that already finished (or already
    failed) processing hours ago used to always say status: "processing" /
    "already being processed" — misleading, since it's actually long done.
    The response must reflect the original call's real current status."""
    _redirect_local_storage(monkeypatch, tmp_path)
    token = _register_founder(client)["access_token"]
    same_bytes = b"ID3already finished recording"

    with patch.object(sarvam, "transcribe_file", return_value=dict(_GOOD_TRANSCRIPT)), \
         patch.object(lead_analyzer, "sarvam_extract", side_effect=_canned_sarvam_extract), \
         patch("time.sleep", return_value=None):
        first = _upload(client, token, content=same_bytes, phone="+919876500025")
    assert first.status_code == 202, first.text
    call_id = first.json()["call_id"]

    job = db_session.query(ProcessingJob).filter(ProcessingJob.call_id == call_id).first()
    assert job is not None and job.status == "done"

    second = _upload(client, token, content=same_bytes, phone="+919876500025")
    assert second.status_code == 202, second.text
    assert second.json()["status"] == "done"
    assert "already-processed" in second.json()["message"]


def test_duplicate_upload_sequential_returns_same_call_id(client, db_session, monkeypatch, tmp_path):
    """Re-uploading the exact same bytes (a retry, or the offline outbox
    replaying a file the server already has) must dedupe via content_hash
    instead of creating a second AudioCall/ProcessingJob and re-paying for
    transcription."""
    _redirect_local_storage(monkeypatch, tmp_path)
    token = _register_founder(client)["access_token"]
    same_bytes = b"ID3identical recording bytes"

    with patch.object(sarvam, "transcribe_file", return_value=dict(_GOOD_TRANSCRIPT)), \
         patch.object(lead_analyzer, "sarvam_extract", side_effect=_canned_sarvam_extract), \
         patch("time.sleep", return_value=None):
        first = _upload(client, token, content=same_bytes, phone="+919876500020")
        assert first.status_code == 202, first.text
        second = _upload(client, token, content=same_bytes, phone="+919876500020")

    assert second.status_code == 202, second.text
    assert second.json()["call_id"] == first.json()["call_id"]
    assert (
        db_session.query(AudioCall)
        .filter(AudioCall.call_id == first.json()["call_id"])
        .count()
        == 1
    )


def test_duplicate_upload_race_falls_back_to_db_constraint(client, db_session, monkeypatch, tmp_path):
    """Simulates two near-simultaneous uploads of the identical file: the
    application-level "does this hash already exist" pre-check races and both
    requests see "no existing call" before either has committed, so only the
    DB's own uq_audio_calls_org_content_hash constraint (see the
    y8r9s0t1u2v3 migration) catches the second INSERT. That must be handled as
    a graceful "return the winner's call_id", not a raw 500 IntegrityError.
    """
    from sqlalchemy.orm import Query

    _redirect_local_storage(monkeypatch, tmp_path)
    token = _register_founder(client)["access_token"]
    same_bytes = b"ID3raced recording bytes"

    with patch.object(sarvam, "transcribe_file", return_value=dict(_GOOD_TRANSCRIPT)), \
         patch.object(lead_analyzer, "sarvam_extract", side_effect=_canned_sarvam_extract), \
         patch("time.sleep", return_value=None):
        first = _upload(client, token, content=same_bytes, phone="+919876500021")
    assert first.status_code == 202, first.text
    winner_call_id = first.json()["call_id"]

    original_first = Query.first
    already_blinded = {"done": False}

    def _blind_to_existing_hash(self):
        # Blind only the FIRST content_hash-filtered lookup — the duplicate
        # pre-check — to simulate the race window where it runs before either
        # request has committed. The recovery re-query the except-branch runs
        # AFTER the real IntegrityError (once the winner is genuinely
        # committed) must see it normally, same as it would in production.
        if (
            not already_blinded["done"]
            and self.whereclause is not None
            and "content_hash" in str(self.whereclause)
        ):
            already_blinded["done"] = True
            return None
        return original_first(self)

    with patch.object(sarvam, "transcribe_file", return_value=dict(_GOOD_TRANSCRIPT)), \
         patch.object(lead_analyzer, "sarvam_extract", side_effect=_canned_sarvam_extract), \
         patch("time.sleep", return_value=None), \
         patch.object(Query, "first", _blind_to_existing_hash):
        second = _upload(client, token, content=same_bytes, phone="+919876500021")

    assert second.status_code == 202, second.text
    assert second.json()["call_id"] == winner_call_id, (
        "the race loser must return the winner's call_id via the DB constraint, "
        "not create a second AudioCall row"
    )
    assert (
        db_session.query(AudioCall).filter(AudioCall.call_id == winner_call_id).count() == 1
    )
