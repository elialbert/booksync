---
id: 0002
title: Skeleton hardening (review follow-ups from PR #1)
owner: codex (implementer), coordinator: claude
depends-on: 0001
spec: AGENTS.md; review comment on PR #1
branch: task/0002-skeleton-hardening
---

# 0002 — Skeleton hardening

Follow-ups from the cross-vendor review of PR #1, done before real tables
land. Keep each change small; no new features.

## Deliverables

1. **Alembic uses the URL it is given.** `migrations/env.py` should prefer
   `config.get_main_option("sqlalchemy.url")` and fall back to
   `Settings().database_url`. Pass `disable_existing_loggers=False` to
   `fileConfig`. Add a test that runs `alembic upgrade head` programmatically
   against `BOOKSYNC_TEST_DATABASE_URL` (skipped when unset).
2. **The migration template passes ruff.** Fix the import order in
   `migrations/script.py.mako`. Prove it by generating a throwaway revision,
   running ruff on it, then deleting it.
3. **Constraint naming convention.** Give the declarative `Base` a `MetaData`
   with the standard SQLAlchemy naming convention (ix, uq, ck, fk, pk).
4. **Ignore local data.** Add `data/` to `.gitignore` and `.dockerignore`.
5. **Fixed data path under Compose.** Mount the app volume at `/data` and set
   `BOOKSYNC_DATA_DIR=/data` in `compose.yaml`, with no override. Document
   that.
6. **Docker build.** Pin the uv image to a specific version (not `latest`).
   Install dependencies with `uv sync --locked --no-dev --no-install-project`
   before copying `src/`, then install the project, so source edits don't
   bust the dependency layer.
7. **CI hardening.** Add `timeout-minutes: 15` to the `ci` job. Add a step
   that runs `alembic upgrade head` against the service database.
8. **Separate local test database.** Compose's Postgres creates a second
   database, `booksync_test` (via an init script), and the README's
   local-test instructions use it.
9. **Logging.** Make `log_level` case-insensitive, and configure Python
   logging from it in the app factory. Log the caught `SQLAlchemyError` in
   `/readyz` at warning level, without leaking it in the response.
10. **Host port for Postgres:** make it configurable with
    `BOOKSYNC_POSTGRES_PORT`, default 5432, because 5432 is often already
    taken on a development machine.

## Out of scope

Anything else from the review (pinning actions by SHA, TLS docs, the httpx
warning). New features.

## Done when

ruff check, ruff format --check and pytest pass, with the database tests run
against a real Postgres and reported as passing. `docker compose config`
validates. The container builds and `/readyz` answers `ready`.
