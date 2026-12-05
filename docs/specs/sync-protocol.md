# Sync protocol and server data model (v1)

Status: **draft**, awaiting owner review. Protocol version: `sync_protocol = 1`,
HTTP API `/v1`.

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
[18 Open questions](#18-open-questions)

## 1. Principles

| Principle | Consequence |
| --- | --- |
| Offline-first client | The client's local store is authoritative for reading. Sync is a background reconciliation, never on the reading path. |
| The server orders, clocks don't | Every accepted change gets a **server revision** (`rev`) from a per-user counter. Ordering and conflict detection use `rev` and `base_rev` preconditions. Client timestamps are stored for display only. |
| Stable identities | Rows are keyed by UUIDs (annotations: client-generated) or by `(user, book)` (positions). Nothing mutable is keyed by a locator or locator hash. |
| Lossless | Readium Locator JSON is stored verbatim. Client-specific extras ride in an opaque `client_data` object that the server round-trips untouched. |
| Idempotent writes | Every push op carries a client `op_id`. Replays return the stored result. |
| Small and boring | Postgres, files on disk, one process. No queue service, no CRDT library. |

## 2. Conventions

| Item | Rule |
| --- | --- |
| Base path | `/v1`. Unauthenticated: `GET /v1/server`, `POST /v1/auth/login`, `/healthz`, `/readyz`. |
| Auth | `Authorization: Bearer <token>` on everything else. |
| IDs | UUIDs as lowercase strings. |
| Times | RFC 3339 UTC with `Z`, server-generated unless the field name starts with `client_`. |
| Revisions | JSON integers (`rev`, `base_rev`, `head_rev`). |
| Cursors / page tokens | Opaque strings. Clients store and echo them; never parse. |
| Lists | `?limit=` (default 100, max 500) and `?page_token=`; responses carry `next_page_token` (null at end). |
| Unknown request fields | Ignored (forward compatibility). Unknown response fields: clients MUST ignore. |
| Content types | `application/json`; errors `application/problem+json`; books `application/epub+zip`. |
| Client identification | Clients SHOULD send `Booksync-Client: <name>/<version> (sync <n>)`, e.g. `vreader-ios/0.4.0 (sync 1)`. |

## 3. Identities and auth

### 3.1 Entities

| Entity | Notes |
| --- | --- |
| **User** | Owns a library. A server may have several (household). No self-registration: an admin creates users with the CLI (`booksync user add <name> [--admin]`) or `POST /v1/users` (admin scope). |
| **Device** | One install of a client, or one agent/script identity. Every token is bound to exactly one device, so every write has a `device_id`. |
| **Token** | Opaque bearer secret, `bks_` + 32 random bytes base32 (no padding). The server stores only `sha256(token)` and an 8-char display prefix. Long-lived, revocable, optional expiry. No JWT, no refresh tokens. |

Token kinds and scopes:

| Kind | Created by | Default scopes | Device |
| --- | --- | --- | --- |
| `device` | `POST /v1/auth/login` | `read write` | the logging-in device (created or reused) |
| `api` | `POST /v1/tokens`, or CLI `booksync token add <user> <name>` | `read` (opt-in `write`) | a new device row with `platform: "agent"` |

Scopes: `read` (all GETs and pulls), `write` (push, upload, PATCH/DELETE), `admin`
(user management; only for users with `is_admin`). A token's scopes never exceed
its user's.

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
  "user": {"id": "a1d2…", "username": "eli", "is_admin": true},
  "scopes": ["read", "write"]
}
```

Login is rate-limited (default 10 failures per 10 min per username and per
client IP; `429 rate_limited`). Passwords are hashed with Argon2id.
`POST /v1/auth/logout` revokes the calling token. `GET /v1/me` returns the
user, device and scopes of the calling token.

### 3.3 Agent flow

```http
POST /v1/tokens            (device token with write scope)
{"name": "reading-notes agent", "scopes": ["read"], "expires_at": null}

