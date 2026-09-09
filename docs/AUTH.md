# Auth

How a caller proves who they are, how long that proof lasts, how it is
revoked, and what each role may do. Phase 4 of the architecture plan;
mechanism in `app/api/auth.py`, `app/utils/security.py`, `app/models_auth.py`.

## Tokens

| | Access token | Refresh token |
|---|---|---|
| Form | HS256 JWT: `sub`, `org_id`, `role`, `jti`, `typ="access"`, `iat`, `exp` | Opaque 256-bit random string (43 chars urlsafe-base64). Never a JWT. |
| Stored | Nothing, unless revoked early (denylist row keyed by `jti`) | SHA-256 only (`refresh_tokens.token_hash`) — a DB read yields nothing presentable |
| Lifetime | `AUTH_ACCESS_TOKEN_MINUTES`, default `settings.jwt_expire_minutes` (**7 days today**) | `JWT_REFRESH_EXPIRE_DAYS`, default 30 |
| Verified by | signature + `exp` + `typ` + one denylist lookup (cached) | one indexed lookup by hash |

Both lifetimes are read from the environment at call time (`security.py`),
so a deploy tunes them without a code change; a non-integer or non-positive
value raises at the first login rather than being silently ignored.

### Why the access default is still 7 days

The Flutter telecaller app stores one `access_token` and has no refresh
flow. Shortening the access lifetime before the app refreshes would log
every telecaller out mid-shift. So the **mechanism** ships now and the
**default** stays put. Rollout order:

1. Mobile app: store `refresh_token`, call `POST /api/auth/refresh` when a
   request returns 401 (or before `expires_in` elapses), send the new pair.
2. Web portal: same.
3. Only then set `AUTH_ACCESS_TOKEN_MINUTES=60` in prod.

Tokens issued before this change have no `jti`/`typ`. They keep working
until their own `exp` (≤7 days after deploy) and cannot be individually
revoked; deactivating the user still cuts them off (`is_active` is checked
on every request).

### Endpoints

| Endpoint | Body | Returns |
|---|---|---|
| `POST /api/auth/register`, `/login` | as before | as before **plus** `expires_in` (seconds) and `refresh_token` |
| `POST /api/auth/refresh` | `{refresh_token}` | a new pair; the presented token is marked `replaced_by` the new one |
| `POST /api/auth/logout` | `{refresh_token?}` + optional bearer | 204. Revokes the refresh token's family and denylists the bearer's `jti` |
| `GET /api/auth/me` | — | as before **plus** `permissions: [...]` |

`/refresh` and `/logout` are rate-limited like `/login` (10/min per client
IP) — both are unauthenticated-reachable paths that touch the token table.
`/logout` is deliberately lenient: an expired bearer or an unknown refresh
token is simply nothing to revoke, never a 401 — the caller said "I'm done"
and must not be trapped logged-in by a stale token.

### Rotation and reuse

Every refresh token belongs to a **family** (`family_id` = the id of the
first token issued at login). A refresh replaces the token with a new
family member. Presenting a token that already has `replaced_by` set is
treated as theft: the legitimate client already holds the successor, so a
second presenter copied the old value. Rather than guess which of the two is
the attacker, the whole family is revoked (`revoked_at`), a WARNING with the
user id is logged, and both parties must log in again. A fresh login is a
new family and is unaffected.

### Revocation of access tokens

