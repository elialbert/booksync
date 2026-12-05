FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.9.18 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH" \
    BOOKSYNC_DATA_DIR=/data \
    BOOKSYNC_LOG_LEVEL=info

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev

COPY alembic.ini ./
COPY migrations ./migrations
COPY docker-entrypoint.sh ./
RUN useradd --system --create-home booksync \
    && mkdir -p /data \
    && chown booksync:booksync /data

USER booksync
EXPOSE 8000
CMD ["sh", "/app/docker-entrypoint.sh"]
