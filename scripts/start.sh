#!/bin/sh
# Container entrypoint: migrate, optionally start an in-container Celery worker,
# then serve.
#
# RUN_WORKER_IN_WEB=1 (+ REDIS_URL) runs the Celery worker AND beat inside this
# same container, next to uvicorn. That is the zero-extra-cost setup for Render:
# background workers have no free plan there, while the web service is already
# paid for. It uses the thread pool (same model as eager mode today, which ran
# tasks in web-process threads) so it fits in a 512 MB instance. Assumes ONE web
# instance: embedded beat (-B) must not run twice. When the load justifies it,
# move to a separate `leadpilot-worker` service (render.yaml) and unset the flag.
set -e

alembic upgrade head

if [ "${RUN_WORKER_IN_WEB:-0}" = "1" ]; then
  if [ -n "${CELERY_BROKER_URL:-}${REDIS_URL:-}" ]; then
    (
      # Supervise: a crashed worker must not leave queued uploads unprocessed
      # while uvicorn keeps answering /health.
      while true; do
        celery -A app.workers.beat worker -B \
          -Q default,stt,llm,translate,memory \
          --pool threads --concurrency "${WORKER_CONCURRENCY:-2}" \
          --schedule /tmp/celerybeat-schedule \
          -l info || true
        echo "start.sh: celery worker exited, restarting in 5s" >&2
        sleep 5
      done
    ) &
  else
    echo "start.sh: RUN_WORKER_IN_WEB=1 but no REDIS_URL/CELERY_BROKER_URL; tasks run eagerly in the web process" >&2
  fi
fi

exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
