"""Business logic behind the routers (architecture plan §4.2).

Before this package every transaction, authorisation rule and pipeline stage
lived inside two files — `app/api/calls.py` (3,600 lines) and
`app/api/dashboard.py` (1,800) — and other routers imported their private
helpers. The routers are now thin: validate, resolve the caller, one service
call, return. The logic lives here, callable without HTTP.

The telecaller surface, in dependency order (a module only imports the ones
above it):

  leads_intel   contact identity (`audio_calls.lead_id` join, regex fallback),
                per-contact call history, telecaller scoping rules, lead
                creation/dedupe, inbox, lead detail, telecaller score
  memory        memory bubble build/upsert and the pre-call brief cache,
                scheduler and task bodies
  analysis      lead-analysis read/patch/run, typed-column projection of the
                analysis payload, Score tab payload, "chat with this call"
  pipeline      the recording pipeline task body (transcribe -> analyse),
                job-row bookkeeping and startup crash recovery
  calls         upload (dedupe, lead upsert, storage put, job row, enqueue),
                call CRUD, audio/transcript access, processing status

The founder surface:

  dashboard_common  shared window/pagination helpers and the latest-analysis
                    per-lead loader the board and the aggregates both use
  leads_board       board, stage transitions, lead detail, archive/restore
  telecallers       performance, live status, per-telecaller calls, coaching
  insights          snapshot, revenue, goal, activity, quality, ageing,
                    wastage, zombie leads and the rule-based insights feed
  notifications     founder notification feed and read-state
  reports           read-only previews of the four founder reports
  ai_metrics        cost, latency and verdict-drift reads over the LLM ledger

HTTP status codes and `detail` strings are part of the mobile/web contract,
so services raise `fastapi.HTTPException` directly where the router used to;
the router does not re-map them. Every service function takes an explicit
`Session`; task bodies that own their session say so in their docstring and
set the tenant (app.db.tenancy) themselves.
"""
