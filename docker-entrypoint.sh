#!/bin/sh
set -eu

alembic upgrade head
log_level=$(printf '%s' "${BOOKSYNC_LOG_LEVEL:-info}" | tr '[:upper:]' '[:lower:]')
exec uvicorn booksync.main:create_app --factory --host 0.0.0.0 --port 8000 \
    --log-level "$log_level" --no-proxy-headers
