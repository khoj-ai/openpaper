#!/bin/bash

# Start Celery worker with health monitoring
echo "Starting Celery worker..."
source .venv/bin/activate

# Start worker with additional flags. exec makes Celery PID 1 so SIGTERM
# triggers warm shutdown instead of stopping at the wrapper shell.
exec python -m celery --app src.celery_app worker \
    --loglevel=info \
    --concurrency="${CELERY_CONCURRENCY:-2}" \
    --queues=pdf_processing,user_processing,zotero_sync \
    --max-tasks-per-child=1000 \
    --without-gossip \
    --without-mingle \
    --without-heartbeat \
    --time-limit=300 \
    --soft-time-limit=240
