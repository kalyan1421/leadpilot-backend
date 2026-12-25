"""Main FastAPI application for Voice Summary."""

import logging
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy import text

import app.database as app_database
from app.ratelimit import limiter
from app.api.admin_ai import router as admin_ai_router  # Phase 6: founder-facing AI cost/drift page
from app.api.attendance import router as attendance_router
from app.api.automation_rules import router as automation_rules_router
from app.api.auth import router as auth_router
from app.api.call_log import router as call_log_router
from app.api.calls import router as calls_router
from app.api.calls import intel_router
from app.api.client_records import services_router, visits_router
from app.api.dashboard import router as dashboard_router
from app.api.dnd import router as dnd_router
from app.api.workflow import router as workflow_router
from app.api.ad_spend import router as ad_spend_router
from app.api.ad_connections import router as ad_connections_router
from app.api.files import public_router as files_public_router
from app.api.files import router as files_router
from app.api.follow_ups import router as follow_ups_router
from app.api.ingest import router as ingest_router
from app.api.lead_import import router as lead_import_router
from app.api.lead_sources import router as lead_sources_router
from app.api.team import router as team_router
from app.api.telemetry import router as telemetry_router
from app.api.whatsapp_templates import router as whatsapp_templates_router
from app.config import settings

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "X-Request-ID"


def _init_sentry() -> None:
    """Report unhandled exceptions to Sentry when SENTRY_DSN is set.

    Unset DSN -> nothing happens, so local/dev/test boots are unaffected. The
    import is lazy and tolerated-missing so an image built without the
    `sentry-sdk` extra still starts (it just logs that reporting is off).
    sentry-sdk auto-enables its FastAPI/Starlette integrations when those
    packages are importable, so no explicit integration list is needed.
    """
    if not settings.sentry_dsn:
        return
    try:
        import sentry_sdk
    except ImportError:
        logger.warning("SENTRY_DSN is set but sentry-sdk is not installed; errors will not be reported")
        return
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment or "production",
        traces_sample_rate=0.05,
        # Transcripts, phone numbers and names flow through request bodies;
        # never ship those to a third party by default.
        send_default_pii=False,
    )
    logger.info("Sentry error reporting enabled")


def _api_docs_kwargs(debug: bool) -> dict:
    """OpenAPI/Swagger/ReDoc are exposed only in debug. In production they
    hand an attacker the full route map for free; the frontends and mobile
    app don't read them at runtime."""
    if debug:
        return {"docs_url": "/docs", "redoc_url": "/redoc", "openapi_url": "/openapi.json"}
    return {"docs_url": None, "redoc_url": None, "openapi_url": None}


_init_sentry()

# Create FastAPI app
app = FastAPI(
    title="Voice Summary API",
    description="API for managing audio call information with transcripts and S3 audio files",
    version="0.1.0",
    **_api_docs_kwargs(settings.debug),
)

# Rate limiting (slowapi): per-route @limiter.limit(...) decorators (see
# app/api/auth.py) need the limiter on app.state, plus a handler that turns an
# exceeded limit into a 429 instead of falling through to the generic 500 below.
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Add CORS middleware
_cors_origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
# allow_credentials with a wildcard origin is an invalid combo (browsers ignore
# it) and is flagged by scanners. This API authenticates with bearer tokens in
# the Authorization header, not cookies, so credentialed CORS isn't needed when
# origins are wildcarded — only enable it when explicit origins are configured.
_allow_credentials = "*" not in _cors_origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _usable_request_id(candidate: str | None) -> str | None:
    """Accept a caller-supplied id only if it is safe to echo back verbatim:
    short and free of control characters (a newline in a header value would
    make the response unsendable and turn a harmless header into a 500)."""
    if candidate and len(candidate) <= 128 and candidate.isprintable():
        return candidate
    return None


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    """Tag every request with an id so a user-reported failure can be matched
    to a log line. Honour an upstream X-Request-ID (Render's edge sets one)
    so the id is the same in their logs and ours; otherwise mint a uuid4."""
    request_id = _usable_request_id(request.headers.get(REQUEST_ID_HEADER)) or uuid.uuid4().hex
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers[REQUEST_ID_HEADER] = request_id
    return response


# Include API routers.
# calls_router/intel_router MUST come before dashboard_router: both mount
# under /api, and intel_router's static GET /leads/dedupe (and POST /leads)
# would otherwise be shadowed by dashboard_router's GET /leads/{lead_id} —
# FastAPI/Starlette resolves an overlapping path shape by registration
# order across the WHOLE app, not by per-route specificity or which router
# it came from. (intel_router no longer defines its own /leads/{contact_key}
# — that wildcard-vs-wildcard collision with dashboard's /leads/{lead_id} is
# now resolved by a single dispatching handler in dashboard.py's
# get_lead_detail, keyed on the caller's role, instead of two competing
# routes silently shadowing each other.)
app.include_router(auth_router)
app.include_router(calls_router)
app.include_router(intel_router)
# Before dashboard_router for the same registration-order reason as above:
# this mounts under /api/leads/import/*, and dashboard's GET /leads/{lead_id}
# is a wildcard at the same prefix. The shapes don't currently overlap (its
# routes are deeper than one segment), but relying on that would make any
# future /api/leads/{x} route silently shadow the importer.
app.include_router(lead_import_router)
# Before dashboard_router for the same registration-order reason: visits_router
# mounts /api/leads/{id}/visits, and dashboard's GET /leads/{lead_id} is a
# wildcard at the same prefix.
app.include_router(visits_router)
app.include_router(services_router)
app.include_router(dashboard_router)
app.include_router(team_router)
app.include_router(attendance_router)
app.include_router(follow_ups_router)
app.include_router(call_log_router)
app.include_router(telemetry_router)
app.include_router(admin_ai_router)  # /api/admin/ai/* — own prefix, no overlap with the routers above

