"""Shared pytest fixtures — an isolated in-memory SQLite DB per test, so tests
never touch the real dev/prod Postgres database and leave nothing behind."""

import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.database as app_database
from app.database import Base, get_db
from app.main import app
from app.ratelimit import limiter


# ---------------------------------------------------------------------------
# Serialising the one shared SQLite connection
# ---------------------------------------------------------------------------
#
# The suite runs the whole app in-process, and several code paths do real work
# on threads: the upload pipeline (BackgroundTasks), the eager task dispatcher
# (memory rebuild, pre-call brief, translation) and the AI gateway's ledger
# writes. Every one of them must see the SAME in-memory database as the test
# that started it, which is why the engine below uses StaticPool — one SQLite
# connection, handed to every thread.
#
# pysqlite does not serialise concurrent use of a single connection. Two
# threads inside sqlite3_step at once segfault the interpreter rather than
# raising, which is what happened once the pipeline, the memory task and the
# ledger all wrote during one upload test.
#
# Production never has this shape: each thread takes its own connection from
# the Postgres pool. So the fix belongs here, in the harness. Every call that
# enters SQLite's C API takes one re-entrant lock, which is the granularity
# that matters — statements from different threads may still interleave, on
# their own cursors, exactly as they would against Postgres.

_SQLITE_LOCK = threading.RLock()


class _SerializedCursor:
    def __init__(self, cursor):
        self._cursor = cursor

    def __getattr__(self, name):
        attr = getattr(self._cursor, name)
        if not callable(attr):
            return attr

        def _locked(*args, **kwargs):
            with _SQLITE_LOCK:
                return attr(*args, **kwargs)

        return _locked

    def __iter__(self):
        with _SQLITE_LOCK:
            return iter(list(self._cursor))


class _SerializedConnection:
    def __init__(self, connection):
        self._connection = connection

    def cursor(self, *args, **kwargs):
        with _SQLITE_LOCK:
            return _SerializedCursor(self._connection.cursor(*args, **kwargs))

    def __getattr__(self, name):
        attr = getattr(self._connection, name)
        if not callable(attr):
            return attr

        def _locked(*args, **kwargs):
            with _SQLITE_LOCK:
                return attr(*args, **kwargs)

        return _locked


def _serialized_sqlite_connection():
    return _SerializedConnection(
        sqlite3.connect(":memory:", check_same_thread=False)
    )


@pytest.fixture(autouse=True)
def _pin_reasoning_provider(monkeypatch):
    """Pin the analysis provider for the suite.

    Nearly every analyzer/memory/brief test stubs `sarvam_extract` to drive the
    logic under test (retry, chunking, assembly, truncation). Those tests are
    about that logic, not about which provider is configured — but they only
    exercise it if the Sarvam path is the one taken. When the production default
    flipped to `gemini` on 2026-09-08, 17 of them broke, and worse, they started
    reaching for the REAL Gemini API instead of the stub.

    Pinning it here makes the dependency explicit instead of accidental. Tests
    that mean to exercise Gemini override this with their own monkeypatch.
    """
    import app.config as app_config

    monkeypatch.setattr(app_config.settings, "reasoning_provider", "sarvam")


@pytest.fixture(autouse=True)
def _pin_scoring_mode_llm(monkeypatch):
    """Phase 5 made `facts` the production default for SCORING_MODE (Stage A
    extraction + app.ai.rubric). The analyzer tests written before that stub
    `sarvam_extract` with a direct-scoring payload keyed on
    `tool_name == "record_analysis"` and assert behaviours that only exist on
    that path (verdict passthrough, missing-verdict fallback, evidence turns
    copied from the payload). They are llm-mode tests by construction, so the
    suite pins llm here; tests for the facts path set SCORING_MODE=facts
    themselves (tests/test_w2_ai_*.py)."""
    monkeypatch.setenv("SCORING_MODE", "llm")


@pytest.fixture(autouse=True)
def _block_live_gemini_calls(monkeypatch):
    """No test may reach the real Gemini API — the counterpart to the Sarvam
    block below. Added when `gemini` became the default provider: without it a
    test whose stub no longer matched the active provider would silently make a
    real, billed HTTP call instead of failing."""
    import app.utils.gemini as gemini

    def _blocked(*a, **kw):
        raise RuntimeError(
            "live Gemini API call blocked in tests — stub gemini_extract, or let "
            "the _pin_reasoning_provider fixture route through Sarvam"
        )

    monkeypatch.setattr(gemini.httpx, "post", _blocked)


@pytest.fixture(autouse=True)
def _block_live_sarvam_calls(monkeypatch):
    """No test may reach the real Sarvam API. Found 2026-09-07: the upload
    pipeline tests only stub `lead_analyzer.sarvam_extract`, but the memory
    bubble rebuild they trigger runs on its own daemon thread through
    `memory_bubble.sarvam_extract` -> a real HTTP call (visible as a burst of
    402 "No credits available" tracebacks mid-suite once the keys ran dry —
    and as real spend when they hadn't). Fail fast at client construction
    instead; tests that exercise rotation replace `_client_for` themselves,
    and a test-level monkeypatch overrides this fixture-level one."""
    import app.utils.sarvam as sarvam

    def _blocked(key):
        raise RuntimeError("live Sarvam API call blocked in tests — stub sarvam_extract/_client_for")

    monkeypatch.setattr(sarvam, "_client_for", _blocked)


