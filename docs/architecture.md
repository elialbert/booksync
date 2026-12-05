# Architecture

One FastAPI process, one Postgres database, one data directory. No queue
service, no cache, no outbound network calls. The design reference is
[specs/sync-protocol.md](specs/sync-protocol.md); section numbers below refer
to it.

```text
 iOS reader ─┐                    ┌─ api/ routers (/v1) ──┐
 scripts    ─┼─ HTTPS, Bearer ───▶│  auth deps, problems  │
 agents     ─┘                    └──────────┬────────────┘
                                             │
        ┌──────────────┬──────────────┬──────┴───────┬──────────────┐
        ▼              ▼              ▼              ▼              ▼
     auth/         library/        sync/          search/        epub/
  users, tokens   books, files,   revisions,     indexer job,   validate, OPF
  devices         dedup           pull, push,    query          metadata, cover,
                                  merge rules,                  text extraction
                                  pruning
        │              │              │              │              │
        └──────────────┴───────┬──────┴──────────────┴──────────────┘
                               ▼
                  db.py (SQLAlchemy 2, Alembic)   storage/ (blobs on disk)
                         Postgres                 <data_dir>/blobs, uploads
```

## Modules (under `src/booksync/`)

| Module | Responsibility | Spec |
| --- | --- | --- |
| `main.py` | App factory, lifespan (engine, background jobs), router registration | – |
| `config.py` | `Settings` (`BOOKSYNC_*`): database, data dir, limits, retention | §14 limits |
| `db.py`, `models/` | Declarative base and ORM models; Alembic migrations in `migrations/` | §5 |
| `errors.py` | Problem+json exceptions and handlers; stable `code`s | §15 |
| `api/` | Thin routers: `server`, `auth`, `devices`, `tokens`, `books`, `uploads`, `sync`, `annotations`, `search`. Validation via Pydantic schemas in `api/schemas/`; no business logic | §2, §11 |
| `auth/` | Argon2id passwords, token minting and hashing, `current_principal` dependency (user, device, token kind, scopes; rejects disabled users), trusted-proxy-aware login rate limit | §3 |
| `storage/` | Content-addressed blob store: streaming write + hash to temp, atomic rename, open for range reads, GC of unreferenced blobs, upload scratch files | §10 |
| `epub/` | One safe zip reader (entry count, path checks, streaming decompressed-size cap) used by everything below; `defusedxml` OPF/container parsing, metadata, raster-only cover, spine text extraction | §10.1, §12 |
| `library/` | The shared household library: book creation from a stored blob, library-wide dedup (checked under the `sync_state` lock), metadata edits, removal and purge; `serialize_book()`, the one `book.data` shape used by REST, the feed and search | §4, §7.2, §11 |
| `sync/` | `allocate_rev` (the one server-wide counter lock), incremental and snapshot cursors, pull query (all books plus the caller's own rows), push engine (epoch check, lock, payload-hashed `applied_ops`), per-entity merge rules (`rules.py`, pure functions), tombstone pruning, epoch reset | §7–9 |
| `search/` | Indexing worker (polls `book_files.index_state`), one `english`-config FTS query over the library and snippet-to-locator mapping | §12 |
| `jobs.py` | Small registry of in-process periodic tasks (created in 0003; later tasks register into it): index sweep, tombstone/op pruning, expired uploads, blob GC | §9, §10.2 |
| `cli.py` | `booksync user add/passwd/disable`, `token add`, `sync prune`, `sync reset-epoch`. The only user-management interface in v1. | §3, §9 |

## Rules that cut across modules

- **One shared library, per-user reading state.** Library tables (`blobs`,
  `books`, `book_files`, `book_text`) have no `user_id`; any authenticated
  user reads them and any `write` token changes them. Every query on a
  per-user table (devices, tokens, positions, device positions, book states, annotations,
  applied ops, uploads) filters on `user_id` from the principal; other
  users' ids return 404.
- **One revision counter for the server**, not per user, so shared book
  changes and each user's own changes share one ordered feed and cursor.
- **Every feed mutation goes through `sync/`**: REST edits call the same push
  engine as `/v1/sync/push`, so revisions, `field_meta` and conflict rules have
  exactly one implementation.
- **REST writes are all-or-nothing; push applies per field.** Both call the
  same rules; REST rolls back on any conflict.
- **Merge rules are pure functions** of (current row, op, device) → (new row,
  status). They are unit-tested without a database; the push engine handles
  locking, revs and persistence.
- **Blobs are immutable;** `book_files` maps them to library books.
  Downloads go through a `book_id`, never by hash.
- **Background work runs in-process** (asyncio tasks started in the lifespan)
  and is idempotent, so a restart just re-sweeps. Nothing requires a second
  container.

## Phase 2 task map

| Task | Modules |
| --- | --- |
| 0003 API foundation | `api/`, `errors.py`, `jobs.py` registry, test fixtures |
| 0004 Users, login, device tokens | `auth/`, `models/`, `cli.py` |
| 0005 Device and API-token management | `api/devices`, `api/tokens`, `auth/` |
| 0006 Blob store, upload, download, dedup | `storage/`, `library/`, `epub/` (validation), `sync/` (`allocate_rev`) |
| 0007 EPUB metadata and covers | `epub/`, `library/` |
| 0008 Change feed: pull, push, positions | `sync/`, `api/sync` |
| 0009 Annotations, book metadata ops, REST | `sync/rules`, `api/annotations`, `api/books` |
| 0010 Tombstone pruning, cursor expiry, convergence harness | `sync/`, `jobs.py`, `cli.py`, `tests/` |
| 0011 Full-text search | `epub/` (text), `search/`, `jobs.py` |
| 0012 Resumable uploads | `api/uploads`, `storage/`, `jobs.py` |
