"""Phase 3 — the tenant ORM hook (app/database.py + app/db/tenancy.py).

What has to be true for the ~150 manual `org_id` filters to become deletable:

  1. With tenant A set, an ORM select on ANY org-scoped model returns no org-B
     rows, with no manual filter in the query — parametrised over the
     discovered model list, so a new org-bearing model is tested the day it
     is declared.
  2. Switching tenant in the same session switches the rows (the criteria is
     a closure over org_id; a cached statement must not serve tenant A's
     value to tenant B).
  3. `INCLUDE_ALL_TENANTS` opts one statement out; `no_tenant()` unsets.
  4. No tenant + non-strict = unfiltered (today's worker behaviour);
     TENANCY_STRICT=1 raises for org-scoped selects only.
  5. The auth dependency sets the tenant for the request and resets it after,
     and the value reaches sync endpoints and thread offloads.
  6. New org-scoped rows built without an org_id get the tenant's on flush.
"""

import asyncio
import datetime as dt
import uuid

import pytest
import sqlalchemy as sa
from fastapi import Depends
from sqlalchemy import inspect as sa_inspect

from app.api.auth import get_current_user_optional
from app.database import Base
from app.db.tenancy import (
    IDENTITY_BOOTSTRAP_MODELS,
    INCLUDE_ALL_TENANTS,
    TenantNotSetError,
    current_org_id,
    no_tenant,
    org_scoped_classes,
    tenant,
    tenant_enforced_classes,
)
from app.main import app
from app.models import Lead, Organization, ProcessingJob, User

ENFORCED = tenant_enforced_classes()
ALL_TENANTS = {INCLUDE_ALL_TENANTS: True}


# --------------------------------------------------------------------------
# fixtures / helpers
# --------------------------------------------------------------------------

def _org(db, name):
    org = Organization(id=str(uuid.uuid4()), name=name, slug=f"{name.lower()}-{uuid.uuid4().hex[:8]}")
    db.add(org)
    db.flush()
    return org


def _value_for(col):
    """A valid, unique value for a NOT NULL column with no default."""
    t = col.type
    if isinstance(t, (sa.String, sa.Text)):
        return f"{col.name}-{uuid.uuid4().hex}"
    if isinstance(t, sa.Boolean):
        return False
    if isinstance(t, sa.Integer):
        return 1
    if isinstance(t, sa.Float):
        return 1.0
    if isinstance(t, sa.DateTime):
        return dt.datetime.now(dt.timezone.utc)
    if isinstance(t, sa.Date):
        return dt.date.today()
    if isinstance(t, sa.JSON):
        return {}
    raise AssertionError(f"no filler for {col} of type {t!r}")


def _row(model, org_id):
    """Build a minimal valid row of `model` in `org_id`, filling every NOT NULL
    column that has no default. SQLite doesn't enforce FKs, so FK columns to
    users/leads can hold any unique string."""
    mapper = sa_inspect(model)
    kwargs = {}
    for col in mapper.columns:
        key = mapper.get_property_by_column(col).key
        if key == "org_id":
            kwargs[key] = org_id
        elif col.primary_key or (
            not col.nullable and col.default is None and col.server_default is None
        ):
            kwargs[key] = _value_for(col)
    return model(**kwargs)


def _pk(obj):
    return sa_inspect(obj).identity[0]


@pytest.fixture
def two_orgs(db_session):
    a, b = _org(db_session, "OrgA"), _org(db_session, "OrgB")
    db_session.commit()
    return a.id, b.id


@pytest.fixture
def probe_routes():
    """Temporary routes that report the tenant the request context carries,
    from an async handler, a sync (threadpool) handler, and a thread offload."""

    async def _async_probe(user=Depends(get_current_user_optional)):
        return {
            "org": current_org_id.get(),
            "thread": await asyncio.to_thread(current_org_id.get),
            "user_org": getattr(user, "org_id", None),
        }

    def _sync_probe(user=Depends(get_current_user_optional)):
        return {"org": current_org_id.get()}

    app.add_api_route("/_phase3/tenant", _async_probe, methods=["GET"])
    app.add_api_route("/_phase3/tenant-sync", _sync_probe, methods=["GET"])
    yield
    app.router.routes[:] = [
        r for r in app.router.routes if not getattr(r, "path", "").startswith("/_phase3/")
    ]