@pytest.fixture(autouse=True)
def _isolate_ai_gateway(monkeypatch):
    """Phase 2 moved every LLM call behind app.ai.gateway, which (a) writes one
    `llm_generations` row per attempt on its own SessionLocal and (b) keeps a
    per-provider circuit breaker. Both leak across tests: the ledger would
    reach the REAL configured database from tests that never open the
    in-memory one, and five stubbed failures in one test would open the
    breaker for the next. Ledger off by default (the ledger tests re-enable it
    against `db_session`), breaker/semaphore state reset per test."""
    from app.ai import gateway, tracing

    monkeypatch.setenv("AI_LEDGER_ENABLED", "0")
    gateway.reset_resilience_state()
    tracing.reset_for_tests()
    yield
    gateway.reset_resilience_state()


@pytest.fixture(autouse=True)
def _hermetic_memory_ledger(request, monkeypatch):
    """Phase 5: `build_memory_bubble` reads the lead's fact ledger through its
    own short-lived `SessionLocal()` when the caller passes no session — the
    right thing in production, and a read of the REAL configured database
    from any test that does not use `db_session` (which is what swaps
    SessionLocal for the in-memory engine). Tests without `db_session` get
    the legacy analyses path; tests with it exercise the ledger for real."""
    if "db_session" in request.fixturenames:
        return
    from app.utils import memory_bubble

    monkeypatch.setattr(memory_bubble.MemoryBubbleBuilder, "_ledger_rows",
                        staticmethod(lambda calls, *, db=None, lead_id=None: []))


@pytest.fixture(autouse=True)
def _disable_rate_limiter():
    """The rate limiter keeps its counters in a process-wide in-memory store
    that the single imported `app` shares across every test. Without this,
    auth tests that each make a few login/register calls accumulate hits under
    the same test-client IP and start getting 429s once the suite runs
    together — so they pass in isolation but fail in a full run. Disable the
    limiter for tests (no test asserts rate-limiting) to keep them isolated.
    """
    previously = limiter.enabled
    limiter.enabled = False
    yield
    limiter.enabled = previously


@pytest.fixture()
def db_session(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        creator=_serialized_sqlite_connection,
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    # Request-scoped DB access goes through get_db() (overridden below in `client`),
    # but some code — the calls/upload background pipeline
    # (_process_uploaded_recording) and startup crash-recovery (recover_stuck_jobs)
    # — opens its OWN session via `from app.database import SessionLocal` instead,
    # bypassing that override entirely. Left unpatched, exercising that code in a
    # test would silently reach past this isolated in-memory DB into the real
    # configured Postgres. Patch the module-level factory too, bound to the SAME
    # engine as `session` below, so such code lands in this same in-memory DB.
    monkeypatch.setattr(app_database, "SessionLocal", TestingSessionLocal)

    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


@pytest.fixture()
def client(db_session):
    """Deliberately NOT `with TestClient(app) as c: ...` — that form runs the
    app's lifespan, and app.main's startup handler calls recover_stuck_jobs(),
    which opens its own SessionLocal() straight to the REAL configured
    database, bypassing the get_db override below entirely. Instantiating
    without the context manager skips lifespan (confirmed: requests still
    work, startup/shutdown just never fire), keeping tests fully isolated to
    the in-memory SQLite session."""

    def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    yield TestClient(app)
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Phase 1 workers (app/workers): tests run in Celery EAGER mode, hermetically.
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session", autouse=True)
def _force_eager_workers():
    """The suite never talks to a broker. app.workers.celery_app already picks
    eager mode when REDIS_URL/CELERY_BROKER_URL are unset; force it here so a
    developer with REDIS_URL exported in their shell does not have the whole
    suite quietly enqueue onto their local Redis."""
    from app.workers.celery_app import celery_app

    previous = (celery_app.conf.task_always_eager, celery_app.conf.task_eager_propagates)
    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = False
    yield
    celery_app.conf.task_always_eager, celery_app.conf.task_eager_propagates = previous


@pytest.fixture(autouse=True)
def _hermetic_background_work(request, monkeypatch):
    """No background task may outlive the test that started it.

    In eager mode, work enqueued outside a request (the memory rebuild a
    pipeline run enqueues, a pre-call brief, startup recovery) runs on a
    detached thread (app.workers.dispatch). A thread still running after
    `db_session` tears down would call `SessionLocal()` with the monkeypatch
    already undone — i.e. write a processing_jobs row into the REAL
    configured database. So this fixture:
      - orders itself AFTER `db_session` when the test uses one, so its
        teardown (the drain) runs BEFORE the DB is dropped;
      - zeroes the gateway retry back-off, so a background LLM stub
        that fails (every live provider call is blocked above) finishes in
        milliseconds instead of sleeping 2s+4s per attempt;
      - installs a fresh in-process lock store per test.
    """
    from app.ai import gateway
    from app.workers import dispatch, locks

    if "db_session" in request.fixturenames:
        request.getfixturevalue("db_session")
    locks.use(locks.LocalLock())
    # Phase 2 moved the memory/brief retry back-off into the gateway; zero it
    # there so a failing background LLM stub finishes in milliseconds.
    monkeypatch.setattr(gateway, "RETRY_BASE_SECONDS", 0.0)
    monkeypatch.setattr(gateway, "RETRY_JITTER_SECONDS", 0.0)
    yield
    drained = dispatch.drain_eager(timeout=15.0)
    locks.use(None)
    assert drained, "detached eager task still running at teardown — it would escape the test DB"
