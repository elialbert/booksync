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
| `library/` | Book creation from a stored blob, per-user dedup, metadata edits, removal and purge; `serialize_book()`, the one `book.data` shape used by REST, the feed and search | §4, §7.2, §11 |
| `sync/` | `allocate_rev` (per-user counter lock), incremental and snapshot cursors, pull query, push engine (epoch check, lock, payload-hashed `applied_ops`), per-entity merge rules (`rules.py`, pure functions), tombstone pruning, epoch reset | §7–9 |
| `search/` | Indexing worker (polls `book_files.index_state`, records `ts_config`), per-config FTS query and snippet-to-locator mapping | §12 |
| `jobs.py` | Small registry of in-process periodic tasks (created in 0003; later tasks register into it): index sweep, tombstone/op pruning, expired uploads, blob GC | §9, §10.2 |
| `cli.py` | `booksync user add/passwd/disable`, `token add`, `sync prune`, `sync reset-epoch`. The only user-management interface in v1. | §3, §9 |

## Rules that cut across modules

- **Every user-data query filters on `user_id`** from the principal. Other
  users' ids return 404.
- **Every feed mutation goes through `sync/`**: REST edits call the same push
  engine as `/v1/sync/push`, so revisions, `field_meta` and conflict rules have
  exactly one implementation.
- **REST writes are all-or-nothing; push applies per field.** Both call the
  same rules; REST rolls back on any conflict.
- **Merge rules are pure functions** of (current row, op, device) → (new row,
  status). They are unit-tested without a database; the push engine handles
  locking, revs and persistence.
- **Blobs are immutable and shared;** ownership lives in `book_files`.
  Downloads authorize through the user's book, never by hash.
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