`get_current_user` rejects an access token whose `jti` has a denylist row
(`refresh_tokens` with `typ='access'`; written by `/logout`, `expires_at` =
the token's own `exp`). The lookup is one indexed SELECT with an
**in-process LRU (10k entries, 60 s TTL)** in front of it
(`security.JtiCache`), so the common case costs a dict hit.

The trade-off: a logout is honoured **immediately in the worker process
that handled it** (the cache entry is dropped) and **within 60 s in every
other worker** (they wait for their cached "not revoked" answer to age
out). For a 7-day token that is a rounding error; for a 60-minute one it
is still a 1.6 % tail. If that ever matters, replace `JtiCache` with a
Redis lookup — the interface is `get/set/invalidate`, nothing else in the
code knows about it.

### Housekeeping

Rows in `refresh_tokens` are never deleted by the request path. Refresh
rows outlive their `expires_at` (30 d) and denylist rows their token's
`exp`; both are dead weight after that and indexed on `expires_at` for a
periodic `DELETE ... WHERE expires_at < now() - interval '7 days'`. Wire that
into the Celery beat schedule when one exists; the table is small enough
(one row per login + one per rotation) that this is not urgent.

## Roles and permissions

`Role(str, Enum)` in `app/schemas_auth.py`: `founder | admin | ad_manager |
telecaller`. Request schemas that carry a role (`InviteMemberRequest`,
`UpdateMemberRequest`) are typed with it, so an unknown role is a **422** at
the edge. Response schemas keep `role: str` on purpose: a stored value
outside the enum (legacy data, a manual SQL edit) must render and fail
closed to "no permissions", not turn `/me` into a 500 and lock the person
out of the product.

A **permission** names one capability on the founder surface; a role is a
set of them (`ROLE_PERMISSIONS` in `auth.py`). Routers gate with
`Depends(require_permission("x:read"))`. `require_role` remains for the
nuances that are about *who you are* rather than what you may do (only a
founder may grant the founder role or touch a founder's account). Both
factories reject an unknown name at import, when the route is declared.

| Permission | founder | admin | ad_manager | telecaller | Gates |
|---|:-:|:-:|:-:|:-:|---|
| `dashboard:read` | ✓ | ✓ | ✓ | – | boards, KPIs, insights, reports, telecaller performance (`dashboard.py`, pending) |
| `dashboard:write` | ✓ | ✓ | – | – | stage changes, lead edits, archive/restore, notifications (`dashboard.py`, pending) |
| `team:read` | ✓ | ✓ | ✓ | – | `GET /api/team` |
| `team:write` | ✓ | ✓ | – | – | invite, edit, reset password, push to a member |
| `attendance:read` | ✓ | ✓ | ✓ | – | `GET /api/attendance` |
| `attendance:write` | ✓ | ✓ | – | – | `PATCH /api/attendance/{id}` |
| `clients:read` | ✓ | ✓ | ✓ | – | reserved — services/visits are readable by any authenticated role today |
| `clients:write` | ✓ | ✓ | – | – | service list create/update/import |
| `leads:import` | ✓ | ✓ | – | – | every `/api/leads/import/*` step |
| `telemetry:read` | ✓ | ✓ | ✓ | – | capture stats / diagnostics |
| `org:write` | ✓ | ✓ | – | – | `PATCH /api/auth/org` |

`ad_manager` sees the numbers and the people and changes nothing.
`telecaller` has no founder-surface permissions: the mobile endpoints gate
on identity (`get_current_user`) and ownership, not on this table.
`/api/auth/me` returns the caller's list so a client can branch on
capabilities instead of hard-coding role names.

## Tenancy interaction

`users` and `refresh_tokens` are under the tenant ORM hook like every other
org-scoped table (Phase 4 emptied `IDENTITY_BOOTSTRAP_MODELS`). The queries
that run **before a tenant exists** — login by email, register's email
check, the bearer→User lookup, the denylist check, refresh/logout by token
hash — and the **global-uniqueness** checks (email/phone clash in
`team.py`) opt out per statement with
`execution_options(include_all_tenants=True)`. Login by email is cross-org
by nature: the email is unique across all orgs and *is* how the org is
found. Everything else on `users` runs scoped, which is what stops a
forgotten `org_id` filter on a team query from leaking another org's people.

## Handlers

Every handler in `auth.py`, `team.py`, `attendance.py`, `follow_ups.py`,
`client_records.py`, `lead_import.py`, `telemetry.py`, `call_log.py` is a
plain `def`: FastAPI runs it in its threadpool, so a blocking DB or Firebase
call holds one worker thread, never the event loop. The auth dependencies
stay `async` generators — a sync dependency runs with a *copy* of the
request context and the tenant it sets would never reach the endpoint (see
their docstrings and `docs/TENANCY.md`).
