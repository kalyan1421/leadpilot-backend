"""Business logic behind the calls / intelligence routers (Phase 4).

Before this package every transaction, authorisation rule and pipeline stage
lived inside `app/api/calls.py` (3,600 lines), and other routers imported its
private helpers. The routers are now thin — validate, resolve the caller, one
service call, return — and the logic lives here, callable without HTTP.

Modules, in dependency order (a module only imports the ones above it):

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

HTTP status codes and `detail` strings are part of the mobile/web contract,
so services raise `fastapi.HTTPException` directly where the router used to;
the router does not re-map them. Every service function takes an explicit
`Session`; task bodies that own their session say so in their docstring and
set the tenant (app.db.tenancy) themselves.
"""
