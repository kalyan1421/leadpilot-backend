# Deploying the LeadPilot backend to Coolify

Target: Coolify at `http://49.13.30.199:3000` → project `5-T49LvnpF8Ul0TsSs1WJ` → env `mB9ujEv9zXB1B_H-q-TuP`.

Decisions locked in:
- **Source:** GitHub repo → Coolify (auto-deploy on push), built from the existing `Dockerfile`.
- **Database:** Supabase Postgres, **direct** connection (port 5432, `sslmode=require`).
- **Audio storage:** Supabase Storage (`STORAGE_MODE=supabase`) — survives redeploys, no volume.

---

## Step 1 — Push `voicesummary-main` to GitHub

`.env`, `.venv`, `local_storage/`, `Audio/` are already gitignored, so no secrets leak.

```bash
cd "voicesummary-main"
git init
git add .
git commit -m "Initial commit: LeadPilot FastAPI backend"
# create the repo (private) — via gh CLI:
gh repo create leadpilot-backend --private --source=. --remote=origin --push
# or create it manually on github.com and:
# git remote add origin git@github.com:<you>/leadpilot-backend.git
# git branch -M main && git push -u origin main
```

## Step 2 — Prepare Supabase (DB + Storage)

1. **DB connection string** — Supabase dashboard → Project Settings → Database → **Connection string → URI (Direct connection, port 5432)**. Shape:
   ```
   postgresql://postgres:<PASSWORD>@db.<PROJECT-REF>.supabase.co:5432/postgres?sslmode=require
   ```
   Use the **direct** URI, not the pgBouncer transaction pooler (6543) — the app opens long-lived connections.
2. **Storage bucket** — Storage → New bucket → name it `audio-calls` (keep it Private).
3. **Service role key** — Project Settings → API → `service_role` secret. Server-side only; never ships to Flutter/web.

## Step 3 — Create the resource in Coolify

In the target environment: **+ New → Resource**.

1. **Source:** *Public/Private Repository* → connect your GitHub (Coolify GitHub App for private repos, or a deploy key) → pick `leadpilot-backend`, branch `main`.
2. **Build Pack:** Coolify detects the `Dockerfile` — leave it on **Dockerfile**.
3. **Port:** set **Ports Exposes = `8000`**.
4. **Health check:** already defined in the Dockerfile (`GET /health`). Nothing to configure.

## Step 4 — Environment variables

Coolify resource → **Environment Variables** → paste (fill in real values):

```
# Database (Supabase direct)
DATABASE_URL=postgresql://postgres:<PASSWORD>@db.<PROJECT-REF>.supabase.co:5432/postgres?sslmode=require

# Sarvam (STT + diarization; also default reasoner)
SARVAM_API_KEYS=<key1>,<key2>
SARVAM_CHAT_MODEL=sarvam-105b
SARVAM_STT_MODEL=saaras:v3
SARVAM_STT_MODE=transcribe
SARVAM_TRANSLATE_MODEL=mayura:v1

# Reasoning provider (sarvam | gemini)
REASONING_PROVIDER=gemini          # default since 2026-09-08; STT still runs on Sarvam
GEMINI_API_KEYS=<key1>,<key2>      # REQUIRED when REASONING_PROVIDER=gemini — the app
                                   # refuses to BOOT without it (see app/config.py)
GEMINI_MODEL=gemini-3.5-flash-lite # ~4x cheaper than sarvam-105b and more repeatable
GEMINI_THINKING_LEVEL=low
# To stay on Sarvam for analysis instead: REASONING_PROVIDER=sarvam (no Gemini key needed).
# SARVAM_API_KEYS is required either way — speech-to-text is always Sarvam.

# Storage → Supabase
STORAGE_MODE=supabase
SUPABASE_URL=https://<PROJECT-REF>.supabase.co
SUPABASE_SERVICE_ROLE_KEY=<service_role_key>
SUPABASE_STORAGE_BUCKET=audio-calls

# Auth — generate a fresh secret:  python3 -c "import secrets; print(secrets.token_hex(32))"
JWT_SECRET_KEY=<new-64-char-hex>
JWT_ALGORITHM=HS256
JWT_EXPIRE_MINUTES=10080

# App
APP_HOST=0.0.0.0
APP_PORT=8000
DEBUG=false

# Frontend / CORS  (comma-separated; add every origin that calls this API)
NEXT_PUBLIC_API_URL=<public URL of THIS backend, from Step 5>
CORS_ORIGINS=<web-portal-url>,<any other frontend origin>
```

