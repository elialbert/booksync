# booksync

The self-hosted server for a free, open-source alternative to the Kindle
ecosystem: book storage, plus sync of reading positions, highlights, notes and
bookmarks for a native iOS reader. The server skeleton currently provides
health and database readiness endpoints; reader features will follow.

## Run with Docker Compose

Copy `.env.example` to `.env`, then run:

```sh
docker compose up --build -d
curl http://localhost:8000/healthz
curl http://localhost:8000/readyz
```

The app runs migrations before starting on port 8000. PostgreSQL and app data
use named volumes. Compose fixes the app's data directory and volume mount at
`/data`; `BOOKSYNC_DATA_DIR` cannot override this under Compose.
The example credentials are for development: change both
`BOOKSYNC_POSTGRES_PASSWORD` and the password in `BOOKSYNC_DATABASE_URL` for
your deployment. URL-encode special characters in the URL's password.
`docker compose down` stops the services while keeping their data.
The database binds to localhost port 5432. Set `BOOKSYNC_POSTGRES_PORT` in
`.env` (for example, `55432`) if that host port is already in use; the database
still listens on port 5432 inside Compose.

## Local development and tests

Install [uv](https://docs.astral.sh/uv/), then run:

```sh
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

Tests requiring PostgreSQL skip unless `BOOKSYNC_TEST_DATABASE_URL` is set.
To include them, start the database and run:

```sh
docker compose up -d db
BOOKSYNC_TEST_DATABASE_URL=postgresql+psycopg://booksync:booksync@localhost:5432/booksync_test uv run pytest
```

The Postgres init script creates a separate `booksync_test` database on the
first start with an empty volume. For an existing volume, create it once with
`docker compose exec db createdb -U booksync booksync_test`.
The `booksync_test` database is for development and is harmless in deployments.
Adjust local URLs if you changed the database password or
`BOOKSYNC_POSTGRES_PORT`. To run the app locally against the application database:

```sh
export BOOKSYNC_DATABASE_URL=postgresql+psycopg://booksync:booksync@localhost:5432/booksync
uv run alembic upgrade head
uv run uvicorn booksync.main:create_app --factory --reload
```

The Python app reads `BOOKSYNC_DATABASE_URL`, `BOOKSYNC_DATA_DIR` (default
`data` locally), and `BOOKSYNC_LOG_LEVEL` (default `info`, case-insensitive) from
the environment. The app configures Python logging with this level.
Docker Compose loads `.env` for interpolation; local Python commands use
exported environment variables. Pass `--log-level` to uvicorn for local log
verbosity.

Design: [docs/architecture.md](docs/architecture.md) and the sync protocol
spec, [docs/specs/sync-protocol.md](docs/specs/sync-protocol.md).

Built largely by coding agents; see [AGENTS.md](AGENTS.md) for how.

MIT licensed.
