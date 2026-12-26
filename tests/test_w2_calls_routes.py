"""Route contract for the calls / intelligence routers (Phase 4 service split).

The snapshot below was captured from `app.api.calls` BEFORE the router was
split into `app/api/calls.py` + `app/api/intelligence.py` over `app/services/`.
The Flutter and web apps are released against these exact (method, path,
status) triples, and registration ORDER is load-bearing for the shape-
overlapping routes (`/api/calls/count` must be matched before
`/api/calls/{call_id}`; `/api/leads/dedupe` before dashboard's
`/api/leads/{lead_id}`), so the list is ordered, not a set.

If this test fails, a route moved, was renamed, or changed its default status
code — none of which the refactor is allowed to do.
"""

from app.main import app

CALLS_ROUTES = [
    ("GET", "/api/calls/count", None),
    ("GET", "/api/calls/list", 200),
    ("GET", "/api/calls/{call_id}", None),
    ("GET", "/api/calls/{call_id}/audio", None),
    ("GET", "/api/calls/{call_id}/transcript", None),
    ("GET", "/api/calls/", None),
    ("PUT", "/api/calls/{call_id}", None),
    ("DELETE", "/api/calls/{call_id}", 204),
    ("GET", "/api/calls/{call_id}/lead-analysis", 200),
    ("PATCH", "/api/calls/{call_id}/lead-analysis", 200),
    ("POST", "/api/calls/{call_id}/lead-analysis", 200),
    ("GET", "/api/calls/{call_id}/header", 200),
    ("GET", "/api/calls/{call_id}/score", 200),
    ("POST", "/api/calls/{call_id}/chat", 200),
    ("GET", "/api/calls/{call_id}/memory", 200),
    ("POST", "/api/calls/{call_id}/memory/rebuild", 200),
    ("GET", "/api/calls/{call_id}/processing-status", 200),
    ("GET", "/api/calls/{call_id}/transcript/translate", 200),
    ("POST", "/api/calls/upload", 202),
]

INTEL_ROUTES = [
    ("GET", "/api/memory/{contact_key}", 200),
    ("POST", "/api/memory/{contact_key}/rebuild", 200),
    ("GET", "/api/inbox", 200),
    ("GET", "/api/leads/dedupe", 200),
    ("POST", "/api/leads", 201),
    ("POST", "/api/leads/{contact_key}/pre-call-brief/rebuild", 200),
    ("GET", "/api/telecaller/score", 200),
    ("POST", "/api/translate", 200),
]

RESPONSE_MODELS = {
    ("GET", "/api/calls/{call_id}"): "AudioCallResponse",
    ("PUT", "/api/calls/{call_id}"): "AudioCallResponse",
    ("GET", "/api/calls/"): "List",
}


def _triples(router):
    return [
        (method, route.path, route.status_code)
        for route in router.routes
        for method in sorted(route.methods)
    ]


def _app_routes():
    """Every (method, path) the app serves, walking FastAPI's included-router
    wrappers (fastapi >= 0.135 keeps included routers nested in app.routes)."""
    out = set()

    def walk(routes):
        for route in routes:
            if hasattr(route, "methods") and hasattr(route, "path"):
                out.update((m, route.path) for m in route.methods)
            elif hasattr(route, "original_router"):
                walk(route.original_router.routes)
            elif hasattr(route, "routes"):
                walk(route.routes)

    walk(app.routes)
    return out


def test_calls_router_routes_are_unchanged_and_in_order():
    from app.api.calls import router

    assert router.prefix == "/api/calls"
    assert _triples(router) == CALLS_ROUTES


def test_intel_router_routes_are_unchanged_and_in_order():
    from app.api.calls import intel_router

    assert intel_router.prefix == "/api"
    assert _triples(intel_router) == INTEL_ROUTES


def test_response_models_are_unchanged():
    from app.api.calls import intel_router, router

    seen = {}
    for rt in (router, intel_router):
        for route in rt.routes:
            if route.response_model is not None:
                for method in route.methods:
                    seen[(method, route.path)] = getattr(route.response_model, "__name__", None)
    assert seen == RESPONSE_MODELS


def test_every_snapshotted_route_is_mounted_on_the_app():
    mounted = _app_routes()
    for method, path, _ in CALLS_ROUTES + INTEL_ROUTES:
        assert (method, path) in mounted, (method, path)


def test_main_still_finds_the_router_objects_it_imports():
    """app/main.py is outside this phase's ownership: it must keep importing
    `router`, `intel_router` and `recover_stuck_jobs` from app.api.calls."""
    from app.api import calls

    assert callable(calls.recover_stuck_jobs)
    assert calls.router is not None and calls.intel_router is not None
