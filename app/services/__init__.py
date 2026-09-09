"""Service layer (architecture plan §4.2): business logic that routers call and
workers/scripts reuse.

Routers validate, resolve `db` + the caller, make one service call and return;
services own the queries, transactions and response shape. Phase 4 split the
router bodies into modules here; Phase 6 added the read-side AI metrics
(app.services.ai_metrics).
"""