def _register(client, org, email):
    res = client.post(
        "/api/auth/register",
        json={"org_name": org, "name": "F", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    return body["user"]["org_id"], {"Authorization": f"Bearer {body['access_token']}"}


# --------------------------------------------------------------------------
# discovery
# --------------------------------------------------------------------------

def test_hook_discovers_every_model_with_an_org_id_column():
    expected = set()
    for mapper in Base.registry.mappers:
        if "org_id" in {c.name for c in mapper.local_table.columns}:
            expected.add(mapper.class_)
    assert set(org_scoped_classes()) == expected
    assert len(expected) >= 15


def test_nothing_is_exempt_from_the_hook():
    """Phase 4 brought the identity directory under the hook; the bootstrap
    queries opt out per statement instead (test_w2_auth_roles.py). Widening
    the exemption again must be a visible decision, not a side effect."""
    assert IDENTITY_BOOTSTRAP_MODELS == frozenset()
    assert set(org_scoped_classes()) == set(ENFORCED)
    assert User in ENFORCED


# --------------------------------------------------------------------------
# 1 + 2 + 3: per-model isolation, tenant switching, opt-out
# --------------------------------------------------------------------------

@pytest.mark.parametrize("model", ENFORCED, ids=lambda m: m.__name__)
def test_tenant_a_cannot_see_tenant_b_rows_without_a_manual_filter(db_session, two_orgs, model):
    org_a, org_b = two_orgs
    row_a, row_b = _row(model, org_a), _row(model, org_b)
    db_session.add_all([row_a, row_b])
    db_session.commit()
    pk_a, pk_b = _pk(row_a), _pk(row_b)
    db_session.expunge_all()  # a get() must hit SQL, not the identity map

    with tenant(org_a):
        rows = db_session.query(model).all()
        assert {r.org_id for r in rows} == {org_a}
        assert db_session.get(model, pk_b) is None
        assert db_session.get(model, pk_a) is not None
        assert db_session.query(sa.func.count()).select_from(model).scalar() == 1

    db_session.expunge_all()
    with tenant(org_b):
        # Same statement shapes, other tenant: the cached plan must carry B.
        rows = db_session.query(model).all()
        assert {r.org_id for r in rows} == {org_b}
        assert db_session.get(model, pk_a) is None
        assert db_session.query(sa.func.count()).select_from(model).scalar() == 1

    db_session.expunge_all()
    with tenant(org_a):
        assert {r.org_id for r in db_session.query(model).all()} == {org_a}
        both = db_session.query(model).execution_options(**ALL_TENANTS).all()
        assert {r.org_id for r in both} == {org_a, org_b}


def test_tenant_filter_applies_through_joins_and_aliases(db_session, two_orgs):
    """A Lead reached via a join or an aliased() reference is filtered too
    (include_aliases=True), so a subquery can't become the side door."""
    from sqlalchemy.orm import aliased

    org_a, org_b = two_orgs
    db_session.add_all([_row(Lead, org_a), _row(Lead, org_b)])
    db_session.commit()
    db_session.expunge_all()

    with tenant(org_a):
        alias = aliased(Lead)
        assert db_session.query(alias).count() == 1
        sub = db_session.query(Lead.id).subquery()
        ids = [r[0] for r in db_session.query(sub.c.id).all()]
        assert len(ids) == 1


def test_user_is_filtered_by_the_hook_and_opts_out_per_statement(db_session, two_orgs):
    """Login identifiers are global, so the email/phone clash checks in
    team.py/auth.py must still see other orgs' rows — via INCLUDE_ALL_TENANTS
    on those statements, not a blanket exemption."""
    org_a, org_b = two_orgs
    db_session.add_all([_row(User, org_a), _row(User, org_b)])
    db_session.commit()
    with tenant(org_a):
        assert {u.org_id for u in db_session.query(User).all()} == {org_a}
        both = db_session.query(User).execution_options(**ALL_TENANTS).all()
        assert {u.org_id for u in both} == {org_a, org_b}


# --------------------------------------------------------------------------
# 4: no tenant — permissive by default, strict on demand
# --------------------------------------------------------------------------

def test_no_tenant_is_unfiltered_when_not_strict(db_session, two_orgs, monkeypatch):
    monkeypatch.delenv("TENANCY_STRICT", raising=False)
    org_a, org_b = two_orgs
    db_session.add_all([_row(Lead, org_a), _row(Lead, org_b)])
    db_session.commit()

    assert current_org_id.get() is None
    assert {l.org_id for l in db_session.query(Lead).all()} == {org_a, org_b}

    with tenant(org_a):
        assert db_session.query(Lead).count() == 1
        with no_tenant():
            assert db_session.query(Lead).count() == 2
        assert current_org_id.get() == org_a  # restored after the block
    assert current_org_id.get() is None


def test_strict_mode_raises_for_org_scoped_selects_with_no_tenant(db_session, two_orgs, monkeypatch):
    monkeypatch.setenv("TENANCY_STRICT", "1")
    org_a, org_b = two_orgs
    db_session.add_all([_row(Lead, org_a), _row(Lead, org_b)])
    db_session.commit()

    with pytest.raises(TenantNotSetError):
        db_session.query(Lead).all()
    with tenant(org_a), pytest.raises(TenantNotSetError):
        with no_tenant():
            db_session.query(Lead).all()

    # Still allowed with no tenant: non-scoped models and an explicit opt-out
    # (which is what the auth bootstrap queries on User use).
    assert db_session.query(Organization).count() == 2
    with pytest.raises(TenantNotSetError):
        db_session.query(User).all()
    db_session.query(User).execution_options(**ALL_TENANTS).all()  # opt-out: no raise
    assert db_session.query(Lead).execution_options(**ALL_TENANTS).count() == 2
    with tenant(org_a):
        assert db_session.query(Lead).count() == 1


# --------------------------------------------------------------------------
# 5: the auth dependency sets and resets the tenant per request
# --------------------------------------------------------------------------

def test_request_tenant_comes_from_the_user_row_and_resets_between_requests(client, probe_routes):
    org_a, headers_a = _register(client, "OrgA", "a@example.com")
    org_b, headers_b = _register(client, "OrgB", "b@example.com")
    assert org_a != org_b

    assert client.get("/_phase3/tenant", headers=headers_a).json() == {
        "org": org_a, "thread": org_a, "user_org": org_a,
    }
    # An unauthenticated request right after must not inherit A.
    assert client.get("/_phase3/tenant").json()["org"] is None
    assert client.get("/_phase3/tenant", headers=headers_b).json()["org"] == org_b
    assert client.get("/_phase3/tenant", headers=headers_a).json()["org"] == org_a
    # A sync handler runs in the threadpool with a copy of the request context.
    assert client.get("/_phase3/tenant-sync", headers=headers_b).json()["org"] == org_b
    assert current_org_id.get() is None


def test_real_endpoint_sees_only_its_own_org(client, db_session):
    org_a, headers_a = _register(client, "OrgA", "a@example.com")
    org_b, headers_b = _register(client, "OrgB", "b@example.com")
    for headers, phone in ((headers_a, "9000000001"), (headers_b, "9000000002")):
        assert client.post("/api/leads", headers=headers, json={"name": "L", "phone": phone}).status_code == 201

    board_a = client.get("/api/leads/board", headers=headers_a).json()["leads"]
    assert [l["phone"] for l in board_a] == ["9000000001"]
    assert db_session.query(Lead).count() == 2  # the test thread has no tenant


# --------------------------------------------------------------------------
# 6: flush stamping
# --------------------------------------------------------------------------

def test_new_rows_without_an_org_id_get_the_tenant_on_flush(db_session, two_orgs):
    org_a, org_b = two_orgs
    with tenant(org_a):
        # Exactly what _set_job in calls.py does: no org_id at construction.
        job = ProcessingJob(id=str(uuid.uuid4()), call_id="call_x_" + uuid.uuid4().hex[:8])
        explicit = ProcessingJob(id=str(uuid.uuid4()), call_id="call_y_" + uuid.uuid4().hex[:8], org_id=org_b)
        db_session.add_all([job, explicit])
        db_session.commit()
        assert job.org_id == org_a
        assert explicit.org_id == org_b  # only NULL is filled, never overwritten
        # ...and, being stamped, the row is visible to its own tenant.
        assert db_session.query(ProcessingJob).filter(ProcessingJob.id == job.id).first() is not None

    unscoped = ProcessingJob(id=str(uuid.uuid4()), call_id="call_z_" + uuid.uuid4().hex[:8])
    db_session.add(unscoped)
    db_session.commit()
    assert unscoped.org_id is None