201 Created
{"id": "c9…", "token": "bks_…", "prefix": "bks_6Q2M", "device_id": "77…", "scopes": ["read"], "expires_at": null}
```

The secret is returned once. `GET /v1/tokens` lists (no secrets);
`DELETE /v1/tokens/{id}` revokes.

### 3.4 Devices

`GET /v1/devices` → `[{id, name, platform, client_version, created_at, last_seen_at, last_pull_rev, revoked_at, current: bool}]`.
`PATCH /v1/devices/{id}` renames. `DELETE /v1/devices/{id}` revokes the device
and all its tokens; its history (positions, authored annotations) remains.

## 4. Book identity

| Concept | Definition |
| --- | --- |
| **Blob** | Exact bytes, identified by `sha256` (64 lowercase hex) + `size`. Stored once on disk, content-addressed, shared across users. |
| **Fingerprint** | `epub:<sha256>:<size>`, identical to VReader's `DocumentFingerprint.canonicalKey` for EPUBs, so the client can match local books without new code. |
| **Book** | The user's *logical* book: a library entry with metadata, tags, position and annotations. Server-assigned UUID `book_id`. |
| **Book file** | A rendition of a book: `(book_id, role, blob)`. v1 has exactly one role, `epub` (the bytes clients read). Future roles: `original` (e.g. MOBI before server-side conversion), alternative EPUB editions. |

Rules:

- **Dedup is per user by EPUB sha256.** Uploading bytes the user already has
  returns the existing book (`200`, `"deduplicated": true`), and un-removes it
  if it was removed. Two devices importing the same file offline converge on
  one `book_id`.
- **No cross-user ownership by hash.** A user can only skip an upload by hash
  if *they* already own that blob. Otherwise they must send the bytes, so knowing
  a hash never grants access to another user's book, and the response never
  reveals that another user has it.
- **Different bytes = different book** in v1, even for the same title. See
  open question Q3.
- Positions and annotations record `file_sha256`, the rendition they were made
  against, so a later rendition change can be detected and re-anchored by text
  quote.
- Clients refer to books by `book_id`. Push ops may instead give
  `"book": {"sha256": "…"}`; the server resolves it for that user. If the user
  has no such book yet, the op returns `retry` with `book_not_found` (upload
  first).

## 5. Data model

Postgres. All user data tables carry `user_id` and every query filters on it.
`rev` columns come from the user's single counter (section 7.1), so revisions
are unique and totally ordered across tables for one user.

| Table | Key columns | Notes |
| --- | --- | --- |
| `users` | `id uuid PK`, `username text UNIQUE` (case-insensitive), `password_hash`, `is_admin`, `created_at`, `disabled_at` | |
| `sync_state` | `user_id PK`, `head_rev bigint`, `min_valid_rev bigint`, `epoch text` | One row per user; the revision counter and lock. `epoch` is random, regenerated by `booksync sync reset-epoch` after a database restore. |
| `devices` | `id uuid PK`, `user_id`, `name`, `platform` (`ios`, `android`, `web`, `agent`, `other`), `client_version`, `created_at`, `last_seen_at`, `last_pull_rev`, `revoked_at` | |
| `tokens` | `id uuid PK`, `user_id`, `device_id`, `kind`, `name`, `scopes text[]`, `token_hash bytea UNIQUE`, `prefix`, `created_at`, `last_used_at`, `expires_at`, `revoked_at` | |
| `blobs` | `sha256 char(64) PK`, `size bigint`, `media_type`, `created_at` | Path derived: `<data_dir>/blobs/ab/cd/<sha256>`. No `user_id`: shared. |
| `books` | `id uuid PK`, `user_id`, `rev`, `title`, `sort_title`, `authors jsonb` (list of `{name, sort_name?, role?}`), `language`, `publisher`, `published`, `description`, `series`, `series_index numeric`, `identifiers jsonb`, `tags text[]`, `favorite bool`, `removed_at`, `cover_sha256 → blobs`, `field_meta jsonb`, `created_at`, `updated_at`, `purged_at` | Metadata initially extracted from the OPF; user edits overwrite. `purged_at` set = tombstone. Index `(user_id, rev)`. |
| `book_files` | `id uuid PK`, `user_id`, `book_id`, `role`, `blob_sha256`, `filename`, `created_at`, `index_state` (`pending`, `ready`, `failed`, `skipped`) | `UNIQUE (user_id, blob_sha256)` gives per-user dedup. |
| `positions` | PK `(user_id, book_id)`, `rev`, `locator jsonb`, `total_progression double`, `file_sha256`, `device_id`, `client_time`, `updated_at`, `deleted_at` | The current position. **Keyed by book, never by locator.** Index `(user_id, rev)`. |
| `device_positions` | PK `(user_id, book_id, device_id)`, `locator jsonb`, `total_progression`, `file_sha256`, `client_time`, `received_at` | Last position each device reported, applied or not. Feeds the "furthest read / other device" UI. Not in the feed. |
| `annotations` | PK `(user_id, id)` with client-generated `id uuid`, `book_id`, `kind` (`highlight`, `note`, `bookmark`), `rev`, `locator jsonb`, `total_progression`, `file_sha256`, `color`, `style`, `note text`, `title`, `client_data jsonb`, `field_meta jsonb`, `created_device_id`, `client_created_at`, `created_at`, `updated_at`, `deleted_at` | One table for all three kinds. `deleted_at` set = tombstone (payload columns nulled). Index `(user_id, rev)`, `(user_id, book_id)`. |
| `applied_ops` | PK `(user_id, op_id)`, `rev`, `result jsonb`, `created_at` | Push idempotency. Pruned after 30 days. |
| `book_text` | PK `(blob_sha256, seq)`, `spine_index`, `href`, `char_start`, `text`, `tsv tsvector` | Search chunks, per blob (shared). GIN index on `tsv`. |
| `uploads` | `id uuid PK`, `user_id`, `sha256`, `size`, `offset`, `filename`, `expires_at`, `created_at` | Resumable uploads in progress; partial bytes in `<data_dir>/uploads/<id>`. |

`field_meta` holds per-field provenance for merge:
`{"note": {"rev": 1043, "device": "5f0c…"}, "color": {"rev": 1012, "device": "77…"}}`.
A field absent from `field_meta` was last written at the row's creation `rev`.

Mutable kinds per annotation field:

| Field | highlight | note | bookmark |
| --- | --- | --- | --- |
| `locator` | required (selection, with `text.highlight`) | required | required (position) |
| `color`, `style` | yes (`yellow`, `green`, `blue`, `pink`, `purple`, `underline`…) | – | – |
| `note` | optional attached note | required text | – |
| `title` | – | – | optional |
| `client_data` | opaque, ≤ 16 KiB | same | same |

`kind` is immutable after creation.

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
| `type` | string |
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

- `sync_state.head_rev` is the user's counter. Every accepted mutation of a
  feed entity (book, position, annotation, including deletes) takes
  `rev = head_rev + 1` via
  `UPDATE sync_state SET head_rev = head_rev + 1 WHERE user_id = $1 RETURNING head_rev`
  inside the writing transaction.
- That row lock is held to commit, so one user's writers are serialized and
  **revisions become visible in order**: a reader can never see rev N+1
  committed while rev N is still pending. This is what makes "everything
  after my cursor" safe. (Different users never contend.)
- A row's `rev` is the rev of its last mutation; earlier revs of that row
  disappear from the feed. The feed is a set of latest states, not an event log.

### 7.2 Pull

`GET /v1/sync/changes?cursor=<opaque>&limit=500` (scope `read`; omit `cursor`
for a full snapshot). Runs in a `REPEATABLE READ` read-only transaction: one
snapshot for rows and `head_rev`. Returns rows from `books`, `positions` and
`annotations` with `rev > cursor`, ordered by `rev`, up to `limit` (max 1000).

```json
{
  "changes": [
    {"type": "book", "id": "8c1d…", "rev": 1040, "deleted": false,
     "data": {"title": "The Left Hand of Darkness", "authors": [{"name": "Ursula K. Le Guin"}],
              "language": "en", "series": "Hainish Cycle", "series_index": 4, "tags": ["sf"],
              "favorite": false, "removed": false,
              "file": {"sha256": "9f86d0…", "size": 482113, "fingerprint": "epub:9f86d0…:482113",
                       "url": "/v1/books/8c1d…/file"},
              "cover_url": "/v1/books/8c1d…/cover", "search_index": "ready",
              "created_at": "2026-12-01T18:02:11Z", "updated_at": "2026-12-04T09:12:40Z"}},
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
  "cursor": "k3J9:1044",
  "has_more": false,
  "head_rev": 1044
}
```

- Position `id` is its `book_id` (one per book).
- `cursor` is the max rev returned, or the snapshot's `head_rev` when nothing
  is returned. It embeds `sync_state.epoch`.
- The server records the request's cursor rev in `devices.last_pull_rev` and
  bumps `last_seen_at`. Pulls have no other side effects; **an acknowledgement
  is simply the next pull's cursor.**
- `410 cursor_expired` if the cursor's epoch differs, its rev is below
  `min_valid_rev`, or above `head_rev` (server restored from an older backup).
  See section 9.

### 7.3 Push

`POST /v1/sync/push` (scope `write`). Up to 500 ops or 4 MiB. Ops are applied
**in order**, in one transaction holding the user's counter lock. A failing op
does not abort the others (each runs in a savepoint).

```json
{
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
     "fields": {"tags": ["sf", "re-read"], "favorite": true}}
  ]
}
```

Op reference:

| type | action | target | `fields` |
| --- | --- | --- | --- |
| `position` | `set` | `book_id` or `book` | `locator`, `file_sha256`, `client_time` |
| `annotation` | `upsert` | `id` (client UUID); `book_id`/`book` required when creating | create: `kind` + kind's fields; update: any subset of mutable fields |
| `annotation` | `delete` | `id` | – |
| `book` | `update` | `id` | any of `title`, `authors`, `series`, `series_index`, `tags`, `favorite`, `removed`, `language`, `description` |

Books are created only by upload (section 10). `base_rev` is the row `rev` the
client last saw (0 if never).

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
| `applied` | Every field was written. | Record `rev`; clear the op. |
| `merged` | Written, but the server combined it with a concurrent change (section 8). `entity` is the result. | Replace local row with `entity`; clear op. |
| `conflict` | Some or all fields were not written because another device changed them after `base_rev`. `entity` is the current server row; `conflicts` lists them. | Adopt `entity`. Optionally surface it and re-push with the new `base_rev` if the user insists. Clear op. |
| `gone` | Target is tombstoned. | Delete locally; clear op. |
| `rejected` | Invalid (`error` has a problem object). | Clear op; log. Never retry unchanged. |
| `retry` | Temporarily impossible, e.g. `book_not_found` before upload. | Keep op; retry later. |

Idempotency: results are stored in `applied_ops` keyed by `(user_id, op_id)`.
A repeated `op_id` returns the stored result with `"replayed": true` and does
nothing else, even if the payload differs.

Echo: pushed changes appear again in the pusher's next pull. The client
compares `rev` with what it recorded from the push result and skips rows it
already has. No origin filtering is needed.

## 8. Conflict rules

Definitions: an incoming write to field *f* of row *r* from device *d* with
`base_rev` *b* is **concurrent** if `field_meta[f].rev > b` and
`field_meta[f].device != d`. Same-device writes are never concurrent with
each other (the device's own outbox orders them). No rule reads client clocks.

| Entity / case | Rule | Result status |
| --- | --- | --- |
| Any field, not concurrent | Write it. | `applied` |
| **Position**, `positions.rev == base_rev` or last writer is this device | Replace current position. | `applied` |
| **Position**, another device moved it after `base_rev` | Keep current position. Store the report in `device_positions`. Return current as `entity`. The client shows Kindle's prompt ("Your iPad is at p. 212, ch. 9. Go there?"); if the user stays, re-push with the new `base_rev`. | `conflict` |
| Position for a removed book | Apply normally (removal is reversible). | per rules above |
| Position for a purged book | Ignored. | `gone` |
| **Annotation create** (`id` unknown) | Insert. Two devices highlighting the same passage create two highlights; the server does not dedupe by locator. | `applied` |
| Annotation create whose `id` exists | Treated as an update with `base_rev` as given. | per field |
| **Annotation `locator`, `color`, `style`, `title`, `client_data`**, concurrent | Server value kept. | `conflict` |
| **Annotation `note`**, concurrent, values differ | Merge, never lose text: `server_note + "\n\n" + incoming_note` (skipped if one contains the other). See Q1. | `merged` |
| **Annotation delete** | Always wins over concurrent edits. Tombstone gets a new `rev`. Deleting a tombstone: no-op, `applied`. | `applied` |
| Update to tombstoned annotation | Ignored. Tombstones are never resurrected; a client wanting it back creates a new UUID. | `gone` |
| **Book metadata** scalar fields, concurrent | Server value kept. | `conflict` |
| **Book `tags`**, concurrent | Union of server and incoming sets. | `merged` |
| **Book `removed`** | Ordinary field (soft remove; reversible; annotations and position kept). Re-uploading the same bytes sets `removed=false`. | per field |
| **Book purge** (`DELETE /v1/books/{id}?purge=true`, REST only) | Tombstones the book, its position and its annotations (each a new `rev`), deletes `book_files`; blob GC removes unreferenced blobs. Irreversible. | – |
| Any op referencing a purged book | Ignored. | `gone` |

Why this converges: the server applies ops in one serialized order per user;
every outcome is a deterministic function of the current row and the op; every
change gets a rev; every client eventually pulls every rev and adopts the
server row. Devices never merge independently, so they cannot disagree.

## 9. Tombstones and full resync

| Item | Rule |
| --- | --- |
| Tombstones | Annotation rows with `deleted_at`, book rows with `purged_at`, position rows with `deleted_at` (purge only). Payload nulled except ids and `book_id`. They appear in the feed as `"deleted": true`. |
| Retention | `BOOKSYNC_TOMBSTONE_RETENTION_DAYS` (default 180). A daily in-process job (and CLI `booksync sync prune`) hard-deletes older tombstones and sets `sync_state.min_valid_rev` to the highest pruned rev. |
| Stale cursor | `410 cursor_expired` when the cursor rev < `min_valid_rev`, rev > `head_rev`, or epoch differs. |
| Full resync | Client pulls with no cursor until `has_more=false`, staging the ids it sees. Then, in one local transaction: upsert all seen rows; delete local synced rows (ones that have a server rev) that were not seen; keep rows that exist only in the outbox (never pushed) and push them afterwards. Then store the new cursor. |
| Device staleness | `GET /v1/devices` shows `last_pull_rev` and `last_seen_at`, so a user can see which device would need a full resync. Pruning does not wait for stale devices. |
| Epoch | After restoring the database from backup, the admin runs `booksync sync reset-epoch`; every client then gets `410` and full-resyncs, instead of silently missing revs it already saw from the lost timeline. Outbox ops are re-pushed; their `op_id`s may be unknown to the restored server, which is safe because ops are state-based. |

## 10. Book upload and download

### 10.1 Single-shot upload (scripts, agents, small books)

`POST /v1/books` (scope `write`), `multipart/form-data` with `file` and
optional `sha256` (verified if given), or a raw `application/epub+zip` body
with optional `Content-Digest: sha-256=:<base64>:` header. Max
`BOOKSYNC_MAX_UPLOAD_MB` (default 200).

Server steps: stream to a temp file under `data_dir` while hashing → verify
the digest if supplied (`422 checksum_mismatch`) → validate EPUB (zip,
`mimetype` = `application/epub+zip`, `META-INF/container.xml`, OPF parses;
total uncompressed size ≤ 20× compressed and ≤ 2 GiB; XML parsed with
`defusedxml`) → dedup → atomic rename into the blob store → create book,
extract metadata and cover → allocate rev → queue search indexing.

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
| `POST /v1/uploads` `{"sha256": "9f86d0…", "size": 482113, "filename": "lhod.epub"}` | `201 {"id": "u-…", "offset": 0, "expires_at": "…", "chunk_size": 8388608}`, or `200 {"status": "exists", "book": {…}}` if the user already has these bytes |
| `HEAD /v1/uploads/{id}` | `204`, `Upload-Offset: <n>` |
| `PATCH /v1/uploads/{id}` with `Upload-Offset: <n>`, `Content-Type: application/offset+octet-stream`, body = next chunk | `204` + new `Upload-Offset`; `409 upload_offset_mismatch` (with current offset) if `n` ≠ stored offset |
| final `PATCH` (offset reaches `size`) | Server re-hashes the assembled file, then proceeds as 10.1: `201 {"book": …}` or `422 checksum_mismatch` (upload discarded) |
| `DELETE /v1/uploads/{id}` | `204`, abandons |

Uploads expire after 24 h idle; a job deletes them.

### 10.3 Download

`GET /v1/books/{id}/file` (scope `read`):

- `200`, or `206` for `Range: bytes=…` (single range); `416` if unsatisfiable.
- Headers: `ETag: "sha256:<hex>"`, `Content-Digest: sha-256=:<base64>:`
  (of the whole file), `Accept-Ranges: bytes`, `Content-Length`,
  `Content-Type: application/epub+zip`, `Content-Disposition`.
- `If-None-Match` → `304`; `If-Range` honoured.
- The client resumes with `Range` + `If-Range`, then MUST verify the sha256 of
  the complete file against the book's `file.sha256` before using it.

`GET /v1/books/{id}/cover` returns the extracted cover image (`ETag` = its
sha256), `404 no_cover` if none.

## 11. Library and annotation REST API

For agents, scripts and a future web UI. Writes go through the same merge
engine as push (section 8), with the token's device as author. `If-Match:
"<rev>"` supplies `base_rev`; without it, `base_rev` = current rev
(last-writer-wins, for scripts that don't care).

| Method and path | Purpose |
| --- | --- |
| `GET /v1/books?q=&tag=&removed=false&sort=title\|added\|recent&limit=&page_token=` | List library. `q` matches title, author, series. |
| `GET /v1/books/{id}` | One book, with `position` embedded. |
| `PATCH /v1/books/{id}` | Edit metadata. `409 precondition_failed` with the current row when `If-Match` is stale and a field conflicts. |
| `DELETE /v1/books/{id}` | Soft remove (`removed=true`). `?purge=true` purges. |
| `GET /v1/books/{id}/positions` | Current position plus each device's last reported position (for "furthest read"). |
| `GET /v1/books/{id}/annotations?kind=&limit=&page_token=` | Live annotations in reading order (`total_progression`). `?format=markdown` exports. |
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
indexed once per blob and shared by every user who owns it. Text search
configuration: from the book's `dc:language` when Postgres has a matching
configuration (`english`, `french`, …), else `simple`. See Q5.

**Query.** `GET /v1/search?q=<text>&book_id=<optional>&limit=20&page_token=`
(scope `read`). `q` uses `websearch_to_tsquery` syntax (quotes, `or`, `-`).
Only the user's own non-removed books are searched.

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
`index_pending` lists books not yet searchable.

Agents can also fetch text: `GET /v1/books/{id}/text?href=<href>` returns the
extracted plain text of one spine item, and `GET /v1/books/{id}/toc` the
navigation document as JSON. (Phase 3 unless trivial.)

## 13. Later phases (sketch)

| Feature | Sketch |
| --- | --- |
| Reading history and stats | `reading_sessions` table: client UUID, `book_id`, `device_id`, `client_started_at`, `duration_s`, `start_progression`, `end_progression`, `pages`. Insert-only push op (`type: "session"`), idempotent by id, no conflicts. `GET /v1/stats?from=&to=` aggregates. Client times are fine here: they are facts about the session, not ordering. |
| Import/export | `GET /v1/export` streams a zip: `manifest.json` (books, positions, annotations, sessions in the feed's JSON shapes) + `books/<sha256>.epub`. `POST /v1/import` accepts the same; ids preserved, dedup by sha256. Also Markdown annotation export. |
| Collections | `collections` + `collection_books`, both feed entities, same rules. |
| MCP server | Thin wrapper over the REST API with an `api` token. |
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
 "errors": []}
```

