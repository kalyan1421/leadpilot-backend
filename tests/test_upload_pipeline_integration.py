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


def _upload(client, token, *, content=b"fake mp3 bytes", filename="call.mp3", phone="+919876500001"):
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
        res = _upload(client, token, content=b"flaky bytes", phone="+919876500002")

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
        res = _upload(client, token, content=b"silent recording", phone="+919876500003")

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
