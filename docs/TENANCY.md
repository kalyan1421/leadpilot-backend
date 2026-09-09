# Tenancy

How a request is confined to one organisation, and what code outside a
request has to do about it. Phase 3 of the architecture plan; mechanism in
`app/db/tenancy.py`, enforcement in `app/database.py`.

## The rule

Every ORM `SELECT` that touches a model with an `org_id` column gets
`org_id = <current tenant>` added by a `do_orm_execute` listener — the same
mechanism the archive filter (`deleted_at IS NULL`) has used since 2026-09.
The model list is discovered from the mapper registry, so declaring a new
model with `org_id` puts it under the rule with no registration step.

The tenant is a `ContextVar` (`current_org_id`). It is set in exactly one
place: the auth dependencies `get_current_user` / `get_current_user_optional`,
from the **User row**, never from the token's `org_id` claim. It is reset in
a `finally` when the request ends. The dependencies are `async` generators on
purpose — a sync dependency runs in a threadpool with a *copy* of the request
context and its value never reaches the endpoint.

The value reaches: the endpoint (async or sync), `asyncio.to_thread`, and
`BackgroundTasks` (the upload pipeline therefore runs as the uploader's org).
It does **not** reach a raw `threading.Thread`.

The manual `.filter(X.org_id == current_user.org_id)` calls are still in
place. The two are deliberately redundant until Phase 4 splits the routers
and deletes them behind `tests/test_phase3_tenancy.py`.

## Writes

A new org-scoped row that is flushed with `org_id = None` while a tenant is
set gets the tenant's id (`before_flush` listener). An explicit `org_id` is
never overwritten. This is what keeps `_set_job` (which builds
`ProcessingJob(id=, call_id=)`) finding its own row now that the pipeline is
tenant-scoped.

## Outside a request

| Situation | What happens | What to do |
|---|---|---|
| No tenant set, `TENANCY_STRICT` unset | selects run **unfiltered**, logged at DEBUG (`app.db.tenancy`) | today's behaviour for workers, `recover_stuck_jobs`, scripts |
| No tenant set, `TENANCY_STRICT=1` | `TenantNotSetError` on any org-scoped select | wrap in `tenant(org_id)`, or opt out per statement |
| Worker thread that knows its org | — | `with tenant(org_id): ...` around the `SessionLocal()` block |
| System path that must read across orgs | — | `.execution_options(include_all_tenants=True)` on the statement (`INCLUDE_ALL_TENANTS`) |
| Code that may have *inherited* a tenant it shouldn't act as | — | `with no_tenant(): ...` (this is "unset", not "opt out": strict mode still raises inside it) |

```python
from app.db.tenancy import INCLUDE_ALL_TENANTS, tenant

def _rebuild_memory_async(call_id, org_id):
    with tenant(org_id):
        db = SessionLocal()
        ...

# founder cross-org / global-uniqueness path
db.query(User).execution_options(**{INCLUDE_ALL_TENANTS: True}).filter(...)
```

`TENANCY_STRICT` is off by default. Every background path now sets its
tenant: the recording pipeline (`app.services.pipeline.run_pipeline`), the
memory rebuild and the pre-call brief (`app.services.memory`) each read the
call's org under `no_tenant()` and then run every stage inside
`tenant(org_id)`, and startup recovery is explicit about being a system path.
The remaining blocker is the routers outside the calls/intelligence pair.

## What is not covered

- **`User`** carries an `org_id` but is exempt (`IDENTITY_BOOTSTRAP_MODELS`).
  It is how a tenant gets established (login, register, the bearer lookup),
  and email/phone are unique across all orgs, so the clash checks in
  `app/api/auth.py` and `app/api/team.py` must see other orgs' rows. To bring
  it under the hook: add `INCLUDE_ALL_TENANTS` to the four checks in
  team.py (lines ~154, 163, 283, 303), then remove it from the set. A test
  pins the set to exactly `{"User"}`.
- **Core selects and raw SQL** — the hook is ORM-level, same as the archive
  filter. Migrations and `sa.text()` queries are on their own.
- **Relationship (lazy) loads** are not filtered
  (`propagate_to_loaders=False`). They follow a foreign key from a row the
  tenant could already see, so they cannot cross tenants; leaving them
  unfiltered keeps legacy child rows with a NULL `org_id` reachable through
  their parent, exactly as the manual filters do today.
- **Rows with `org_id IS NULL`** are hidden from every tenant, as they are by
  the manual `==` filters. Migration `ee4x5y6z7a8b` re-stamps
  `lead_analysis.org_id` and `processing_jobs.org_id` from the parent call so
  no child row is orphaned by this.

## Contact identity (`audio_calls.lead_id`)

The same phase adds the FK from a call to its lead. `upload_recording` sets
it; migration `ee4x5y6z7a8b` backfills older rows by deriving the contact key
with the same three regexes as `contact_key_from_call_id` (Postgres
`regexp_replace`, verified identical to the Python function on every
`call_id` in the local DB plus edge cases) and matching
`(leads.org_id, leads.contact_key)`. `scripts/backfill_audio_call_lead_id.py
[--dry-run]` re-runs the same match from Python, idempotently. Read sites
still key on `contact_key_from_call_id`; switching them to the FK is Phase 4.