`errors` lists field problems for validation: `[{"path": "ops[2].fields.locator.href", "code": "required"}]`.

| HTTP | `code` | When |
| --- | --- | --- |
| 400 | `bad_request` | Malformed JSON, bad header |
| 401 | `unauthenticated`, `invalid_token`, `token_revoked`, `token_expired`, `invalid_credentials` | |
| 403 | `insufficient_scope`, `forbidden` | |
| 404 | `not_found`, `no_cover` | Also for other users' resources (never 403, so ids don't leak) |
| 409 | `precondition_failed`, `upload_offset_mismatch`, `username_taken` | |
| 410 | `cursor_expired`, `gone` | |
| 413 | `payload_too_large` | |
| 415 | `unsupported_media_type` | |
| 416 | `range_not_satisfiable` | |
| 422 | `validation_failed`, `invalid_locator`, `invalid_epub`, `checksum_mismatch` | |
| 426 | `client_too_old` | |
| 429 | `rate_limited` | With `Retry-After` |
| 500/503 | `internal`, `unavailable` | Clients back off exponentially (1 s → 5 min, jitter) |

Inside a push response, per-op errors use the same problem object under
`error`; the HTTP status of the push itself is 200.

## 16. Client obligations

The server can only be as correct as the client's bookkeeping. A conforming
client:

