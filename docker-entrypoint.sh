#!/bin/sh
set -eu

alembic upgrade head
exec uvicorn booksync.main:create_app --factory --host 0.0.0.0 --port 8000 \
    --log-level "${BOOKSYNC_LOG_LEVEL:-info}"
