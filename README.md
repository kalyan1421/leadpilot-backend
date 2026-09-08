# 🎯 LeadPilot

**AI call intelligence for Indian telecalling teams.** Record a sales call → it's transcribed,
speaker-diarized, scored, and remembered — so every rep gets coaching and every lead gets a verdict.

<p>
<code>Python 3.11 · FastAPI</code> &nbsp;·&nbsp; <code>Next.js 14 · TypeScript</code> &nbsp;·&nbsp;
<code>PostgreSQL</code> &nbsp;·&nbsp; <code>Sarvam AI (STT + LLM)</code>
</p>

---

## What it does

```
  📞 recording ──▶ Sarvam STT + diarization ──▶ structured AI analysis ──▶ memory bubble
                      (Saaras v3, batch)          (sarvam-105b, tool-calling)    (per phone)
                                         │                                  │
                                         ▼                                  ▼
                                   PostgreSQL  ◀──── deterministic scoring (rings, trends)
                                         │
                          Telecaller portal: Call Score · Summary · Transcript
```

Every recorded call produces:
- a **Call Score** + four rings — Overall (rep execution), Telecaller (rolling), Lead Quality (BANT), Sentiment;
- a **5-dimension breakdown** (Opening / Discovery / Pitch / Objection / Closing) — each with a one-line note **and an auditable transcript quote**;
- a **sentiment timeline**, **key points**, and **next steps**;
- a per-contact **memory bubble** that makes the next call smarter.

## Features

| | |
|---|---|
| 🎙️ **Diarized transcription** | Sarvam Saaras v3 — SOTA for Indian languages (Hindi/Telugu/…); speakers split into a chat |
| 🧠 **Structured AI analysis** | sarvam-105b via **forced tool-calling** → guaranteed-valid JSON; decomposed + map-reduce for long calls |
| 🔍 **Evidence-backed scores** | every score cites the exact quote + timestamp — auditable, not "trust me" |
| 🫧 **Memory bubble** | cumulative per-contact facts, objections, commitments across all calls |
| 🌐 **Multilingual** | Indian-language native; one-tap "View English" |
| ♻️ **Durable pipeline** | crash-safe job queue (`processing_jobs`) with startup recovery |
| 🛡️ **Trust & governance** | gold-set validation gate + consent / "coaching aid, not a verdict" guardrails |

## Quickstart

**Prerequisites:** Python 3.11+, Node 18+, PostgreSQL 14+.

