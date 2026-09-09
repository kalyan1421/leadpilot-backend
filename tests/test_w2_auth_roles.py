"""Phase 4 auth — roles, permissions, the identity directory under the tenant
hook, and the sync-handler conversion. What has to hold:

  1. Role is an enum at the edge: an unknown role is a 422, never a 500.
  2. /me reports the caller's permissions; the matrix in docs/AUTH.md is the
     one in code (ROLE_PERMISSIONS).
  3. ad_manager can READ what the matrix says (team, attendance, telemetry,
     services) and is 403 on every write and on org settings.
  4. With User under the tenant hook, the email/phone clash checks in team.py
     still see other orgs' rows (409, not a duplicate-key 500).
  5. The converted routers are sync (threadpool) and still tenant-scoped.
"""

import asyncio
import inspect

import pytest

from app.api import attendance, auth, call_log, client_records, follow_ups, lead_import, team, telemetry
from app.api.auth import ALL_PERMISSIONS, ROLE_PERMISSIONS, permissions_for, require_permission, require_role
from app.schemas_auth import Role


def _register(client, email, org):
    res = client.post(
        "/api/auth/register",
        json={"org_name": org, "name": "Founder", "email": email, "password": "FounderPass123!"},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    return body["user"]["org_id"], {"Authorization": f"Bearer {body['access_token']}"}


def _invite(client, headers, email, role, phone=None):
    payload = {"email": email, "name": role.title(), "role": role}
    if phone:
        payload["phone"] = phone
    return client.post("/api/team/invite", headers=headers, json=payload)


def _login_as(client, headers, email, role):
    invite = _invite(client, headers, email, role)
    assert invite.status_code == 201, invite.text
    res = client.post("/api/auth/login", json={"email": email, "password": invite.json()["temp_password"]})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


@pytest.fixture
def org(client):
    """One org with a founder, an ad_manager and a telecaller signed in."""
    org_id, founder = _register(client, "founder@a.com", "OrgA")
    return {
        "id": org_id,
        "founder": founder,
        "ad_manager": _login_as(client, founder, "ads@a.com", "ad_manager"),
        "telecaller": _login_as(client, founder, "tc@a.com", "telecaller"),
    }


# --------------------------------------------------------------------------
# 1. Role enum at the edge
# --------------------------------------------------------------------------

def test_unknown_role_is_a_422_on_invite_and_update(client, org):
    res = _invite(client, org["founder"], "x@a.com", "superuser")
    assert res.status_code == 422
    assert "role" in str(res.json()["detail"])

    tc = _invite(client, org["founder"], "y@a.com", "telecaller").json()["member"]
    res = client.patch(f"/api/team/{tc['id']}", headers=org["founder"], json={"role": "wizard"})
    assert res.status_code == 422
    # ...and a real one still applies and comes back as its plain string.
    res = client.patch(f"/api/team/{tc['id']}", headers=org["founder"], json={"role": "ad_manager"})
    assert res.status_code == 200 and res.json()["role"] == "ad_manager"


def test_role_enum_and_valid_roles_agree():
    assert {r.value for r in Role} == {"founder", "admin", "ad_manager", "telecaller"}
    assert team.VALID_ROLES == frozenset(r.value for r in Role)


def test_gate_factories_reject_typos_at_declaration_time():
    with pytest.raises(ValueError):
        require_role("fonder")
    with pytest.raises(ValueError):
        require_permission("dashboard:raed")
    require_role(Role.founder, "admin")  # enum or string, both fine


# --------------------------------------------------------------------------
# 2. /me permissions and the matrix
# --------------------------------------------------------------------------

def test_me_reports_permissions_per_role(client, org):
    founder = client.get("/api/auth/me", headers=org["founder"]).json()
    ads = client.get("/api/auth/me", headers=org["ad_manager"]).json()
    tc = client.get("/api/auth/me", headers=org["telecaller"]).json()
    assert set(founder["permissions"]) == ALL_PERMISSIONS
    assert set(ads["permissions"]) == ROLE_PERMISSIONS[Role.ad_manager]
    assert tc["permissions"] == []


def test_permission_matrix_shape():
    """Pins the documented matrix (docs/AUTH.md). Change both together."""
    assert set(ROLE_PERMISSIONS) == set(Role)
    assert ROLE_PERMISSIONS[Role.founder] == ROLE_PERMISSIONS[Role.admin] == ALL_PERMISSIONS
    assert ROLE_PERMISSIONS[Role.ad_manager] == {
        "dashboard:read", "team:read", "attendance:read", "clients:read", "telemetry:read",
    }
    assert not any(p.endswith(":write") for p in ROLE_PERMISSIONS[Role.ad_manager])
    assert ROLE_PERMISSIONS[Role.telecaller] == frozenset()
    assert permissions_for("not-a-role") == []  # unknown stored role fails closed


# --------------------------------------------------------------------------
# 3. ad_manager reads, never writes
# --------------------------------------------------------------------------

def test_ad_manager_can_read_the_matrix_and_is_403_elsewhere(client, org):
    ads = org["ad_manager"]
    ok = [
        ("get", "/api/team"),
        ("get", "/api/attendance"),
        ("get", "/api/telemetry/capture-stats"),
        ("get", "/api/telemetry/capture-diagnostics"),
        ("get", "/api/services"),  # any authenticated role
    ]
    for method, path in ok:
        res = getattr(client, method)(path, headers=ads)
        assert res.status_code == 200, (path, res.status_code, res.text)

    forbidden = [
        ("post", "/api/team/invite", {"email": "z@a.com", "name": "Z", "role": "telecaller"}),
        ("patch", "/api/auth/org", {"name": "Renamed"}),
        ("post", "/api/services", {"name": "Facial", "default_price": 100}),
        ("post", "/api/services/import-from-profile", None),
        ("get", "/api/leads/import/telecallers", None),
        ("post", "/api/leads/import/validate", {"rows": []}),
    ]
    for method, path, body in forbidden:
        kwargs = {"json": body} if body is not None else {}
        res = getattr(client, method)(path, headers=ads, **kwargs)
        assert res.status_code == 403, (path, res.status_code, res.text)
        assert res.json()["detail"] == "Insufficient permissions"


def test_telecaller_is_403_on_the_read_gates_too(client, org):
    for path in ("/api/team", "/api/attendance", "/api/telemetry/capture-stats"):
        assert client.get(path, headers=org["telecaller"]).status_code == 403


def test_founder_only_nuances_survive_the_enum(client, org):
    """require_role is still what guards WHO may grant founder."""
    admin = _login_as(client, org["founder"], "admin@a.com", "admin")
    res = _invite(client, admin, "f2@a.com", "founder")
    assert res.status_code == 403 and "founder" in res.json()["detail"].lower()
    assert _invite(client, org["founder"], "f2@a.com", "founder").status_code == 201


# --------------------------------------------------------------------------
# 4. clash checks are cross-org with User under the hook
# --------------------------------------------------------------------------

def test_invite_clash_checks_see_other_orgs(client):
    _, a = _register(client, "founder@a.com", "OrgA")
    _, b = _register(client, "founder@b.com", "OrgB")
    assert _invite(client, a, "shared@example.com", "telecaller", phone="9000000001").status_code == 201

    by_email = _invite(client, b, "shared@example.com", "telecaller")
    assert by_email.status_code == 409
    assert by_email.json()["detail"] == "This email is already registered to another account"

    by_phone = _invite(client, b, "other@example.com", "telecaller", phone="9000000001")
    assert by_phone.status_code == 409
    assert by_phone.json()["detail"] == "This phone number is already registered to another account"

    # Same org: the friendlier message that names the teammate.
    same = _invite(client, a, "shared@example.com", "telecaller")
    assert same.status_code == 409 and "already on your team" in same.json()["detail"]


def test_update_clash_checks_see_other_orgs(client):
    _, a = _register(client, "founder@a.com", "OrgA")
    _, b = _register(client, "founder@b.com", "OrgB")
    assert _invite(client, a, "taken@example.com", "telecaller", phone="9000000002").status_code == 201
    member_b = _invite(client, b, "mine@example.com", "telecaller").json()["member"]

    res = client.patch(f"/api/team/{member_b['id']}", headers=b, json={"email": "taken@example.com"})
    assert res.status_code == 409 and "another account" in res.json()["detail"]
    res = client.patch(f"/api/team/{member_b['id']}", headers=b, json={"phone": "9000000002"})
    assert res.status_code == 409 and "another account" in res.json()["detail"]


def test_team_listing_and_member_lookup_are_tenant_scoped(client):
    """The hook, not the manual filter, is what keeps B's founder out of A's
    team — a member id from A is a 404 for B, and B's list has only B."""
    _, a = _register(client, "founder@a.com", "OrgA")
    _, b = _register(client, "founder@b.com", "OrgB")
    member_a = _invite(client, a, "tc@a.com", "telecaller").json()["member"]
    assert [m["email"] for m in client.get("/api/team", headers=b).json()] == ["founder@b.com"]
    assert client.patch(f"/api/team/{member_a['id']}", headers=b, json={"name": "Hijack"}).status_code == 404
    assert client.post(f"/api/team/{member_a['id']}/reset-password", headers=b).status_code == 404


def test_login_and_bearer_lookup_work_before_a_tenant_exists_in_strict_mode(client, monkeypatch):
    """The bootstrap queries opt out explicitly, so TENANCY_STRICT=1 (the
    end state for workers) doesn't break login, refresh or /me."""
    monkeypatch.setenv("TENANCY_STRICT", "1")
    _, headers = _register(client, "founder@a.com", "OrgA")
    body = client.post("/api/auth/login", json={"email": "founder@a.com", "password": "FounderPass123!"}).json()
    assert client.get("/api/auth/me", headers=headers).status_code == 200
    assert client.post("/api/auth/refresh", json={"refresh_token": body["refresh_token"]}).status_code == 200
    assert client.post("/api/auth/logout", headers=headers, json={"refresh_token": body["refresh_token"]}).status_code == 204


# --------------------------------------------------------------------------
# 5. sync handlers, still tenant-scoped
# --------------------------------------------------------------------------

def test_owned_routers_have_no_async_handlers():
    routers = [
        attendance.router, auth.router, call_log.router, client_records.services_router,
        client_records.visits_router, follow_ups.router, lead_import.router, team.router, telemetry.router,
    ]
    for router in routers:
        for route in router.routes:
            assert not inspect.iscoroutinefunction(route.endpoint), f"{route.path} is still async"
    # The auth dependencies stay async generators on purpose (see their docstrings).
    assert inspect.isasyncgenfunction(auth.get_current_user)
    assert inspect.isasyncgenfunction(auth.get_current_user_optional)


def test_sync_handlers_are_tenant_scoped(client):
    org_a, founder_a = _register(client, "founder@a.com", "OrgA")
    org_b, founder_b = _register(client, "founder@b.com", "OrgB")
    tc_a = _login_as(client, founder_a, "tc@a.com", "telecaller")
    tc_b = _login_as(client, founder_b, "tc@b.com", "telecaller")

    # attendance (sync handler + attendance:read gate)
    assert client.post("/api/attendance/check-in", headers=tc_a).status_code == 200
    assert len(client.get("/api/attendance", headers=founder_a).json()["records"]) == 1
    assert client.get("/api/attendance", headers=founder_b).json()["records"] == []

    # call log (sync handler, identity-gated)
    entries = [{
        "device_call_id": "d1", "phone": "+919000000009", "direction": "outbound",
        "duration_seconds": 30, "called_at": "2026-09-09T10:00:00+05:30",
    }]
    assert client.post("/api/call-log/sync", headers=tc_a, json={"entries": entries}).status_code == 200
    assert client.get("/api/call-log", headers=tc_a).json()["total"] == 1
    assert client.get("/api/call-log", headers=tc_b).json()["total"] == 0

    # services (sync handler, any role reads, clients:write creates)
    assert client.post("/api/services", headers=founder_a, json={"name": "Facial", "default_price": 100}).status_code == 201
    assert [s["name"] for s in client.get("/api/services", headers=founder_a).json()["services"]] == ["Facial"]
    assert client.get("/api/services", headers=founder_b).json()["services"] == []


def test_sync_handler_runs_off_the_event_loop_with_the_tenant(client):
    """A sync endpoint runs in the threadpool with a COPY of the request
    context; the tenant the async dependency set must be in that copy."""
    from fastapi import Depends

    from app.api.auth import get_current_user
    from app.db.tenancy import current_org_id
    from app.main import app

    def _probe(user=Depends(get_current_user)):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        return {"org": current_org_id.get(), "on_loop": on_loop}

    app.add_api_route("/_w2/sync-probe", _probe, methods=["GET"])
    try:
        org_id, headers = _register(client, "founder@a.com", "OrgA")
        assert client.get("/_w2/sync-probe", headers=headers).json() == {"org": org_id, "on_loop": False}
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/_w2/sync-probe"]


# ---------------------------------------------------------------------------
# 6. The dashboard gates, switched from require_role to require_permission
#    after the auth and dashboard branches merged.
# ---------------------------------------------------------------------------

DASHBOARD_READS = [
    "/api/leads/board",
    "/api/leads/archived",
    "/api/telecallers/performance",
    "/api/telecallers/status",
    "/api/coaching/queue",
    "/api/dashboard/snapshot",
    "/api/dashboard/revenue",
    "/api/dashboard/goal",
    "/api/dashboard/activity",
    "/api/leads/quality",
    "/api/leads/score-distribution",
    "/api/leads/ageing",
    "/api/leads/wastage",
    "/api/leads/zombie",
    "/api/insights",
    "/api/reports/preview?report_type=weekly_summary",
    "/api/notifications",
]


@pytest.mark.parametrize("path", DASHBOARD_READS)
def test_ad_manager_can_read_the_dashboard(client, org, path):
    """`dashboard:read` is in the ad_manager row of the matrix, so every
    founder read surface answers rather than 403s. This is the one place the
    switch from require_role widened access on purpose."""
    res = client.get(path, headers=org["ad_manager"])
    assert res.status_code == 200, (path, res.status_code, res.text)


@pytest.mark.parametrize("path", DASHBOARD_READS)
def test_telecaller_still_cannot_read_the_dashboard(client, org, path):
    res = client.get(path, headers=org["telecaller"])
    assert res.status_code == 403, (path, res.status_code, res.text)


def test_ad_manager_cannot_write_through_the_dashboard(client, org):
    """`dashboard:write` is NOT in the ad_manager row: it sees the numbers and
    changes nothing."""
    writes = [
        ("post", "/api/notifications/read-all", None),
        ("patch", "/api/leads/does-not-exist/stage", {"pipeline_stage": "Contacted"}),
        ("delete", "/api/leads/does-not-exist", None),
        ("post", "/api/leads/does-not-exist/restore", None),
        ("patch", "/api/leads/does-not-exist/details", {"name": "X"}),
    ]
    for method, path, body in writes:
        kwargs = {"json": body} if body is not None else {}
        res = getattr(client, method)(path, headers=org["ad_manager"], **kwargs)
        assert res.status_code == 403, (path, res.status_code, res.text)
        assert res.json()["detail"] == "Insufficient permissions"