# P0/P1 routers. Every one of these deliberately mounts on a HYPHENATED or
# distinct top-level prefix (/api/ingest, /api/lead-sources, /api/automation-rules,
# /api/whatsapp-templates, /api/dnd) rather than under /api/leads/*. That side-steps
# the registration-order shadowing described above entirely: none of them can
# collide with dashboard_router's wildcard GET /leads/{lead_id}, so their position
# here carries no hidden meaning and a future reorder cannot silently break them.
app.include_router(ingest_router)
app.include_router(lead_sources_router)
app.include_router(automation_rules_router)
app.include_router(whatsapp_templates_router)
app.include_router(dnd_router)
app.include_router(workflow_router)
app.include_router(ad_spend_router)
app.include_router(ad_connections_router)
app.include_router(files_router)
app.include_router(files_public_router)


@app.on_event("startup")
async def startup_event():
    """Initialize application on startup.

    The schema is NOT touched here. Alembic is the sole owner of the schema and
    runs before uvicorn in the container start command (see Dockerfile). This
    handler used to call `Base.metadata.create_all()`, and that pairing caused
    the 2026-09-07 outage documented in Dockerfile:29-42: create_all created
    tables the pending migration also wanted to create, so alembic refused to
    run, while the column that migration would have added never appeared and
    every lead query 500'd for ~50 minutes. With create_all gone, a database
    that is missing a table is a deploy that failed its migration step — loud,
    and recoverable — rather than one that half-built itself at boot.
    """
    logger.info("Starting Voice Summary API...")

    # Durable pipeline recovery: re-dispatch any call left mid-flight by a crash/restart.
    try:
        from app.api.calls import recover_stuck_jobs
        n = recover_stuck_jobs()
        if n:
            logger.info(f"Recovered {n} stuck pipeline job(s) after restart")
    except Exception as e:
        logger.warning(f"Pipeline job recovery skipped: {e}")


@app.on_event("shutdown")
async def shutdown_event():
    """Cleanup on application shutdown."""
    logger.info("Shutting down Voice Summary API...")


@app.get("/")
async def root():
    """Root endpoint with API information."""
    return {
        "message": "Voice Summary API",
        "version": "0.1.0",
        "docs": app.docs_url,
        "health": "/health",
    }


@app.get("/health")
def health_check():
    """Liveness + DB reachability. 200 only when a `SELECT 1` round-trips.

    Deliberately a plain `def`: the DB driver is synchronous, so FastAPI runs
    this in its threadpool instead of blocking the event loop while the probe
    waits on a dead connection. The session factory is looked up on the module
    at call time (not imported by name) so tests can swap it.

    Any failure — connection refused, pool exhausted, a raising factory — must
    become a 503, never a 500 traceback: the orchestrator's health probe is the
    one caller that has to get a well-formed answer while the system is broken.
    """
    try:
        with app_database.SessionLocal() as db:
            db.execute(text("SELECT 1"))
    except Exception as e:  # noqa: BLE001 — see docstring; logged, not swallowed
        logger.error(f"Health check: database unreachable: {e}")
        return JSONResponse(status_code=503, content={"status": "degraded", "db": "unreachable"})
    return {"status": "ok", "db": "ok"}


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc: RequestValidationError):
    """Same response shape as FastAPI's default handler, but scrubs the raw
    submitted value for any field whose name mentions "password". Pydantic v2
    error dicts include an "input" key by default — for a too-short or
    too-long password on register/change-password/reset-password, that
    default behavior echoed the user's plaintext password back in the 422
    response body.

    Also drops "ctx" (or stringifies it) when it's not JSON-serializable —
    a `ValueError`-raising AfterValidator (e.g. the bcrypt 72-byte length
    check on Password/BcryptSafeString) produces a `ctx: {"error":
    ValueError(...)}` entry: a real exception OBJECT, not a string.
    json.dumps can't serialize that, so any such validation failure crashed
    with an unhandled 500 from INSIDE this error handler itself — the
    request that should have gotten a clean 422 instead. "msg" already
    carries the same message as a plain string, so ctx is redundant here
    anyway.
    """
    errors = []
    for err in exc.errors():
        err = dict(err)
        if any("password" in str(part).lower() for part in err.get("loc", ())):
            err.pop("input", None)
        err.pop("ctx", None)
        errors.append(err)
    return JSONResponse(status_code=422, content={"detail": errors})


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc):
    """Global exception handler. Log the method+path and full traceback so a 500
    is diagnosable from the server log (the client still gets a generic message).

    The request id goes in the body as well as the header: this handler runs in
    Starlette's outermost ServerErrorMiddleware, i.e. outside
    request_id_middleware, so the header is set here by hand — and a user can
    quote the id from an error dialog far more easily than from a header."""
    # `request.state` is backed by the ASGI scope, which is shared with the
    # middleware — the id set there is visible here. It can only be absent if
    # the failure happened before the middleware ran.
    request_id = getattr(request.state, "request_id", None)
    logger.error(
        f"Unhandled exception on {request.method} {request.url.path} [request_id={request_id}]: {exc}",
        exc_info=True,
    )
    headers = {REQUEST_ID_HEADER: request_id} if request_id else None
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "request_id": request_id},
        headers=headers,
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=settings.debug,
    )