1. Writes every local mutation **and** its outbox op in the same local
   transaction, from every code path that mutates synced data (one persistence
   boundary, not UI notifications).
2. Gives each op a UUID `op_id` when it is enqueued and persists it; retries
   reuse it. May coalesce unsent ops on the same row (keep the earliest
   `base_rev`).
3. Applies a pulled page **and** stores its cursor in one local transaction.
   Never advances the cursor before the apply is durable.
4. Marks rows applied from the server as clean, without enqueueing ops or
   bumping local edit timestamps (no echo).
5. Order per sync: push outbox (in enqueue order) → pull until `has_more=false`
   → repeat if the outbox grew. Triggers: launch, foreground, background
   refresh, after a debounced position change (≥ 5 s idle or on leaving the
   book), and after any annotation edit.
6. Uploads (or claims) a book before pushing ops that reference it; ops that
   return `retry` stay queued.
7. Partitions local sync state per (server URL, user id); switching account
   never mixes outboxes or cursors.
8. Verifies the sha256 of every downloaded book.
9. Uses HTTPS except to hosts the user explicitly marks as LAN/Tailscale;
   no blanket arbitrary-loads exception.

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
| 10 | Whole-collection snapshots, no incremental change stream | Per-user revision feed with cursor paging (section 7). |
| 11 | Logical book vs file/rendition conflated (converted Kindle `sourceCanonicalKey`) | `books` vs `book_files`; annotations record `file_sha256` (section 4). |
| 12 | OPF-relative vs container-relative hrefs needed ad hoc resolution | Hrefs are container-root-relative, validated by the server; search results emit the same form. |
| 13 | CFI doesn't round-trip across engines | Server ignores CFI; resume and re-anchor by `href` + `progression` + text quote. |
| 14 | Old clients, account switching, crash between push and cursor commit untested | `sync_protocol` negotiation (`426`), per-account partitioning (16.7), idempotent replays; task 0010 adds a two-device convergence test harness. |
| 15 | Global arbitrary-HTTP exception and Basic auth to WebDAV | Bearer tokens, no passwords stored on the device after login, HTTPS by default (16.9). |

