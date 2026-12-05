---
id: 0003
title: API foundation (v1 router, error model, server info, test fixtures)
owner: codex
depends-on: 0002
spec: docs/specs/sync-protocol.md §2, §14, §15; docs/architecture.md
branch: task/0003-api-foundation
---

# 0003 — API foundation

Put the shared plumbing in place so every later task only adds endpoints.

## Deliverables

1. **`/v1` router.** `src/booksync/api/__init__.py` builds an `APIRouter`
   with prefix `/v1`, included by the app factory. `/healthz` and `/readyz`
   stay at the root.
2. **Error model** (`src/booksync/errors.py`): an `ApiError` exception
   carrying `status`, `code`, `title`, `detail`, `errors`; handlers that
   render RFC 9457 `application/problem+json` exactly as §15 shows, for
   `ApiError`, FastAPI `RequestValidationError` (→ 422 `validation_failed`,
   `errors[].path` in dotted/indexed form), `HTTPException` (mapped to the
   nearest code) and unhandled exceptions (→ 500 `internal`, logged, no
   leak of details).
3. **`GET /v1/server`** returning the §14 JSON. `version` comes from package
   metadata; limits come from new `Settings` fields (`max_upload_mb=200`,
   `push_max_ops=500`, `pull_max_limit=1000`, `upload_chunk_size=8388608`,
   `tombstone_retention_days=180`). `features` is an empty list for now.
4. **`Booksync-Client` header parsing** helper (name, version, sync protocol
   int or None). Not enforced yet; just available as a dependency.
5. **Pagination helpers:** opaque `page_token` encode/decode (URL-safe
   base64 of JSON) and a `Page[T]` response schema with `next_page_token`.
6. **OpenAPI** served at `/v1/openapi.json` (and docs at `/v1/docs`).
7. **Test fixtures:** a `db_engine` fixture that runs `alembic upgrade head`
   once per session against `BOOKSYNC_TEST_DATABASE_URL`, per-test isolation
   by **truncating all tables** after each test (not a wrapping transaction:
   later tasks test concurrency across connections), and a `client` fixture
   using the app factory. Skip cleanly when the URL is unset.
8. **Job registry** (`src/booksync/jobs.py`): `register(name, interval,
   func)` plus lifespan start/stop of one asyncio task per job, with
   exceptions logged and the loop continuing. A setting disables jobs in
   tests. No jobs registered yet; 0010–0012 add theirs.

## Out of scope

Auth, any domain tables or endpoints.

## Done when

Tests cover: the job registry runs and stops a dummy job; problem+json shape for a raised `ApiError`, a validation error
and an unhandled exception; `/v1/server` contents; page-token round trip.
`uv run ruff check . && uv run ruff format --check . && uv run pytest` pass,
database tests run against Postgres and reported as passing.
