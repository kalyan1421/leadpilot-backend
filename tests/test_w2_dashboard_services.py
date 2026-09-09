"""Phase 4 (dashboard side) — the founder-dashboard routers split into
app/api/{leads_board,telecallers,insights,notifications}.py over services in
app/services/, with the whole-table aggregates rewritten as SQL.

The contract the split has to keep
----------------------------------
1. Route snapshot: every route the old monolithic `app/api/dashboard.py`
   exposed — method, path, status code, operation name, path params, the
   query params it accepted and whether it takes a body — is still exposed,
   unchanged. New OPTIONAL query params (`limit`/`offset`/`days`) are
   allowed; nothing may become required, disappear or change status.
2. Registration order still protects the `/api/leads/{lead_id}` wildcard:
   every static `GET /api/leads/<x>` route is registered before it (the
   shadowing that once broke `/leads/dedupe` and `/leads/archived`).
3. `from app.api.dashboard import router` keeps working and app.main still
   mounts exactly these routes.
"""

import re

from app.main import app

# (method, path, status, name, path params, ((query param, required), ...), has body)
# Captured from app/api/dashboard.py at b1b6c37, before the split.
ROUTE_SNAPSHOT = [
    ("GET", "/api/leads/board", 200, "get_leads_board", (), (), False),
    ("PATCH", "/api/leads/{lead_id}/stage", 200, "update_lead_stage", ("lead_id",), (), True),
    ("PATCH", "/api/leads/by-contact/{contact_key}/stage", 200, "update_lead_stage_by_contact", ("contact_key",), (), True),
    ("PATCH", "/api/leads/by-contact/{contact_key}/client", 200, "set_lead_client_by_contact", ("contact_key",), (), True),
    ("GET", "/api/telecallers/performance", 200, "get_telecaller_performance", (), (("start", False), ("end", False)), False),
    ("GET", "/api/telecallers/status", 200, "get_team_status", (), (), False),
    ("GET", "/api/coaching/queue", 200, "get_coaching_queue", (), (), False),
    ("GET", "/api/dashboard/snapshot", 200, "get_dashboard_snapshot", (), (("start", False), ("end", False)), False),
    ("GET", "/api/dashboard/revenue", 200, "get_dashboard_revenue", (), (("range", False),), False),  # wire name (alias), not the Python name
    ("GET", "/api/dashboard/goal", 200, "get_dashboard_goal", (), (), False),
    ("GET", "/api/dashboard/activity", 200, "get_dashboard_activity", (), (), False),
    ("GET", "/api/notifications", 200, "get_notifications", (), (("unread_only", False), ("limit", False)), False),
    ("PATCH", "/api/notifications/{notification_id}/read", 200, "mark_notification_read", ("notification_id",), (), False),
    ("POST", "/api/notifications/read-all", 200, "mark_all_notifications_read", (), (), False),
    ("GET", "/api/leads/quality", 200, "get_leads_quality", (), (), False),
    ("GET", "/api/leads/score-distribution", 200, "get_score_distribution", (), (), False),
    ("GET", "/api/leads/ageing", 200, "get_leads_ageing", (), (), False),
    ("GET", "/api/leads/wastage", 200, "get_leads_wastage", (), (), False),
    ("GET", "/api/leads/zombie", 200, "get_leads_zombie", (), (), False),
    ("GET", "/api/leads/archived", 200, "list_archived_leads", (), (), False),
    ("GET", "/api/leads/{lead_id}", 200, "get_lead_detail", ("lead_id",), (), False),
    ("DELETE", "/api/leads/{lead_id}", 200, "delete_lead", ("lead_id",), (("permanent", False),), False),
    ("POST", "/api/leads/{lead_id}/restore", 200, "restore_lead", ("lead_id",), (), False),
    ("PATCH", "/api/leads/{lead_id}/details", 200, "update_lead_details", ("lead_id",), (), True),
    ("GET", "/api/telecallers/performance/{telecaller_id}", 200, "get_telecaller_performance_detail", ("telecaller_id",), (("start", False), ("end", False)), False),
    ("GET", "/api/telecallers/performance/{telecaller_id}/calls", 200, "get_telecaller_call_log", ("telecaller_id",), (("start", False), ("end", False), ("skip", False), ("limit", False)), False),
    ("GET", "/api/insights", 200, "get_insights", (), (), False),
    ("GET", "/api/reports/preview", 200, "get_report_preview", (), (("report_type", True),), False),
]


