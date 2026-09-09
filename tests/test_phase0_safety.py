"""Phase 0 safety nets (app/main.py + the dead-table migration).

Covers: /health is DB-backed and never 500s; API docs are off outside debug;
every response carries a request id and a 500 body quotes it; Sentry is a
no-op without a DSN; create_all is gone from startup; and the migration that
drops the model-less voicesummary tables chains onto the previous head and is
idempotent.
"""

import ast
import importlib.util
import inspect
import pathlib
import sys
import types

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect as sa_inspect, text
from sqlalchemy.orm import sessionmaker

import app.database as app_database
import app.main as app_main
from app.config import settings
from app.database import Base
from app.main import REQUEST_ID_HEADER, _api_docs_kwargs, _init_sentry, app

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
MIGRATION = REPO_ROOT / "alembic" / "versions" / "cc2v3w4x5y6z_drop_dead_voicesummary_tables.py"
DEAD_TABLES_NAMED_BY_AUDIT = {"agent_comparisons", "agent_comparison_aggregates", "call_extracted_data"}


# ---------------------------------------------------------------------------
# /health
# ---------------------------------------------------------------------------

def test_health_ok_when_db_answers(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "db": "ok"}


def test_health_503_when_session_factory_raises(client, monkeypatch):
    def _refuses():
        raise RuntimeError("connection refused")

    monkeypatch.setattr(app_database, "SessionLocal", _refuses)
    r = client.get("/health")
    assert r.status_code == 503
    assert r.json() == {"status": "degraded", "db": "unreachable"}


def test_health_503_when_engine_cannot_connect(client, monkeypatch):
    """The realistic failure: the factory works, the connection does not."""
    dead_engine = create_engine("sqlite:////nonexistent-dir/phase0/never.db")
    monkeypatch.setattr(app_database, "SessionLocal", sessionmaker(bind=dead_engine))
    r = client.get("/health")
    assert r.status_code == 503
    assert r.json()["db"] == "unreachable"


# ---------------------------------------------------------------------------
# API docs
# ---------------------------------------------------------------------------

def test_docs_kwargs_disable_everything_unless_debug():
    assert _api_docs_kwargs(False) == {"docs_url": None, "redoc_url": None, "openapi_url": None}
    assert _api_docs_kwargs(True) == {
        "docs_url": "/docs",
        "redoc_url": "/redoc",
        "openapi_url": "/openapi.json",
    }


def test_live_app_docs_follow_debug_flag(client):
    """`app` is built once at import from settings.debug, so assert the wiring
    matches whatever the flag is in this environment (False in CI)."""
    assert (app.docs_url is not None) is settings.debug
    expected = 200 if settings.debug else 404
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == expected, path
    assert client.get("/").json()["docs"] == app.docs_url


# ---------------------------------------------------------------------------
# Request id
# ---------------------------------------------------------------------------

def test_request_id_is_generated_when_absent(client):
    rid = client.get("/health").headers[REQUEST_ID_HEADER]
    assert len(rid) == 32  # uuid4().hex


def test_caller_request_id_is_echoed(client):
    r = client.get("/health", headers={REQUEST_ID_HEADER: "trace-abc-123"})
    assert r.headers[REQUEST_ID_HEADER] == "trace-abc-123"


def test_oversized_caller_request_id_is_replaced(client):
    huge = "x" * 500
    rid = client.get("/health", headers={REQUEST_ID_HEADER: huge}).headers[REQUEST_ID_HEADER]
    assert rid != huge
    assert len(rid) == 32


@pytest.fixture()
def boom_route():
    """A route that raises, added for the test and removed after so the shared
    app is left as it was found."""
    async def _boom():
        raise RuntimeError("kaboom")

    app.add_api_route("/_phase0_boom", _boom)
    yield
    app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != "/_phase0_boom"]


def test_500_response_quotes_request_id(boom_route):
    c = TestClient(app, raise_server_exceptions=False)
    r = c.get("/_phase0_boom", headers={REQUEST_ID_HEADER: "quote-me"})
    assert r.status_code == 500
    assert r.json() == {"detail": "Internal server error", "request_id": "quote-me"}
    assert r.headers[REQUEST_ID_HEADER] == "quote-me"


# ---------------------------------------------------------------------------
# Sentry
# ---------------------------------------------------------------------------

def test_sentry_is_noop_without_dsn(monkeypatch):
    import sentry_sdk

    monkeypatch.setattr(settings, "sentry_dsn", None)
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: pytest.fail("init must not be called"))
    _init_sentry()


def test_sentry_init_uses_dsn_and_safe_defaults(monkeypatch):
    import sentry_sdk

    calls = []
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: calls.append(kw))
    monkeypatch.setattr(settings, "sentry_dsn", "https://key@o0.ingest.sentry.io/1")
    monkeypatch.setattr(settings, "sentry_environment", None)
    _init_sentry()
    assert len(calls) == 1
    assert calls[0]["dsn"] == "https://key@o0.ingest.sentry.io/1"
    assert calls[0]["environment"] == "production"
    assert calls[0]["send_default_pii"] is False
    assert calls[0]["traces_sample_rate"] == 0.05


# ---------------------------------------------------------------------------
# Schema ownership
# ---------------------------------------------------------------------------

def test_startup_no_longer_calls_create_all():
    """Regression guard for the 2026-09-07 outage: Alembic is the sole schema
    owner, so the app must never build tables at boot again. Checked on the
    AST rather than the text so the comment explaining *why* may name it."""
    tree = ast.parse(inspect.getsource(app_main))
    create_all_calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "create_all"
    ]
    assert create_all_calls == []


