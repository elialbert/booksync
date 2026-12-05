---
id: 0001
title: Server skeleton
owner: codex (implementer), coordinator: claude
depends-on: none
spec: AGENTS.md (Stack, Tests)
branch: task/0001-server-skeleton
---

# 0001 — Server skeleton

Stand up an empty but production-shaped FastAPI service, so later tasks only
add features. No sync, book or auth logic yet.

## Deliverables

1. **Project:** `pyproject.toml` managed with `uv` (Python 3.13), with a
   committed `uv.lock`. The package lives at `src/booksync/`. Dependencies:
   fastapi, uvicorn, sqlalchemy 2.x, psycopg 3 (binary), alembic,
   pydantic-settings. Dev dependencies: pytest, httpx, ruff.
2. **Config:** `src/booksync/config.py`, a pydantic-settings `Settings` class
   with the `BOOKSYNC_` prefix. Fields: `database_url`, `data_dir` (where
   books and covers will live) and `log_level`. Add `.env.example`.
3. **App:** an app factory in `src/booksync/main.py`.
   - `GET /healthz` returns `{"status": "ok"}` without touching the database.
   - `GET /readyz` runs `SELECT 1` and returns 200 `{"status": "ready"}`, or
     503 if the database is unreachable.
4. **Database:** `src/booksync/db.py` with a sync SQLAlchemy engine and a
   session dependency. Configure Alembic (`alembic.ini`, `migrations/`) to
   read the URL from `Settings`, with one empty baseline revision.
5. **Container:** a `Dockerfile` (python:3.13-slim, uv, non-root user) that
   runs migrations, then uvicorn. A `compose.yaml` with `db` (postgres:17,
   named volume, healthcheck) and `app` (depends on a healthy `db`, mounts a
   named volume at `data_dir`, port 8000).
6. **Tests:** `tests/` covering `/healthz`, `/readyz` happy path against a
   real database, `/readyz` returning 503 with a bad URL, and settings
   loading from the environment. Database tests read
   `BOOKSYNC_TEST_DATABASE_URL` and skip cleanly when it is unset.
7. **CI:** `.github/workflows/ci.yml` with a single job whose id is **`ci`**.
   It runs on `pull_request` and on `push` to `main`, uses ubuntu-latest and
   a `postgres:17` service container, installs uv, and runs
   `ruff check`, `ruff format --check`, and `pytest` with
   `BOOKSYNC_TEST_DATABASE_URL` set. Use `pull_request`, never
   `pull_request_target`.
8. **README.md:** a short section on running it with Docker Compose and on
   running the tests locally.

## Out of scope

Auth, users, books, sync, search, any domain tables. Don't add other
dependencies without saying why in your report.

## Done when

`uv run ruff check . && uv run ruff format --check . && uv run pytest`
passes locally. The database tests either pass against a local Postgres or
skip, and your report says which. `docker compose config` validates.