SNAPSHOT_PATHS = {row[1] for row in ROUTE_SNAPSHOT}


def _operation_id(name, path, method):
    """FastAPI's default `generate_unique_id`, so the operation name survives
    the round trip through the OpenAPI document."""
    return re.sub(r"\W", "_", f"{name}{path}") + f"_{method.lower()}"


def _current_routes():
    """The dashboard routes as the app actually mounts them, in registration
    order. Read from the OpenAPI document rather than `router.routes`: on this
    FastAPI version an included router is a lazy placeholder in `routes`, and
    the document is the flattened, ordered view Starlette matches against."""
    rows = []
    for path, operations in app.openapi()["paths"].items():
        if path not in SNAPSHOT_PATHS:
            continue
        for method, op in operations.items():
            assert op.get("tags") == ["dashboard"], f"{method.upper()} {path} lost the dashboard tag"
            status = min(int(code) for code in op["responses"] if code.startswith("2"))
            params = op.get("parameters", [])
            rows.append((
                method.upper(), path, status, op["operationId"],
                tuple(p["name"] for p in params if p["in"] == "path"),
                tuple((p["name"], bool(p.get("required"))) for p in params if p["in"] == "query"),
                "requestBody" in op,
            ))
    return rows


def _expected_routes():
    return [
        (method, path, status, _operation_id(name, path, method), path_params, query, has_body)
        for method, path, status, name, path_params, query, has_body in ROUTE_SNAPSHOT
    ]


def _identity(row):
    method, path, status, name, path_params, _query, has_body = row
    return (method, path, status, name, path_params, has_body)


def test_every_route_survives_the_split_unchanged():
    current = {_identity(r): dict(r[5]) for r in _current_routes()}
    expected = {_identity(r): dict(r[5]) for r in _expected_routes()}
    assert set(current) == set(expected), (
        f"missing: {set(expected) - set(current)}; unexpected: {set(current) - set(expected)}"
    )
    for key, old_query in expected.items():
        new_query = current[key]
        for name, required in old_query.items():
            assert name in new_query, f"{key}: query param {name!r} disappeared"
            assert new_query[name] == required, f"{key}: query param {name!r} changed required={required}"
        for name in set(new_query) - set(old_query):
            assert new_query[name] is False, f"{key}: new query param {name!r} must be optional"


def test_static_lead_routes_are_registered_before_the_lead_id_wildcard():
    order = [(r[0], r[1]) for r in _current_routes()]
    wildcard = order.index(("GET", "/api/leads/{lead_id}"))
    static_gets = [
        (i, path) for i, (method, path) in enumerate(order)
        if method == "GET" and path.startswith("/api/leads/") and "{" not in path
    ]
    assert static_gets, "no static /api/leads/* GET routes found"
    late = [path for i, path in static_gets if i > wildcard]
    assert not late, f"shadowed by /api/leads/{{lead_id}}: {late}"


def test_app_mounts_the_dashboard_router():
    # app.routes holds lazily-included routers on this FastAPI version, so the
    # OpenAPI document is the flattened view of what is actually mounted.
    mounted = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
    }
    for row in ROUTE_SNAPSHOT:
        assert (row[0], row[1]) in mounted, f"{row[0]} {row[1]} not mounted on the app"
    # And the aggregator import app.main relies on still resolves.
    from app.api.dashboard import router

    assert router.prefix == "/api"
