FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# psycopg2-binary is used, so no libpq-dev build step is needed; ffmpeg is required by the audio pipeline.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

RUN mkdir -p /app/local_storage

# Render (and most PaaS) inject $PORT; default to 8000 for local/other hosts.
ENV PORT=8000
EXPOSE 8000

# start-period covers the migration step below as well as app boot.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://localhost:%s/health' % os.environ.get('PORT','8000'))" || exit 1

# Migrate, THEN serve.
#
# This used to be uvicorn alone, on the reasoning that Base.metadata.create_all()
# (app/main.py) builds the schema at startup so migrations were only optional
# incremental patches. That reasoning is wrong, and it cost a production outage
# on 2026-09-07: create_all creates missing TABLES but never ALTERs an existing
# one, so a migration that adds a COLUMN is silently never applied. The founder
# dashboard 500'd on every lead query for ~50 minutes with
# `column leads.client_since does not exist`, while alembic simultaneously
# refused to run because create_all had already made the tables it wanted to
# create. Deploying schema-dependent code with no schema step is the bug.
#
# `&&` is deliberate — a failed migration must abort the boot. On Render that
# fails the DEPLOY rather than taking the site down: the previous version keeps
# serving until the migration is fixed. Fail-fast here is the safe direction.
#
# Safe to run on every boot: each migration is guarded by an inspector check
# (see alembic/versions/aa0t1u2v3w4x), so re-running against an up-to-date or
# create_all-drifted database is a no-op.
#
# NOTE: assumes a single instance (Render numInstances=1). If this service is
# ever scaled out, move the migration to a release/pre-deploy step so two
# containers cannot race each other applying the same revision. render.yaml
# already does exactly that (preDeployCommand) and overrides this CMD; the
# migrate-then-serve CMD stays for hosts without a pre-deploy hook (Coolify).
#
# WORKER: the same image runs the Celery worker (app/workers) with the command
# overridden — render.yaml's `leadpilot-worker` service, or on any other host:
#   celery -A app.workers.celery_app worker -Q default,stt,llm,translate,memory --concurrency=4 -l info
# It needs REDIS_URL and the same DATABASE_URL/provider/storage env as the web
# service, and no PORT. Without REDIS_URL the web service runs tasks itself
# (eager mode, dev only).
# scripts/start.sh = the migrate-then-serve above, plus the optional in-container
# Celery worker (RUN_WORKER_IN_WEB=1). Behaviour is unchanged when the flag is unset.
CMD ["sh", "scripts/start.sh"]