Notes:
- **Do not** reuse the dev `JWT_SECRET_KEY` — mint a new one; rotating it invalidates all existing tokens.
- Flutter/mobile talk to the API directly with a bearer token, so they don't need a CORS entry — only browser origins do.

## Step 5 — Expose it (reach it over the network)

Two options:

- **Quick, IP-based:** Coolify resource → **Ports Mappings** → `8080:8000`. Then the API is at `http://49.13.30.199:8080` (and `/docs`, `/health`). Set `NEXT_PUBLIC_API_URL=http://49.13.30.199:8080`.
- **Domain (better):** point a subdomain (e.g. `api.yourdomain.com`) A-record at `49.13.30.199`, put it in the resource's **Domains** field. Coolify's Traefik gets a Let's Encrypt cert automatically → `https://api.yourdomain.com`. Set `NEXT_PUBLIC_API_URL` to that.

## Step 6 — Deploy

Click **Deploy**. Watch the build/deploy logs. On success, `/health` should return `{"status":"ok","db":"ok"}` —
it runs `SELECT 1` against the database, so a 503 `{"status":"degraded","db":"unreachable"}` means the
app is up but `DATABASE_URL` is wrong or the DB is unreachable.

## Step 7 — Migrations

**Alembic is the sole owner of the schema.** The app no longer creates tables at startup
(`Base.metadata.create_all` was removed from `app/main.py` after the 2026-09-07 outage it caused — see the
comment in the `Dockerfile`). The image's start command already runs the migrations before serving:

```
sh -c "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000"
```

so nothing needs to be run by hand on first boot or on later deploys. A failed migration aborts the boot,
which on Coolify fails the deploy and leaves the previous container serving — that is the intended direction.

If you ever override the **Start Command** in Coolify, keep the `alembic upgrade head &&` prefix. If the
service is scaled to more than one container, move the migration out of the start command and into a
single pre-deploy step instead, so two containers cannot race each other applying the same revision.

## Step 8 — Verify

```bash
curl http://49.13.30.199:8080/health        # or your https domain -> {"status":"ok","db":"ok"}
```

`/docs`, `/redoc` and `/openapi.json` are only served when `DEBUG=true`; in production they return 404 by design.

Then point the Flutter app / web portal at the new `NEXT_PUBLIC_API_URL` and test an auth + upload flow end to end.

---

### After this
- Every `git push` to `main` auto-deploys (enable "Auto Deploy" on the resource, on by default).
- Set `CORS_ORIGINS` the moment you know the deployed frontend URL — a wrong/missing origin is the #1 cause of "works in curl, fails in browser".
- Turn on Coolify's scheduled backups only if you add a Coolify-managed Postgres later; with Supabase, backups are Supabase's job.

## Step 7 — Workers (Celery + Redis)

Since Phase 1 of the architecture plan the transcribe/analyse pipeline, memory rebuilds and
pre-call briefs run on a Celery worker (`app/workers/`). On Coolify:

1. Add a **Redis** resource (any Redis 6+; set `maxmemory-policy noeviction` — a broker must
   never evict queued jobs) and put its URL in the web service env as `REDIS_URL`.
   The same variable also backs the rate limiter and the brief locks.
2. Add a second service from the **same repo/Dockerfile** with the start command overridden:

   ```
   celery -A app.workers.celery_app worker -Q default,stt,llm,translate,memory --concurrency=4 -l info
   ```

   Give it the same env as the web service (`DATABASE_URL`, `SARVAM_API_KEYS`, `GEMINI_API_KEYS`,
   `SUPABASE_*`, `STORAGE_MODE=supabase`, `REDIS_URL`). No port, no health check.
3. Add a third service, again from the same repo and Dockerfile, for the **scheduler** (exactly
   one instance):

   ```
   celery -A app.workers.beat beat -l info --schedule /tmp/celerybeat-schedule
   ```

   Same env as the worker. Without it the periodic jobs never run: the 5-minute re-churn and
   escalation sweeps, the Google Sheets lead poll and the weekly drift report. Beat only
   enqueues; the worker above runs the jobs.
4. `STORAGE_MODE=local` does not work across two containers — the worker cannot see the web
   container's disk. Use Supabase Storage (Step 2).

If `REDIS_URL` is unset the web service runs the tasks itself (eager mode). That keeps a single
container working but is a development mode: a redeploy loses in-flight work.