```bash
# 1. Backend
python -m venv .venv && .venv/Scripts/activate     # mac/linux: source .venv/bin/activate
pip install -r requirements.txt
cp env.example .env                                # set DATABASE_URL + SARVAM_API_KEYS
createdb voicesummary
python -m uvicorn app.main:app --port 8000 --reload   # API docs → http://localhost:8000/docs

# 2. Frontend
cd frontend && npm install && npm run dev          # portal → http://localhost:3000/portal
```
The only hard requirement is **PostgreSQL + a Sarvam API key** (https://dashboard.sarvam.ai). Tables auto-create on startup.

## Testing

```bash
pip install -r requirements-dev.txt
pytest
```
Tests run against an isolated in-memory SQLite DB (see `tests/conftest.py`) — never the
configured `DATABASE_URL` — so they're safe to run against a dev database with real data.

## Project structure

```
app/
  main.py            # FastAPI app + startup (table create + pipeline recovery)
  config.py          # settings (env-driven)
  database.py        # SQLAlchemy engine/session
  models.py          # AudioCall · LeadAnalysis · MemoryBubble · Lead · ProcessingJob
  schemas.py         # Pydantic response models
  api/calls.py       # all endpoints (calls, /score, lead-analysis, inbox, memory, leads, upload, telecaller)
  utils/
    sarvam.py        # ⭐ sole AI provider: 3-key rotation, STT+diarization, tool-calling, chat
    lead_analyzer.py # structured analysis (decomposed + map-reduce + validation)
    lead_intelligence.py  # deterministic scoring (rings, composite, trends, sentiment)
    memory_bubble.py · transcription.py · translation.py · local_storage.py · s3.py
config/score_dimensions.json   # per-dimension trust status (validated/beta/hidden)
scripts/             # ops/dev utilities (gold_set_eval, import_audio, reprocess_all, …)
frontend/            # Next.js telecaller portal (app/portal, components/portal)
```

## API

All endpoints + exact JSON shapes are in **[BACKEND_INTEGRATION.md](BACKEND_INTEGRATION.md)** — the single
integration guide for the backend team. The headline one:

```
GET /api/calls/{id}/score   → hero Call Score + 4 rings (w/ trends) + breakdown (w/ notes + evidence) + sentiment timeline
```
Interactive docs at `http://localhost:8000/docs`.

## AI provider

**Sarvam AI only** (Indian-language SOTA + data residency). Three API keys are rotated automatically on
credit/rate limits. Models: `saaras:v3` (STT+diarization), `sarvam-105b` (analysis), `mayura:v1` (translation).
Swapping the reasoning model is a config change — see [BACKEND_INTEGRATION.md](BACKEND_INTEGRATION.md).

## Trust, cost & deployment

- **Governance (read before going live):** [GOVERNANCE.md](GOVERNANCE.md) — DPDP consent, no automated adverse
  decisions, evidence requirement, gold-set gate.
- **AI engine audit (2026-09-07):** [docs/AI_ENGINE_AUDIT_2026-09-07.md](docs/AI_ENGINE_AUDIT_2026-09-07.md)
  — scorecard, measured token/latency figures, and the ranked backlog. **Read §3b before deploying a
  prompt change:** the anchored rubric scores harder than the old one, so stored scores and new scores
  are not on the same scale until stored calls are re-analysed.
- **Are the scores trustworthy?** Two separate questions, two harnesses:
  | question | harness |
  |---|---|
  | Is a score *right*? (accuracy vs humans) | `python scripts/gold_set_prepare.py` → label → `python scripts/gold_set_eval.py` |
  | Is a score *stable*? (same call, re-scored) | `python scripts/score_variance.py --usage` |
  A dimension needs both before anyone is coached on it. Every dimension is `beta` until
  `gold_set_eval.py` promotes it (see `config/score_dimensions.json`).
- **Cost:** [COST_ANALYSIS.md](COST_ANALYSIS.md) — STT dominates (~₹45/hr of audio); LLM is a rounding error.
- **Scaling out:** `render.yaml` declares web + worker + Redis; see "Workers" below. `STORAGE_MODE=s3`
  and a managed Postgres are configuration, not code changes.

## Workers

The paid, slow work — transcribe + analyse a recording, rebuild a contact's memory bubble, generate a
pre-call brief — runs as **Celery tasks** (`app/workers/`) on a **Redis** broker. The web process only
enqueues; `processing_jobs` remains the user-visible status the mobile app polls. Queues are per
provider (`stt`, `llm`, `memory`, `translate`, `default`) so a Sarvam outage does not block Gemini work.

**Locally, with Redis** (the production shape):

```bash
export REDIS_URL=redis://localhost:6379/0        # also backs the rate limiter and the brief locks
uvicorn app.main:app --reload                     # web
celery -A app.workers.celery_app worker -Q default,stt,llm,translate,memory -l info   # worker
```

**Without `REDIS_URL`** the app runs Celery in *eager* mode: tasks execute inside the web process
(after the response, so `POST /upload` still returns 202 and the app polls as usual; briefs and
recovery on a small bounded thread pool). This is for development and the test suite only — work
dies with the process and there is no cross-process lock. `STORAGE_MODE=local` also only works in
eager mode or with a volume shared with the worker container.

Tasks are idempotent and acked late (`task_acks_late`, `task_reject_on_worker_lost`), so a worker
that dies mid-job hands it back to the broker rather than losing it; startup `recover_stuck_jobs()`
re-enqueues rows that are explicitly failed or stale for longer than the task time limit. On Render,
`render.yaml` provisions the worker and a Key Value instance and moves `alembic upgrade head` to the
pre-deploy step.

## Runbook: schema, health, errors

- **Schema migrations.** Alembic owns the schema; the app never calls `create_all` (it did until
  2026-09-08, and the combination caused the 2026-09-07 outage described in the `Dockerfile`). The container
  start command runs `alembic upgrade head && uvicorn ...`, so every deploy migrates before it serves and a
  broken migration fails the deploy instead of the site. This is safe only while Render runs **one
  instance**: once the service is scaled beyond that, set `alembic upgrade head` as the service's
  **Pre-Deploy Command** in Render and drop it from the start command, so two instances can never race
  each other applying the same revision.
- **Adding a migration.** Chain it onto the current head (`alembic heads`), guard it with an inspector check
  (see `alembic/versions/aa0t1u2v3w4x_*`), and never create or alter a table from application code.
- **Health.** `GET /health` runs `SELECT 1`: `200 {"status":"ok","db":"ok"}` or
  `503 {"status":"degraded","db":"unreachable"}`. Point Render's health check at it.
- **Errors.** Every response carries an `X-Request-ID` header (an upstream one is honoured, otherwise a
  uuid is minted); a 500 body includes the same `request_id`, so ask the user for it and grep the logs.
  Set `SENTRY_DSN` (and optionally `SENTRY_ENVIRONMENT`, default `production`) to have unhandled
  exceptions reported to Sentry; unset means off.
- **API docs.** `/docs`, `/redoc`, `/openapi.json` are served only when `DEBUG=true`.
- **CI.** `.github/workflows/ci.yml` lints (`ruff`), applies the migrations to a Postgres 16 service
  container in the same shape production has, and runs the test suite on every push and PR.

## License

See [LICENSE](LICENSE).