class _FakeOp:
    """Just enough of `alembic.op` for the migration's upgrade() to run against
    a real connection, recording drop order.

    The installed alembic package cannot be imported from the test process:
    the repo's own `alembic/` directory is a regular package (it has an
    __init__.py) and shadows it whenever the repo root is first on sys.path,
    which `python -m pytest` guarantees. The alembic CLI is unaffected (its
    own bin dir comes first), so this only bites tests.
    """

    def __init__(self, conn):
        self.conn = conn
        self.dropped = []

    def get_bind(self):
        return self.conn

    def drop_table(self, name):
        self.conn.execute(text(f'DROP TABLE "{name}"'))
        self.dropped.append(name)


def _load_migration(monkeypatch, op=None):
    fake_alembic = types.ModuleType("alembic")
    fake_alembic.op = op if op is not None else object()
    monkeypatch.setitem(sys.modules, "alembic", fake_alembic)
    spec = importlib.util.spec_from_file_location(MIGRATION.stem, MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_drop_dead_tables_migration_chains_onto_previous_head(monkeypatch):
    mod = _load_migration(monkeypatch)
    assert mod.revision == "cc2v3w4x5y6z"
    assert mod.down_revision == "bb1u2v3w4x5y"
    assert DEAD_TABLES_NAMED_BY_AUDIT <= set(mod.DEAD_TABLES)


def test_dead_tables_have_no_model(monkeypatch):
    assert not (set(_load_migration(monkeypatch).DEAD_TABLES) & set(Base.metadata.tables))


def test_drop_dead_tables_migration_drops_children_first_and_is_idempotent(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE agent_comparisons (id TEXT PRIMARY KEY)"))
        conn.execute(text(
            "CREATE TABLE agent_comparison_runs (id TEXT PRIMARY KEY, "
            "comparison_id TEXT REFERENCES agent_comparisons(id))"
        ))
        conn.execute(text("CREATE TABLE call_extracted_data (id TEXT PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE leads (id TEXT PRIMARY KEY)"))  # a live table: must survive

        op = _FakeOp(conn)
        mod = _load_migration(monkeypatch, op)
        mod.upgrade()
        # agent_comparison_aggregates was absent, so it must simply be skipped;
        # the FK child must go before its parent.
        assert op.dropped == ["agent_comparison_runs", "agent_comparisons", "call_extracted_data"]
        assert set(sa_inspect(conn).get_table_names()) == {"leads"}

        mod.upgrade()  # second run: nothing left to drop, must not raise
        assert op.dropped[3:] == []


def test_a_dead_table_with_rows_is_kept_and_so_is_its_parent(monkeypatch):
    """The cleanup must never be the reason production data disappears.

    `call_extracted_data` held real extracted-call rows before the Bolna
    integration was removed, and the downgrade cannot bring anything back. A
    table that still has rows therefore stays — and so does any table it points
    at, because dropping a parent out from under a kept child would fail on the
    foreign key and take the deploy down with it.
    """
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE agent_comparisons (id TEXT PRIMARY KEY)"))
        conn.execute(text(
            "CREATE TABLE agent_comparison_runs (id TEXT PRIMARY KEY, "
            "comparison_id TEXT REFERENCES agent_comparisons(id))"
        ))
        conn.execute(text("CREATE TABLE agent_comparison_aggregates (id TEXT PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE call_extracted_data (id TEXT PRIMARY KEY)"))
        # One row in the child, one in an unrelated dead table. Everything else empty.
        conn.execute(text("INSERT INTO agent_comparisons (id) VALUES ('parent-1')"))
        conn.execute(text(
            "INSERT INTO agent_comparison_runs (id, comparison_id) VALUES ('run-1', 'parent-1')"
        ))
        conn.execute(text("INSERT INTO call_extracted_data (id) VALUES ('extracted-1')"))

        op = _FakeOp(conn)
        mod = _load_migration(monkeypatch, op)
        mod.upgrade()

        # Only the provably empty table went.
        assert op.dropped == ["agent_comparison_aggregates"]
        survivors = set(sa_inspect(conn).get_table_names())
        assert {"agent_comparisons", "agent_comparison_runs", "call_extracted_data"} <= survivors
        # The data itself is untouched.
        assert conn.execute(text("SELECT COUNT(*) FROM call_extracted_data")).scalar_one() == 1
        assert conn.execute(text("SELECT COUNT(*) FROM agent_comparison_runs")).scalar_one() == 1

        mod.upgrade()  # re-running changes nothing while the rows are still there
        assert op.dropped == ["agent_comparison_aggregates"]


def test_an_empty_parent_is_dropped_once_its_child_is_empty_too(monkeypatch):
    """The complement: with no rows anywhere, the whole dead set goes, children
    first. This is what a production database that never used the feature sees."""
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE agent_comparisons (id TEXT PRIMARY KEY)"))
        conn.execute(text(
            "CREATE TABLE agent_comparison_runs (id TEXT PRIMARY KEY, "
            "comparison_id TEXT REFERENCES agent_comparisons(id))"
        ))
        op = _FakeOp(conn)
        mod = _load_migration(monkeypatch, op)
        mod.upgrade()
        assert op.dropped == ["agent_comparison_runs", "agent_comparisons"]
        assert sa_inspect(conn).get_table_names() == []
