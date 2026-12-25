"""Per-call routes: upload, CRUD, audio, transcript, analysis, score, chat,
memory-by-call, processing status.

Every handler is a thin shell over app.services — validate, resolve the
caller, one service call, return. Handlers are plain `def`: FastAPI runs them
in its threadpool, the tenant ContextVar set by the async auth dependency is
copied into that thread, and the synchronous SQLAlchemy work no longer blocks
the event loop (audit finding 1).

Registration ORDER is load-bearing: `/count`, `/list` and `/upload` must be matched
before `/{call_id}`. tests/test_w2_calls_routes.py pins the exact list.

The cross-call intelligence routes live in app/api/intelligence.py; the
`intel_router` and a handful of helper names are re-exported at the bottom
for modules that still import them from here.
"""

from typing import Any, Dict, List, Optional

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.api.auth import get_current_user as _get_current_user
from app.api.auth import require_permission
from app.database import get_db
from app.ratelimit import limiter
from app.schemas import AudioCallResponse, AudioCallUpdate, LeadAnalysisUpdate
from app.services import analysis, memory, telecallers
from app.services import calls as calls_service
from app.services.dashboard_common import date_range

router = APIRouter(prefix="/api/calls", tags=["calls"])


@router.get("/count")
def get_calls_count(
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Total calls visible to the caller (org-wide; own calls under strict scoping)."""
    return {"total": calls_service.count_calls(db, current_user)}


@router.get("/list", status_code=status.HTTP_200_OK)
def list_org_calls(
    telecaller_id: Optional[List[str]] = Query(None),
    start: Optional[str] = None,
    end: Optional[str] = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    current_user=Depends(require_permission("dashboard:read")),
    db: Session = Depends(get_db),
):
    """The founder's All Calls table (R9). Registered before /{call_id}."""
    s, e = date_range(start, end)
    return telecallers.org_calls(db, current_user.org_id, telecaller_ids=telecaller_id, start=s, end=e,
                                 skip=skip, limit=limit)


@router.get("/{call_id}", response_model=AudioCallResponse)
def get_call(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    return calls_service.require_call(db, call_id, current_user)


@router.get("/{call_id}/audio")
def download_audio(
    request: Request,
    call_id: str,
    redirect: bool = False,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Serve the audio: streamed through the API by default; with `?redirect=1`
    and a backend that can sign (Supabase), 302 to a short-lived signed URL.

    Byte ranges are honoured. Media players scrub by asking for one, and a
    response with no `Accept-Ranges` is treated as unseekable — the in-app
    player's slider does nothing on a recording served without this.
    """
    call = calls_service.require_call(db, call_id, current_user)
    audio = calls_service.resolve_audio_for_download(call, db)
    if redirect:
        signed = audio.signed_url()
        if signed:
            return RedirectResponse(signed, status_code=status.HTTP_302_FOUND)
    stream = calls_service.open_audio_stream(audio, call_id)
    headers = {
        "Content-Disposition": f"attachment; filename={call_id}.{audio.ext}",
        "Cache-Control": "public, max-age=3600",
        "Accept-Ranges": "bytes",
    }
    length = calls_service.stream_length(stream)
    try:
        span = calls_service.parse_range(request.headers.get("range"), length)
    except HTTPException:
        stream.close()  # nothing downstream will consume the generator
        raise
    if span is not None:
        first, last = span
        headers["Content-Range"] = f"bytes {first}-{last}/{length}"
        headers["Content-Length"] = str(last - first + 1)
        return StreamingResponse(
            calls_service.iter_stream(stream, start=first, end=last),
            status_code=status.HTTP_206_PARTIAL_CONTENT,
            media_type=audio.content_type,
            headers=headers,
        )
    if length is not None:
        headers["Content-Length"] = str(length)
    return StreamingResponse(calls_service.iter_stream(stream), media_type=audio.content_type, headers=headers)


@router.get("/{call_id}/transcript")
def get_transcript(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    call = calls_service.require_call(db, call_id, current_user)
    return {"call_id": call_id, "transcript": calls_service.ensure_semantic_speaker_roles(call, db)}


@router.get("/", response_model=List[AudioCallResponse])
def list_calls(
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    return calls_service.list_calls(db, current_user, skip=skip, limit=limit)


@router.put("/{call_id}", response_model=AudioCallResponse)
def update_call(
    call_id: str,
    call_update: AudioCallUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    call = calls_service.require_call(db, call_id, current_user)
    return calls_service.update_call(db, call, current_user, call_update.dict(exclude_unset=True))


@router.delete("/{call_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_call(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    call = calls_service.require_call(db, call_id, current_user)
    calls_service.delete_call(db, call, current_user)


# ---------------------------------------------------------------------------
# Lead analysis
# ---------------------------------------------------------------------------

def _analysis_404(call_id: str) -> str:
    return f"No lead analysis found for call {call_id}"


@router.get("/{call_id}/lead-analysis", status_code=status.HTTP_200_OK)
def get_lead_analysis(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Stored analysis (BANT, verdict, sentiment arc, next action). Ownership is
    checked via the AudioCall row, not LeadAnalysis.org_id."""
    calls_service.require_call(db, call_id, current_user, detail=_analysis_404(call_id))
    return analysis.get_lead_analysis(db, call_id)


@router.patch("/{call_id}/lead-analysis", status_code=status.HTTP_200_OK)
def update_lead_analysis(
    call_id: str,
    update: LeadAnalysisUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Telecaller correction (key points). Never cascades into a memory rebuild."""
    calls_service.require_call(db, call_id, current_user, detail=_analysis_404(call_id))
    return analysis.patch_lead_analysis(db, call_id, update.dict(exclude_unset=True))


@router.post("/{call_id}/lead-analysis", status_code=status.HTTP_200_OK)
# The most expensive single LLM call in the product, behind a manual button:
# 20/hour leaves room to retry a handful of calls, not to script it.
@limiter.limit("20/hour")
def run_lead_analysis(
    request: Request,
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Run (or re-run) the full analysis and persist it. 500 when it fails —
    a failed run leaves the row `failed` with NULL scores, never zeros."""
    call = calls_service.require_call(db, call_id, current_user, detail=f"Call {call_id} not found")
    return analysis.run_lead_analysis(db, call, current_user)


@router.get("/{call_id}/header", status_code=status.HTTP_200_OK)
def get_call_header(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Who/when/how-long for the Call Analysis title bar (+ signed audio URL)."""
    call = calls_service.require_call(db, call_id, current_user, detail=f"Call {call_id} not found")
    return calls_service.call_header(db, call, current_user)


@router.get("/{call_id}/score", status_code=status.HTTP_200_OK)
def get_call_score(
    call_id: str,
    window_days: int = 7,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Everything the Score screen needs in one request."""
    call = calls_service.require_call(db, call_id, current_user, detail=f"Call {call_id} not found")
    return analysis.score_payload(db, call, window_days=window_days)


@router.post("/{call_id}/chat", status_code=status.HTTP_200_OK)
# Every question is a billed completion with the full transcript as context.
@limiter.limit("30/hour")
def chat_with_call(
    request: Request,
    call_id: str,
    payload: Dict[str, Any],
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """"Chat with this call": Q&A grounded in the transcript + stored analysis."""
    question = (payload.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=422, detail="question is required")
    call = calls_service.require_call(db, call_id, current_user, detail=f"Call {call_id} not found")
    return {"call_id": call_id, "question": question, "answer": analysis.chat_answer(db, call, question)}


# ---------------------------------------------------------------------------
# Memory bubble, addressed by call
# ---------------------------------------------------------------------------

@router.get("/{call_id}/memory", status_code=status.HTTP_200_OK)
def get_memory_bubble_for_call(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """The contact's memory bubble, addressed by one of their call_ids."""
    call = calls_service.require_call(db, call_id, current_user, detail=f"Call {call_id} not found")
    return memory.memory_bubble_for_call(db, call, current_user)


@router.post("/{call_id}/memory/rebuild", status_code=status.HTTP_200_OK)
# Re-summarises every call for the contact; same manual-button budget as analysis.
@limiter.limit("20/hour")
def rebuild_memory_bubble_for_call(
    request: Request,
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    call = calls_service.require_call(db, call_id, current_user, detail=f"Call {call_id} not found")
    return memory.rebuild_memory_bubble_for_call(db, call, current_user)


# ---------------------------------------------------------------------------
# Pipeline status, translation, upload
# ---------------------------------------------------------------------------

@router.get("/{call_id}/processing-status", status_code=status.HTTP_200_OK)
def get_processing_status(
    call_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """The Upload -> Transcribe -> Analyse -> Done stepper the app polls."""
    call = calls_service.require_call(db, call_id, current_user, detail=f"Call {call_id} not found")
    return calls_service.processing_status(db, call)


@router.get("/{call_id}/transcript/translate", status_code=status.HTTP_200_OK)
# Billed translation behind an uncached UI toggle; 60/hour absorbs a review session.
@limiter.limit("60/hour")
def get_translated_transcript(
    request: Request,
    call_id: str,
    target: str = "en",
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    call = calls_service.require_call(db, call_id, current_user, detail=f"Call {call_id} not found")
    return calls_service.translated_transcript(call, db, target)


@router.post("/upload", status_code=status.HTTP_202_ACCEPTED)
# The app's core loop (one upload per call, all day, a whole office behind one
# NAT), so the most generous limit here — it still stops an unattended script.
@limiter.limit("200/hour")
def upload_recording(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    phone: Optional[str] = Form(None),
    source: Optional[str] = Form(None),
    call_date: Optional[str] = Form(None),
    contact_key_override: Optional[str] = Form(None),
    capture_source: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user=Depends(_get_current_user),
):
    """Store a call recording and start transcribe -> analyse -> memory.
    Returns at once with a call_id; poll /{call_id}/processing-status."""
    file_bytes = calls_service.read_upload_capped(file)
    return calls_service.upload_recording(
        db, current_user,
        file_bytes=file_bytes, filename=file.filename, name=name, phone=phone, source=source,
        call_date=call_date, contact_key_override=contact_key_override, capture_source=capture_source,
        background_tasks=background_tasks,
    )


# ---------------------------------------------------------------------------
# DEPRECATED re-exports. These names moved to app.services / app.api.intelligence
# in the Phase 4 service split; app/main.py, app/api/{dashboard,client_records,
# lead_import}.py and scripts/{reprocess_all,reprocess_not_relevant}.py still
# import them from here. New code imports from the owning module; each alias
# goes when its last importer moves.
# ---------------------------------------------------------------------------
from app.api.intelligence import get_lead_detail_for_telecaller, intel_router  # noqa: E402,F401
from app.services.leads_intel import (  # noqa: E402,F401
    LeadCreateStatus,
    create_lead_row as _create_lead_row,
    find_lead_by_phone,
    gather_contact_calls as _gather_contact_calls,
    latest_call_block as _latest_call_block,
    org_context as _org_context,
    pick_telecaller_for_assignment as _pick_telecaller_for_assignment,
    scoping_active as _scoping_active,
)
from app.services.memory import (  # noqa: E402,F401
    build_and_store_memory as _build_and_store_memory,
    serialize_bubble as _serialize_bubble,
)
from app.services.pipeline import recover_stuck_jobs  # noqa: E402,F401
