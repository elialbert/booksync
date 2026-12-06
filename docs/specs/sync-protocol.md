# Sync protocol and server data model (v1)

Status: **draft**; owner decisions recorded 2026-12-05 (§18). Protocol
version: `sync_protocol = 1`, HTTP API `/v1`.

This is the contract between booksync and its clients: the iOS reader (a
VReader fork on Readium), scripts and AI agents. It is written to be
implemented directly. Where it says MUST, tests should check it.

Contents: [1 Principles](#1-principles) ·
[2 Conventions](#2-conventions) · [3 Identities and auth](#3-identities-and-auth) ·
[4 Book identity](#4-book-identity) · [5 Data model](#5-data-model) ·
[6 Locators](#6-locators) · [7 Change feed](#7-change-feed) ·
[8 Conflict rules](#8-conflict-rules) · [9 Tombstones and full resync](#9-tombstones-and-full-resync) ·
[10 Book transfer](#10-book-upload-and-download) · [11 Library REST API](#11-library-and-annotation-rest-api) ·
[12 Search](#12-search) · [13 Later phases](#13-later-phases-sketch) ·
[14 Versioning](#14-api-versioning) · [15 Errors](#15-error-model) ·
[16 Client obligations](#16-client-obligations) · [17 VReader pitfalls](#17-vreader-pitfalls-and-how-this-design-avoids-them) ·
[18 Decisions](#18-decisions) ·
[19 Changes after review](#19-changes-after-review)

## 1. Principles

| Principle | Consequence |
| --- | --- |
| Offline-first client | The client's local store is authoritative for reading. Sync is a background reconciliation, never on the reading path. |
| The server orders, clocks don't | Every accepted change gets a **server revision** (`rev`) from one server-wide counter. Ordering and conflict detection use `rev` and `base_rev` preconditions. Client timestamps are stored for display only. |
| Stable identities | Rows are keyed by UUIDs (annotations: client-generated) or by `(user, book)` (positions, book states). Nothing mutable is keyed by a locator or locator hash. |
| Lossless | Readium Locator JSON is stored verbatim. Client-specific extras ride in an opaque `client_data` object that the server round-trips untouched. |
| Idempotent writes | Every push op carries a client `op_id`. Replays return the stored result. |
| Small and boring | Postgres, files on disk, one process. No queue service, no CRDT library. |

## 2. Conventions

| Item | Rule |
| --- | --- |
| Base path | `/v1`. Unauthenticated: `GET /v1/server`, `POST /v1/auth/login`, `/healthz`, `/readyz`. |
| Auth | `Authorization: Bearer <token>` on everything else. |
| IDs | UUIDs, stored as native `uuid`. Input is accepted in any case (Swift's `uuidString` is uppercase); output is always lowercase, including inside JSONB such as `field_meta`. |
| Times | RFC 3339 UTC with `Z`, server-generated unless the field name starts with `client_`. |
| Revisions | JSON integers (`rev`, `base_rev`, `head_rev`). |
| Cursors / page tokens | Opaque strings. Clients store and echo them; never parse. |
| Lists | `?limit=` (default 100, max 500) and `?page_token=`; responses carry `next_page_token` (null at end). |
| Unknown request fields | Ignored except sync operations and library/annotation REST write bodies (§7.3). Unknown response fields: clients MUST ignore. |
| Content types | `application/json`; errors `application/problem+json`; books `application/epub+zip`. |
| Client identification | Clients SHOULD send `Booksync-Client: <name>/<version> (sync <n>)`, e.g. `vreader-ios/0.4.0 (sync 1)`. |

## 3. Identities and auth

### 3.1 Entities

| Entity | Notes |
| --- | --- |
| **User** | A member of the household. A server may have several; they share one library (§4) and each has their own devices, tokens, positions, book states (`favorite`), annotations and (later) reading sessions. No self-registration and no user-management API in v1: users are created with the CLI (`booksync user add <name>`). A user with `disabled_at` set cannot log in, and all their tokens get `401 user_disabled`. |
| **Device** | One install of a client, or one agent/script identity. Every token is bound to exactly one device, so every write has a `device_id`. |
| **Token** | Opaque bearer secret, `bks_` + 32 random bytes base32 (no padding). The server stores only `sha256(token)` and an 8-char display prefix. Long-lived, revocable, optional expiry. No JWT, no refresh tokens. |

Token kinds and scopes:

| Kind | Created by | Default scopes | Device |
| --- | --- | --- | --- |
| `device` | `POST /v1/auth/login` | `read write` | the logging-in device (created or reused) |
| `api` | `POST /v1/tokens`, or CLI `booksync token add <user> <name>` | `read` (opt-in `write`) | a new device row with `platform: "agent"` |

Scopes: `read` (all GETs and pulls) and `write` (push, upload, PATCH/DELETE).
`write` covers the whole shared library: any user can add a book, edit its
metadata, remove or purge it (household trust; no per-book permissions).
**Credential management** (`POST /v1/tokens`, `DELETE /v1/tokens/{id}`,
`PATCH`/`DELETE /v1/devices/{id}`) and **book purge**
(`DELETE /v1/books/{id}?purge=true`) additionally require a `device`-kind
token, so a leaked agent token cannot mint tokens, revoke the user's phone,
or irreversibly delete every user's annotations on a book. Agent tokens with
`write` can still remove (reversibly).

### 3.2 Native app flow

1. `GET /v1/server` to show the server name and check `sync_protocol` compatibility.
2. `POST /v1/auth/login` with username, password and device info. If the app
   kept a `device_id` from a previous login to this server and user, it sends
   it to reuse the device row (its earlier tokens stay valid until revoked).
3. Store the token in the Keychain, keyed by server URL + user id.
4. On `401 invalid_token` / `token_revoked`: stop syncing, keep local data,
   prompt for login.

```http
POST /v1/auth/login
{
  "username": "eli",
  "password": "correct horse battery staple",
  "device": {"id": null, "name": "Eli's iPhone", "platform": "ios", "client_version": "vreader-ios/0.4.0"}
}

200 OK
{
  "token": "bks_6Q2M3W5XK7Y4ZP8R…",
  "token_id": "0b3e…",
  "device_id": "5f0c9a3e-1d2b-4c7e-9f00-3a1b2c3d4e5f",
  "user": {"id": "a1d2…", "username": "eli"},
  "scopes": ["read", "write"]
}
```

Login is rate-limited (default 10 failures per 10 min per username and per
client IP; `429 rate_limited`). The client IP is taken from
`X-Forwarded-For` only when the peer is in `BOOKSYNC_TRUSTED_PROXIES`
(otherwise one bad login behind a reverse proxy would lock out the
household); the in-memory limiter map is bounded and evicts old entries.
Passwords are hashed with Argon2id.
`POST /v1/auth/logout` revokes the calling token. `GET /v1/me` returns the
user, device and scopes of the calling token.

### 3.3 Agent flow

```http
POST /v1/tokens            (device token with write scope)
{"name": "reading-notes agent", "scopes": ["read"], "expires_at": null}

201 Created
{"id": "c9…", "token": "bks_…", "prefix": "bks_6Q2M", "device_id": "77…", "scopes": ["read"], "expires_at": null}
```

The secret is returned once. `GET /v1/tokens` lists all the user's tokens,
device and api kinds, without secrets, so a single stale device token can be
revoked with `DELETE /v1/tokens/{id}`.

### 3.4 Devices

`GET /v1/devices` → `[{id, name, platform, client_version, created_at, last_seen_at, last_pull_rev, revoked_at, current: bool}]`.
`PATCH /v1/devices/{id}` renames. `DELETE /v1/devices/{id}` revokes the device
and all its tokens; its history (positions, authored annotations) remains.

## 4. Book identity

| Concept | Definition |
| --- | --- |
| **Blob** | Exact bytes, identified by `sha256` (64 lowercase hex) + `size`. Stored once on disk, content-addressed. |
| **Fingerprint** | `epub:<sha256>:<size>`, identical to VReader's `DocumentFingerprint.canonicalKey` for EPUBs, so the client can match local books without new code. |
| **Library** | The server's one shared household library. Books, their files and blobs, covers, metadata (including `tags` and `removed`) and full-text search are shared by every user. Positions (with `device_positions` and position offers), book states (`favorite`), annotations and reading sessions are per user. |
| **Book** | A *logical* book: a library entry with metadata, tags and files, shared by all users, on which each user has their own position and annotations. Server-assigned UUID `book_id`. |
| **Book file** | A rendition of a book: `(book_id, role, blob)`. v1 has exactly one role, `epub` (the bytes clients read). Future roles: `original` (e.g. MOBI before server-side conversion), alternative EPUB editions. |

Rules:

- **Dedup is library-wide by EPUB sha256.** Uploading bytes the library
  already has, whoever uploaded them, returns the existing book (`200`,
  `"deduplicated": true`); a second user's upload of the same file is the
  same book. If it was removed, it is un-removed as an ordinary
  `removed=false` write: new `rev` and `field_meta.removed` updated, so every
  device pulls the change. Two devices (of one user or of two) importing the
  same file offline converge on one `book_id`.
- **Skipping an upload by hash is fine.** Every user can already read every
  book, so knowing a hash grants nothing new (§10.2 `exists`).
- **Different bytes = different book** in v1, even for the same title
  (Q3, §18).
- Positions and annotations record `file_sha256`, the rendition they were made
  against, so a later rendition change can be detected and re-anchored by text
  quote.
- Clients refer to books by `book_id`. Push ops may instead give
  `"book": {"sha256": "…"}`; the server resolves it in the library. If the
  library has no such book yet, the op returns `retry` with `book_not_found`
  (upload first). A `book_id` that doesn't resolve returns `gone`: a client
  can only hold a server-assigned id the server once issued, so the book was
  purged.

## 5. Data model

Postgres. **Per-user tables** (`devices`, `tokens`, `positions`,
`device_positions`, `book_states`, `annotations`, `applied_ops`, `uploads`) carry `user_id`
and every query on them filters on it. **Library tables** (`blobs`, `books`,
`book_files`, `book_text`) have no `user_id`: every user sees the same rows.
`rev` columns come from the server's single counter (section 7.1), so
revisions are unique and totally ordered across tables and users.

| Table | Key columns | Notes |
| --- | --- | --- |
| `users` | `id uuid PK`, `username text UNIQUE` (case-insensitive), `password_hash`, `created_at`, `disabled_at` | |
| `sync_state` | `id smallint PK CHECK (id = 1)`, `head_rev bigint`, `min_valid_rev bigint`, `epoch text` | Exactly one row, created by the migration: the server-wide revision counter and lock. `epoch` is random, regenerated by `booksync sync reset-epoch` after a database restore. |
| `devices` | `id uuid PK`, `user_id`, `name`, `platform` (`ios`, `android`, `web`, `agent`, `other`), `client_version`, `created_at`, `last_seen_at`, `last_pull_rev`, `revoked_at` | |
| `tokens` | `id uuid PK`, `user_id`, `device_id`, `kind`, `name`, `scopes text[]`, `token_hash bytea UNIQUE`, `prefix`, `created_at`, `last_used_at`, `expires_at`, `revoked_at` | |
| `blobs` | `sha256 char(64) PK`, `size bigint`, `media_type`, `created_at` | Path derived: `<data_dir>/blobs/ab/cd/<sha256>`. |
| `books` | `id uuid PK`, `rev`, `title`, `sort_title`, `authors jsonb` (list of `{name, sort_name?, role?}`), `language`, `publisher`, `published`, `description`, `series`, `series_index numeric`, `identifiers jsonb`, `tags text[]`, `removed_at`, `cover_sha256 → blobs`, `field_meta jsonb`, `created_at`, `updated_at`, `purged_at` | Metadata initially extracted from the OPF; user edits overwrite. `purged_at` set = tombstone. Index `(rev)`. |
| `book_files` | `id uuid PK`, `book_id`, `role`, `blob_sha256`, `filename`, `created_at`, `index_state` (`pending`, `ready`, `failed`, `skipped`) | `UNIQUE (blob_sha256)` gives library-wide dedup. |
| `positions` | PK `(user_id, book_id)`, `rev`, `locator jsonb`, `total_progression double`, `file_sha256`, `device_id`, `client_time`, `updated_at`, `deleted_at` | The current position. **Keyed by book, never by locator.** Index `(user_id, rev)`. |
| `device_positions` | PK `(user_id, book_id, device_id)`, `locator jsonb`, `total_progression`, `file_sha256`, `client_time`, `received_at` | Last position each device reported, applied or not. Feeds the "furthest read / other device" UI. Not in the feed. |
| `book_states` | PK `(user_id, book_id)`, `rev`, `favorite bool`, `field_meta jsonb`, `updated_at`, `deleted_at` | The user's own flags on a shared book; v1 has only `favorite`. Created on first write; no row = defaults. `deleted_at` set = tombstone (purge only). Index `(user_id, rev)`. |
| `annotations` | PK `(user_id, id)` with client-generated `id uuid`, `book_id`, `kind` (`highlight`, `note`, `bookmark`), `rev`, `locator jsonb`, `total_progression`, `file_sha256`, `color`, `style`, `note text`, `title`, `client_data jsonb`, `field_meta jsonb`, `created_device_id`, `client_created_at`, `created_at`, `updated_at`, `deleted_at` | One table for all three kinds. `deleted_at` set = tombstone (payload columns nulled). Index `(user_id, rev)`, `(user_id, book_id)`, `(book_id)` (cross-user purge). |
| `applied_ops` | PK `(user_id, op_id)`, `payload_hash bytea`, `rev`, `result jsonb`, `created_at` | Push idempotency; decided outcomes only (§7.3). Pruned after 30 days. |
| `book_text` | PK `(blob_sha256, seq)`, FK `blob_sha256 → blobs ON DELETE CASCADE`, `spine_index`, `href`, `char_start`, `text`, `tsv tsvector` | Search chunks, per blob. `tsv` is `to_tsvector('english', text)` (a stored generated column is fine). GIN index on `tsv`. |
| `uploads` | `id uuid PK`, `user_id`, `sha256`, `size`, `offset`, `filename`, `expires_at`, `created_at` | Resumable uploads in progress; partial bytes in `<data_dir>/uploads/<id>`. |

`field_meta` holds per-field provenance for merge:
`{"note": {"rev": 1043, "device": "5f0c…"}, "color": {"rev": 1012, "device": "77…"}}`.

- **Annotations:** on creation, every provided field gets
  `{rev: <creation rev>, device: <creating device>}`.
- **Books and book states:** metadata extracted from the OPF, and a book
  state's defaults, get no entry. **A field with no
  entry counts as `rev 0`**, so the first user edit of any extracted field
  never conflicts. Every edit records `{rev, device}`.

Mutable kinds per annotation field:

| Field | highlight | note | bookmark |
| --- | --- | --- | --- |
| `locator` | required (selection, with `text.highlight`) | required | required (position) |
| `color`, `style` | open strings ≤ 32 chars: named (`yellow`) or legacy hex (`#f0d25a`); `style` optional (e.g. `underline`) | – | – |
| `note` | optional attached note, ≤ 64 KiB | required text, ≤ 64 KiB | – |
| `title` | – | – | optional |
| `client_data` | opaque, ≤ 16 KiB | same | same |

`kind`, `book_id` and `client_created_at` are immutable after creation
(`rejected`, `immutable_field`); resubmitting the same value is allowed.
Annotation titles and shared book short text (title, series, language, author
names/sort names/roles, and individual tags) are limited to 1024 characters;
shared book descriptions are limited to 64 KiB of UTF-8 text.

## 6. Locators

Positions and annotation locations are **Readium Locator JSON** (Readium
Swift/Kotlin toolkit 3.x shape), stored verbatim in JSONB.

```json
{
  "href": "OEBPS/chapter09.xhtml",
  "type": "application/xhtml+xml",
  "title": "Chapter 9",
  "locations": {"progression": 0.4213, "totalProgression": 0.5131, "position": 212,
                "partialCfi": "/4/2/14,/1:0,/1:57"},
  "text": {"before": "the lamps were lit and ", "highlight": "nobody spoke of the war", "after": " again until spring."}
}
```

Server validation (reject with `422 invalid_locator`):

| Field | Rule |
| --- | --- |
| whole object | JSON object ≤ 16 KiB |
| `href` | non-empty string, container-root-relative path as in the EPUB zip, no leading `/`, no scheme |
| `type` | if present: string. Clients SHOULD send it; VReader's bookmarks and notes don't carry one today. |
| `locations.progression`, `locations.totalProgression` | if present: finite number in `[0, 1]` |
| `locations.position` | if present: integer ≥ 1 |
| `text.*` | if present: strings ≤ 4 KiB each |

The server never hashes a locator and never uses one as a key. It copies
`locations.totalProgression` into the `total_progression` column for sorting
and "furthest read". It does not interpret CFI or `domRange`; those are
platform-local hints. **Cross-device resume and re-anchoring use `href` +
`progression` + `text`** (VReader's own decision for CFI). Highlights MUST
carry `text.highlight` and SHOULD carry `text.before`/`text.after`.

Client-only envelope data (for example VReader's `VReaderLocator` fields or a
DOM-range `anchorData`) goes in the entity's `client_data`, which the server
returns byte-for-byte equivalent JSON.

## 7. Change feed

### 7.1 Revisions

- `sync_state.head_rev` is the server's one counter, shared by all users.
  Every accepted mutation of a feed entity (book, position, book state,
  annotation, including deletes) takes `rev = head_rev + 1` via
  `UPDATE sync_state SET head_rev = head_rev + 1 RETURNING head_rev`
  inside the writing transaction.
- That row lock is held to commit, so all feed writers are serialized and
  **revisions become visible in order**: a reader can never see rev N+1
  committed while rev N is still pending. This is what makes "everything
  after my cursor" safe.
- One counter rather than one per user because book rows are shared: a book
  change must land in every user's feed in the same order as that user's own
  changes, under one cursor. Users of one household server do contend for
  the lock, but writes are small and rare, so this costs nothing in practice.
- A row's `rev` is the rev of its last mutation; earlier revs of that row
  disappear from the feed. The feed is a set of latest states, not an event log.
- Every mutated row gets its own rev. Bulk mutations (purge) allocate
  distinct consecutive revs, so `ORDER BY rev LIMIT n` never splits equal
  revs across pages.
- A push takes the lock first (`SELECT … FROM sync_state FOR UPDATE`), before reading `applied_ops`, so concurrent retries of one
  `op_id` cannot both pass the idempotency check.
- A rev is allocated only when a stored value actually changes.

### 7.2 Pull

`GET /v1/sync/changes?cursor=<opaque>&limit=500` (scope `read`; omit `cursor`
for a full snapshot). Runs in a `REPEATABLE READ` read-only transaction: one
snapshot for rows and `head_rev`. Returns rows with `rev >` the cursor's rev
from `books` (the whole shared library) and from the caller's own
`positions`, `book_states` and `annotations` (`user_id` = caller), ordered by `rev`, up to
`limit` (max 1000). Other users' per-user rows never appear.
Because revs are server-wide, one user's feed has gaps where other users'
rows took revs; clients MUST NOT assume consecutive revs.

```json
{
  "changes": [
    {"type": "book", "id": "8c1d…", "rev": 1040, "deleted": false,
     "data": {"title": "The Left Hand of Darkness", "authors": [{"name": "Ursula K. Le Guin"}],
              "language": "en", "series": "Hainish Cycle", "series_index": 4, "tags": ["sf"],
              "removed": false, "sort_title": "Left Hand of Darkness, The",
              "publisher": "Ace", "published": "1969", "description": "…",
              "identifiers": [{"scheme": "isbn", "value": "9780441478125"}],
              "file": {"sha256": "9f86d0…", "size": 482113, "fingerprint": "epub:9f86d0…:482113",
                       "url": "/v1/books/8c1d…/file"},
              "cover_url": "/v1/books/8c1d…/cover", "search_index": "ready",
              "created_at": "2026-12-01T18:02:11Z", "updated_at": "2026-12-04T09:12:40Z"}},
    {"type": "book_state", "id": "8c1d…", "rev": 1041, "deleted": false,
     "data": {"book_id": "8c1d…", "favorite": true, "updated_at": "2026-12-04T09:13:02Z"}},
    {"type": "position", "id": "8c1d…", "rev": 1042, "deleted": false,
     "data": {"book_id": "8c1d…", "locator": {"href": "OEBPS/chapter09.xhtml", "type": "application/xhtml+xml",
              "locations": {"progression": 0.42, "totalProgression": 0.513}},
              "file_sha256": "9f86d0…", "device_id": "5f0c…", "device_name": "Eli's iPhone",
              "client_time": "2026-12-04T22:41:03Z", "updated_at": "2026-12-04T22:41:05Z"}},
    {"type": "annotation", "id": "3b2f6c8e-…", "rev": 1043, "deleted": false,
     "data": {"book_id": "8c1d…", "kind": "highlight", "locator": {"…": "…"}, "color": "yellow",
              "note": "Compare with Estraven's speech in ch. 6", "file_sha256": "9f86d0…",
              "client_data": {"vreader": {"anchor": {"…": "…"}}},
              "created_device_id": "5f0c…", "client_created_at": "2026-12-04T22:40:51Z",
              "created_at": "2026-12-04T22:41:05Z", "updated_at": "2026-12-04T22:41:05Z"}},
    {"type": "annotation", "id": "e01a…", "rev": 1044, "deleted": true, "data": {"book_id": "8c1d…"}}
  ],
  "cursor": "aTprM0o5OjEwNDQ",
  "epoch": "k3J9",
  "has_more": false,
  "head_rev": 1044
}
```

- Position and book state `id` is the `book_id` (one each per book and
  user).
- `book.data` fields: `title`, `sort_title`, `authors`, `language`,
  `publisher`, `published`, `description`, `identifiers`, `series`,
  `series_index`, `tags`, `removed`, `file`, `cover_url` (`null`
  when there is no cover), `search_index`, `created_at`, `updated_at`.
- `epoch` is returned in every pull response. The client stores it **with
  the cursor, in the same local transaction**, and sends that stored value
  on push (§7.3). It never takes the epoch from anywhere else.
- **Two cursor kinds**, both opaque to clients (URL-safe base64 of the
  internal form) and both embedding `sync_state.epoch`:

| Kind | Form (internal) | Issued when | Validated against |
| --- | --- | --- | --- |
| incremental | `i:<epoch>:<rev>` | `has_more=false` (any mode): `rev` = this snapshot's `head_rev`. `has_more=true` in incremental mode: `rev` = max rev returned. | epoch; `min_valid_rev ≤ rev ≤ head_rev` |
| snapshot | `s:<epoch>:<rev>` | `has_more=true` in snapshot mode (pull started without a cursor): `rev` = max rev returned | epoch; `rev ≤ head_rev`. **Not** `min_valid_rev`: a full resync needs no tombstones, because it deletes unseen rows (§9). |

- So the final page of every pull ends at `head_rev`, never behind
  `min_valid_rev`, and a full resync cannot loop on `410`.
- `410 cursor_expired` if the check above fails, with a `reason` that tells
  the client how to reconcile (§9):

| Failed check | `reason` |
| --- | --- |
| cursor epoch ≠ `sync_state.epoch` | `epoch_changed` |
| cursor rev > `head_rev` (restored without `reset-epoch`) | `epoch_changed` |
| incremental cursor rev < `min_valid_rev` | `pruned` |

  `pruned` is used for that one case only, because it is the one reason that
  makes a client delete local rows.
- After the read transaction, a separate short transaction sets
  `devices.last_pull_rev = GREATEST(COALESCE(last_pull_rev, 0), <cursor rev>)`
  (incremental cursors with a matching epoch only) and bumps `last_seen_at`.
  Pulls have no other side effects; **an acknowledgement is simply the next
  pull's cursor.**

### 7.3 Push

`POST /v1/sync/push` (scope `write`). Up to 500 ops or 4 MiB. Ops are applied
**in order**, in one transaction holding the counter lock. A failing op
does not abort the others (each runs in a savepoint).

**Epoch check first.** The body carries the `epoch` the client stored with
its cursor at its last pull (§7.2). Before applying anything, the server
answers `410 cursor_expired` with `reason: "epoch_changed"` if `epoch`
differs from `sync_state.epoch` or if any op's `base_rev` exceeds `head_rev`.
This stops a client from the pre-restore timeline from overwriting
post-restore writes with `base_rev`s that look newer than they are. `epoch`
may be omitted only by a client that has never completed a pull, in which
case every `base_rev` must be 0 (else `400 bad_request`). There is no
endpoint for fetching the current epoch: a client that could refresh it
before pushing would defeat the check.

```json
{
  "epoch": "k3J9",
  "ops": [
    {"op_id": "c1a0…", "type": "position", "action": "set", "book_id": "8c1d…", "base_rev": 1042,
     "fields": {"locator": {"href": "OEBPS/chapter10.xhtml", "type": "application/xhtml+xml",
                            "locations": {"progression": 0.05, "totalProgression": 0.552}},
                "file_sha256": "9f86d0…", "client_time": "2026-12-05T07:15:00Z"}},
    {"op_id": "c1a1…", "type": "annotation", "action": "upsert", "id": "7d55…", "base_rev": 0,
     "book": {"sha256": "9f86d0…"},
     "fields": {"kind": "bookmark", "locator": {"…": "…"}, "title": "Ch. 10 opening",
                "file_sha256": "9f86d0…", "client_created_at": "2026-12-05T07:14:58Z"}},
    {"op_id": "c1a2…", "type": "annotation", "action": "upsert", "id": "3b2f6c8e-…", "base_rev": 1043,
     "fields": {"color": "green"}},
    {"op_id": "c1a3…", "type": "annotation", "action": "delete", "id": "aa90…", "base_rev": 990},
    {"op_id": "c1a4…", "type": "book", "action": "update", "id": "8c1d…", "base_rev": 1040,
     "fields": {"tags": ["sf", "re-read"]}}
  ]
}
```

Op reference:

| type | action | target | `fields` |
| --- | --- | --- | --- |
| `position` | `set` | `book_id` or `book` | `locator`, `file_sha256`, `client_time` |
| `annotation` | `upsert` | `id` (client UUID); `book_id`/`book` required when creating | create: `kind` + kind's fields; update: any subset of mutable fields |
| `annotation` | `delete` | `id` | – |
| `book` | `update` | `id` | any of `title`, `authors`, `series`, `series_index`, `tags`, `removed`, `language`, `description` |
| `book_state` | `update` | `book_id` or `book` | `favorite` |

Unknown keys in an operation envelope, its `fields`, book reference or author
objects are rejected with `unknown_field`, as are library/annotation REST write
bodies (HTTP 422), while opaque Locator and `client_data` members remain lossless.

Books are created only by upload (section 10). Any user may `book/update`
any book in the library; positions, book states and annotations are always
the caller's own. `base_rev` is the row `rev` the client last saw (0 if never).

Response, one result per op, in order:

```json
{
  "results": [
    {"op_id": "c1a0…", "status": "applied", "rev": 1045},
    {"op_id": "c1a1…", "status": "applied", "rev": 1046, "id": "7d55…", "book_id": "8c1d…"},
    {"op_id": "c1a2…", "status": "conflict", "rev": 1043,
     "conflicts": [{"field": "color", "server": "pink", "yours": "green"}],
     "entity": {"type": "annotation", "id": "3b2f6c8e-…", "rev": 1043, "deleted": false, "data": {"…": "…"}}},
    {"op_id": "c1a3…", "status": "applied", "rev": 1047},
    {"op_id": "c1a4…", "status": "merged", "rev": 1048,
     "entity": {"type": "book", "id": "8c1d…", "rev": 1048, "deleted": false, "data": {"…": "…"}}}
  ],
  "head_rev": 1048
}
```

| status | Meaning | Client action |
| --- | --- | --- |
| `applied` | Every field was written (or already had that value). | Record `rev`; clear the op. |
| `merged` | Written, but the server combined at least one field with a concurrent change (section 8). `entity` is the result. | Replace local row with `entity`; clear op. |
| `conflict` | Fields listed in `conflicts` were not written because another device changed them after `base_rev`; the op's other fields were written. `entity` is the current server row. | Annotations, books and book states: adopt `entity`, clear op; may surface it, and re-push with the new `base_rev` if the user insists. Positions: keep the local position and record an offer (§16.6). |
| `gone` | Target is tombstoned. | Delete locally; clear op. |
| `rejected` | Invalid (`error` has a problem object). | Clear op; log. Never retry unchanged. |
| `retry` | Temporarily impossible, e.g. `book_not_found` before upload. | Keep op; retry later. |

**Multi-field ops** are decided field by field: non-conflicting fields are
written even when others conflict. The op's status is its most severe
outcome, `gone` > `conflict` > `merged` > `applied`. A rev is allocated only if
at least one stored value changes; otherwise the result carries the row's
current `rev` (as op `c1a2` above shows).

Rejected operations echo a valid `op_id` UUID in lowercase, even if another
field failed validation. An invalid `op_id` is echoed as the original JSON
value so the client can identify the rejected operation; a missing `op_id`
is returned as `null`.

**Idempotency.** Only decided outcomes (`applied`, `merged`, `conflict`,
`gone`) are stored in `applied_ops`, together with `payload_hash` = SHA-256 of
the op's canonical JSON (sorted keys, `op_id` excluded). `retry` and
`rejected` are never stored, so an op retried after its book was uploaded is
evaluated afresh. A repeated `op_id`:

- with the same `payload_hash` returns the stored result with
  `"replayed": true` and does nothing else;
- with a different hash returns `rejected` with code `op_id_reused`. This makes
  a client bug (editing an op after sending it) loud instead of silently
  dropping the edit.

Echo: pushed changes appear again in the pusher's next pull. The client
compares `rev` with what it recorded from the push result and skips rows it
already has. No origin filtering is needed.

## 8. Conflict rules

Definitions: an incoming write to field *f* of row *r* from device *d* with
`base_rev` *b* is **concurrent** if `field_meta[f].rev > b` and
`field_meta[f].device != d`. A field with no `field_meta` entry has rev 0
(§5). Devices of different users are different devices, so two users
editing one book's metadata are concurrent like two devices of one user. Same-device writes are never concurrent with each other (the device's
own outbox orders them). No rule reads client clocks.

| Entity / case | Rule | Result status |
| --- | --- | --- |
| Any field, not concurrent | Write it. | `applied` |
| **Every position op** | Upsert the report into `device_positions` first, whatever the outcome below. | – |
| **Position**, no row yet | Insert. | `applied` |
| **Position**, `positions.rev == base_rev` or last writer is this device | Replace current position. | `applied` |
| **Position**, another device moved it after `base_rev` | Keep current position. Return it as `entity`. The client keeps its own position and offers the other one to the user (§16.6). | `conflict` |
| Position for a removed book | Apply normally (removal is reversible). | per rules above |
| Position for a purged book | Ignored. | `gone` |
| **Annotation create** (`id` unknown, `base_rev` 0) | Insert; `field_meta` set for every provided field. Two devices highlighting the same passage create two highlights; the server does not dedupe by locator. | `applied` |
| Annotation `upsert`, `id` unknown, `base_rev` > 0 | The client saw this row once, so its tombstone was pruned. Never re-insert. | `gone` |
| Annotation create whose `id` exists | Treated as an update with `base_rev` as given. | per field |
| Change to `kind`, `book_id` or `client_created_at` | Immutable. | `rejected` (`immutable_field`) |
| **Annotation `locator`, `color`, `style`, `title`, `client_data`**, concurrent | Server value kept. | `conflict` |
| **Annotation `note`**, concurrent, values differ | Never lose text. If either side is null or empty, keep the non-empty one (a concurrent clear never deletes text). Else if one contains the other, keep the longer. Else `server + "\n\n" + incoming`. Inputs are capped at 64 KiB, so a merged note is at most 128 KiB (Q1, §18). | `merged` |
| **Annotation delete** | Always wins over concurrent edits. Tombstone gets a new `rev`. Deleting a tombstone: no-op. | `applied` |
| Annotation delete, `id` unknown | No-op, no tombstone (created and deleted locally before ever syncing). | `applied` |
| Update to tombstoned annotation | Ignored. Tombstones are never resurrected; a client wanting it back creates a new UUID. | `gone` |
| **Book metadata** scalar fields, concurrent | Server value kept. | `conflict` |
| **Book `tags`**, concurrent | Union of server and incoming sets. | `merged` |
| **Book state** `favorite` | Inserts the row if missing; otherwise like a book scalar field (concurrent → server value kept). Applies to a removed book. | `applied` / `conflict` |
| **Book `removed`** | Ordinary shared field: any user's remove hides the book from everyone's library and search. Soft and reversible: no position, book state or annotation of any user is touched. Removing goes through this rule from push and from `DELETE /v1/books/{id}` alike, so it always records `field_meta.removed`; removing a removed book is a no-op. Un-removing (any user, by `removed=false` or by re-uploading the same bytes through either upload path, which writes `removed=false` with a new `rev` and `field_meta.removed`) brings the book back for everyone with every user's position, book state and annotations as they were. | per field |
| **Book purge** (`DELETE /v1/books/{id}?purge=true`, REST only, any user with a `device`-kind token) | Tombstones the book and **every user's** position, book state and annotations on it (each its own consecutive `rev`), deletes their `device_positions` and the `book_files`; blob GC removes unreferenced blobs. Irreversible. Re-uploading the same bytes later creates a new `book_id`. | – |
| Any op referencing a purged book | Ignored. | `gone` |

Why this converges: the server applies ops in one serialized order;
every outcome is a deterministic function of the current row and the op; every
change gets a rev; every client eventually pulls every rev and adopts the
server row. Devices never merge independently, so they cannot disagree.

## 9. Tombstones and full resync

| Item | Rule |
| --- | --- |
| Tombstones | Annotation rows with `deleted_at`, book rows with `purged_at`, position and book state rows with `deleted_at` (purge only). Payload nulled except ids and `book_id`. They appear in the feed as `"deleted": true`. |
| Retention | `BOOKSYNC_TOMBSTONE_RETENTION_DAYS` (default 180). A daily in-process job (and CLI `booksync sync prune`) hard-deletes older tombstones of every user and sets the server-wide `sync_state.min_valid_rev = GREATEST(min_valid_rev, <highest pruned rev>)`. In one transaction it deletes child tombstones (annotations, book states, positions) before book tombstones, and takes the highest pruned rev across all four tables, so a foreign key never blocks the delete or cascades away a higher-rev child unseen. |
| Stale cursor | `410 cursor_expired` per the checks in §7.2 (pull) and §7.3 (push). The `reason` selects one of the two reconciliations below. |
| Full resync, `reason: "pruned"` | The server deleted data the client missed. Client pulls with no cursor (snapshot mode, §7.2) until `has_more=false`, staging the ids it sees. Snapshot pages are not checked against `min_valid_rev`, and the last page returns an incremental cursor at `head_rev`, so this always terminates. Then, in one local transaction: upsert all seen rows as server baselines (rows with pending outbox ops keep their local values, §16.4); delete local synced rows (ones that have a server rev) that were not seen and have no pending ops; keep rows that exist only in the outbox (never pushed). Then store the new cursor and epoch, and push the outbox unchanged. The epoch is the same, so existing ops stay valid. |
| Device staleness | `GET /v1/devices` shows `last_pull_rev` and `last_seen_at`, so a user can see which device would need a full resync. Pruning does not wait for stale devices. `min_valid_rev` is server-wide, so a device idle past retention resyncs even if only another user's tombstones were pruned; that costs a snapshot, nothing more. |
| Full resync, `reason: "epoch_changed"` | The server was restored from a backup and *lost* data that the clients still hold, so nothing is deleted locally. After restoring, the operator runs `booksync sync reset-epoch`, which changes the one server-wide epoch (the `rev > head_rev` checks are only a backstop for a forgotten reset; they can't catch it once new writes push `head_rev` past old revs). The client: (1) pulls a snapshot as above, without deleting anything; (2) **discards its whole outbox and rebuilds it from local state**, never editing an old op. It enqueues, with fresh `op_id`s and `base_rev` 0: an upload for each local book not in the snapshot; one upsert per local row not in the snapshot (and with no tombstone there) carrying all its fields, with the book given as `book: {sha256}`; one upsert per seen row that had pending changes, carrying only the changed fields; one delete per pending local delete; and the local position of each book it had changed. Uploads go first, then one op per row, so there is never an update ahead of its create. (3) Stores the new cursor and epoch and pushes. `base_rev` 0 is conservative: these writes win only over fields nobody else has written since the restore (notes still merge). Restores are rare in a personal server, so this path favours being simple and lossless over being clever. |
| Local book files | A full resync never deletes a local book file the user hasn't removed on this device. A book whose server tombstone is in the snapshot is removed from the library; its file may be kept as an orphan import at the client's discretion. |

## 10. Book upload and download

### 10.1 Single-shot upload (scripts, agents, small books)

`POST /v1/books` (scope `write`), `multipart/form-data` with `file` and
optional `sha256` (hex, verified if given). One encoding only, e.g.
`curl -F file=@book.epub`. Max `BOOKSYNC_MAX_UPLOAD_MB` (default 200).

Server steps: stream to a temp file under `data_dir` while hashing → verify
the digest if supplied (`422 checksum_mismatch`) → validate EPUB → extract
metadata and cover → atomic rename into the blob store (if the blob already
exists, discard the temp file) → **one short transaction holding the
`sync_state` lock** (§7.1): dedup against the library, insert `blobs` rows
with `ON CONFLICT DO NOTHING`, then either create the book (`201`) or return
the existing one (`200`, `deduplicated`, un-removing it if removed, §4) →
allocate rev → commit → queue search indexing. Taking the lock before the
dedup check means two users uploading the same new file at once get one
book, not a unique-constraint error, and a concurrent purge cannot
interleave.

EPUB validation (`422 invalid_epub`), shared by every code path that opens a
zip (validation, metadata, covers, text extraction):

| Check | Limit |
| --- | --- |
| Container | Valid zip; `mimetype` = `application/epub+zip`; `META-INF/container.xml` names an OPF that parses |
| XML | Parsed with `defusedxml` (no entities, no external references) |
| Entries | ≤ 10 000; names must not be absolute or contain `..` |
| Decompressed size | Counted on the bytes actually decompressed, while streaming (zip headers can lie): ≤ 20× compressed and ≤ 2 GiB in total |
| Cover | Raster only: `image/jpeg`, `image/png`, `image/webp`, `image/gif`, checked by magic bytes; ≤ 10 MiB. SVG covers are ignored. |

```json
201 Created   (or 200 OK with "deduplicated": true)
{"book": {"id": "8c1d…", "rev": 1040, "title": "The Left Hand of Darkness", "…": "…",
          "file": {"sha256": "9f86d0…", "size": 482113, "fingerprint": "epub:9f86d0…:482113"}},
 "deduplicated": false}
```

### 10.2 Resumable upload (the app)

A minimal tus-like protocol, no extra dependency.

| Request | Response |
| --- | --- |
| `POST /v1/uploads` `{"sha256": "9f86d0…", "size": 482113, "filename": "lhod.epub"}` | `201 {"id": "u-…", "offset": 0, "expires_at": "…", "chunk_size": 8388608}`, or `200 {"status": "exists", "book": {…}}` if the library already has these bytes. If that book is removed, the server first un-removes it as §4 says (under the `sync_state` lock: new `rev`, `field_meta.removed` = this device), so `book` carries `removed: false` and the new `rev`. |
| `HEAD /v1/uploads/{id}` | `204`, `Upload-Offset: <n>` |
| `PATCH /v1/uploads/{id}` with `Upload-Offset: <n>`, `Content-Type: application/offset+octet-stream`, body = next chunk | `204` + new `Upload-Offset`; `409 upload_offset_mismatch` (with current offset) if `n` ≠ stored offset |
| final `PATCH` (offset reaches `size`) | Server re-hashes the assembled file, then proceeds as 10.1: `201 {"book": …}`, `200 {"book": …, "deduplicated": true}` if the same bytes reached the library during the upload (un-removed if removed), or `422 checksum_mismatch` (upload discarded) |
| `DELETE /v1/uploads/{id}` | `204`, abandons |

Upload sessions belong to the user who started them (another user's upload
id is `404`). Uploads expire after 24 h idle; a job deletes them.

### 10.3 Download

`GET /v1/books/{id}/file` (scope `read`; any user, any book in the library):

- `200`, or `206` for `Range: bytes=…` (single range); `416` if unsatisfiable.
- Headers: `ETag: "sha256:<hex>"`, `Content-Digest: sha-256=:<base64>:`
  (of the whole file), `Accept-Ranges: bytes`, `Content-Length`,
  `Content-Type: application/epub+zip`, `X-Content-Type-Options: nosniff`,
  and `Content-Disposition: attachment` with an ASCII-sanitized `filename`
  plus RFC 5987 `filename*` (control characters, quotes and path separators
  stripped).
- `If-None-Match` → `304`; `If-Range` honoured.
- The client resumes with `Range` + `If-Range`, then MUST verify the sha256 of
  the complete file against the book's `file.sha256` before using it.

`GET /v1/books/{id}/cover` returns the extracted cover image (`ETag` = its
sha256, `X-Content-Type-Options: nosniff`, the stored raster type), `404
no_cover` if none.

## 11. Library and annotation REST API

For agents, scripts and a future web UI. Writes go through the same merge
engine as push (section 8), with the token's device as author. `If-Match:
"<rev>"` supplies `base_rev`; without it, `base_rev` = current rev
(last-writer-wins, for scripts that don't care). **REST writes are
all-or-nothing:** if any field would conflict, nothing is written (the
transaction rolls back) and the response is `409 precondition_failed` with the
current row. Only `/v1/sync/push` does per-field partial application.

| Method and path | Purpose |
| --- | --- |
| `GET /v1/books?q=&tag=&removed=false&sort=title\|added\|recent&limit=&page_token=` | List the shared library. `q` matches title, author, series. `sort=recent` uses the caller's positions. |
| `GET /v1/books/{id}` | One book, with the caller's `position` and `favorite` embedded (`favorite: false` when the caller has no book state row). |
| `PATCH /v1/books/{id}` | Edit metadata (any user). A `favorite` field in the body writes the caller's book state in the same transaction (last-writer-wins: `If-Match` applies to the book row only); changing both the book and the book state allocates two consecutive revs. The response embeds `favorite` like `GET`. `409 precondition_failed` with the current row when `If-Match` is stale and a field conflicts. |
| `DELETE /v1/books/{id}` | Soft remove for everyone: a `removed=true` write through the merge engine (§8), so it records `field_meta.removed`, honours `If-Match`, and is a no-op without a new rev if already removed. `?purge=true` purges, including every user's positions, book states and annotations; requires a `device`-kind token (`403 forbidden`). |
| `GET /v1/books/{id}/positions` | The caller's current position plus each of the caller's devices' last reported position (for "furthest read"). |
| `GET /v1/books/{id}/annotations?kind=&limit=&page_token=` | The caller's live annotations in reading order: `total_progression NULLS LAST, created_at, id`. `?format=markdown` exports. |
| `POST /v1/books/{id}/annotations` | Create; `id` optional (server generates). |
| `GET/PATCH/DELETE /v1/annotations/{id}` | Read, edit, delete. |
| `GET /v1/annotations?q=&limit=` | Search the user's highlight text and notes across books. |

## 12. Search

Full-text search inside books, Postgres FTS, no external engine.

**Indexing.** After a book file is stored, an in-process worker (polling
`book_files.index_state = 'pending'`, also re-swept at startup) extracts text
per spine item in reading order, splitting at block elements into chunks of
about 2 000 characters. Each chunk stores `href`, `spine_index`, `char_start`
(offset in that spine item's extracted text) and a `tsvector`. Text is
indexed once per blob. **Every book uses the Postgres `english` text search
configuration** (Q5, §18): one `tsvector` column, one GIN index, no
per-book language detection. Non-English books therefore get English
stemming and stop words, which the owner accepts. (The `english` parser does
not segment unspaced CJK text either; that is a known v1 limit.)

**Query.** `GET /v1/search?q=<text>&book_id=<optional>&limit=20&page_token=`
(scope `read`). `q` uses `websearch_to_tsquery` syntax (quotes, `or`, `-`).
Every non-removed book in the shared library is searched. One query,
`tsv @@ websearch_to_tsquery('english', :q)` ranked by `ts_rank`, uses the
GIN index.

```json
{
  "hits": [
    {"book_id": "8c1d…", "book_title": "The Left Hand of Darkness",
     "snippet": "…and <mark>nobody</mark> <mark>spoke</mark> of the war again…",
     "locator": {"href": "OEBPS/chapter09.xhtml", "type": "application/xhtml+xml",
                 "locations": {"progression": 0.43},
                 "text": {"before": "the lamps were lit and ", "highlight": "nobody spoke", "after": " of the war again"}},
     "rank": 0.61}
  ],
  "next_page_token": null,
  "index_pending": ["b77e…"]
}
```

`locations.progression` is approximate (character ratio within the spine
item); the client lands precisely by searching `text.highlight` with Readium.
`index_pending` lists library books not yet searchable.

Agents can also fetch text: `GET /v1/books/{id}/text?href=<href>` returns the
extracted plain text of one spine item, and `GET /v1/books/{id}/toc` the
navigation document as JSON. (Phase 3 unless trivial.)

## 13. Later phases (sketch)

| Feature | Sketch |
| --- | --- |
| Reading history and stats | Per-user `reading_sessions` table (Q8: history is derived from these, no position log; start simple): `user_id`, client UUID, `book_id`, `device_id`, `client_started_at`, `duration_s`, `start_progression`, `end_progression`, `pages`. Insert-only push op (`type: "session"`), idempotent by id, no conflicts. `GET /v1/stats?from=&to=` aggregates the caller's sessions. Client times are fine here: they are facts about the session, not ordering. |
| Import/export | `GET /v1/export` streams a zip: `manifest.json` (the library's books plus the caller's positions, book states, annotations and sessions, in the feed's JSON shapes) + `books/<sha256>.epub`. `POST /v1/import` accepts the same; ids preserved, dedup by sha256. Also Markdown annotation export. |
| Collections | `collections` + `collection_books`, both feed entities, same rules. **Shared** household shelves, like `tags` (any user edits them); no per-user collections. |
| MCP server | Thin wrapper over the REST API with an `api` token. |
| User management API | `POST/GET/PATCH /v1/users` behind an `admin` scope, if the CLI proves insufficient. |
| Server-side conversion | Original MOBI/AZW3 stored as a `book_files` row with `role=original`; converted EPUB is the `epub` role. Identity of the logical book stays the `book_id`. |

## 14. API versioning

- Path version `/v1`. Additive changes (new endpoints, new optional fields,
  new enum values documented as open) do not bump it. Breaking changes ship
  as `/v2` alongside `/v1` for at least one minor release.
- `sync_protocol` (integer) versions the feed and push semantics separately.
  `GET /v1/server` returns it:

```json
{"name": "booksync", "version": "0.3.0", "api_versions": ["v1"],
 "sync_protocol": 1, "min_sync_protocol": 1,
 "limits": {"max_upload_mb": 200, "push_max_ops": 500, "pull_max_limit": 1000, "upload_chunk_size": 8388608},
 "features": ["resumable_uploads", "search"]}
```

- A client whose `Booksync-Client` header says `sync N` with
  `N < min_sync_protocol` gets `426 client_too_old` on sync endpoints.
- Clients MUST ignore unknown fields, unknown change `type`s (skip but still
  advance the cursor) and unknown enum values.
- OpenAPI is served at `/v1/openapi.json`, with examples. It is the agent
  reference; this document is the design reference.

## 15. Error model

RFC 9457 `application/problem+json`, with a stable machine-readable `code`:

```json
{"type": "https://github.com/elialbert/booksync/blob/main/docs/specs/sync-protocol.md#15-error-model",
 "title": "Cursor expired", "status": 410, "code": "cursor_expired",
 "detail": "Cursor is older than retained tombstones; perform a full resync.",
 "reason": "pruned", "errors": []}
```

`errors` lists field problems for validation: `[{"path": "ops[2].fields.locator.href", "code": "required"}]`.

| HTTP | `code` | When |
| --- | --- | --- |
| 400 | `bad_request` | Malformed JSON, bad header |
| 401 | `unauthenticated`, `invalid_token`, `token_revoked`, `token_expired`, `invalid_credentials`, `user_disabled` | |
| 403 | `insufficient_scope`, `forbidden` | `forbidden` also for credential management or purge with a non-device token |
| 404 | `not_found`, `no_cover` | Also for other users' per-user resources: devices, tokens, uploads, annotations (never 403, so ids don't leak). Books are shared, so never 404 for being another user's. |
| 409 | `precondition_failed`, `upload_offset_mismatch`, `username_taken` | |
| 410 | `cursor_expired` (`reason`: `pruned` or `epoch_changed`, per the §7.2 table), `gone` | |
| 413 | `payload_too_large` | |
| 415 | `unsupported_media_type` | |
| 416 | `range_not_satisfiable` | |
| 422 | `validation_failed`, `invalid_locator`, `invalid_epub`, `checksum_mismatch` | |
| 426 | `client_too_old` | |
| 429 | `rate_limited` | With `Retry-After` |
| 500/503 | `internal`, `unavailable` | Clients back off exponentially (1 s → 5 min, jitter) |

Inside a push response, per-op errors use the same problem object under
`error`; the HTTP status of the push itself is 200. Per-op codes include
`validation_failed`, `invalid_locator`, `immutable_field`, `op_id_reused`
(all `rejected`) and `book_not_found` (`retry`).

## 16. Client obligations

The server can only be as correct as the client's bookkeeping. A conforming
client:

1. **Transactional outbox.** Writes every local mutation **and** its outbox
   op in the same local transaction, from every code path that mutates synced
   data (one persistence boundary, not UI notifications).
2. **Op ids.** Gives each op a UUID `op_id` when it is enqueued and persists
   it; retries reuse it unchanged. **An op is never modified once it has been
   sent** (mark it in flight before the request). Later edits to the same row
   either coalesce into an op that has *not* been sent (keeping its
   `base_rev`) or become a new op. That is always safe, because one device's
   writes never conflict with each other (§8).
3. **Atomic pull.** Applies a pulled page **and** stores its cursor in one
   local transaction. Never advances the cursor before the apply is durable.
4. **Applying server rows.** For each pulled row, by entity id only:
   - store it as the row's server baseline (server `rev` and values);
   - if the row has no pending ops, make it the local row and mark it clean,
     without enqueueing ops or bumping local edit timestamps (no echo);
   - if the row has pending ops, keep the local values of the fields those
     ops change, and keep a pending delete deleted; the push result settles
     them;
   - bypass any local dedup. VReader's highlight insert dedups by
     `profileKey` + anchor hash; sync apply must upsert by `highlightId` so
     a second device's highlight of the same passage isn't dropped.
5. **Sync loop.** Push outbox (in enqueue order, with the `epoch` stored
   alongside the cursor) → pull until `has_more=false` → repeat if the
   outbox grew. Triggers: launch, foreground, background refresh, after a
   debounced position change (≥ 5 s idle or on leaving the book), and after
   any annotation edit. On `410`, full-resync per §9: `pruned` deletes unseen
   synced rows and keeps the outbox; `epoch_changed` deletes nothing and
   rebuilds the outbox with fresh op ids. Then push.
6. **Position offers.** The client keeps its local position whenever the
   server holds a different one from another device that it cannot simply
   adopt: a push returned `conflict`, or a pulled position arrived while the
   local position has a pending op. It records an **offer**
   `(book_id, server rev, locator, device name)` and does not overwrite the
   local position. When the book is open, or next opened, it asks: "Your
   iPad is at chapter 9 (51%). Go there?" *Go* sets the local position to the
   offer and pushes it with `base_rev` = offer rev; *Stay* pushes the local
   position with `base_rev` = offer rev. An offer for a rev the user already
   answered is not shown again. If the local position has no pending op, the
   pulled position is adopted silently. Background syncs therefore never
   move the reader.
7. **Book edits.** Sends `book/update` with only the fields the user edited;
   the user's favourite goes in `book_state/update`, never in `book/update`.
   Never round-trips the whole book: VReader's model has one author string and
   an integer series index, which would clobber multi-author lists and
   fractional indexes like 1.5. If a purged book is re-uploaded, re-binds the
   local book (unique by fingerprint) to the new `book_id`. Book rows are
   shared, so a pulled book change may come from another user: a book
   pulled with `removed: true` is hidden from the library, but its local
   position, book state and annotations are kept, since un-removing restores
   them.
8. **Books before ops.** Uploads (or claims) a book before pushing ops that
   reference it; ops that return `retry` stay queued.
9. **Account partitioning.** Partitions local sync state per (server URL,
   user id); switching account never mixes outboxes or cursors.
10. **Integrity.** Verifies the sha256 of every downloaded book.
11. **Transport.** Uses HTTPS except to hosts the user explicitly marks as
    LAN/Tailscale; no blanket arbitrary-loads exception.
12. **Readium form only.** Pushes locators in Readium form with
    container-root-relative hrefs. VReader's scrolling EPUB mode uses its own
    WKWebView engine with OPF-relative hrefs and its custom `Locator`; the
    fork must route that mode through Readium or convert (e.g. with
    `ReadiumDecorationHighlightAdapter`'s href resolution) before pushing.
    Paged Readium is the v1 scope anyway.

## 17. VReader pitfalls and how this design avoids them

From `FACTORY-REVIEW.md` (the review of the VReader client).

| # | VReader pitfall | Avoided by |
| --- | --- | --- |
| 1 | Annotation dedup keys (`profileKey = bookKey:locatorHash`) and position hashes derived from mutable locators | Rows keyed by client UUID or `(user, book)`. The server never hashes locators (sections 5, 6). |
| 2 | Lossy wire format: backup DTOs drop `anchorData`, `vreaderLocatorData` and device id, and use `lastOpenedAt` as the update time | Full Readium Locator stored verbatim; opaque `client_data` round-trips envelopes and anchors; every write records `device_id` and a server `rev`. Task 0009 tests the round trip. |
| 3 | Readium highlights decomposed into custom quote locators; the full selection Locator is not stored | Highlights carry the full Readium Locator including `text.before/highlight/after` (section 6). |
| 4 | Position restore clears the Readium envelope and mints a new local timestamp with an empty device id | Server positions keep locator, device and rev; clients apply them as clean rows (section 16.4). |
| 5 | `SyncPipeline.fetchChanges` advances the token before a durable apply | Pull is side-effect free; the client commits page + cursor atomically (16.3); acknowledgement = next cursor. |
| 6 | Memory-only outbound queue; enqueue from UI notifications; several unsynchronized writers | Durable, transactional outbox required (16.1–2); server idempotency by `op_id` makes any retry safe. |
| 7 | Wall-clock conflict resolution; equal timestamps favor local, so devices diverge | Server rev order + `base_rev` preconditions; client clocks are display-only (section 8). |
| 8 | "Field-level" highlight merge actually picks a whole field set by one timestamp | Per-field `field_meta` revs; conflicts are decided per field. |
| 9 | Deletes don't propagate; tombstone store not fed by model deletes | Tombstones are rows in the feed; delete wins; retention + `410` full resync (section 9). |
| 10 | Whole-collection snapshots, no incremental change stream | Revision feed with cursor paging: the shared library plus the caller's own rows (section 7). |
| 11 | Logical book vs file/rendition conflated (converted Kindle `sourceCanonicalKey`) | `books` vs `book_files`; annotations record `file_sha256` (section 4). |
| 12 | OPF-relative vs container-relative hrefs needed ad hoc resolution | Hrefs are container-root-relative, validated by the server; search results emit the same form. |
| 13 | CFI doesn't round-trip across engines | Server ignores CFI; resume and re-anchor by `href` + `progression` + text quote. |
| 14 | Old clients, account switching, crash between push and cursor commit untested | `sync_protocol` negotiation (`426`), per-account partitioning (16.9), idempotent replays with payload hashes; task 0010 adds a two-device convergence test harness. |
| 15 | Global arbitrary-HTTP exception and Basic auth to WebDAV | Bearer tokens, no passwords stored on the device after login, HTTPS by default (16.11). |
| 16 | Local highlight insert dedups by `profileKey` + anchor hash | Sync apply upserts by UUID and bypasses local dedup (16.4). |
| 17 | Swift `uuidString` is uppercase | Server accepts any case and emits lowercase; `uuid` columns (§2). |
| 18 | Scrolling EPUB uses a non-Readium engine with OPF-relative hrefs and the custom `Locator` | Only Readium-form locators are pushed (16.12). |
| 19 | Local `Book` has one author string and integer `seriesIndex` | Partial `book/update` patches of user-edited fields only (16.7). |

## 18. Decisions

The open questions of earlier drafts, answered by the owner on 2026-12-05.
The reviewer (Antigravity, PR #3) had given an opinion on each.

| # | Question | Owner's decision (2026-12-05) |
| --- | --- | --- |
| Q1 | Concurrent edits to an annotation's note: server-side concatenation, or keep the server's text and report a conflict for the client to resolve? | **Spec default.** Concatenate (never lose text), with the empty/containment rules and 64 KiB cap in §8. |
| Q2 | Position conflicts: prompt the user (Kindle style), or have the server auto-adopt whichever position is furthest (`totalProgression`)? | **Spec default.** The server keeps the current position; the client keeps its own and prompts via an offer (§16.6). Furthest-wins would ignore deliberate jumps back. |
| Q3 | Same book, different bytes (new download, fixed edition): separate books, or let the user merge them into one logical book and re-anchor annotations by text quote? | **Spec default.** Separate books in v1; the schema allows merging later. |
| Q4 | Household: separate libraries per user, or a shared family library with per-user positions and annotations? | **Changed: one shared household library.** Books, files, blobs, covers, metadata (incl. `tags`, `removed`) and full-text search are shared by every user; positions (incl. `device_positions` and offers), annotations and reading sessions are per user. Any user can add, edit, remove or purge any book; no per-book ACLs. Dedup is library-wide (§4). One server-wide rev counter, epoch and `min_valid_rev`; each pull returns all book rows plus the caller's own rows (§7). Removal is shared and touches nobody's annotations; purge tombstones every user's (§8). Collections, when they come, are shared (§13). The "copy book to another user" helper is unnecessary. |
| Q5 | Search stemming: language-aware configurations per book, or one configuration everywhere? | **Changed: English stemming everywhere.** Every book is indexed and queried with the `english` configuration: one `tsvector` column, one GIN index, one query (§12). Non-English books get English stemming, which is acceptable. |
| Q6 | Tombstone retention: is 180 days right for devices that may sit unused for months? | **Spec default.** 180 days (`BOOKSYNC_TOMBSTONE_RETENTION_DAYS`). |
| Q7 | Auth: username + password only in v1, or also OIDC / passkeys? | **Spec default.** Password + tokens; OIDC later if asked. |
| Q8 | Should the server keep an append-only history of positions beyond `device_positions`, or derive reading history from reading sessions in Phase 3? | **Spec default.** Derive from reading sessions (§13); start simple. |
| Q9 | With a shared library, is `favorite` shared or per user? | **Per user** (coordinator default, owner may flip; 2026-12-05). A per-user `book_states` row, synced like positions as feed type `book_state` with a `book_state/update` op; v1 holds only `favorite` (§5, §7, §8). |
| Q10 | Who may purge a book, given it destroys every user's annotations on it? | **Device-kind tokens only** (coordinator default, owner may flip; 2026-12-05), like credential management. Agent/API tokens can remove but not purge (§3.1, §11). |

## 19. Changes after review

Cross-vendor review of PR #3 (Antigravity). Blocking findings:

| # | Finding | Change |
| --- | --- | --- |
| 1 | Full resync loops on `410` once tombstones are pruned | Two cursor kinds (§7.2): snapshot pages skip the `min_valid_rev` check, and every final page returns an incremental cursor at `head_rev`. 0008 and 0010 test it. |
| 2 | `retry` results cached forever; coalescing into a sent op loses edits | Only decided outcomes are stored, with a `payload_hash`; a reused `op_id` with a different payload is `rejected` (`op_id_reused`) (§7.3). Clients never modify a sent op (§16.2). |
| 3 | Dead-epoch pushes overwrite post-restore writes; pruned tombstones resurrect; unknown `book_id` retries forever | Push carries `epoch` and gets `410` before applying anything on mismatch or a `base_rev` above `head_rev` (§7.3). Unknown annotation id with `base_rev` > 0 → `gone`; unknown `book_id` → `gone`, unknown sha256 → `retry` (§4, §8). Also added: `410` carries a `reason`, and an `epoch_changed` resync re-creates unseen local rows instead of deleting them, since the server lost them (§9). |
| 4 | `field_meta` fallback relied on a creation rev that isn't stored | Annotations get `field_meta` for every field at creation; for books an absent entry means rev 0 (§5, §8). |
| 5 | Partial-apply semantics and §8 edge cases underspecified | Per-field application, status precedence, rev only on real change (§7.3); REST is all-or-nothing (§11). New §8 rows: position insert, `device_positions` always upserted, delete of unknown id, note null/empty/containment rules and 64 KiB cap, immutable `kind`/`book_id`, un-remove on re-upload gets a rev. |
| 6 | Position conflict silently drops background reading progress; pulls clobber dirty rows | Position offers (§16.6): the local position is kept and the user is prompted on open. Pulled rows update a server baseline without overwriting fields with pending ops (§16.4, §9). |
| 7 | Per-language `tsvector` without a stored config breaks queries and index use | `book_text.ts_config` stored; search runs one constant-config sub-query per distinct config and merges by rank (§12). I kept per-language stemming rather than `simple` everywhere; Q5 stays open. (Superseded by the Q5 decision: third round.) |

Non-blocking findings adopted: highlight dedup bypass, uppercase UUIDs,
deterministic annotation order, optional `locator.type`, open `color`/`style`
strings, scrolling-engine note, partial book patches, `cover_url: null` and
the full `book.data` field list, `disabled_at` enforced, device-kind tokens
for credential management, `GET /v1/tokens` lists all kinds, trusted proxies
and a bounded rate limiter, raster-only covers with `nosniff`, sanitized
`Content-Disposition`, streaming decompression and entry caps with path
checks, `last_pull_rev` updated outside the read-only transaction with
`GREATEST`, push lock before the idempotency check, consecutive revs for bulk
operations, `GREATEST` on `min_valid_rev`, `book_text` cascade. Trims:
the `admin` scope and `POST /v1/users` moved to Later phases; single-shot
upload is multipart only. Task fixes: truncation-based test isolation and a
job registry (0003), shared `serialize_book()` (0006), `sort=recent` (0008),
0011 depends on 0008.

Not adopted: splitting 0006 (it's heavy but cohesive; the coordinator can
split it if the PR grows). 0012 stays in Phase 2 but is last and
independent, so it can be deferred.

### Second round

Re-review of the revision: findings 1, 2 and 4–7 resolved; 3 partial, with
three new defects, all in the epoch/restore path.

| # | Finding | Change |
| --- | --- | --- |
| R1 | Push needs `epoch`, but pulls didn't return it and cursors are opaque; fetching it from `GET /v1/sync/state` before pushing would defeat the check | Every pull returns `epoch`; the client stores it with its cursor and pushes that stored value. `GET /v1/sync/state` is removed (§7.2, §7.3). |
| R2 | The `epoch_changed` rebase edited already-sent ops in place (breaking `payload_hash`/`op_id_reused`) and could push an update before its create | Simplified rather than patched: on `epoch_changed` the client discards its outbox and rebuilds it from local state with fresh op ids. Uploads go first, then one op per row (full fields for rows the server lost, changed fields for the rest). No old op is ever edited (§9, §16.5). My first-round addition (re-creating rows the server lost) caused this complexity. I kept the behaviour, because otherwise a restore deletes the only remaining copy of post-backup highlights on every device, but it is now one rule. |
| R3 | `410` reason unspecified for `rev`/`base_rev` > `head_rev` | `epoch_changed` for an epoch mismatch and for any rev above `head_rev`; `pruned` only for `rev < min_valid_rev` (§7.2 table, §7.3). |

### Third round — owner decisions

The owner's answers to §18 (2026-12-05). Q1–Q3 and Q6–Q8 confirm the spec
as written; Q4 and Q5 change it, and Q9–Q10 are coordinator defaults that
follow from Q4:

| Decision | Change |
| --- | --- |
| Q4: shared household library | `books`, `book_files` lose `user_id`; dedup is `UNIQUE (blob_sha256)`, so a second user's upload of the same file is the same book (§4, §5, §10). `sync_state` becomes a single server-wide row: one rev counter, lock, epoch and `min_valid_rev`; `reset-epoch` and pruning are server-wide (§5, §7.1, §9). A user's pull is all `books` rows plus their own `positions` and `annotations`, with rev gaps (§7.2). Any user may update, remove or purge any book (§3.1, §7.3, §11). Removal hides the book for everyone and keeps every user's positions and annotations, so un-remove restores them; purge tombstones every user's (§8, §16.7). The no-cross-user-hash rule is dropped (§4). `tags` are shared metadata; collections will be shared (§13). Search covers the whole library (§12). |
| Q5: English stemming everywhere | `book_text.ts_config`, per-book language detection and the per-config sub-query merge are removed; `tsv` is `to_tsvector('english', text)` with one GIN index and one query (§5, §12). |
| Q9: per-user `favorite` | `books.favorite` and `book/update`'s `favorite` removed. New per-user `book_states` table and feed entity `book_state` (`id` = `book_id`), written by `book_state/update`, scalar conflict rule, tombstoned by purge (§5, §7, §8, §9, §11, §16.7). |
| Q10: purge needs a device token | `DELETE /v1/books/{id}?purge=true` returns `403 forbidden` to `api` tokens (§3.1, §8, §11, §15). |

### Third round — review

Cross-vendor review (Antigravity) of the third-round changes. Blocking
findings:

| # | Finding | Change |
| --- | --- | --- |
| T1 | `POST /v1/uploads` `exists` did not un-remove a removed book, so re-importing in the app left it hidden | `exists` un-removes first (new `rev`, `field_meta.removed`) and returns `removed: false` (§10.2). 0012 tests it. |
| T2 | `DELETE /v1/books/{id}` didn't record `field_meta.removed`, so a stale offline un-remove would silently win | REST remove is a `removed=true` write through the merge engine: `field_meta.removed`, `If-Match`, no-op if already removed (§8, §11). 0006 records it directly; 0009 routes it through the engine. |

Non-blocking findings adopted: upload commit runs in one short transaction
holding the `sync_state` lock, with the dedup check inside it and `ON
CONFLICT DO NOTHING` on `blobs`; final resumable `PATCH` may return `200`
dedup (§10.1, §10.2). Pruning deletes child tombstones before books and
takes the highest rev across all four tables (§9, 0010). Book-state wording
added to §1, §3.1, §7.3, §8, §11, §13 and §16.7; 0008, 0009 and 0010 task
lists updated.