## 18. Open questions

For the owner. Each has a default this spec assumes; changing it is cheap
until task 0009 lands.

| # | Question | Default in this spec |
| --- | --- | --- |
| Q1 | Concurrent edits to an annotation's note: server-side concatenation, or keep the server's text and report a conflict for the client to resolve? | Concatenate (never lose text). |
| Q2 | Position conflicts: prompt the user (Kindle style), or auto-adopt the other device's position when it is further ahead? | Keep current server position, client prompts. |
| Q3 | Same book, different bytes (new download, fixed edition): separate books, or let the user merge them into one logical book and re-anchor annotations by text quote? | Separate books in v1; schema allows merging later. |
| Q4 | Household: purely separate libraries per user, or a shared family library with per-user positions and annotations? | Separate libraries; blobs deduplicated on disk only. |
| Q5 | Search stemming: language-aware configurations per book, or `simple` everywhere (predictable, works for every language, no stemming)? | Per-book language when Postgres supports it, else `simple`. |
| Q6 | Tombstone retention: is 180 days right for devices that may sit unused for months? (Only costs a full resync when exceeded.) | 180 days. |
| Q7 | Auth: username + password only in v1, or also OIDC / passkeys for households already running an identity provider? | Password + tokens; OIDC later if asked. |
| Q8 | Should the server keep an append-only history of positions (for "reading timeline" stats) beyond `device_positions`, or derive that from reading sessions in Phase 3? | Derive from reading sessions. |
