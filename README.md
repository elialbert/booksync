# Shpindex

<img src="docs/brand/spool-512.png" alt="Shpindex spool mark" width="96" height="96">

Shpindex (formerly booksync) is a small self-hosted sync server for ebooks,
reading positions, highlights, notes and bookmarks. It stores your library,
provides full-text search, and exposes a web UI and an API for clients and agents.

It belongs with [Shpindle](https://github.com/elialbert/shpindle), Eli's iOS
reader fork of VReader, built on Readium. Your books and reading state live on
a server you run, with no vendor account and no telemetry. Reading positions
can follow you between devices, and a household can share a library. The shared
spindle mark ties the reader to the server that keeps its library and state.
**Shpindle's sync client is still planned, not built.** Upstream VReader does
not provide this kind of self-hosted sync.

**Status:** public, but built for Eli's personal use right now. There are no
stability promises, and the protocol may change.

The Python package, CLI, environment variables and deployment identifiers still
use `booksync` internally for compatibility with existing installs and clients.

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

## Kindle imports

Both API upload paths and the web picker accept EPUB, MOBI, AZW and AZW3.
Formats are detected from bytes. Kindle files are converted automatically by
Calibre's `ebook-convert` (a separate GPLv3 process; Shpindex remains MIT).
The image pins the official Calibre 9.20.0 bundle and its SHA-256 for amd64
and arm64.
DRM-protected or corrupt files cannot be converted. Clients always download
the EPUB; original Kindle bytes are retained for deduplication and purged with
the book, with no original download endpoint. Re-uploading an original preserves
the first EPUB rendition so locators and annotations remain valid.

Compose starts a non-root `converter` service without a network, secrets or
access to app data. It shares only a size-capped tmpfs spool with the app;
output is copied into private storage before validation. Conversion concurrency
is fixed at 1: a higher `BOOKSYNC_CONVERT_CONCURRENCY` is clamped with a warning,
because a compromised parser could read other jobs in the spool. The app and CLI
imports take turns through a lock file in the data directory, so they must share
it. An upload that cannot get a turn within a second returns `503`; an import
waits longer. The worker refuses connections from inside its own PID namespace,
so a parser cannot queue jobs for itself; the app must not share that namespace.
The spool directory must be used for nothing else, as its other contents are
deleted. The process timeout is
`BOOKSYNC_CONVERT_TIMEOUT_S` (120 seconds), and the shared spool cap is
`BOOKSYNC_CONVERT_SPOOL_MB` (1024 MiB). Output is also bounded by
`BOOKSYNC_MAX_UPLOAD_MB`. A full spool returns `503`; conversion failures return
`422 conversion_failed`. Calibre missing returns `422 unsupported_format`.

Single-container or direct Uvicorn runs need a separately isolated converter
with its spool mounted at `BOOKSYNC_CONVERT_SPOOL_DIR` (default
`/var/lib/shpindex/convert`). Without its Unix socket, Kindle uploads return
`422 conversion_failed`; there is no local conversion fallback. EPUB uploads
continue to work. `BOOKSYNC_APP_PORT` changes Compose's app host port.

## Bulk import

Import a local folder of DRM-free EPUB/MOBI/AZW/AZW3 books directly from the
CLI into a user's library:

```sh
booksync books import /path/to/books --user eli --dry-run --report import-report.md
booksync books import /path/to/books --user eli --report import-report.json
```

The importer walks the directory recursively, detects formats by magic bytes
(skipping non-book files), cleans extracted metadata and author names, and sends
each book through the same validation, conversion (via the `converter` sidecar),
and blob-dedupe path as an HTTP upload. Byte-identical files and duplicates with
the same normalized `(title, first-author surname)` are grouped before import,
preferring native EPUB over Kindle, then a copy with an ISBN, then the larger
file. Books already in the user's library are skipped, so re-running the same
import is idempotent. Bad files are logged in the report without aborting the
batch. `--report` writes JSON for `.json` paths and Markdown otherwise.

An EPUB that fails validation is rewritten once through the converter and, if the
result is valid and titled, imported and reported as `repaired` (`--dry-run` only
reports the failed check). A re-run recognizes a repaired book by title and author.
If the converter is unavailable, that file fails and later conversions and repairs
are reported as skipped; run the import again to retry them.

## Users and login

Create users with the local CLI; there is no user-management HTTP API:

```sh
docker compose exec app booksync user add eli
docker compose exec app booksync user passwd eli
docker compose exec app booksync user disable eli
docker compose exec app booksync user enable eli
```

`add` and `passwd` prompt for the password and confirmation without echoing.
For automation, append `--password-stdin` and pipe one password line through
`docker compose exec -T app booksync user add eli --password-stdin`.
Passwords must be nonempty and at most 4096 characters; usernames are
case-insensitive, at most 255 characters, and cannot start or end with whitespace.
Keep passwords out of shell
arguments and history. Disabling a user blocks login and existing tokens;
enabling restores access to tokens that remain valid. Changing a password
does not revoke existing tokens.

Clients log in with `POST /v1/auth/login` (username, password and device info),
use the returned bearer token with `GET /v1/me`, and revoke the calling token
with `POST /v1/auth/logout`. See the protocol spec for request/response shapes.

## Web UI

Open `http://localhost:8000/web/` (or your server's address plus `/web/`) and
log in with a username and password created by the CLI above. The UI lets you
browse and search the library, edit, upload, download, remove and permanently
delete books, review and delete your highlights and notes, see reading
positions, manage devices and API tokens, and see your team and toggle sharing.
Serve it over HTTPS in production (see Reverse proxies) so the session cookie is
marked `Secure`. Design notes are in section 20 of the protocol spec.

## Agent CLI

`shpindex-agent` pins and evicts books on a phone through an agent token; see
[docs/agent-cli.md](docs/agent-cli.md).

## Reverse proxies

Use HTTPS for deployments outside a trusted LAN. Login permits 10 failed
attempts per rolling 10 minutes, independently per username and per client IP
(IPv6 clients share a budget per /64 subnet). In-flight attempts reserve that
budget until verification finishes; successful logins release their reservation.
Further attempts receive `429 rate_limited` with a `Retry-After` in seconds.
At most two password checks run concurrently; requests arriving when both slots
are busy receive `429` with `Retry-After: 1` without waiting for a password check.
The bounded limiter is in memory in one app process; restarting clears it.

`BOOKSYNC_TRUSTED_PROXIES` defaults to `[]`: forwarded headers are ignored.
Behind a reverse proxy, set it to a JSON array of that proxy's IPs or CIDRs,
for example `BOOKSYNC_TRUSTED_PROXIES=["172.20.0.2", "2001:db8::2/128"]` in
`.env`. Trust only your proxy addresses. Configure the proxy to replace or
append the actual client IP to `X-Forwarded-For`. The app walks the chain
from the peer right to left, skipping trusted proxies and choosing the first
untrusted address; malformed chains fall back to the peer. This lets clients
behind the proxy have separate IP budgets without trusting client-supplied
addresses.

The container disables Uvicorn's proxy-header rewriting so the app can check
the actual peer. When running Uvicorn directly behind a proxy, also pass
`--no-proxy-headers` and set `BOOKSYNC_TRUSTED_PROXIES` in the app environment.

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
`BOOKSYNC_MAX_REQUEST_BODY_BYTES` defaults to 4194304 (4 MiB) for ordinary
requests, including JSON and web forms. Requests over this bound return 413
before parsing, without draining oversized bodies. Streaming book uploads and
resumable chunks retain their separate upload/chunk limits. Large sync batches
must be split to fit; route-specific smaller limits continue to apply.
Web uploads must send the `csrf` form field before the `file` part (the built-in
form already does), so invalid tokens are rejected before receiving the file.

Docker Compose loads `.env` for interpolation; local Python commands use
exported environment variables. Pass `--log-level` to uvicorn for local log
verbosity.

Design: [docs/architecture.md](docs/architecture.md) and the sync protocol
spec, [docs/specs/sync-protocol.md](docs/specs/sync-protocol.md).

Built largely by coding agents; see [AGENTS.md](AGENTS.md) for how.

MIT licensed.
