# Sync protocol and server data model (v1)

Status: **draft**; owner decisions recorded 2026-12-05 (§18). Protocol
version: `sync_protocol = 1`, HTTP API `/v1`.

Addendum 2026-12-07: §21 specifies agent-managed device libraries and an
owner-created `agent` token kind. This is a contract for follow-up implementation;
the new endpoints and token kind are not implemented by this spec task.

Addendum 2026-12-07: §22 specifies per-user ordered collections, synced and
editable by agents. It is also a contract for follow-up implementation; nothing
in it is implemented yet.

Addendum 2026-12-10: §23 specifies per-user preferences, synced between one
user's devices. The server side is implemented with it.

This is the contract between Shpindex and its clients: the iOS reader
Shpindle (a VReader fork on Readium), scripts and AI agents. It is written
to be implemented directly. Where it says MUST, tests should check it.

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
[19 Changes after review](#19-changes-after-review) · [20 Web UI](#20-web-ui) ·
[21 Agent-managed device library](#21-agent-managed-device-library) ·
[22 Collections](#22-collections) ·
[23 User preferences](#23-user-preferences)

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
| Unknown request fields | Ignored except sync operations, library/annotation REST write bodies (§7.3), and the extension bodies in §21, §22 and §23. Unknown response fields: clients MUST ignore. |
| Content types | `application/json`; errors `application/problem+json`; books `application/epub+zip`. |
| Request body size | Ordinary requests (including JSON and web forms) are bounded before parsing by `BOOKSYNC_MAX_REQUEST_BODY_BYTES` (default 4194304 bytes / 4 MiB, preserving §7.3’s push allowance). Oversized declared lengths are rejected before reading; missing or understated lengths are bounded while reading, returning `413 payload_too_large` without draining the remainder. Streaming `POST /v1/books`, `POST /web/books/upload`, and `PATCH /v1/uploads/{id}` retain their existing file/chunk limits (§10). Route-specific smaller limits still apply. Clients split large sync batches when they receive 413. |
| Client identification | Clients SHOULD send `Booksync-Client: <name>/<version> (sync <n>)`, e.g. `vreader-ios/0.4.0 (sync 1)`. |

## 3. Identities and auth

### 3.1 Entities

| Entity | Notes |
| --- | --- |
| **Tenant** | A library owner: either a solo user's personal tenant or a multi-user **team** (a team *is* a tenant; a solo user is a tenant of one). Each tenant owns one isolated library (§4). Users belong to one tenant in v1 (Q11, §18, owner-may-flip). Created with `booksync tenant add <name>` or implicitly on `booksync user add <name>`. |
| **User** | Belongs to exactly one tenant. Members of the same tenant share that tenant's library (§4); each user keeps their own devices, tokens, positions, book states (`favorite`), annotations and (later) reading sessions. Carries `share_with_team` (default `true`, owner-may-flip; Q13–Q14, §18): on a team, other members can view the user's annotations and current reading positions read-only while `share_with_team` is `true` (§7.4, §11). No self-registration and no user-, tenant- or invite-management API in v1 (Q12, §18, owner-may-flip): managed via CLI only. A user with `disabled_at` set cannot log in, all their tokens get `401 user_disabled`, and they are hidden from teammates (treated as ineligible for teammate visibility, emitting a visibility tombstone; re-enabling reseeds teammates if `share_with_team` is `true`, and preserves any existing visibility tombstone if `share_with_team` is `false`; Q17, §18, owner-may-flip). |
| **Device** | One install of a client, or one agent/script identity. Every token is bound to exactly one device, so every write has a `device_id`. |
| **Token** | Opaque bearer secret, `bks_` + 32 random bytes base32 (no padding). The server stores only `sha256(token)` and an 8-char display prefix. Long-lived, revocable, optional expiry. No JWT, no refresh tokens. |

CLI management (server admin only; no invite API in v1):

- `booksync tenant add <name>` — creates a new tenant with unique case-insensitive `name`.
- `booksync user add <name> [--tenant <tenant>]` — creates a user (`share_with_team = true`). Without `--tenant`, creates a new solo tenant (named `<name>`, or `<name>-<short-id>` if taken) and places the user in it. With `--tenant` (name or UUID), adds the user to that existing tenant and bumps its `team_reseed_epoch` (§7.4).
- `booksync team add <tenant> <user>` — moves an existing user into `<tenant>` (name or UUID). **Default (owner-may-flip; Q19, §18):** if the user's current tenant has any non-purged books (`books` with `purged_at IS NULL`) or other members, reject the move with a clear CLI error (no implicit book transfer or library merge; leaving another team must go through `booksync team remove` first). For a solo user whose prior tenant has no non-purged books, moves the user under the `sync_state` lock, discards any open `uploads` in the prior tenant, clears any stale `team_visibility_tombstones` row for `(target_tenant, user)`, and increments `target_tenant.team_reseed_epoch`.
- `booksync team remove <tenant> <user>` — removes `<user>` from `<tenant>` (rejected if `<user>` is the sole member of `<tenant>`, to avoid orphaning a library). **Default (owner-may-flip; Q15, §18):** under the `sync_state` lock, creates a new solo tenant for `<user>` without copying books, moves `users.tenant_id`, discards any open `uploads` of `<user>` in `<tenant>`, records a `team_visibility_tombstones` entry in `<tenant>` (so former teammates evict `<user>`'s cached rows, §7.4), tombstones `<user>`'s live `positions`, `book_states` and `annotations` on `<tenant>`'s books (payload-free, distinct consecutive revs; delivered to `<user>` via §7.2), and deletes `<user>`'s `device_positions` on those books. Prior `applied_ops` rows are retained for duplicate-write protection until normal pruning, while cross-tenant replay never returns stored old-tenant payloads (§7.3).

Token kinds and scopes:

| Kind | Created by | Default scopes | Device |
| --- | --- | --- | --- |
| `device` | `POST /v1/auth/login` | `read write` | the logging-in device (created or reused) |
| `api` | `POST /v1/tokens`, or CLI `booksync token add <user> <name>` | `read` (opt-in `write`) | a new device row with `platform: "agent"` |
| `agent` | Owner's device token via `POST /v1/tokens` with `kind: "agent"` (§21.3), including the web UI | fixed `read write`, subject to §21.3 exclusions | a new device row with `platform: "agent"` |

Scopes: `read` (all GETs and pulls, including `/v1/me`, `/v1/team`, teammate book reads, and `/v1/team/changes`) and `write` (push, upload, PATCH/DELETE, including `PATCH /v1/me`).
`write` covers the whole **tenant** library: any member of the tenant can add a
book, edit its metadata, remove or purge it (team trust; no per-book
permissions within a tenant, and strict isolation between tenants).
`PATCH /v1/me` (toggling `share_with_team`) requires `write` scope and by
default allows `device`, `api` and `agent` kinds, with no additional
device-kind restriction (Q18, §18, owner-may-flip; agent extension §21.3).
**Credential management** (`POST /v1/tokens`, `DELETE /v1/tokens/{id}`,
`PATCH`/`DELETE /v1/devices/{id}`) and **book purge**
(`DELETE /v1/books/{id}?purge=true`) additionally require a `device`-kind
token, so a leaked agent token cannot mint tokens, revoke the user's phone,
or irreversibly delete every team member's annotations on a book. Agent tokens
with `write` can still remove (reversibly). There is no write scope or route
for modifying a teammate's annotations or positions.
The `agent` kind extends this model with broad account data access but no
credential-management access, including token listing (§21.3). Device-library
intent writes are data operations, not device rename/revocation (§21).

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
(otherwise one bad login behind a reverse proxy would lock out all users on
the server); the in-memory limiter map is bounded and evicts old entries.
Passwords are hashed with Argon2id.
`POST /v1/auth/logout` revokes the calling token. `GET /v1/me` (scope `read`)
returns the user, `tenant_id`, `share_with_team`, device and scopes of the
calling token; `PATCH /v1/me` (scope `write`, `device`, `api` or `agent` kind)
updates the caller's `share_with_team` flag (§11).

### 3.3 Agent flow

Legacy scoped API token example; for the broad account-data `agent` kind,
see §21.3.

```http
POST /v1/tokens            (device token with write scope)
{"name": "reading-notes agent", "scopes": ["read"], "expires_at": null}

201 Created
{"id": "c9…", "token": "bks_…", "prefix": "bks_6Q2M", "device_id": "77…", "scopes": ["read"], "expires_at": null}
```

The secret is returned once. `GET /v1/tokens` returns a plain JSON array (no
pagination) of all the user's tokens, including device, api and agent kinds,
without secrets, so a single stale
device token can be revoked with `DELETE /v1/tokens/{id}`. The `agent` kind
and its stricter credential restrictions are specified in §21.3.

### 3.4 Devices

`GET /v1/devices` returns a plain JSON array (no pagination):
`[{id, name, platform, client_version, created_at, last_seen_at, last_pull_rev, revoked_at, current: bool}]`.
§21.4 adds optional `library_management` capability/reporting metadata.
`PATCH /v1/devices/{id}` renames. `DELETE /v1/devices/{id}` revokes the device
and all its tokens; its history (positions, authored annotations) remains.

## 4. Book identity

| Concept | Definition |
| --- | --- |
| **Blob** | Exact bytes, identified by `sha256` (64 lowercase hex) + `size`. Stored once on disk in global content-addressed storage, without `tenant_id`. Never addressed directly by clients; every access goes through a tenant-scoped library row. |
| **Fingerprint** | `epub:<sha256>:<size>`, identical to VReader's `DocumentFingerprint.canonicalKey` for EPUBs, so the client can match local books without new code. |
| **Tenant** | The owner of one library: either a solo user (a tenant of one) or a multi-user **team**. Libraries are fully isolated across tenants; a tenant can never learn another tenant's books exist. |
| **Library** | One tenant's collection of books. Books, their files, covers, metadata (including `tags` and `removed`) and full-text search are scoped to that tenant and shared only among its members. Positions (with `device_positions` and position offers), book states (`favorite`), annotations and reading sessions are per user; on a team, annotations and current positions are readable by teammates by default (§7.4, §11). |
| **Book** | A *logical* book in one tenant's library: a tenant-scoped entry with metadata, tags and files, shared by members of that tenant, on which each member has their own position, book state and annotations. Server-assigned UUID `book_id`. |
| **Book file** | A rendition of a book: `(tenant_id, book_id, role, blob)`, constrained so the file and its book belong to the same tenant. Exactly one `epub` row contains the bytes clients read. Converted books also have one or more `original` rows containing uploaded Kindle bytes. Originals are not downloadable (§10.3). |

Rules:

- **Dedup is tenant-wide by uploaded sha256, matching either file role.**
  Uploading bytes the caller's tenant library already has, whichever team
  member uploaded them, returns the
  existing book (`200`, `"deduplicated": true`); a teammate's upload of the
  same file is the same book. If it was removed, it is un-removed as an
  ordinary `removed=false` write: new `rev` and `field_meta.removed` updated,
  so every device in that tenant pulls the change. Two devices (of one user or
  of teammates) importing the same file offline converge on one `book_id`.
  Uploading bytes that exist only in *another* tenant's library creates a new
  `book_id` in the caller's tenant (`201`, `"deduplicated": false`) while
  reusing the global `blobs` row internally on disk.
- **Skipping an upload by hash is tenant-scoped.** `POST /v1/uploads` returns
  `exists` only when the caller's tenant already has a book with that hash;
  otherwise it starts a normal upload session, just as for an unseen hash
  (§10.2). A tenant can never probe whether another tenant holds a given file.
- **Different bytes = different book**, except when distinct Kindle originals
  produce an EPUB already in the tenant. Attach each original to that existing
  book and return it as deduplicated. Several `original` rows are allowed; there
  is exactly one `epub` row. Never replace an existing EPUB rendition: locators
  and annotations refer to its paths. Calibre output is not byte-stable, so an
  original's hash remains its identity even when a later conversion differs.
  Both original and converted hashes are looked up inside the `sync_state` lock;
  conversion happens before taking that lock. Concurrent identical originals
  therefore converge on one book, with the original EPUB rendition unchanged.
- Positions and annotations record `file_sha256`, the rendition they were made
  against, so a later rendition change can be detected and re-anchored by text
  quote.
- Clients refer to books by `book_id`. Push ops may instead give
  `"book": {"sha256": "…"}`; the server resolves it **only in the caller's
  tenant library**, matching `epub` or `original` hashes. If that tenant has
  no such book yet (even if another tenant does), the op returns `retry` with `book_not_found` (upload first). A
  `book_id` that doesn't resolve in the caller's tenant returns `gone`
  (indistinguishable from a purged book, so cross-tenant IDs never leak).

## 5. Data model

Postgres. Tables fall into three scoping tiers:

- **Tenant-scoped library tables** (`tenants`, `books`, `book_files`,
  `team_visibility_tombstones`): carry `tenant_id` (or `id` on `tenants`).
  Every query filters by the caller's `tenant_id`.
- **Global content-addressed storage** (`blobs`, `book_text`): have **no**
  `tenant_id` and store no duplicate bytes or FTS chunks across tenants.
  Accessed exclusively through tenant-scoped joins; blob GC checks references
  across **all** tenants (`book_files.blob_sha256` and `books.cover_sha256`).
- **Per-user tables** (`users`, `devices`, `tokens`, `positions`,
  `device_positions`, `book_states`, `annotations`, `applied_ops`, `uploads`):
  carry `user_id` (and `users`, `uploads`, and `applied_ops` also carry
  `tenant_id`). All
  writes and caller REST reads filter by `user_id = caller.id`; teammate
  read-only views (§7.4, §11) read `positions` and `annotations` only for
  eligible teammates (`tenant_id = caller.tenant_id`, `share_with_team = true`,
  `disabled_at IS NULL`, `user_id != caller.id`).

`rev` columns come from the server's single counter (section 7.1), so
revisions are unique and totally ordered across tables, users and tenants.

| Table | Key columns | Notes |
| --- | --- | --- |
| `tenants` | `id uuid PK`, `name text UNIQUE` (case-insensitive), `team_reseed_epoch bigint NOT NULL DEFAULT 1`, `created_at` | One library per tenant; a solo user is a tenant of one, a team is a multi-user tenant. `team_reseed_epoch` increments whenever teammate visibility expands (§7.4). |
| `users` | `id uuid PK`, `tenant_id uuid NOT NULL → tenants`, `username text UNIQUE` (case-insensitive), `password_hash`, `share_with_team bool NOT NULL DEFAULT true`, `created_at`, `disabled_at` | Index `(tenant_id)`. One tenant per user in v1 (Q11, §18). `share_with_team` is owner-may-flip (Q13–Q14, §18). |
| `sync_state` | `id smallint PK CHECK (id = 1)`, `head_rev bigint`, `min_valid_rev bigint`, `epoch text` | Exactly one row, created by the migration: the server-wide revision counter and lock. `epoch` is random, regenerated by `booksync sync reset-epoch` after a database restore. |
| `devices` | `id uuid PK`, `user_id`, `name`, `platform` (`ios`, `android`, `web`, `agent`, `other`), `client_version`, `created_at`, `last_seen_at`, `last_pull_rev`, `revoked_at` | |
| `tokens` | `id uuid PK`, `user_id`, `device_id`, `kind`, `name`, `scopes text[]`, `token_hash bytea UNIQUE`, `prefix`, `created_at`, `last_used_at`, `expires_at`, `revoked_at` | |
| `blobs` | `sha256 char(64) PK`, `size bigint`, `media_type`, `created_at` | Global content-addressed storage (no `tenant_id`). Path derived: `<data_dir>/blobs/ab/cd/<sha256>`. Blob GC deletes a row and file only when unreferenced by any `book_files.blob_sha256` or `books.cover_sha256` across **all** tenants. |
| `books` | `id uuid PK`, `tenant_id uuid NOT NULL → tenants`, `rev`, `title`, `sort_title`, `authors jsonb` (list of `{name, sort_name?, role?}`), `language`, `publisher`, `published`, `description`, `series`, `series_index numeric`, `identifiers jsonb`, `tags text[]`, `removed_at`, `cover_sha256 → blobs`, `field_meta jsonb`, `created_at`, `updated_at`, `purged_at` | Metadata initially extracted from the OPF; edits overwrite. `purged_at` set = tombstone. `UNIQUE (tenant_id, id)` (for same-tenant FK from `book_files`). Index `(tenant_id, rev)`. |
| `book_files` | `id uuid PK`, `tenant_id uuid NOT NULL`, `book_id`, `role`, `blob_sha256 → blobs`, `filename`, `created_at`, `index_state` (`pending`, `ready`, `failed`, `skipped`) | Composite FK `(tenant_id, book_id) → books (tenant_id, id)` enforces that a file and its book belong to the same tenant. `UNIQUE (tenant_id, blob_sha256)` gives tenant-wide dedup across `epub` and `original` roles. One `epub` per book, multiple `original` rows allowed. Index `(blob_sha256)` for global GC and indexing reuse. |
| `positions` | PK `(user_id, book_id)`, `rev`, `locator jsonb`, `total_progression double`, `file_sha256`, `device_id`, `client_time`, `updated_at`, `deleted_at` | The current position. **Keyed by book, never by locator.** `deleted_at` set = payload-free tombstone (purge or team leave; `locator`, `total_progression`, `file_sha256`, `device_id`, `client_time` nulled). Index `(user_id, rev)`, `(book_id)`. |
| `device_positions` | PK `(user_id, book_id, device_id)`, `locator jsonb`, `total_progression`, `file_sha256`, `client_time`, `received_at` | Last position each device reported, applied or not. Feeds the caller's "furthest read / other device" UI. Not in any feed and never exposed to teammates. |
| `book_states` | PK `(user_id, book_id)`, `rev`, `favorite bool`, `field_meta jsonb`, `updated_at`, `deleted_at` | The user's own flags on a book; v1 has only `favorite`. Created on first write; no row = defaults. Never exposed to teammates (Q16, §18). `deleted_at` set = payload-free tombstone (purge or team leave; `favorite` and `field_meta` cleared). Index `(user_id, rev)`. |
| `annotations` | PK `(user_id, id)` with client-generated `id uuid`, `book_id`, `kind` (`highlight`, `note`, `bookmark`, `ink`), `rev`, `locator jsonb`, `total_progression`, `file_sha256`, `color`, `style`, `note text`, `title`, `strokes jsonb`, `opacity double`, `width double`, `layout jsonb`, `client_data jsonb`, `field_meta jsonb`, `created_device_id`, `client_created_at`, `created_at`, `updated_at`, `deleted_at` | One table for all four kinds. PK `(user_id, id)` isolates each user's UUID namespace: a caller-owned annotation may share a UUID with a teammate's and never modifies that teammate's row. `deleted_at` set = payload-free tombstone (delete, purge, or team leave; payload columns — including `strokes`, `opacity`, `width`, `layout` — nulled). Index `(user_id, rev)`, `(user_id, book_id)`, `(book_id)` (purge and teammate queries). |
| `applied_ops` | PK `(user_id, op_id)`, `tenant_id uuid NOT NULL → tenants`, `payload_hash bytea`, `rev`, `result jsonb`, `created_at` | Push idempotency; decided outcomes only, bound to originating `tenant_id` (§7.3). Lookup stays `(user_id, op_id)` to preserve duplicate-write protection across tenant moves; replay re-checks tenant and target authorization before returning stored payloads. Pruned after 30 days. |
| `book_text` | PK `(blob_sha256, seq)`, FK `blob_sha256 → blobs ON DELETE CASCADE`, `spine_index`, `href`, `char_start`, `text`, `tsv tsvector` | Global search chunks, per blob (no `tenant_id`, no duplicate chunks). `tsv` is `to_tsvector('english', text)` (a stored generated column is fine). GIN index on `tsv`. Queried only via tenant-scoped joins (§12). |
| `uploads` | `id uuid PK`, `user_id`, `tenant_id uuid NOT NULL → tenants`, `sha256`, `size`, `offset`, `filename`, `expires_at`, `created_at` | Resumable uploads in progress; partial bytes in `<data_dir>/uploads/<id>`. Scoped to `(user_id, tenant_id)`; abandoned if the user switches tenants. |
| `team_visibility_tombstones` | PK `(tenant_id, user_id)`, `rev bigint`, `updated_at` | Visibility eviction markers for teammates in `tenant_id` who turned off `share_with_team`, were disabled, or left the tenant (§7.4). Index `(tenant_id, rev)`. Pruned alongside other tombstones when `min_valid_rev` advances (§9). |

`field_meta` holds per-field provenance for merge:
`{"note": {"rev": 1043, "device": "5f0c…"}, "color": {"rev": 1012, "device": "77…"}}`.

- **Annotations:** on creation, every provided field gets
  `{rev: <creation rev>, device: <creating device>}`.
- **Books and book states:** metadata extracted from the OPF, and a book
  state's defaults, get no entry. **A field with no
  entry counts as `rev 0`**, so the first user edit of any extracted field
  never conflicts. Every edit records `{rev, device}`.

Mutable kinds per annotation field:

| Field | highlight | note | bookmark | ink |
| --- | --- | --- | --- | --- |
| `locator` | required (selection, with `text.highlight`) | required | required (position) | required (page-start anchor locator with `href` and `locations.progression`, §6) |
| `color` | open string ≤ 32 chars: named (`yellow`) or legacy hex (`#f0d25a`) | – | – | required on create; open string ≤ 32 chars reusing highlight palette names (`yellow`, etc.) or legacy hex |
| `style` | optional open string ≤ 32 chars (e.g. `underline`) | – | – | – |
| `note` | optional attached note, ≤ 64 KiB | required text, ≤ 64 KiB | – | – |
| `title` | – | – | optional | – |
| `strokes` | – | – | – | required; non-empty list of strokes (see below), ≤ 4000 points and ≤ 64 KiB compact JSON |
| `opacity` | – | – | – | optional on create (default `0.35`); finite number in `(0, 1]` |
| `width` | – | – | – | required on create; stroke width normalized to authored page content box width, finite number in `(0, 0.25]` |
| `layout` | – | – | – | required; layout fingerprint `{aspect_ratio, font_size, layout_id}`, ≤ 1 KiB |
| `client_data` | opaque, ≤ 16 KiB | same | same | same |

**Ink annotation payload (`kind = "ink"`):** one record represents a drawing
session on a page (a set of translucent highlighter strokes), not an individual
stroke (Q22, §18). Multiple `ink` records may exist on the same page.

- **`strokes`**: non-empty JSON array of strokes. Each stroke is a flat array
  of fixed-precision integers `[x0, y0, x1, y1, …]` of even length ≥ 2 (at
  least one `(x, y)` point), where each integer is in `[0, 10000]` representing
  a coordinate normalized `0..1` to the authored page **content box** (the
  reader's page content area excluding margins; `0` = top/left edge, `10000` =
  bottom/right edge; booleans and floats are rejected). Total points across all
  strokes (`sum(len(s) // 2)`) MUST be in `1..4000`, and the compact UTF-8 JSON
  encoding of `strokes` MUST be ≤ 64 KiB (`65536` bytes) as a defensive cap
  (the largest valid 4000-point compact encoding is 56,001 bytes: 4000
  singleton strokes of `[10000,10000]`) (Q23, §18). Empty `strokes` (`[]`) is
  rejected: erasing the last stroke deletes the record (tombstone) instead.
- **`opacity`**: translucent ink alpha in `(0, 1]` (booleans and non-finite
  numbers rejected). Omitted on create defaults to `0.35`; an explicit `null`
  is rejected, on create and on update.
- **`width`**: normalized stroke width relative to the authored page content
  box width in `(0, 0.25]` (e.g. `0.03` ≈ 3% of page content box width).
- **`layout`**: layout fingerprint object recording the authored page geometry
  so clients can detect reflow and preserve aspect ratio (Q24, §18). Exact
  allowed keys (unknown keys rejected with `unknown_field`; compact JSON ≤ 1 KiB):
  - `aspect_ratio`: finite number in `(0.1, 10.0)` — authored page content box
    `width / height` (excluding margins).
  - `font_size`: finite number in `(0, 1000]` — reader base font size (points
    or scale percentage, consistent per `layout_id`).
  - `layout_id`: non-empty string ≤ 128 chars identifying the reader layout
    engine/mode (e.g. `"readium-epub-paginated-v1"`).
- **Validation errors:** oversize point counts, oversize byte payloads,
  out-of-range coordinates/numbers, disallowed fields for the kind, or empty
  `strokes` are rejected with the standard error model (`422 validation_failed`
  on REST; `status: "rejected"` with a `validation_failed` problem object on
  push). Extra keys in `fields` or `layout` return `unknown_field`.

`kind`, `book_id` and `client_created_at` are immutable after creation
(`rejected`, `immutable_field`); resubmitting the same value is allowed.
Annotation titles and book short text (title, series, language) are limited to
1024 characters; book descriptions are limited to 64 KiB of UTF-8 text.

**Book metadata caps.** A book has at most 64 `tags` (`MAX_TAGS`) and 32
`authors` (`MAX_AUTHORS`); each tag and each author `name`, `sort_name` and
`role` is at most 256 characters (`MAX_TAG_LENGTH`, `MAX_AUTHOR_FIELD_LENGTH`).
Client-sent values over a limit (REST `PATCH`, push `book/update`) are rejected
(`422 validation_failed` / `rejected`); a concurrent tag union that would exceed
64 is likewise rejected. Authors extracted from an uploaded EPUB's OPF are
silently truncated to the same limits (an info-level log line records it).

### 5.1 Migration from the household model

Existing single-household installs upgrade in one transactional Alembic
migration so they behave identically after upgrade, with every existing user in
one shared `"household"` team tenant:

1. **Schema additions:** create `tenants` (case-insensitive unique index on
   `lower(name)`) and `team_visibility_tombstones`; add nullable `tenant_id` to
   `users`, `books`, `book_files`, `uploads`, and `applied_ops`, and add
   `share_with_team bool NOT NULL DEFAULT true` to `users`.
2. **Backfill:** if any row exists in `users`, `books`, `book_files`,
   `uploads`, or `applied_ops`, insert one default tenant named `"household"`
   (`team_reseed_epoch = 1`) and backfill `tenant_id` on all existing rows in
   those five tables to that tenant's ID. `blobs`, `book_text`, and `sync_state`
   are untouched. Existing clients that present legacy 3-part cursors
   (`i:<epoch>:<rev>` / `s:<epoch>:<rev>`) receive `410 cursor_expired` with
   `reason: "epoch_changed"`, prompting one non-destructive full resync to
   obtain tenant-scoped 4-part cursors (§7.2).
3. **Constraints and indexes:** mark `tenant_id NOT NULL` with FK to
   `tenants(id)` on `users`, `books`, `book_files`, `uploads`, and
   `applied_ops`; add
   `UNIQUE (tenant_id, id)` and index `(tenant_id, rev)` on `books` (dropping
   the old `(rev)` index); replace `book_files`'s FK `book_id → books(id)` with
   composite FK `(tenant_id, book_id) → books (tenant_id, id)` and replace
   `UNIQUE (blob_sha256)` with `UNIQUE (tenant_id, blob_sha256)` plus a
   non-unique index `(blob_sha256)`; add indexes `users(tenant_id)` and
   `positions(book_id)`.

**Rollback (downgrade):**

1. **Safety pre-check:** abort the downgrade with a clear error if more than
   one tenant has rows in `users`, `books`, `book_files`, `uploads`, or
   `applied_ops`, or if
   `book_files` contains duplicate `blob_sha256` values. Collapsing multiple
   tenants back into one household would expose isolated libraries across
   tenants and violate `UNIQUE (blob_sha256)`.
2. **Revert schema:** restore `book_files`'s `UNIQUE (blob_sha256)` and
   single-column FK `book_id → books(id)`; drop `UNIQUE (tenant_id, blob_sha256)`
   and `books`'s `UNIQUE (tenant_id, id)`; restore `books(rev)` and drop
   `books(tenant_id, rev)`, `users(tenant_id)`, and `positions(book_id)`; drop
   `tenant_id` from `applied_ops`, `uploads`, `book_files`, `books`, and `users`,
   and drop `share_with_team` from `users`; drop `team_visibility_tombstones` and
   `tenants`; regenerate `sync_state.epoch` so clients discard 4-part cursors
   cleanly.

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

**Ink anchor locators and reflow:** an `ink` annotation's `locator` is the
Readium Locator of the **start of the page** on which the strokes were drawn.
It MUST carry `href` **and** `locations.progression` (finite number in `[0, 1]`;
the server rejects `ink` locators missing `locations.progression` with
`422 invalid_locator`). `locations.position` (when known) and
`locations.totalProgression` SHOULD be populated; `text.highlight` is not
required, though clients MAY include opening page text in `text.after` as an
extra hint.

- **Page resolution and fallback:** clients resolve the page in `href` whose
  progression range contains `locations.progression` (using `locations.position`
  to disambiguate when known). If `locations.progression` cannot be resolved to
  an exact page (e.g. after reflow), fall back to `locations.position` within
  `href` when present and resolvable, or else clamp/snap to the nearest valid
  page in `href` (page 0 if out of range). If `href` does not exist in the
  current rendition, clients MUST NOT drop the annotation; retain it in local
  storage and surface it outside the page overlay (e.g. annotations list).
- **Content box and reflow transform:** the **content box** is the reader's
  page content area excluding page margins, with origin `(0, 0)` at top-left,
  width `W_c > 0`, height `H_c > 0`, and aspect ratio `A_c = W_c / H_c`. Clients
  render `ink` with an **aspect-preserving uniform scale centered in the current
  content box** (Q24, §18):
  - With authored aspect ratio `A_s = layout.aspect_ratio`, compute rendered
    box dimensions `W_r = min(W_c, H_c * A_s)` and `H_r = W_r / A_s`, and
    centering offsets `dx = (W_c - W_r) / 2`, `dy = (H_c - H_r) / 2`.
  - Map each integer point `(x, y)` in `[0, 10000]` to
    `px = dx + (x / 10000) * W_r`, `py = dy + (y / 10000) * H_r`, and scale the
    stroke width by the same uniform factor: `stroke_px = width * W_r`.
  - When `A_c == A_s`, this reduces directly to `W_r = W_c`, `H_r = H_c`,
    `dx = dy = 0`, `stroke_px = width * W_c`. The `layout` fingerprint
    (`layout_id`, `aspect_ratio`, `font_size`) serves as a reflow indicator
    (note that equal `aspect_ratio` and `font_size` on different absolute
    viewport sizes can still repaginate, so page resolution still relies on
    `locator` and rendering always uses the transform above).
  - **Eraser hit-testing:** evaluate hit-testing in the rendered content-box
    coordinate space under the same `(dx, dy, W_r, H_r)` transform and rendered
    stroke width `stroke_px` (or via its inverse transform), so erasing stays
    accurate after rotation or reflow.

Client-only envelope data (for example VReader's `VReaderLocator` fields or a
DOM-range `anchorData`) goes in the entity's `client_data`, which the server
returns byte-for-byte equivalent JSON.

## 7. Change feed

### 7.1 Revisions

- `sync_state.head_rev` is the server's one counter, shared across all tenants
  and users. Every accepted mutation of a feed entity (book, position, book
  state, annotation, including deletes, as well as `team_visibility_tombstones`
  entries) takes `rev = head_rev + 1` via
  `UPDATE sync_state SET head_rev = head_rev + 1 RETURNING head_rev`
  inside the writing transaction.
- That row lock is held to commit, so all feed writers are serialized and
  **revisions become visible in order**: a reader can never see rev N+1
  committed while rev N is still pending. This is what makes "everything
  after my cursor" safe.
- One server-wide counter rather than one per user or per tenant because
  tenant books are shared among team members (a book change must land in every
  member's feed in the same order as that member's own changes, under one
  cursor) and one counter keeps locking, epochs, and `min_valid_rev` pruning
  simple. **Cross-tenant disclosure:** a shared counter leaks **gaps only**
  (and aggregate server-wide write pace across polls) — never entity types,
  IDs, book existence, users, or payloads. This is **acceptable in v1** for a
  small self-hosted server where writes are small and rare.
- A row's `rev` is the rev of its last mutation; earlier revs of that row
  disappear from the feed. The feed is a set of latest states, not an event log.
- Every mutated row gets its own rev. Bulk mutations (book purge, or
  tombstoning a departing team member's rows on leave) allocate distinct
  consecutive revs, so `ORDER BY rev LIMIT n` never splits equal revs across
  pages.
- A push takes the lock first (`SELECT … FROM sync_state FOR UPDATE`), before reading `applied_ops`, so concurrent retries of one
  `op_id` cannot both pass the idempotency check.
- A rev is allocated only when a stored value actually changes.

### 7.2 Pull

`GET /v1/sync/changes?cursor=<opaque>&limit=500` (scope `read`; omit `cursor`
for a full snapshot). Runs in a `REPEATABLE READ` read-only transaction: one
snapshot for rows and `head_rev`. Returns rows with `rev >` the cursor's rev
(or `rev > 0` when `cursor` is omitted) from:

- `books` where `books.tenant_id = caller.tenant_id`, and
- the caller's own `positions`, `book_states` and `annotations` where
  `user_id = caller.id` — **without** joining `books.tenant_id = caller.tenant_id`,

ordered by `rev`, up to `limit` (max 1000).

- **Why per-user rows do not join `books.tenant_id`:** when a user leaves or
  is removed from a team, they move to a new solo tenant without copying the
  old team's books, and their live `positions`, `book_states` and `annotations`
  on the old team's books are converted into payload-free tombstones (`deleted:
  true`, `data: {"book_id": "..."}`, payload columns nulled, distinct
  consecutive revs; §3.1, §8). Scoping per-user feed queries by `user_id =
  caller.id` keeps those payload-free tombstones deliverable to the former
  owner after the tenant switch without exposing any book metadata or content
  from the old tenant.
- **No teammate rows here:** other users' per-user rows — including
  teammates' — never appear in `/v1/sync/changes`. Teammate annotations and
  positions are strictly read-only and come from the separate teammate feed
  (`GET /v1/team/changes`, §7.4).
- Because revs are server-wide, a user's feed has gaps where other users' or
  other tenants' rows took revs; clients MUST NOT assume consecutive revs.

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
              "style": null, "note": "Compare with Estraven's speech in ch. 6", "title": null,
              "strokes": null, "opacity": null, "width": null, "layout": null,
              "file_sha256": "9f86d0…", "client_data": {"vreader": {"anchor": {"…": "…"}}},
              "created_device_id": "5f0c…", "client_created_at": "2026-12-04T22:40:51Z",
              "created_at": "2026-12-04T22:41:05Z", "updated_at": "2026-12-04T22:41:05Z"}},
    {"type": "annotation", "id": "4c9a1e2b-…", "rev": 1044, "deleted": false,
     "data": {"book_id": "8c1d…", "kind": "ink",
              "locator": {"href": "OEBPS/chapter09.xhtml", "type": "application/xhtml+xml",
                          "locations": {"progression": 0.42, "totalProgression": 0.513, "position": 212}},
              "color": "yellow", "style": null, "note": null, "title": null,
              "strokes": [[1200, 3400, 1280, 3415, 2400, 3420]], "opacity": 0.35, "width": 0.032,
              "layout": {"aspect_ratio": 0.65, "font_size": 18.0, "layout_id": "readium-epub-paginated-v1"},
              "file_sha256": "9f86d0…", "client_data": null,
              "created_device_id": "5f0c…", "client_created_at": "2026-12-06T18:10:00Z",
              "created_at": "2026-12-06T18:10:02Z", "updated_at": "2026-12-06T18:10:02Z"}},
    {"type": "annotation", "id": "e01a…", "rev": 1045, "deleted": true, "data": {"book_id": "8c1d…"}}
  ],
  "cursor": "aTprM0o5OjlmMWEyYjNjLTRkNWUtNmY3MC04MTkyLWEzYjRjNWQ2ZTdmODoxMDQ1",
  "epoch": "k3J9",
  "tenant_id": "9f1a2b3c-4d5e-6f70-8192-a3b4c5d6e7f8",
  "has_more": false,
  "head_rev": 1045
}
```

- Position and book state `id` is the `book_id` (one each per book and
  user).
- `book.data` fields: `title`, `sort_title`, `authors`, `language`,
  `publisher`, `published`, `description`, `identifiers`, `series`,
  `series_index`, `tags`, `removed`, `file` (`null` when the book has no EPUB),
  `cover_url` (`null` when there is no cover), `search_index` (`null` when
  there is no EPUB to index), `created_at`, `updated_at`.
- `epoch` and `tenant_id` are returned in every pull response. The client
  stores both **with the cursor, in the same local transaction**, sends the
  stored `epoch` on push (§7.3), and compares the stored `tenant_id` against
  the snapshot response during `epoch_changed` recovery (§9) so a simultaneous
  tenant switch is never mistaken for a same-tenant restore. It never takes
  `epoch` from anywhere else.
- **Two cursor kinds**, both opaque to clients (URL-safe base64 without
  padding of the internal form) and both embedding `sync_state.epoch` and
  `caller.tenant_id`:

| Kind | Form (internal) | Issued when | Validated against |
| --- | --- | --- | --- |
| incremental | `i:<epoch>:<tenant_id>:<rev>` | `has_more=false` (any mode): `rev` = this snapshot's `head_rev`. `has_more=true` in incremental mode: `rev` = max rev returned. | epoch; tenant_id; `min_valid_rev ≤ rev ≤ head_rev` |
| snapshot | `s:<epoch>:<tenant_id>:<rev>` | `has_more=true` in snapshot mode (pull started without a cursor): `rev` = max rev returned | epoch; tenant_id; `rev ≤ head_rev`. **Not** `min_valid_rev`: a full resync needs no tombstones, because it deletes unseen rows (§9). |

- Passing a malformed cursor or a teammate-feed cursor (`ti:` / `ts:`) to
  `/v1/sync/changes` returns `400 bad_request`.
- So the final page of every pull ends at `head_rev`, never behind
  `min_valid_rev`, and a full resync cannot loop on `410`.
- `410 cursor_expired` if the check above fails (evaluated in order below),
  with a `reason` that tells the client how to reconcile (§9):

| Failed check | `reason` | Client reconciliation |
| --- | --- | --- |
| 4-part cursor with `tenant_id` ≠ `caller.tenant_id` **and** (cursor epoch ≠ `sync_state.epoch` or cursor rev > `head_rev`) | `tenant_and_epoch_changed` | Combined recovery (§9): pull full snapshot, reconcile membership by evicting old-tenant synced books (and cached EPUBs/covers), synced rows, and pending ops on evicted books before rebuilding the outbox only for never-synced local books and seen rows; store new cursor, `epoch` and `tenant_id`, and resync the teammate feed (§7.4). Never copies old-team books into the new tenant. |
| cursor epoch ≠ `sync_state.epoch`, cursor rev > `head_rev` (restored without `reset-epoch`), or legacy 3-part pre-tenant cursor | `epoch_changed` | Full snapshot pull without deleting unsynced local rows (§9). If the client already had a stored `tenant_id` that differs from the snapshot's `tenant_id` (e.g. `epoch_changed` returned by `POST /v1/sync/push` after a simultaneous tenant change), run combined `tenant_and_epoch_changed` recovery instead. |
| cursor `tenant_id` ≠ `caller.tenant_id` (user left a team or joined a new tenant, epoch unchanged) | `tenant_changed` | Full snapshot pull (`GET /v1/sync/changes` with no cursor): apply all returned rows (including payload-free tombstones on old team books), delete locally cached synced books (and their cached EPUBs/covers), synced rows, and pending ops targeting those evicted books absent from the new tenant's snapshot; store the new cursor, `epoch` and `tenant_id`, and resync the teammate feed (§7.4, §9). |
| incremental cursor rev < `min_valid_rev` | `pruned` | Full snapshot pull and delete synced local rows unseen in the snapshot (§9). |

  `pruned`, `tenant_changed`, and `tenant_and_epoch_changed` make a client
  sweep unseen synced local rows; only same-tenant `epoch_changed` preserves
  and re-uploads unseen synced books. Note that `tenant_changed` and
  `tenant_and_epoch_changed` reconcile cached old books on team leave (whose
  `books` rows were not tombstoned because the old team still owns them) and
  also deliver all pre-existing books of a team when a user joins it even
  though those books' `rev`s precede the user's old cursor.
- After the read transaction, a separate short transaction sets
  `devices.last_pull_rev = GREATEST(COALESCE(last_pull_rev, 0), <cursor rev>)`
  (incremental cursors with matching `epoch` and `tenant_id` only) and bumps
  `last_seen_at`. Pulls have no other side effects; **an acknowledgement is
  simply the next pull's cursor.**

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
before pushing would defeat the check. When recovering from a push-triggered
`epoch_changed`, the client compares the snapshot pull's `tenant_id` (§7.2)
against its stored `tenant_id` and runs combined `tenant_and_epoch_changed`
recovery (§9) if its tenant also changed, so old-team books are never uploaded
into the new tenant.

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
| `annotation` | `upsert` | `id` (client UUID); `book_id`/`book` required when creating | create: `kind` + kind's fields; update: any subset of mutable fields (for `ink`, edits are decided atomically for the whole record, §8; erasing strokes rewrites `strokes` or uses `delete` when empty) |
| `annotation` | `delete` | `id` | – |
| `book` | `update` | `id` | any of `title`, `authors`, `series`, `series_index`, `tags`, `removed`, `language`, `description` |
| `book_state` | `update` | `book_id` or `book` | `favorite` |

Unknown keys in an operation envelope, its `fields`, book reference, `layout`
or author objects are rejected with `unknown_field`, as are library/annotation
REST write bodies (HTTP 422), while opaque Locator and `client_data` members
remain lossless.

Books are created only by upload (section 10). Any member of a tenant may
`book/update` any book in that tenant's library; a `book_id` not belonging to
`caller.tenant_id` returns `gone`, and `"book": {"sha256": "…"}` resolves only
within `caller.tenant_id` (returning `retry` with `book_not_found` if absent,
even if another tenant holds that blob). Positions, book states and annotations
are always resolved in the caller's own `user_id` namespace — there is no
teammate write operation, and an annotation UUID that exists only for a
teammate is treated as unknown to the caller (preserving unknown-ID create and
delete semantics without ever modifying the teammate's row). `base_rev` is the
row `rev` the client last saw (0 if never).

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
| `conflict` | For books, book states, and `highlight`/`note`/`bookmark` annotations: fields listed in `conflicts` were not written because another device changed them after `base_rev`, while the op's other fields were written. **Exception — `ink` annotations (§8):** conflicts are whole-record; nothing in the op is written (no `rev` allocated), `entity` is the unchanged server record, and `conflicts` reports the differing incoming fields of the record. | Annotations, books and book states: adopt `entity`, clear op; may surface it, and re-push with the new `base_rev` if the user insists. Positions: keep the local position and record an offer (§16.6). |
| `gone` | Target is tombstoned. | Delete locally; clear op. |
| `rejected` | Invalid (`error` has a problem object). | Clear op; log. Never retry unchanged. |
| `retry` | Temporarily impossible, e.g. `book_not_found` before upload. | Keep op; retry later. |

**Multi-field ops** on books, book states, and `highlight`/`note`/`bookmark`
annotations are decided field by field: non-conflicting fields are written even
when others conflict. **Exception for `ink` annotations (§8):** updates are
decided atomically for the whole record — if any field on the row was modified
by another device after `base_rev` and any incoming field differs from the
stored row, **no field is written** (even incoming fields untouched by the
other device or already equal to the server), no `rev` is allocated, `entity`
is the unchanged server record, and `conflicts` lists every differing incoming
field. For example, if device A updated `strokes` on `ink` annotation `4c9a…`
at rev `1050` (leaving `color: "yellow"`, `opacity: 0.35`) and device B pushes
`base_rev: 1044` with `fields: {"color": "green", "opacity": 0.35}`, the server
writes nothing and returns `status: "conflict"`, `rev: 1050`,
`conflicts: [{"field": "color", "server": "yellow", "yours": "green"}]`, and
the unchanged `entity` (unchanged `opacity` is omitted from `conflicts` and
unwritten). Across all kinds, an op's status is its most severe outcome,
`gone` > `conflict` > `merged` > `applied`, and a rev is allocated only if at
least one stored value changes; otherwise the result carries the row's current
`rev` (as op `c1a2` above shows).

Rejected operations echo a valid `op_id` UUID in lowercase, even if another
field failed validation. An invalid `op_id` is echoed as the original JSON
value so the client can identify the rejected operation; a missing `op_id`
is returned as `null`.

**Idempotency.** Only decided outcomes (`applied`, `merged`, `conflict`,
`gone`) are stored in `applied_ops` under PK `(caller.user_id, op_id)`,
together with `tenant_id = caller.tenant_id` (the originating tenant) and
`payload_hash` = SHA-256 of the op's canonical JSON (sorted keys, `op_id`
excluded). `retry` and `rejected` are never stored, so an op retried after its
book was uploaded is evaluated afresh. A repeated `op_id` (looked up by
`(caller.user_id, op_id)` across tenants so duplicate-write protection and
`op_id_reused` detection remain intact even after a tenant move):

- with a different `payload_hash` returns `rejected` with code `op_id_reused`
  and does nothing else. This makes a client bug (editing an op after sending
  it) loud instead of silently dropping the edit;
- with the same `payload_hash` **never re-executes the write** (preserving
  duplicate-write protection). Before returning the stored result, the server
  re-checks tenant binding and current authorization:
  - if `applied_ops.tenant_id != caller.tenant_id`, the server MUST NOT return
    stored `entity`, `conflicts`, or other old-tenant result data; it returns
    `{"op_id": "<op_id>", "status": "gone", "replayed": true}`;
  - if `applied_ops.tenant_id == caller.tenant_id` and the stored result
    carries a payload (`entity` or `conflicts`, i.e., `merged` or `conflict`),
    the server verifies the target is still currently authorized for the caller
    (for `book`, the book still exists with `purged_at IS NULL` in
    `caller.tenant_id`; for `position`, `book_state`, or `annotation`, the row
    belongs to `caller.user_id` and its book still exists with
    `purged_at IS NULL` in `caller.tenant_id`). If that check fails, the server
    returns `{"op_id": "<op_id>", "status": "gone", "replayed": true}` instead
    of the stored payload;
  - otherwise, it returns the stored result with `"replayed": true`.

*Note:* Binding `applied_ops` to `tenant_id` and re-authorizing payloads on
replay prevents a lost `book/update` conflict or merge response from leaking
old-tenant metadata after `booksync team remove`, while keeping `(user_id,
op_id)` duplicate-write protection intact.

Echo: pushed changes appear again in the pusher's next pull. The client
compares `rev` with what it recorded from the push result and skips rows it
already has. No origin filtering is needed.

### 7.4 Teammate feed

`GET /v1/team/changes?cursor=<opaque>&limit=500` (scope `read`; omit `cursor`
for a full teammate snapshot). A **separate, strictly read-only change feed**
for teammates' annotations and current reading positions in `caller.tenant_id`,
so teammate rows never mix with the caller's writable rows in
`/v1/sync/changes` and clients do not need to poll per-book REST endpoints.

Runs in a `REPEATABLE READ` read-only transaction (one snapshot for rows,
`tenants.team_reseed_epoch`, and `sync_state.head_rev`), returning up to
`limit` (max 1000) items ordered by `rev`:

- **Eligible teammates:** users with `users.tenant_id = caller.tenant_id`,
  `users.id != caller.id`, `users.share_with_team = true`, and
  `users.disabled_at IS NULL`. Never includes the caller's own rows,
  `book_states` (`favorite`), or `device_positions`.
- **Incremental mode** (with `ti:` cursor): returns rows with `rev > cursor.rev`
  from eligible teammates' `positions` and `annotations` (both live rows and
  tombstones) on `books` where `books.tenant_id = caller.tenant_id`, PLUS
  `team_visibility_tombstones` where `tenant_id = caller.tenant_id`,
  `user_id != caller.id`, and `rev > cursor.rev`.
- **Initial snapshot page** (no `cursor`): returns live (`deleted_at IS NULL`)
  `positions` and `annotations` of eligible teammates on non-purged `books` of
  `caller.tenant_id` (`books.tenant_id = caller.tenant_id` and
  `books.purged_at IS NULL`) with `rev > 0`.
- **Snapshot continuation** (`ts:` cursor): uses the same query as incremental
  mode — returns both live rows **and** ordinary row tombstones
  (`deleted_at IS NOT NULL`) of eligible teammates' `positions` and
  `annotations` on `books` where `books.tenant_id = caller.tenant_id`
  (including purged books, without filtering `books.purged_at IS NULL`) with
  `rev > cursor.rev`, PLUS `team_visibility_tombstones` where
  `tenant_id = caller.tenant_id`, `user_id != caller.id`, and
  `rev > cursor.rev`. Including ordinary row tombstones (and purged-book
  tombstones) during continuation ensures that any row deleted or book purged
  after an earlier snapshot page was emitted is removed from the staged
  snapshot before the final incremental cursor advances to `head_rev`.

Entity types in `/v1/team/changes`:

| `type` | `id` | `user_id` | Local cache key | Meaning |
| --- | --- | --- | --- | --- |
| `team_position` | `book_id` | teammate's `user_id` | `(user_id, book_id)` | Teammate's current position (`deleted: true` on book purge). Live `data`: `book_id`, `user_id`, `locator`, `total_progression`, `file_sha256`, `updated_at`. Deleted `data`: `{"book_id": "…", "user_id": "…"}`. |
| `team_annotation` | annotation `id` | teammate's `user_id` | `(user_id, id)` | Teammate's highlight/note/bookmark/ink (`deleted: true` on delete or book purge). Live `data`: `book_id`, `user_id`, `kind`, `locator`, `total_progression`, `file_sha256`, `color`, `style`, `note`, `title`, `strokes`, `opacity`, `width`, `layout`, `client_created_at`, `created_at`, `updated_at` (omits `created_device_id` and `client_data`). Deleted `data`: `{"book_id": "…", "user_id": "…"}`. |
| `team_member` | teammate's `user_id` | teammate's `user_id` | `user_id` | Visibility tombstone (`deleted: true`, `data: {"user_id": "…"}`). Client MUST evict all locally cached `team_position` and `team_annotation` rows authored by `user_id`. |

Keying cached `team_annotation` rows by `(user_id, id)` guarantees that two
teammates (or a teammate and the caller) using the same annotation UUID never
overwrite one another in the client's local store.

```json
{
  "changes": [
    {"type": "team_position", "id": "8c1d…", "user_id": "b4e8…", "rev": 1082, "deleted": false,
     "data": {"book_id": "8c1d…", "user_id": "b4e8…",
              "locator": {"href": "OEBPS/chapter05.xhtml", "type": "application/xhtml+xml",
                          "locations": {"progression": 0.18, "totalProgression": 0.274}},
              "total_progression": 0.274, "file_sha256": "9f86d0…",
              "updated_at": "2026-12-05T19:10:22Z"}},
    {"type": "team_annotation", "id": "9a01…", "user_id": "b4e8…", "rev": 1083, "deleted": false,
     "data": {"book_id": "8c1d…", "user_id": "b4e8…", "kind": "highlight",
              "locator": {"…": "…"}, "total_progression": 0.271, "file_sha256": "9f86d0…",
              "color": "yellow", "style": null, "note": "Great parallel to ch. 2", "title": null,
              "strokes": null, "opacity": null, "width": null, "layout": null,
              "client_created_at": "2026-12-05T19:09:10Z",
              "created_at": "2026-12-05T19:09:12Z", "updated_at": "2026-12-05T19:09:12Z"}},
    {"type": "team_member", "id": "c7f2…", "user_id": "c7f2…", "rev": 1090, "deleted": true,
     "data": {"user_id": "c7f2…"}}
  ],
  "cursor": "dGk6azNKOTo5ZjFhMmIzYy00ZDVlLTZmNzAtODE5Mi1hM2I0YzVkNmU3Zjg6MjoxMDkw",
  "has_more": false,
  "head_rev": 1090
}
```

**Teammate cursors** (URL-safe base64 without padding, opaque to clients)
embed `sync_state.epoch`, `caller.tenant_id`, and `tenants.team_reseed_epoch`
(plus `snapshot_head_rev` on `ts:` cursors):

| Kind | Form (internal) | Issued when | Validated against |
| --- | --- | --- | --- |
| incremental | `ti:<epoch>:<tenant_id>:<team_reseed_epoch>:<rev>` | `has_more=false` (any mode): `rev` = snapshot `head_rev`. `has_more=true` in incremental mode: `rev` = max rev returned. | epoch; tenant_id; team_reseed_epoch; `min_valid_rev ≤ rev ≤ head_rev` |
| snapshot | `ts:<epoch>:<tenant_id>:<team_reseed_epoch>:<snapshot_head_rev>:<rev>` | `has_more=true` in snapshot mode: `snapshot_head_rev` = `sync_state.head_rev` from the initial cursor-less snapshot page (carried forward unchanged on all subsequent `ts:` pages); `rev` = max rev returned on this page. | epoch; tenant_id; team_reseed_epoch; `snapshot_head_rev ≤ head_rev` and `rev ≤ head_rev`; `min_valid_rev ≤ snapshot_head_rev` (checked against `snapshot_head_rev`, **not** `rev`, so old live rows with `rev < min_valid_rev` never loop on `410`, while a snapshot paused across pruning of any post-start row tombstone or visibility marker fails with `pruned` and restarts cleanly) |

Passing an own-feed cursor (`i:` / `s:`) or malformed cursor returns
`400 bad_request`. Validation failures return `410 cursor_expired` (checked in
order):

| Failed check | `reason` |
| --- | --- |
| cursor epoch ≠ `sync_state.epoch`, cursor rev > `head_rev`, or (for `ts:`) `snapshot_head_rev` > `head_rev` | `epoch_changed` |
| cursor `tenant_id` ≠ `caller.tenant_id` or cursor `team_reseed_epoch` ≠ `tenants.team_reseed_epoch` | `team_changed` |
| incremental cursor rev < `min_valid_rev`, or snapshot cursor `snapshot_head_rev` < `min_valid_rev` | `pruned` |

On any `410 cursor_expired` from `/v1/team/changes`, recovery is identical and
safe because the teammate cache is strictly read-only: perform a full snapshot
pull (`GET /v1/team/changes` without `cursor`, following `ts:` cursors to
`has_more: false`), staging incoming pages in order — upserting live rows
(`deleted: false`), removing matching `(user_id, book_id)` or `(user_id, id)`
entries on `team_position` / `team_annotation` tombstones (`deleted: true`),
and evicting all staged rows authored by `user_id` on `team_member` tombstones
(`deleted: true`) — then atomically replace the local teammate cache with the
staged set, refresh `GET /v1/team`, and store the new `ti:` cursor.

*Note:* Checking `min_valid_rev ≤ snapshot_head_rev` on `ts:` relies on
tombstone pruning (§9) advancing `min_valid_rev` across `team_visibility_tombstones`
as well as ordinary row tombstones. Any row emitted on page 1 was live at
`snapshot_head_rev`, so any subsequent delete, purge, or visibility eviction
must have `rev > snapshot_head_rev` and cannot be pruned without pushing
`min_valid_rev > snapshot_head_rev`.

**Visibility transitions and reseed mechanics** (why a plain `rev > cursor`
filter is insufficient):

| Event | Server action (under `sync_state` lock) | Effect on teammates' `/v1/team/changes` | Effect on acting user's `/v1/team/changes` |
| --- | --- | --- | --- |
| **Flag-off** (`share_with_team`: `true → false`) | Set `share_with_team = false`; upsert `team_visibility_tombstones (tenant_id, user_id, rev = next_rev)`. No-op if already `false`. | Incremental (and in-flight snapshot) pulls receive `team_member` `deleted: true` and evict all cached rows of that user; no further rows of that user are emitted. | Unchanged (user still sees teammates who share). |
| **Flag-on** (`share_with_team`: `false → true`) | Set `share_with_team = true`; when `disabled_at IS NULL` (user becomes eligible; disabled callers already get `401 user_disabled`), delete `(tenant_id, user_id)` from `team_visibility_tombstones` and increment `tenants.team_reseed_epoch`. No-op if already `true`. | Existing cursors carry the old `team_reseed_epoch` → `410 cursor_expired` (`reason: "team_changed"`) → snapshot pull exposes **all** of the user's live annotations and positions even though their `rev`s precede the old cursor. | Unchanged. |
| **Member disabled** (`disabled_at` set) | Upsert `team_visibility_tombstones (tenant_id, user_id, rev = next_rev)`. | Same as flag-off: teammates receive `team_member` `deleted: true` and evict cached rows. | User's tokens get `401 user_disabled`. |
| **Member re-enabled** (`disabled_at` cleared) | Clear `disabled_at`. **Only if `share_with_team = true`** (user becomes eligible again): delete `(tenant_id, user_id)` from `team_visibility_tombstones` and increment `tenants.team_reseed_epoch`. If `share_with_team = false` (user remains hidden/ineligible), preserve any existing `(tenant_id, user_id)` row in `team_visibility_tombstones` untouched and do not increment `team_reseed_epoch`. | If `share_with_team = true`, teammates get `410` (`team_changed`) and reseed. If `share_with_team = false`, teammates that have not yet polled still receive the preserved `team_member` eviction tombstone and never retain cached private rows. | Resumes normal sync on next login. |
| **Member joins team** (`user add --tenant` / `team add`) | Delete any stale `(target_tenant, user_id)` from `team_visibility_tombstones`; increment `target_tenant.team_reseed_epoch`. | Existing teammates get `410` (`team_changed`) and refresh roster/snapshot. | Joiner's old cursor embeds old `tenant_id` → `410` (`team_changed`) → snapshot pull exposes all existing teammates' shared rows even with `rev`s preceding the joiner's old cursor. |
| **Member leaves / removed** (`team remove`) | Move user to new solo tenant; upsert `team_visibility_tombstones (old_tenant, user_id, rev = next_rev)`; tombstone leaver's live per-user rows on old team's books (§3.1). | Former teammates receive `team_member` `deleted: true` and evict all cached rows of the leaver. | Leaver's cursor embeds `old_tenant` ≠ new solo tenant → `410` (`team_changed`) → empty snapshot evicts all cached rows of former teammates. |
| **Teammate delete or book purge** | Normal row tombstone with new `rev`. | Eligible teammates' deleted rows appear as `team_annotation` / `team_position` with `deleted: true`. | Same via caller's own feed (§7.2). |

*Invariant:* A `team_visibility_tombstones` row is never deleted while the user
remains ineligible unless `tenants.team_reseed_epoch` is incremented in the
same transaction (invalidating all teammate cursors in that tenant). This
guarantees that disable → re-enable on a user with `share_with_team = false`
cannot erase an undelivered eviction.

`GET /v1/team/changes` does **not** update `devices.last_pull_rev` (it may bump
`devices.last_seen_at`), and it does not return a push `epoch` (push `epoch`
comes exclusively from `GET /v1/sync/changes`, §7.2–§7.3).

## 8. Conflict rules

Definitions: an incoming write to field *f* of row *r* from device *d* with
`base_rev` *b* is **concurrent** if `field_meta[f].rev > b` and
`field_meta[f].device != d`. A field with no `field_meta` entry has rev 0
(§5). Devices of different team members are different devices, so two teammates
editing one book's metadata are concurrent like two devices of one user.
Same-device writes are never concurrent with each other (the device's own
outbox orders them). No rule reads client clocks.

All book operations are scoped to `caller.tenant_id`, and all position,
book-state and annotation operations are scoped to `caller.user_id`. There is
no teammate write rule because teammate rows are read-only.

| Entity / case | Rule | Result status |
| --- | --- | --- |
| Any field, not concurrent | Write it. | `applied` |
| **Every position op** | Upsert the report into `device_positions` first, whatever the outcome below. | – |
| **Position**, no row yet | Insert. | `applied` |
| **Position**, `positions.rev == base_rev` or last writer is this device | Replace current position. | `applied` |
| **Position**, another device moved it after `base_rev` | Keep current position. Return it as `entity`. The client keeps its own position and offers the other one to the user (§16.6). | `conflict` |
| Position for a removed book | Apply normally (removal is reversible). | per rules above |
| Position for a purged or cross-tenant book | Ignored. | `gone` |
| **Annotation create** (`(caller.user_id, id)` unknown, `base_rev` 0) | Insert for `caller.user_id`; `field_meta` set for every provided field (plus defaulted `opacity` on `ink`). Two devices highlighting the same passage or drawing on the same page create two annotations; the server does not dedupe by locator. A teammate's annotation with the same `id` is in a separate `(user_id, id)` namespace and is never touched. | `applied` |
| Annotation `upsert`, `(caller.user_id, id)` unknown, `base_rev` > 0 | The client saw this row once, so its tombstone was pruned (or `id` belongs only to a teammate). Never re-insert or modify another user's row. | `gone` |
| Annotation create whose `(caller.user_id, id)` exists | Treated as an update with `base_rev` as given. | per field (whole-record for `ink`) |
| Change to `kind`, `book_id` or `client_created_at` | Immutable. | `rejected` (`immutable_field`) |
| **Annotation `locator`, `color`, `style`, `title`, `client_data`** (`highlight`/`note`/`bookmark`), concurrent | Server value kept. | `conflict` |
| **Annotation `ink` update** (`locator`, `file_sha256`, `color`, `strokes`, `opacity`, `width`, `layout`, `client_data`) | **Whole-record atomic replacement — no stroke-level merge** (Q25, §18). Concurrency is evaluated across the whole record (concurrent if any `field_meta` entry on the row has `rev > base_rev` and `device != d`; same-device writes remain exempt, including REST `PATCH` with `If-Match`, §11). Non-concurrent updates (including same-device writes and REST `PATCH` without `If-Match`) replace the supplied fields together and stamp all modified fields with the new `(rev, device)` (`applied`). If concurrent and any incoming field differs from the stored row, **no field is written**: the server keeps its whole record (no `rev` allocated) and returns `conflict` with the unchanged `entity` and every differing incoming field in `conflicts` (preventing partial merges of strokes with another device's color/layout; §7.3). Erasing strokes rewrites `strokes`; erasing the last stroke uses `annotation/delete` (tombstone). | `applied` / `conflict` |
| **Annotation `note`**, concurrent, values differ | Never lose text. If either side is null or empty, keep the non-empty one (a concurrent clear never deletes text). Else if one contains the other, keep the longer. Else `server + "\n\n" + incoming`. Inputs are capped at 64 KiB, so a merged note is at most 128 KiB (Q1, §18). | `merged` |
| **Annotation delete** | Scoped to `(caller.user_id, id)`. Always wins over concurrent edits. Tombstone gets a new `rev`. Deleting a tombstone: no-op. | `applied` |
| Annotation delete, `(caller.user_id, id)` unknown | No-op, no tombstone (created and deleted locally before ever syncing, or ID belongs only to a teammate). | `applied` |
| Update to tombstoned annotation | Ignored. Tombstones are never resurrected; a client wanting it back creates a new UUID. | `gone` |
| **Book metadata** scalar fields, concurrent | Server value kept. | `conflict` |
| **Book `tags`**, concurrent | Union of server and incoming sets. | `merged` |
| **Book state** `favorite` | Inserts the row if missing; otherwise like a book scalar field (concurrent → server value kept). Applies to a removed book. | `applied` / `conflict` |
| **Book `removed`** | Ordinary tenant-library field: any member of the tenant removing the book hides it from that tenant's library and search (never affecting other tenants). Soft and reversible: no position, book state or annotation of any member is touched. Removing goes through this rule from push and from `DELETE /v1/books/{id}` alike, so it always records `field_meta.removed`; removing a removed book is a no-op. Un-removing (any member of the tenant, by `removed=false` or by re-uploading the same bytes through either upload path, which writes `removed=false` with a new `rev` and `field_meta.removed`) brings the book back for the tenant with every member's position, book state and annotations as they were. | per field |
| **Book purge** (`DELETE /v1/books/{id}?purge=true`, REST only, any member of the tenant with a `device`-kind token) | Scoped to `caller.tenant_id` (`404 not_found` for a cross-tenant book). Tombstones the book and every live (`deleted_at IS NULL`) position, book state and annotation on it in that tenant (each its own consecutive `rev`), deletes their `device_positions` and the book's `book_files`; global blob GC removes the EPUB and cover blobs only when unreferenced by any `book_files` row or `books.cover_sha256` across **all** tenants. Irreversible. Re-uploading the same bytes later creates a new `book_id`. | – |
| **Team leave / removal** (`booksync team remove`, CLI only) | Moves the departing user to a new solo tenant without touching the old team's books or other members' rows. Tombstones all live (`deleted_at IS NULL`) positions, book states and annotations of the departing user on the old team's books (payload columns nulled, distinct consecutive `rev`s, delivered to the departing user via §7.2), deletes their `device_positions` on those books, and emits a `team_visibility_tombstones` entry for the old team (§7.4). | – |
| Any op referencing a purged or cross-tenant `book_id` | Ignored. (A `"book": {"sha256": "…"}` absent from `caller.tenant_id` returns `retry` with `book_not_found`, §4.) | `gone` |

Why this converges: the server applies ops in one serialized order;
every outcome is a deterministic function of the current row and the op; every
change gets a rev; every client eventually pulls every rev and adopts the
server row. Devices never merge independently, so they cannot disagree.

## 9. Tombstones and full resync

| Item | Rule |
| --- | --- |
| Tombstones | Annotation rows with `deleted_at` (including `ink` — `strokes`, `opacity`, `width`, `layout` and all other payload columns nulled), book rows with `purged_at`, position and book state rows with `deleted_at` (purge or team leave), and `team_visibility_tombstones` (`rev`, `updated_at`) for teammate visibility eviction (§7.4). Payload nulled except ids and `book_id`. They appear in the feed as `"deleted": true`. |
| Retention | `BOOKSYNC_TOMBSTONE_RETENTION_DAYS` (default 180). A daily in-process job (and CLI `booksync sync prune`) hard-deletes older tombstones of every user and tenant (using `deleted_at` / `purged_at`, and `updated_at` on `team_visibility_tombstones`) and sets the server-wide `sync_state.min_valid_rev = GREATEST(min_valid_rev, <highest pruned rev>)`. In one transaction it deletes child tombstones (`annotations`, `book_states`, `positions`) before `books` tombstones, deletes old `team_visibility_tombstones`, and takes the highest pruned rev across all five tables, so a foreign key never blocks the delete, cascades never hide a higher-rev child, and paused `ts:` snapshots or stale `ti:` cursors always detect pruned visibility markers (§7.4). |
| Stale cursor | `410 cursor_expired` per the checks in §7.2 (pull) and §7.3 (push). The `reason` selects one of the four reconciliations below. |
| Full resync, `reason: "pruned"` | The server deleted data the client missed. Client pulls with no cursor (snapshot mode, §7.2) until `has_more=false`, staging the ids it sees. Snapshot pages are not checked against `min_valid_rev`, and the last page returns an incremental cursor at `head_rev`, so this always terminates. Then, in one local transaction: upsert all seen rows as server baselines (rows with pending outbox ops keep their local values, §16.4); delete local synced rows (ones that have a server rev) that were not seen and have no pending ops; keep rows that exist only in the outbox (never pushed). Then store the new cursor, `epoch` and `tenant_id`, and push the outbox unchanged. The epoch is the same, so existing ops stay valid. |
| Full resync, `reason: "tenant_changed"` | The user switched tenants (left a team or joined a new tenant) while the server epoch stayed the same. Client pulls a full snapshot (`GET /v1/sync/changes` with no cursor) until `has_more=false`. In one local transaction: apply all returned rows (including payload-free tombstones on old team books); delete locally cached synced books (those with a prior server `rev`/`book_id`, along with their cached EPUBs and covers), synced rows, and pending outbox ops targeting those evicted old-tenant books that are absent from the new tenant's snapshot; keep never-synced local-only books and their unsynced outbox ops (never uploaded to the old tenant); store the new cursor, `epoch` and `tenant_id`. Then perform a full teammate-feed snapshot (`GET /v1/team/changes` without cursor) and refresh `GET /v1/team` (§7.4), and push any remaining outbox ops. |
| Device staleness | `GET /v1/devices` shows `last_pull_rev` and `last_seen_at`, so a user can see which device would need a full resync. Pruning does not wait for stale devices. `min_valid_rev` is server-wide, so a device idle past retention resyncs even if only another user's tombstones were pruned; that costs a snapshot, nothing more. |
| Full resync, `reason: "epoch_changed"` | Same-tenant restore (or first upgrade from a legacy 3-part pre-tenant cursor with no stored `tenant_id`, §5.1): the server was restored from a backup and *lost* data that the clients still hold, so nothing is deleted locally. After restoring, the operator runs `booksync sync reset-epoch`, which changes the one server-wide epoch (the `rev > head_rev` checks are only a backstop for a forgotten reset; they can't catch it once new writes push `head_rev` past old revs). The client: (1) pulls a snapshot as above; **if the client already had a stored `tenant_id` and it differs from the snapshot response's `tenant_id`** (e.g. `epoch_changed` was returned by `POST /v1/sync/push` after a simultaneous tenant switch and restore), stop here and run combined `tenant_and_epoch_changed` recovery below instead of uploading old-tenant books; (2) otherwise, without deleting anything, **discards its whole outbox and rebuilds it from local state**, never editing an old op. It enqueues, with fresh `op_id`s and `base_rev` 0: an upload for each local book not in the snapshot; one upsert per local row not in the snapshot (and with no tombstone there) carrying all its fields, with the book given as `book: {sha256}`; one upsert per seen row that had pending changes, carrying only the changed fields; one delete per pending local delete; and the local position of each book it had changed. Uploads go first, then one op per row, so there is never an update ahead of its create. (3) Stores the new cursor, `epoch` and `tenant_id` and pushes. `base_rev` 0 is conservative: these writes win only over fields nobody else has written since the restore (notes still merge). Restores are rare in a personal server, so this path favours being simple and lossless over being clever. |
| Full resync, `reason: "tenant_and_epoch_changed"` | **Combined recovery** when both tenant membership and server epoch changed (signaled directly by `GET /v1/sync/changes` on a 4-part cursor, or detected during `epoch_changed` recovery when the snapshot's `tenant_id` differs from the client's stored `tenant_id`). Membership and old-tenant state MUST be reconciled **before** rebuilding the outbox so former team books are never copied into the new tenant: (1) pull a full snapshot (`GET /v1/sync/changes` with no cursor) until `has_more=false`; (2) in one local transaction, apply all returned rows (including any payload-free tombstones on old team books), evict all locally cached synced books (those with a prior server `rev`/`book_id`, along with their cached EPUBs and covers) and synced rows absent from the new tenant's snapshot, and **discard the entire old outbox** (including all pending ops targeting evicted old-tenant books — never re-upload evicted old-tenant books into the new tenant); (3) rebuild the outbox with fresh `op_id`s and `base_rev` 0 (never editing an old op) **only** for remaining non-evicted local state: an upload plus full-field upserts (`book: {sha256}`) for each **never-synced** local-only book (imported offline, never synced to the old tenant) and its unsynced rows, plus changed-field upserts, pending deletes, and changed positions for live rows actually present in the new tenant's snapshot (uploads first, then one op per row); (4) store the new cursor, `epoch` and `tenant_id` in the same local transaction, perform a full teammate-feed snapshot (`GET /v1/team/changes` without cursor) and refresh `GET /v1/team` (§7.4), and push the rebuilt outbox. |
| Local book files | On same-tenant resyncs (`pruned`, `epoch_changed`), a full resync never deletes a local book file the user hasn't removed on this device; a book whose server tombstone is in the snapshot is removed from the library, and its file may be kept as an orphan import at the client's discretion. On tenant switches (`tenant_changed`, `tenant_and_epoch_changed`), cached EPUBs and covers of evicted old-tenant books are removed from the synced library (Q15, §18) and MUST NOT be re-uploaded into the new tenant; never-synced local imports remain untouched. |

## 10. Book upload and download

### 10.1 Single-shot upload (scripts, agents, small books)

`POST /v1/books` (scope `write`), `multipart/form-data` with `file` and
optional `sha256` (hex, verified if given). One encoding only, e.g.
`curl -F file=@book.epub`. Accept EPUB, MOBI, AZW and AZW3, detected by
bytes rather than filename: `BOOKMOBI` at offset 60 identifies Kindle input;
EPUB uses the ZIP check and validation below. Max `BOOKSYNC_MAX_UPLOAD_MB`
(default 200), also applied to converted output.

| Configuration | Default | Meaning |
| --- | --- | --- |
| `BOOKSYNC_CONVERT_TIMEOUT_S` | 120 | Converter process deadline in seconds; app socket deadline is this + 15 s. |
| `BOOKSYNC_CONVERT_CONCURRENCY` | 1 | Conversion slots, clamped to 1 (a higher value logs a warning) because a compromised parser could read other jobs in the spool. A lock file in `BOOKSYNC_DATA_DIR` extends this across the app and CLI imports, which must share that directory. Additional uploads wait at most 1 s, then receive `503 unavailable` with `Retry-After: 1`; this also applies while a sent job is unanswered, until its socket deadline. A CLI import waits up to twice the socket deadline. |
| `BOOKSYNC_CONVERT_SPOOL_DIR` | `/var/lib/shpindex/convert` | Shared Unix socket and per-job spool directory. |
| `BOOKSYNC_CONVERT_SPOOL_MB` | 1024 | Compose tmpfs spool cap in MiB, shared across all jobs. |

Kindle input is converted by Calibre's `ebook-convert` in the isolated,
networkless Compose converter service over a shared spool and Unix socket.
The worker must be PID 1 in its own PID namespace with private `/proc` (no
init wrapper or host PID mode). It serializes jobs and, at startup and before
replying to each job, repeatedly SIGKILLs and reaps every other process of its
own uid until none remain; other users' processes (such as a root-owned
healthcheck exec) are left alone. This includes double-forked descendants that escaped the job's
process group with `setsid()`. If cleanup fails or takes over 5 s, the worker
exits, tearing down the namespace before any later job can run.
The app copies the output through a no-follow regular-file descriptor into
private scratch under `data_dir`, with the upload byte limit. Only that copy
is validated, hashed and installed. At least 3× the input size must be free in
the spool before starting, otherwise `503 unavailable`.
Neither format, or Calibre missing in the converter, yields
`422 unsupported_format`. DRM, corrupt Kindle input, timeout, an absent/dead
converter socket, or unsafe/oversized output yields `422 conversion_failed`;
`detail` is short (at most about 200 characters of converter diagnostics).

Before conversion, a tenant-scoped lookup of the original hash can bypass
Calibre for a duplicate, even when the converter is unavailable. A hit is
rechecked under the `sync_state` lock using the user's current tenant before
returning `200` (and un-removing the book if needed). If a purge or tenant move
invalidates the hit, the upload continues through conversion normally.

Server steps: stream to a temp file under `data_dir` while hashing → verify
the digest if supplied (`422 checksum_mismatch`) → convert Kindle bytes if needed
→ validate EPUB (including converted output) → extract
metadata and cover → atomic rename into the global blob store (if the blob
already exists on disk, discard the temp file) → **one short transaction
holding the `sync_state` lock** (§7.1): dedup against the **caller's tenant
library** (`book_files` with `tenant_id = caller.tenant_id`, first the
uploaded hash, then the converted EPUB hash), insert `blobs`
rows with `ON CONFLICT DO NOTHING` (including original bytes and their
`original` row in this same transaction), then either create the book in
`caller.tenant_id` (`201`, `"deduplicated": false`) or return the caller's
tenant's existing one (`200`, `"deduplicated": true`, un-removing it if
removed, §4) → allocate rev → commit → queue search indexing. If only *another*
tenant already holds the blob, the server reuses the global `blobs` row
internally while still creating a new `book_id` in `caller.tenant_id` and
returning `201`, `"deduplicated": false`, so no tenant can learn another
tenant's books exist. Taking the lock before the dedup check means two members
of the same tenant uploading the same new file at once get one book, not a
unique-constraint error, and a concurrent purge cannot interleave. The response
`file` always describes the `epub` rendition, including deduplicated responses.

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

A minimal tus-like protocol, no extra dependency. Accepts the same
EPUB/MOBI/AZW/AZW3 bytes and conversion errors as §10.1.

| Request | Response |
| --- | --- |
| `POST /v1/uploads` `{"sha256": "9f86d0…", "size": 482113, "filename": "lhod.epub"}` | `200 {"status": "exists", "book": {…}}` **only** if the **caller's tenant library** already has a non-purged book with these bytes in either its `epub` or `original` role (if that book is removed, the server first un-removes it as §4 says under the `sync_state` lock: new `rev`, `field_meta.removed` = this device, so `book` carries `removed: false` and the new `rev`). Otherwise returns `201 {"id": "u-…", "offset": 0, "expires_at": "…", "chunk_size": 8388608}`, starting a normal upload session just as for an unseen hash — even if another tenant already holds that blob. |
| `HEAD /v1/uploads/{id}` | `204`, `Upload-Offset: <n>` |
| `PATCH /v1/uploads/{id}` with `Upload-Offset: <n>`, `Content-Type: application/offset+octet-stream`, body = next chunk | `204` + new `Upload-Offset`; `409 upload_offset_mismatch` (with current offset) if `n` ≠ stored offset |
| final `PATCH` (offset reaches `size`) | Server re-hashes the assembled file, then proceeds as 10.1 (scoped to `caller.tenant_id`): `201 {"book": …, "deduplicated": false}` (even if another tenant already held the blob), `200 {"book": …, "deduplicated": true}` if the same bytes reached the caller's tenant library during the upload (un-removed if removed), or `422 checksum_mismatch` (upload discarded) |
| `DELETE /v1/uploads/{id}` | `204`, abandons |

Upload sessions belong to `(caller.user_id, caller.tenant_id)` (another user's
upload id, or a session from a prior tenant after a tenant move, is
`404 not_found`). Uploads expire after 24 h idle; a job deletes them.

### 10.3 Download

Only the `epub` rendition is downloadable. Originals have no download endpoint.

`GET /v1/books/{id}/file` (scope `read`; any member of the caller's tenant,
any non-purged book in `caller.tenant_id`; cross-tenant or purged book IDs
return `404 not_found`, never `403`):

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

`GET /v1/books/{id}/cover` (scope `read`; resolved strictly inside
`caller.tenant_id`) returns the extracted cover image (`ETag` = its sha256,
`X-Content-Type-Options: nosniff`, the stored raster type), `404 not_found` if
the book does not exist in `caller.tenant_id` (including cross-tenant IDs), or
`404 no_cover` if the book exists in `caller.tenant_id` without a cover.

## 11. Library and annotation REST API

For agents, scripts and a future web UI. Writes go through the same merge
engine as push (section 8), with the token's device as author. `If-Match:
"<rev>"` supplies `base_rev`; without it, `base_rev` = current rev
(last-writer-wins, for scripts that don't care). **REST writes are
all-or-nothing:** if any field would conflict, nothing is written (the
transaction rolls back) and the response is `409 precondition_failed` with the
current row. Only `/v1/sync/push` does per-field partial application.

**Tenant and ownership scoping:** every book route resolves `books` strictly
within `caller.tenant_id` (`404 not_found` for cross-tenant or purged book
IDs). Caller annotation routes (`GET/PATCH/DELETE /v1/annotations/{id}`) look
up `(caller.user_id, id)` and return `404 not_found` for a teammate-only or
other-user ID. There is no teammate write route. All `GET` endpoints require
`read` scope; write endpoints require `write` scope (plus `device`-kind token
where noted in §3.1).

| Method and path | Purpose |
| --- | --- |
| `GET /v1/me` | Caller's `user`, `tenant_id`, `share_with_team`, `device`, and `scopes` (scope `read`). |
| `PATCH /v1/me` | Update caller's `share_with_team` flag (scope `write`; allows `device`, `api` and `agent` kinds, Q18, §18, owner-may-flip; agent extension §21.3). Unknown keys → `422 unknown_field`. Returns the updated `/v1/me` object. |
| `GET /v1/team` | Caller's tenant info and active members (`id`, `username`, `initial`, `color_slot`, `current`; scope `read`). Omits `disabled_at` users. |
| `GET /v1/books?q=&tag=&removed=false&sort=title\|added\|recent&limit=&page_token=` | List the caller's tenant library. `q` matches title, author, series. `sort=recent` uses the caller's positions. |
| `GET /v1/books/{id}` | One book in the caller's tenant, with the caller's `position` and `favorite` embedded (`favorite: false` when the caller has no book state row). |
| `PATCH /v1/books/{id}` | Edit metadata (any member of the tenant). A `favorite` field in the body writes the caller's book state in the same transaction (last-writer-wins: `If-Match` applies to the book row only); changing both the book and the book state allocates two consecutive revs. The response embeds `favorite` like `GET`. `409 precondition_failed` with the current row when `If-Match` is stale and a field conflicts. |
| `DELETE /v1/books/{id}` | Soft remove for the caller's tenant: a `removed=true` write through the merge engine (§8), so it records `field_meta.removed`, honours `If-Match`, and is a no-op without a new rev if already removed. A stale `If-Match` returns `409 precondition_failed` with the current row (`entity`) when `removed` was changed by another device after that revision (§8, same rule as `PATCH`); a stale `If-Match` with no conflicting `removed` change still applies, per field-level merge. `?purge=true` purges within the caller's tenant, tombstoning every live position, book state and annotation on it in that tenant (with global blob GC across all tenants); requires a `device`-kind token (`403 forbidden`). |
| `GET /v1/books/{id}/positions` | The caller's current position plus each of the caller's devices' last reported position (for "furthest read"). Caller-only. |
| `GET /v1/books/{id}/team/positions` | Read-only current positions of eligible teammates (`user_id != caller.id`, `share_with_team = true`, `disabled_at IS NULL`) on this book (scope `read`). |
| `GET /v1/books/{id}/annotations?kind=&limit=&page_token=` | The caller's live annotations in reading order: `total_progression NULLS LAST, created_at, id`. `kind` accepts `highlight`, `note`, `bookmark`, `ink`. `?format=markdown` exports (for `ink`, emits a brief summary with color, stroke count and location). Caller-only. |
| `GET /v1/books/{id}/team/annotations?kind=&limit=&page_token=` | Read-only live annotations of eligible teammates on this book, tagged with `user_id`, in reading order `total_progression NULLS LAST, created_at, user_id, id`, using §11 pagination (scope `read`). `kind` accepts `highlight`, `note`, `bookmark`, `ink`. Omits users with `share_with_team = false` or `disabled_at` set. Incremental changes use `GET /v1/team/changes` (§7.4). |
| `POST /v1/books/{id}/annotations` | Create a caller-owned annotation (`highlight`, `note`, `bookmark`, or `ink`); `id` optional (server generates). |
| `GET/PATCH/DELETE /v1/annotations/{id}` | Read, edit, delete the caller's own annotation `(caller.user_id, id)` (including `ink`, where `PATCH` runs through §8's whole-record concurrency rule via `If-Match` as `base_rev`: LWW without `If-Match`, `409 precondition_failed` writing nothing when another device edited any field after `base_rev` and any incoming field differs, and same-device writes exempt per §8); returns `404 not_found` for a teammate-only ID. |
| `GET /v1/annotations?q=&limit=` | List or search the caller's own annotations across books in their tenant; when `q` is set, matches highlight text and notes. |

**Account and team shapes:**

```http
GET /v1/me

200 OK
{
  "user": {"id": "a1d2…", "username": "eli"},
  "tenant_id": "9f1a2b3c-4d5e-6f70-8192-a3b4c5d6e7f8",
  "share_with_team": true,
  "device": {"id": "5f0c…", "name": "Eli's iPhone", "platform": "ios"},
  "scopes": ["read", "write"]
}
```

```http
PATCH /v1/me
{"share_with_team": false}

200 OK
{
  "user": {"id": "a1d2…", "username": "eli"},
  "tenant_id": "9f1a2b3c-4d5e-6f70-8192-a3b4c5d6e7f8",
  "share_with_team": false,
  "device": {"id": "5f0c…", "name": "Eli's iPhone", "platform": "ios"},
  "scopes": ["read", "write"]
}
```

```http
GET /v1/team

200 OK
{
  "tenant_id": "9f1a2b3c-4d5e-6f70-8192-a3b4c5d6e7f8",
  "name": "household",
  "members": [
    {"id": "a1d2…", "username": "eli", "initial": "E", "color_slot": 1, "current": true},
    {"id": "b4e8…", "username": "sarah", "initial": "S", "color_slot": 4, "current": false}
  ]
}
```

Members in `GET /v1/team` are active (`disabled_at IS NULL`) users in
`caller.tenant_id`, ordered by `username ASC, id ASC` (a solo user gets a
one-element `members` array containing themselves). **Display derivation
(default, owner-may-flip; Q20, §18 — no stored display fields):**

- **`initial`:** the first Unicode alphanumeric code point in `username`
  (falling back to the first non-whitespace code point if none are
  alphanumeric), uppercased (e.g. `"eli"` → `"E"`, `"42reader"` → `"4"`).
- **`color_slot`:** stable integer `0..7` derived from the user's UUID:
  `int.from_bytes(sha256(str(user_id).lower().encode("utf-8"))[:4], "big") % 8`.
  Canonical 8-slot reference palette (clients may adapt shades to light/dark/sepia
  themes while keeping slot indices stable):

| `color_slot` | Name | Reference hex |
| --- | --- | --- |
| `0` | amber | `#D97706` |
| `1` | blue | `#2563EB` |
| `2` | green | `#16A34A` |
| `3` | coral | `#EA580C` |
| `4` | purple | `#9333EA` |
| `5` | teal | `#0D9488` |
| `6` | rose | `#E11D48` |
| `7` | indigo | `#4F46E5` |

```http
GET /v1/books/8c1d…/team/positions

200 OK
{
  "book_id": "8c1d…",
  "positions": [
    {
      "user_id": "b4e8…",
      "locator": {"href": "OEBPS/chapter05.xhtml", "type": "application/xhtml+xml",
                  "locations": {"progression": 0.18, "totalProgression": 0.274}},
      "total_progression": 0.274,
      "file_sha256": "9f86d0…",
      "updated_at": "2026-12-05T19:10:22Z"
    }
  ]
}
```

Ordered by `user_id ASC`.

```http
GET /v1/books/8c1d…/team/annotations?limit=50

200 OK
{
  "annotations": [
    {
      "id": "9a01…",
      "book_id": "8c1d…",
      "user_id": "b4e8…",
      "kind": "highlight",
      "locator": {"…": "…"},
      "total_progression": 0.271,
      "file_sha256": "9f86d0…",
      "color": "yellow",
      "style": null,
      "note": "Great parallel to ch. 2",
      "title": null,
      "strokes": null,
      "opacity": null,
      "width": null,
      "layout": null,
      "client_created_at": "2026-12-05T19:09:10Z",
      "created_at": "2026-12-05T19:09:12Z",
      "updated_at": "2026-12-05T19:09:12Z"
    }
  ],
  "next_page_token": null
}
```

Teammate annotations omit `created_device_id` and `client_data`, matching
`GET /v1/team/changes` (§7.4).

## 12. Search

Full-text search inside books, Postgres FTS, no external engine.

**Indexing.** After a book file is stored, `book_files.index_state` starts as
`pending`. An in-process worker (polling `book_files.index_state = 'pending'`,
also re-swept at startup) extracts text per spine item in reading order,
splitting at block elements into chunks of about 2 000 characters. Each chunk
stores `href`, `spine_index`, `char_start` (offset in that spine item's
extracted text) and a `tsvector`. `book_text` is global content-addressed
storage keyed by `(blob_sha256, seq)` without `tenant_id` or duplicate chunks:
if the worker picks up a `book_files` row whose `blob_sha256` is already
indexed (e.g. another tenant's `book_files` row for that blob is already
`ready`), it marks the row `ready` without re-extracting or duplicating chunks
(and chunk writes use `ON CONFLICT (blob_sha256, seq) DO NOTHING`). **Every
book uses the Postgres `english` text search configuration** (Q5, §18): one
`tsvector` column, one GIN index, no per-book language detection. Non-English
books therefore get English stemming and stop words, which the owner accepts.
(The `english` parser does not segment unspaced CJK text either; that is a
known v1 limit.)

**Query.** `GET /v1/search?q=<text>&book_id=<optional>&limit=20&page_token=`
(scope `read`). `q` uses `websearch_to_tsquery` syntax (quotes, `or`, `-`).
Every non-removed, non-purged book in the **caller's tenant library** is
searched via a tenant-scoped join (`book_text` → `book_files` → `books` on
`books.tenant_id = caller.tenant_id`). If `book_id` is supplied and does not
resolve to a non-purged book in `caller.tenant_id` (including cross-tenant
IDs), the server returns `404 not_found`. One query,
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
`index_pending` lists only non-removed, non-purged books in `caller.tenant_id`
whose `book_files.index_state = 'pending'` (never another tenant's pending
books).

Agents can also fetch text: `GET /v1/books/{id}/text?href=<href>` returns the
extracted plain text of one spine item, and `GET /v1/books/{id}/toc` the
navigation document as JSON, both resolved strictly within `caller.tenant_id`
(`404 not_found` for cross-tenant IDs). (Phase 3 unless trivial.)

## 13. Later phases (sketch)

| Feature | Sketch |
| --- | --- |
| Reading history and stats | Per-user `reading_sessions` table (Q8: history is derived from these, no position log; start simple): `user_id`, client UUID, `book_id`, `device_id`, `client_started_at`, `duration_s`, `start_progression`, `end_progression`, `pages`. Insert-only push op (`type: "session"`), idempotent by id, no conflicts. `GET /v1/stats?from=&to=` aggregates the caller's sessions. Client times are fine here: they are facts about the session, not ordering. |
| Import/export | `GET /v1/export` streams a zip: `manifest.json` (the library's books plus the caller's positions, book states, annotations and sessions, in the feed's JSON shapes) + `books/<sha256>.epub`. `POST /v1/import` accepts the same; ids preserved, dedup by sha256. Also Markdown annotation export. |
| Collections | Superseded by §22: per-user, ordered collections. |
| MCP server | Thin wrapper over the REST API; use the owner-created `agent` token for account and device-library management (§21.9). Existing `api` tokens remain supported. |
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
- **2026-12-07 addendum (§21):** advertise `agent_tokens` when the `agent`
  kind and its authorization rules are implemented, and
  `device_library_management` when all device-library routes are implemented.
  Keep `/v1` and `sync_protocol = 1`: existing feed/push shapes and cursor
  semantics are unchanged. Clients check server features and each device's
  capability before using the extension; old clients have no reconcile duty.

## 15. Error model

RFC 9457 `application/problem+json`, with a stable machine-readable `code`:

```json
{"type": "https://github.com/elialbert/booksync/blob/main/docs/specs/sync-protocol.md#15-error-model",
 "title": "Cursor expired", "status": 410, "code": "cursor_expired",
 "detail": "Cursor is older than retained tombstones; perform a full resync.",
 "reason": "pruned", "errors": []}
```

The problem-type URI keeps the legacy `booksync` identifier for compatibility.

`errors` lists field problems for validation: `[{"path": "ops[2].fields.locator.href", "code": "required"}]`.

| HTTP | `code` | When |
| --- | --- | --- |
| 400 | `bad_request` | Malformed JSON, bad header, malformed cursor, or wrong-feed cursor prefix (`ti:`/`ts:` on `/v1/sync/changes` or `i:`/`s:` on `/v1/team/changes`) |
| 401 | `unauthenticated`, `invalid_token`, `token_revoked`, `token_expired`, `invalid_credentials`, `user_disabled` | |
| 403 | `insufficient_scope`, `forbidden` | `forbidden` also for credential management or purge with a non-device token (`PATCH /v1/me` requires `write` scope only, not a device token); all `/v1/tokens` methods deny `agent`, API tokens cannot write intents, and reports require a self-bound native/other device token (§21). Agent self-logout is allowed. |
| 404 | `not_found`, `no_cover` | Also for cross-tenant resources (books, files, covers, search `book_id`, `/team/positions`, `/team/annotations`, `/text`, `/toc`) and other users' per-user resources (devices, tokens, uploads — including sessions from a prior tenant — and annotations, including teammate-only annotation IDs on `/v1/annotations/{id}` — and other users' or deleted collections, except as §22.7 notes); never `403`, so IDs never leak across tenants or users. Books within the caller's own tenant are shared among teammates. `no_cover` is returned only when the book exists in the caller's tenant without a cover. |
| 409 | `precondition_failed`, `upload_offset_mismatch`, `username_taken`, `device_library_unsupported` | Library pagination changes use `precondition_failed` with `reason: "library_changed"`; unsupported target devices use `device_library_unsupported` (§21). |
| 409 | `collection_name_taken`, `collection_limit_reached`, `not_a_member`, `op_id_reused` | Collection routes only (§22.7, §22.9) |
| 410 | `cursor_expired` (`reason`: `pruned`, `epoch_changed`, `tenant_changed`, `tenant_and_epoch_changed` per §7.2, or `team_changed` per §7.4), `gone` | |
| 413 | `payload_too_large` | |
| 415 | `unsupported_media_type` | |
| 416 | `range_not_satisfiable` | |
| 422 | `validation_failed`, `unknown_field`, `invalid_locator`, `invalid_epub`, `checksum_mismatch`, `op_id_reused` | Intent/report item errors are carried inside `200` (§21). |
| 422 | `pref_limit_reached` | `PATCH /v1/prefs` only (§23.6) |
| 426 | `client_too_old` | |
| 429 | `rate_limited` | With `Retry-After` |
| 500/503 | `internal`, `unavailable` | Clients back off exponentially (1 s → 5 min, jitter) |

§21.8 extends this table for device-library capability, pagination and
per-item intent/report errors; `agent` tokens also have explicit credential
read/write exclusions (§21.3).
Error codes are interpreted with their route and HTTP status: `op_id_reused`
is 409 for collection operations, and a 422 per-item error inside a 200 response
for device-library intent/report batches.

Inside a push response, per-op errors use the same problem object under
`error`; the HTTP status of the push itself is 200. Per-op codes include
`validation_failed`, `unknown_field`, `invalid_locator`, `immutable_field`,
`op_id_reused`, `collection_limit_reached` (§22.5) (all `rejected`) and `book_not_found` (`retry`, when
`"book": {"sha256": "…"}` does not resolve in `caller.tenant_id`).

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
   alongside the cursor and `tenant_id`) → pull until `has_more=false` → repeat
   if the outbox grew. Triggers: launch, foreground, background refresh, after a
   debounced position change (≥ 5 s idle or on leaving the book), and after
   any annotation edit. On `410`, full-resync per §9: `pruned` deletes unseen
   synced rows and keeps the outbox; `tenant_changed` evicts old-tenant synced
   books/rows and resyncs the teammate feed; `epoch_changed` deletes nothing
   and rebuilds the outbox with fresh op ids when `tenant_id` is unchanged (or
   switches to combined `tenant_and_epoch_changed` recovery if the snapshot's
   `tenant_id` differs from the stored `tenant_id`); `tenant_and_epoch_changed`
   evicts old-tenant synced books/rows first and rebuilds the outbox only for
   never-synced local books and seen rows before resyncing the teammate feed.
   Then push. Clients supporting device-library management additionally run
   §21.6 on launch/foreground after this cycle; ordinary annotation/position
   sync triggers do not require another library reconciliation.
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

The open questions of earlier drafts, answered by the owner on 2026-12-05 and
amended on 2026-12-06 for tenants, teams and teammate visibility. The reviewer
(Antigravity, PR #3) had given an opinion on Q1–Q8. Defaults marked
**(owner-may-flip)** are conservative v1 defaults the owner has not yet locked
in.

| # | Question | Decision |
| --- | --- | --- |
| Q1 | Concurrent edits to an annotation's note: server-side concatenation, or keep the server's text and report a conflict for the client to resolve? | **Spec default (2026-12-05).** Concatenate (never lose text), with the empty/containment rules and 64 KiB cap in §8. |
| Q2 | Position conflicts: prompt the user (Kindle style), or have the server auto-adopt whichever position is furthest (`totalProgression`)? | **Spec default (2026-12-05).** The server keeps the current position; the client keeps its own and prompts via an offer (§16.6). Furthest-wins would ignore deliberate jumps back. |
| Q3 | Same book, different bytes (new download, fixed edition): separate books, or let the user merge them into one logical book and re-anchor annotations by text quote? | **Spec default (2026-12-05).** Separate books in v1; the schema allows merging later. |
| Q4 | Household vs. multi-tenant libraries: separate libraries per user, one shared household library, or tenants and teams? | **Superseded (owner decision, 2026-12-06): one isolated library per tenant; a team *is* a tenant.** Replaces the 2026-12-05 single-household-per-server decision. Libraries are fully separate per tenant by default (books, files, covers, metadata, tags, removed state, search, positions, annotations). A solo user is a tenant of one; users added to a team share one tenant library while keeping their own positions, book states and annotations, with read-only teammate visibility of annotations and current positions by default (§3, §4, §5, §7.4, §11). Global content-addressed `blobs` and `book_text` remain shared internally behind tenant-scoped joins, with cross-tenant blob GC. One server-wide rev counter stays (leaks gaps only, acceptable in v1, §7.1). Existing single-household installs migrate into one default `"household"` tenant (§5.1). |
| Q5 | Search stemming: language-aware configurations per book, or one configuration everywhere? | **Changed (2026-12-05): English stemming everywhere.** Every book is indexed and queried with the `english` configuration: one `tsvector` column, one GIN index, one query (§12). Non-English books get English stemming, which is acceptable. |
| Q6 | Tombstone retention: is 180 days right for devices that may sit unused for months? | **Spec default (2026-12-05).** 180 days (`BOOKSYNC_TOMBSTONE_RETENTION_DAYS`). |
| Q7 | Auth: username + password only in v1, or also OIDC / passkeys? | **Spec default (2026-12-05).** Password + tokens; OIDC later if asked. |
| Q8 | Should the server keep an append-only history of positions beyond `device_positions`, or derive reading history from reading sessions in Phase 3? | **Spec default (2026-12-05).** Derive from reading sessions (§13); start simple. |
| Q9 | With a shared library, is `favorite` shared or per user? | **Per user** (coordinator default, **owner-may-flip**; 2026-12-05). A per-user `book_states` row, synced like positions as feed type `book_state` with a `book_state/update` op; v1 holds only `favorite` (§5, §7, §8). |
| Q10 | Who may purge a book, given it destroys every team member's annotations on it? | **Device-kind tokens only** (coordinator default, **owner-may-flip**; 2026-12-05), like credential management. Agent/API tokens can remove but not purge (§3.1, §11). |
| Q11 | Can a user be on several teams? | **No — one tenant per user in v1** (default, **owner-may-flip**; 2026-12-06). `users.tenant_id` is a single non-null FK (§3.1, §5). |
| Q12 | Who can add or remove team members? | **Server admin via CLI only; no invite API in v1** (default, **owner-may-flip**; 2026-12-06). Managed with `booksync tenant add`, `booksync user add [--tenant]`, `booksync team add`, and `booksync team remove` (§3.1). |
| Q13 | Teammate visibility opt-out granularity? | **One per-user `share_with_team` flag, `true` by default** (default, **owner-may-flip**; 2026-12-06). Not per-book or per-teammate; toggled via `PATCH /v1/me` (§3.1, §7.4, §11). |
| Q14 | Can note text be hidden while highlight position stays visible? | **No — all or nothing** (default, **owner-may-flip**; 2026-12-06). `share_with_team` covers annotations (including note text) and current reading positions together (§3.1, §7.4, §11). |
| Q15 | Leaving a team: does a leaver keep a copy of the books? | **No — move the user to a new solo tenant without copying books** (default, **owner-may-flip**; 2026-12-06). Former teammates lose visibility of their rows via `team_visibility_tombstones` (§7.4); the leaver's own positions, book states and annotations on the old team's books are tombstoned (payload-free, deliverable via `user_id` scoping in §7.2), and cached old books are reconciled via `410 cursor_expired` (`reason: "tenant_changed"`, or `"tenant_and_epoch_changed"` if an epoch change coincided). |
| Q16 | Do teammates see each other's `favorite` / book states? | **No** (default, **owner-may-flip**; 2026-12-06). `book_states` (and `device_positions`) are never exposed via `/v1/team/*` (§5, §7.4, §11). |
| Q17 | What happens to teammate visibility for a `disabled_at` user? | **Hidden from teammates** (default, **owner-may-flip**; 2026-12-06). Disabling a user emits a `team_visibility_tombstones` entry and omits them from `GET /v1/team` and `/v1/team/*` without destroying their rows; re-enabling reseeds teammates if `share_with_team = true` (§3.1, §7.4, §11). |
| Q18 | Does `PATCH /v1/me` (`share_with_team`) require a `device`-kind token? | **No — requires `write` scope, allows both `device`- and `api`-kind tokens** (default, **owner-may-flip**; 2026-12-06; §3.1, §11). |
| Q19 | What happens when `booksync team add` targets a user whose prior solo tenant already has books? | **Reject with a clear CLI error** (default, **owner-may-flip**; 2026-12-06). No implicit book transfer or library merge (§3.1). |
| Q20 | Are teammate display initials and avatar colors stored on `users` or derived? | **Derived deterministically without stored display fields** (default, **owner-may-flip**; 2026-12-06): initial from `username`, stable 8-slot `color_slot` from `sha256(user.id)` (§11). |
| Q21 | How does the web UI authenticate, and what may it do? | **A cookie-held `device` token, CSRF-protected, thin over the service layer (owner-may-flip).** See §20. |
| Q22 | Granularity of `ink` annotations: one record per stroke, or one record per drawing session on a page? | **One record per drawing session on a page (a set of strokes)** (default, **owner-may-flip**; 2026-12-06). Keeps revision and tombstone volume small and matches page-level drawing/erasing; multiple `ink` records may exist on the same page (§5). |
| Q23 | Ink stroke encoding, point/byte budgets, and default highlighter appearance? | **Flat arrays of fixed-precision integers `0..10000` (normalized `0..1` to the page content box), capped at 4000 points and 64 KiB compact JSON per record; `color` reuses highlight palette names, `opacity` defaults to `0.35`, `width` is normalized to page width in `(0, 0.25]`** (default, **owner-may-flip**; 2026-12-06; §5). |
| Q24 | How do clients handle page reflow or viewport/font changes when rendering `ink`? | **Store a `layout` fingerprint (`aspect_ratio`, `font_size`, `layout_id`) alongside a page-start anchor `locator` requiring `href` + `locations.progression` (plus `position` when known); render with an exact aspect-preserving uniform scale centered in the content box (excluding margins), scaling stroke width by the same factor, with documented fallback resolution** (default, **owner-may-flip**; 2026-12-06; §5, §6). |
| Q25 | Conflict resolution for concurrent edits to an `ink` annotation? | **Whole-record atomic replacement — no stroke-level merge; concurrent push writes nothing (`conflict` with unchanged `entity` and differing fields in `conflicts`, §7.3), REST `PATCH` follows §8's `If-Match`/`base_rev` rule including the same-device exemption (LWW without `If-Match`), and erasing strokes rewrites `strokes` or deletes the record (tombstone) when empty** (default, **owner-may-flip**; 2026-12-06; §7.3, §8, §11). |
| Q26 | Web UI support for `ink` annotations? | **Out of scope for v1** (default, **owner-may-flip**; 2026-12-06). Web UI may render or list ink annotations in a later phase. |
| Q27 | Can the owner's agent choose which books are on the phone? | **Owner decision (task 0025): yes; removal is only from the phone, the agent has broad account data access, and reconciliation runs on app open/foreground.** §21 defines desired state and reports; small choices D1–D9 there are **owner-may-flip** defaults. |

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

### Fourth round — tenants and teams review (PR #15)

Cross-vendor review of PR #15 (task 0014). Blocking P2 findings fixed:

| # | Finding | Change |
| --- | --- | --- |
| F1 | Teammate snapshot continuation excluded row/purge tombstones, permanently retaining mid-snapshot deletions, and `ts:` skipped `min_valid_rev` across paused-snapshot pruning | Split §7.4 snapshot mode so `ts:` continuation includes ordinary row tombstones (including on purged books) alongside `team_visibility_tombstones`, and embed `snapshot_head_rev` in `ts:` checked against `min_valid_rev ≤ snapshot_head_rev` (avoiding `410` loops on old live rows while catching pruned post-start tombstones/visibility markers); include `team_visibility_tombstones` in §9 pruning's `min_valid_rev` advance. |
| F2 | Re-enabling a disabled user with `share_with_team = false` deleted their visibility tombstone without bumping `team_reseed_epoch`, erasing undelivered evictions | Updated §7.4 transition table (and §3.1) so re-enabling deletes `team_visibility_tombstones` and increments `team_reseed_epoch` only when `share_with_team = true`; when `share_with_team = false`, the marker stays intact so teammates that have not polled still evict cached rows. |
| F3 | Idempotency replay from `applied_ops` could return old-tenant `conflict`/`merged` payloads after `booksync team remove` | Added `tenant_id NOT NULL → tenants` to `applied_ops` (§5, §5.1) while keeping PK `(user_id, op_id)` for cross-tenant duplicate-write protection and `op_id_reused` checks; replay in §7.3 re-checks `applied_ops.tenant_id == caller.tenant_id` and current target authorization before returning stored payloads, returning `{"op_id": …, "status": "gone", "replayed": true}` without re-executing when unauthorized. |
| F4 | When `epoch_changed` and `tenant_changed` coincided, `epoch_changed` won and its recovery copied old-team books into the new tenant | Added `tenant_id` to every `GET /v1/sync/changes` response (stored atomically with cursor and `epoch`), added `tenant_and_epoch_changed` before `epoch_changed` in §7.2 validation, and specified combined recovery in §9 (and §7.3, §15, §16.5) that reconciles membership and evicts old-tenant synced books/rows before rebuilding the outbox only for never-synced local books and seen rows—including when `epoch_changed` arrives from `POST /v1/sync/push`. |

### Fifth round — ink annotations

Added the `"ink"` annotation kind for translucent finger-drawn highlighter
strokes anchored to a page (owner feature request, 2026-12-06):

- **§5 Data model:** added `kind = "ink"` and nullable columns `strokes`,
  `opacity` (default `0.35`), `width`, and `layout` (`aspect_ratio`,
  `font_size`, `layout_id`) to `annotations`, reusing `color` and existing
  revisions, tombstones, and tenant/team scoping; added point budget (4000
  points, flat integer arrays `0..10000`) and 64 KiB byte cap validation.
- **§6 Locators:** defined `ink` anchor locators (start of the drawn page,
  `text.highlight` not required) and best-effort scale-to-fit rendering on
  `layout` mismatch.
- **§7.2, §7.3, §7.4, §11:** included `ink` in pull/push change feeds, the
  read-only teammate feed (`team_annotation`), and the annotation REST API
  (list/get/create/patch/delete, `?kind=ink`, markdown summary).
- **§8, §9:** specified whole-record atomic conflict resolution (no stroke
  merge; eraser rewrites `strokes` or tombstones when empty) and payload-free
  ink tombstoning on delete, purge, and team leave.
- **§18 Decisions:** recorded ink defaults (Q22–Q26) as `owner-may-flip`,
  including Web UI out of scope for v1.
- **Review fixes (PR #24):** required `href` + `locations.progression` on `ink`
  locators with fallback resolution (§5, §6); defined exact centered
  aspect-preserving uniform reflow scaling, content box (excluding margins),
  stroke-width scaling, and rendered-space eraser hit-testing (§5, §6); added
  explicit §7.3 whole-record `ink` push conflict exception and mixed-field
  example; aligned REST `If-Match` for `ink` with §8's same-device exemption
  (§8, §11); noted 56,001-byte max valid 4000-point encoding under the 64 KiB
  defensive cap (§5) and added iOS privacy-eviction/tenant-reconciliation tests.

## 20. Web UI

A small server-rendered UI under `/web/` (FastAPI + Jinja2, no JS framework) so
users can browse and manage the library from a browser. It is a thin client of
the service layer: every write calls the same function the REST route calls
(`edit_book`, `purge_book`, `import_book`, `edit_annotation`,
`set_share_with_team`, token and device management), so revs, tombstones and
the change feed behave exactly as for REST writes. It adds no new data model
and no protocol surface; `/v1` is unchanged.

**Authentication (owner-may-flip, Q21).** `POST /web/login` takes the normal
username and password and uses the same `login` function and rate limiter as
`POST /v1/auth/login`, with a device of `platform: "web"`. The resulting
`device` token secret is held in an `HttpOnly`, `SameSite=Lax` cookie scoped to
`/web` (`Secure` when the request is HTTPS, directly or via a trusted proxy
sending `X-Forwarded-Proto: https`). A second cookie remembers the web device
id so logging in again from the same browser reuses that device. Only a
`device` token of a `web` device is accepted from the cookie; a pasted API or app
token is not a login. The session cookie lasts 365 days, renewed on each authenticated page load; the token itself never expires. `POST /web/logout` revokes the token. Disabled users
cannot log in, and an existing session of a user who is then disabled stops
working like any token (§3.1). Every response is `Cache-Control: no-store`.

**CSRF.** Every `POST` form carries a hidden `csrf` field that must match the
session's token: an HMAC of the session token's server-side digest, so it is
bound to the login, unguessable from another origin and never stored. The login
form, which has no session yet, uses a double-submit cookie. The multipart
upload form carries the field as a form part **before the file part**; it is
validated as that field finishes, before accepting any file bytes. A missing,
wrong, or reordered token is
`403 csrf_failed`. `SameSite=Lax` and a restrictive Content-Security-Policy are
defence in depth.

**Scope.** The UI shows the caller's tenant library with the same tenant
scoping as REST (another tenant's ids are plain 404s). It manages books
(edit, favorite, remove/restore, permanent delete behind a confirm page, simple
non-resumable upload, download), the caller's annotations (list, delete) and
positions (read-only), devices and tokens (rename or remove a device, revoke a
token, create an API token whose secret is shown once), and the team roster
with the `share_with_team` toggle. There is no user, tenant or invite
management (Q12) and no reader.

## 21. Agent-managed device library

The owner may ask an agent to download or remove books on a particular phone.
The server records **desired state**, not commands: one current intent per
`(user_id, tenant_id, device_id, book_id)`, retained while the device is offline.
Accepting an intent does not mean the file has moved; only a later device
report describes the outcome. Owner decisions: eviction is local to the phone;
the agent can see and manage the owner's account data; reconcile on app
open/foreground, with no push notification or background delivery guarantee.

### 21.1 State and storage

| `desired_state` | Meaning |
| --- | --- |
| `"pinned"` | Keep a verified EPUB on this device; download if absent. |
| `"evicted"` | Remove this device's cached EPUB (and disposable cover/cache), subject to the loss-prevention checks in §21.6. |
| `null` | Unset: the user/client chooses local residency. Clearing an intent does not itself download or evict anything. |

Eviction MUST NOT call `DELETE /v1/books/{id}`, set `removed`, purge a book,
or delete positions, highlights, notes, bookmarks, ink, favorites or their
local outbox entries. Keep those local records even when the file is absent;
the server copy and every user's annotations remain. Server-library removal
is still the separate tenant-wide operation in §8/§11. A pin neither restores
a soft-removed book nor overrides a purge or tenant-membership reconciliation.

Storage additions (all access is scoped to the caller's user and current
tenant, with same-owner device and same-tenant book constraints):

| Record | Key and contents |
| --- | --- |
| `device_library_intents` | PK `(user_id, tenant_id, device_id, book_id)`; nullable `desired_state`, `rev`, `actor` (`user` or `agent`), `actor_device_id`, `actor_token_id`, `updated_at`. No row means `null`, `rev: 0`, null provenance. Keep an explicitly cleared row and its revision, so stale preconditions can be checked. |
| `device_library_reports` | Same key; `observation_seq`, `present`, `file_sha256`, `desired_rev`, `outcome`, `reason`, `reported_at`. No report means presence **unknown**, not absent. This is the latest observation, not a proof that an offline device still has the file. |
| Device capability/bookkeeping | `library_management_supported` (initially false), `library_last_reported_at`, and a server report-generation counter incremented on each changed report. Only a valid self-report enables support (§21.5). |
| `device_library_activity` | Server UUID `id`, monotonic per-device `seq`, user/tenant/target device/book IDs, `event`, actor/source IDs, intent revision/state if any, outcome/reason/presence if any, server `created_at`. Events: `intent_set`, `intent_cleared`, `device_report`; no annotation text or file bytes. |

Intent changes take the §7.1 `sync_state` lock and distinct server `rev`s;
they are served only through §21 routes, never added as feed entities to
`/sync/changes` or `/team/changes`. Reports and activity do not consume sync
revisions or advance `devices.last_pull_rev`. Membership changes, purge and
library writers share the lock so authorization and writes cannot race.

**Retention (D6, owner-may-flip):** retain intents and latest reports until
book purge or tenant change, including while offline or soft-removed. Purge
deletes their book-linked rows; clients handle the book tombstone first. On a
tenant move discard the user's old-tenant intents, reports, capabilities and
activity; never replay them into the new tenant. Device revocation preserves
history but prevents new intents and reports. Keep activity for 30 days and
at most the newest 1000 events per device, pruning whichever bound is reached
first. Expiring activity never expires an intent. Idempotency records retain
the existing 30-day window (§21.4), separately from activity.

### 21.2 Intent ordering and manual actions

**Newest accepted intent wins (D1, owner-may-flip).** Newness is server
acceptance/revision order, never `client_time`. Both agent and user intents
use the same endpoint. The server derives `actor`: `device` token → `user`;
`agent` token → `agent`. Legacy `api` tokens cannot write
intents. Clients cannot supply provenance.

A manual download records `pinned`; a manual "remove download" records
`evicted`, even if it reverses an agent's choice. An explicit "stop managing"
action records `null`. Automatic downloads, cache cleanup and reconcile
outcomes only report observations; they MUST NOT create new intents or echo
an agent intent as a user action. A supported client MUST NOT automatically
discard a pinned file to free space; report `failed/storage_full` if it cannot
retain it. The explicit user remove action can override the pin.

Example: an agent pin at rev 1101 is superseded by a user eviction at 1102;
reconcile evicts. An agent pin accepted later at 1103 supersedes that eviction.
There is no permanent user or agent priority. An offline user action is
persisted with its UUID before applying the local choice and submitted before
reconciling remote intents. It counts as newest **when received**, even if it
happened earlier in wall-clock time than an agent action. This receipt-order
tradeoff is deliberate; without trusted clocks the server cannot infer the
real order of disconnected actions. The app surfaces the accepted actor and
time so the owner can reverse a surprising result.

`base_rev` is optional on an intent: omitted means a deliberate unconditional
replacement; supplied means exact compare-and-set against the current intent
revision (0 if no row), even for the same source device. A mismatch returns
per-item `conflict` and writes nothing; no §8 same-device exemption. An agent
SHOULD read then send `base_rev`; a conflict requires a fresh decision, not
an automatic rebase that silently overwrites a user action. Offline manual
actions omit `base_rev` and preserve enqueue order. Repeating the same state
and provenance is a no-op (`applied`, existing `rev`); a changed state or
actor/source gets a new revision. Request retries use the original `op_id`,
so they never become new intents ahead of an intervening user choice.

### 21.3 Owner-created agent token

Add `kind: "agent"` to `POST /v1/tokens`; omission continues to create the
existing `api` kind with its existing scope defaults. Creation requires the
owner's `device` token with `write` and cannot target a supplied user, tenant
or device ID. Each agent token gets its own `platform: "agent"` device for
attribution, not the phone's identity. The web UI adds an agent-token choice
using the same service, cookie authentication and CSRF protection as §20.

**Token defaults (D2, owner-may-flip):** `agent` has fixed `read` + `write`;
omitting `scopes` chooses both, and supplying a different set is
`422 validation_failed`. Name is 1–255 characters. `expires_at` is optional,
defaults to null (no expiry), and otherwise must be a future RFC 3339 time.
For `kind: "agent"`, unknown creation fields are `422 unknown_field`; only
`kind`, `name`, `scopes`, `expires_at` are accepted. Unknown kind values are
`422 validation_failed`. Clients check `agent_tokens` before creation so an
older server cannot ignore `kind` and mint an ordinary API token instead.

```http
POST /v1/tokens
Authorization: Bearer <owner-device-token>
{"kind": "agent", "name": "phone librarian", "expires_at": null}

201 Created
Cache-Control: no-store
{
  "id": "c9…", "kind": "agent", "token": "bks_…", "prefix": "bks_6Q2M",
  "device_id": "77…", "scopes": ["read", "write"], "expires_at": null
}
```

The secret is returned once; use the existing random `bks_` format and store
only SHA-256 plus display prefix (§3.1). Never log the secret, Authorization
header, cookie or creation response. Agent hosts keep it in an OS credential
store or protected secret file, never in prompts, source control or book
content. Transport follows §16.11. Creation is intentionally non-idempotent
like existing token creation: after a lost response, the owner lists and
revokes the orphan before creating another; no secret can be recovered.

`GET /v1/tokens` remains an array and includes `agent` rows for the owner,
with `id`, `kind`, `name`, `prefix`, `device_id`, `scopes`, `created_at`,
`last_used_at`, `expires_at`, `revoked_at`, never a secret/hash. For example:

```json
[{"id": "c9…", "kind": "agent", "name": "phone librarian", "prefix": "bks_6Q2M",
  "device_id": "77…", "scopes": ["read", "write"],
  "created_at": "2026-12-07T15:00:00Z", "last_used_at": null,
  "expires_at": null, "revoked_at": null}]
```

The owner revokes with existing `DELETE /v1/tokens/{id}` → `204` (repeat is
also `204`). Revoking the agent's device revokes its tokens. Every request
checks token/device revocation, expiry and `users.disabled_at`; failures use
the existing `401` codes. `last_used_at` and device `last_seen_at` use the
existing at-most-once-per-minute database update, so they are approximate.
Revocation blocks subsequent authenticated requests; it does not undo already
accepted intents. The owner can clear or replace them separately.

An agent can read/download/upload/search/edit/remove/restore tenant books,
read and write the owner's positions, favorite flags and annotations of all
four kinds (including ink), toggle the owner's `share_with_team`, read the
same eligible teammate views, and manage desired residency on **all of the
owner's** supported devices. Position writes use existing sync push semantics;
there is no new position REST writer. "Everything" means these account data
permissions, preserving teammate read-only rules and the existing purge gate.

An agent MUST NEVER create, list, edit or revoke tokens through `/v1/tokens`,
rename/revoke devices, authenticate as another user, manage accounts,
membership or server administration, purge books, modify teammates' private
data, or report a phone's holdings. All `/v1/tokens` methods return
`403 forbidden` to `agent` tokens. `POST /v1/auth/logout` may revoke only
the calling agent token, like other token kinds. Other credential management and
purge keep
their existing device-kind gate. An agent token is not accepted as a `/web/`
session. Future routes must explicitly allow the kind; possession of `write`
alone must not grant future administrative or credential permissions.

### 21.4 Device discovery, library reads and bulk intents

**Authorization compatibility (D3, owner-may-flip):** owner `device` tokens
and `agent` tokens can read with `read` and write intents with `write`.
Existing `api` tokens have read-only access with `read`, even if they have
`write`; intent writes return `403 forbidden`. Every target device must belong
to `caller.user_id`, including in a shared tenant. Another user's device is
`404 not_found`. A known revoked device remains readable but mutation is
`410 gone`. No agent/token can claim another device's identity by supplying
its UUID. Per-device reporting has the stricter gate in §21.5.

`GET /v1/devices` preserves its existing unpaginated array (§3.4). Add an
optional `library_management` object; absence on old servers means unsupported:

```json
[{"id": "5f0c…", "name": "Eli's iPhone", "platform": "ios",
  "client_version": "shpindle/0.5.0", "created_at": "2026-12-01T18:00:00Z",
  "last_seen_at": "2026-12-07T15:04:00Z", "last_pull_rev": 1100,
  "revoked_at": null, "current": false,
  "library_management": {"supported": true,
                         "last_reported_at": "2026-12-07T15:04:00Z"}}]
```

`GET /v1/devices/{device_id}/library?limit=100&page_token=` lists every
non-purged book in the caller's current tenant, including soft-removed books,
ordered by `book_id`. It joins that device's intent and latest report; it does
not infer presence from a pin, a download request, or the account's sync feed.

```json
{
  "device_id": "5f0c…", "tenant_id": "9f1a…", "epoch": "k3J9",
  "head_rev": 1101,
  "items": [{
    "book_id": "8c1d…", "removed": false,
    "desired": {"state": "pinned", "rev": 1101, "actor": "agent",
                "actor_device_id": "77…", "actor_token_id": "c9…",
                "updated_at": "2026-12-07T15:05:00Z"},
    "on_device": {"present": true, "file_sha256": "9f86d0…",
                  "observation_seq": 12, "desired_rev": 1101,
                  "outcome": "downloaded", "reason": null,
                  "reported_at": "2026-12-07T15:06:00Z"}
  }],
  "next_page_token": null
}
```

`on_device` is null if never reported; `present: false` is an explicit absence
report. `desired` always exists; an unset never-written intent has `state:
null`, `rev: 0`, all provenance/time fields null. Explicitly cleared intents
have nonzero `rev`. Fetch book metadata from the existing book endpoints.

`GET /v1/devices/{device_id}/library/desired?limit=100&page_token=` is the
device pull: same envelope and ordering, but `items` contain only `book_id`,
`removed`, `desired`, and only rows with a stored intent (including clears).
For example, a cleared intent is returned as:

```json
{"device_id": "5f0c…", "tenant_id": "9f1a…", "epoch": "k3J9", "head_rev": 1104,
 "items": [{"book_id": "8c1d…", "removed": false,
            "desired": {"state": null, "rev": 1104, "actor": "user",
                        "actor_device_id": "5f0c…", "actor_token_id": "0b3e…",
                        "updated_at": "2026-12-07T15:10:00Z"}}],
 "next_page_token": null}
```

A foreground starts with a **full desired-state snapshot**. For cheap refreshes,
`GET …/library/desired?since_rev=N` returns only stored intents with `rev > N`,
including clears, using the same envelope and pagination. `since_rev` is a
non-negative signed 64-bit integer; above-head values require `410
cursor_expired` with `epoch_changed`. Bind `since_rev` into continuation tokens
and keep it unchanged through a traversal. Merge a completed delta into the
local snapshot; missing delta rows do not clear existing intents. Use the
completed response's `head_rev` for the next refresh. This is not a command
queue or a substitute for ordinary tenant/purge sync. On an empty result it
returns `items: []` and `next_page_token: null`. All authorized readers may
inspect it.

**Pagination (D4, owner-may-flip):** both reads default to 100, max 500.
Each page runs in a read-only repeatable-read snapshot. Opaque page tokens
bind route, user, tenant, target device, epoch, `head_rev`, report-generation
counter and last book ID. Continuation must see the same epoch, head and
report generation; otherwise `409 precondition_failed`, `reason:
"library_changed"`, and the client discards staged pages and restarts.
Membership mismatch is `410 cursor_expired` with `tenant_changed`, epoch
mismatch uses `epoch_changed` (both mismatches: `tenant_and_epoch_changed`).
Wrong route/device or malformed token is `400 bad_request`. These page tokens
cannot be used as §7 cursors. The global-head check may restart after an
unrelated write; this trades efficiency for a small implementation and a
consistent full snapshot. Only replace local desired state after the last
page is durable; missing rows mean unset, never an instruction to evict.

`POST /v1/devices/{device_id}/library/desired` sets independent book intents.
Body requires the epoch and tenant from a completed library read; they guard
against a concurrent restore or tenant move. They MUST NOT replace the
separately stored §7 push epoch. A supported self-report is required before
accepting intents (`409 device_library_unsupported` otherwise).

```http
POST /v1/devices/5f0c…/library/desired
{
  "epoch": "k3J9", "tenant_id": "9f1a…",
  "items": [
    {"op_id": "a001…", "book_id": "8c1d…", "desired_state": "pinned", "base_rev": 0},
    {"op_id": "a002…", "book_id": "b77e…", "desired_state": "evicted"},
    {"op_id": "a003…", "book_id": "c88f…", "desired_state": null}
  ]
}

200 OK
{
  "results": [
    {"op_id": "a001…", "book_id": "8c1d…", "status": "applied",
     "desired": {"state": "pinned", "rev": 1101, "actor": "agent",
                 "actor_device_id": "77…", "actor_token_id": "c9…",
                 "updated_at": "2026-12-07T15:05:00Z"}},
    {"op_id": "a002…", "book_id": "b77e…", "status": "applied",
     "desired": {"state": "evicted", "rev": 1102, "actor": "agent",
                 "actor_device_id": "77…", "actor_token_id": "c9…",
                 "updated_at": "2026-12-07T15:05:00Z"}},
    {"op_id": "a003…", "book_id": "c88f…", "status": "gone"}
  ],
  "head_rev": 1102
}
```

Process items in order, under the `sync_state` lock, with per-item savepoints.
One item's failure never rolls back other valid items. Limits (D5,
owner-may-flip): 1–100 items, body at most 256 KiB; reports (§21.5) allow
0–100 items for capability registration. A book may appear once per batch;
duplicates or an invalid outer envelope are whole-request
`422 validation_failed`. Unknown fields in the envelope or any item are
rejected (`422 unknown_field` for the envelope, per-item `rejected` for an
item), including client-supplied `actor`. Oversized bodies are `413
payload_too_large`; >100 items is `422 validation_failed`.

Each item requires UUID `op_id` and `book_id`; intent `desired_state` is
required even when null. `base_rev` and report `desired_rev` are non-negative
signed 64-bit integers (booleans are invalid); `base_rev: null` is invalid.
All report fields in the example are required. IDs/hashes follow §2/§10.

| Per-item `status` | Meaning |
| --- | --- |
| `applied` | Intent accepted or already identical; return full `desired`. No-op allocates no revision or activity. This is not a device acknowledgement. |
| `conflict` | `base_rev` mismatch; return current `desired` and a §15 problem under `error` with `status: 409`, `code: "precondition_failed"`. |
| `gone` | Unknown, purged or cross-tenant book; no metadata or current intent returned. |
| `rejected` | Item validation or reused `op_id`; §15 `error` (`status: 422`, `validation_failed`, `unknown_field` or `op_id_reused`). |

A conflict result, within a `200` response, for example:

```json
{"op_id": "a004…", "book_id": "8c1d…", "status": "conflict",
 "desired": {"state": "evicted", "rev": 1102, "actor": "user",
             "actor_device_id": "5f0c…", "actor_token_id": "0b3e…",
             "updated_at": "2026-12-07T15:07:00Z"},
 "error": {"type": "https://github.com/elialbert/booksync/blob/main/docs/specs/sync-protocol.md#15-error-model",
           "title": "Precondition failed", "status": 409,
           "code": "precondition_failed", "detail": "Intent revision changed.",
           "errors": []}}
```

**Idempotency:** extend `applied_ops` to these intent/report items, sharing
the `(user_id, op_id)` namespace with sync. Hash canonical JSON of route,
target device, epoch, tenant and item excluding `op_id`; include the operation
family so a sync op ID cannot be reused for an intent or report. Lookup and
replay run under the same lock as the write. Store decided `applied`,
`conflict`, `gone` outcomes for 30 days; `rejected` is not stored. Same ID
and payload returns the stored result plus `replayed: true`, with no new
write, sequence or activity. Changed payload returns `rejected/op_id_reused`.
Re-check current tenant, device ownership and book authorization before
returning stored data; loss of book access gives payload-free `gone`, and
loss of target-device access gives whole-request `404`. Never return an
old-tenant conflict/desired/report payload. Authenticate and validate the
outer epoch/tenant before any replay; neither stale replay nor stale write
can bypass those guards. After 30 days, clients MUST read current state and
make a fresh decision with a fresh ID instead of retrying an old intent.

### 21.5 Device reports

`POST /v1/devices/{device_id}/library/report` requires `write` and a
`device`-kind token bound to **that device**. Resolve target ownership first:
another owner's device is `404`. For an owned target, agent/API tokens or a
token bound to another device get `403 forbidden`.
Only `ios`, `android` or `other` device platforms may
report. The first accepted request (possibly empty) sets support true; web
sessions and agent identities cannot advertise phone reconciliation support.

```http
POST /v1/devices/5f0c…/library/report
{
  "epoch": "k3J9", "tenant_id": "9f1a…",
  "items": [{"op_id": "b001…", "book_id": "8c1d…", "observation_seq": 12,
             "present": true, "file_sha256": "9f86d0…", "desired_rev": 1101,
             "outcome": "downloaded", "reason": null}]
}

200 OK
{"results": [{"op_id": "b001…", "book_id": "8c1d…", "status": "applied",
              "observation_seq": 12, "reported_at": "2026-12-07T15:06:00Z"}]}
```

For initial capability registration, epoch/tenant come from a completed §7.2
pull. Otherwise use the completed desired snapshot's context. Do not combine
pages or observations from different tenants/epochs. Report fields:

- `observation_seq`: device-generated positive signed 64-bit integer,
  increasing for every new observation and durably persisted with the report
  outbox. Compare per `(device, book)`: after duplicate replay handling, a
  value ≤ the stored value yields per-item `conflict/precondition_failed`
  with current `observation_seq`; it cannot regress inventory. Never reset
  the counter while reusing a device ID; if the local counter/store is lost,
  log in as a new device rather than guessing.
- `present`: boolean for a complete verified EPUB. `file_sha256`: the tenant
  book's EPUB hash when true, null when false; partial downloads are absent.
  A different hash is `rejected` with `422 checksum_mismatch`.
- `desired_rev`: revision attempted, or 0 if no intent. It may be older than
  the current intent; accept the observation but never treat it as success
  for a newer revision. A revision above `head_rev` triggers the outer
  epoch-recovery error before processing any item.
- `outcome`: `downloaded` (present true), `evicted` (present false), `failed`,
  `skipped`, or `observed` (inventory/no action needed). `reason` is required
  and non-null only for `failed` or `skipped`; otherwise null. Failures/skips
  report actual presence, not the intended result.

**Outcome vocabulary (D7, owner-may-flip):** `failed` reasons are
`network_error`, `storage_full`, `checksum_mismatch`, `book_removed`,
`file_unavailable`, `io_error`. `skipped` reasons are `local_only`,
`unsynced_data`, `book_in_use`, `intent_changed`. These are codes, never raw
exception strings or user text. Invalid combinations are
`rejected/validation_failed`. Clients ignore future unknown response values.
`observed` also covers already-present pins and already-absent evictions;
reconciling repeatedly must not pretend another download/deletion happened.

The response has one result per item; `gone` and `rejected` follow §21.4.
Idempotency, limits, strict fields and epoch/tenant guards are the same.
Report writes never alter desired state or reading data. Server
`reported_at` and device `library_last_reported_at` describe receipt time;
a report is changed only when `(present, file_sha256, outcome, reason,
desired_rev)` differs from the stored row. Changed reports advance the target
device's report generation and append activity. An unchanged new observation
updates only `observation_seq` and `reported_at` on the report, with no activity
or generation bump.
An empty capability report may refresh device reporting time but emits no
book activity. Duplicates do not refresh per-book timestamps or activity.

Only server-known `book_id`s can be reported or managed remotely. On each
foreground, report all mapped books currently held and explicit absences for
previously reported books no longer held, in batches. Omission is not absence.
Never upload titles, paths or hashes for an unmapped local-only import merely
to populate inventory. If a mapped local record also has an independent
local-only file/data reference that eviction would destroy, report
`skipped/local_only`; unmapped imports stay outside these endpoints entirely.

### 21.6 Foreground reconciliation and loss prevention

**Scheduling and transfer policy (D8, owner-may-flip):** at most one library
reconciler per device. Run on app launch and each foreground transition after
the ordinary §16.5 sync cycle. Manual residency actions while online can run
the same cycle immediately. No APNs, server command delivery, periodic
background library job or continuous polling is required. Downloads use the
current permitted network (including cellular), at most two at once; process
evictions first after safety checks. Failures keep desired state pending and
retry on the next foreground; ordinary transient HTTP retries use §15 backoff.
Do not run an unbounded foreground retry loop.

1. Complete normal upload/push/pull and any §9 membership/epoch recovery.
   Reading remains available during this work. If sync cannot complete,
   postpone remote residency changes and keep local data. Tenant-switch and
   purge handling take precedence over residency safety exceptions; they
   retain their §9 privacy semantics.
2. Register capability if needed, using a self-report. Read a desired snapshot
   for current write context, without acting on it yet; submit queued manual
   intents in order, binding only never-sent intents still authorized in the
   current tenant to that context. Already-sent retries keep their original
   context and ID. Discard queued residency actions for
   purged/old-tenant books. On same-tenant epoch change, discard old sent
   residency/report ops and require a fresh user action for any old manual
   intent; report current inventory afresh with fresh IDs. Never refresh an
   old op's epoch and blindly replay it.
3. Pull all desired pages and store the full snapshot atomically. Rebuild
   current inventory; report baseline observations and previously known
   absences. No intent means retain the user's existing local choice.
4. Refresh desired state once per batch of file operations using `since_rev`,
   merge the completed delta, and re-check the local pending-user-intent flag
   and desired state/revision. Serialize file changes with manual actions.
   A newer local action cancels the older operation. If an intent changes
   while a transfer is in flight, re-check before installing/removing the
   file, discard unnecessary temporary bytes, and reconcile the newer intent
   on the next bounded cycle. A remote race after the last check may briefly
   leave stale residency; a report never marks a newer revision complete.
5. **Pin:** a soft-removed book reports `failed/book_removed`; do not silently
   restore it. Otherwise, if already verified, report `observed`. Else fetch the
   existing `/books/{id}/file`, resume with §10.3 range/ETag rules, verify
   SHA-256, then atomically install without replacing annotations or local
   reading position. Report network, space, checksum or I/O failures
   with actual presence. Interrupted partial bytes are never `present: true`.
6. **Evict:** ensure file removal cannot delete the only copy of a local
   import, pending position, highlight, note, bookmark or ink. Preserve the
   database rows/outbox independently from the file. If that cannot be
   guaranteed, or book upload/annotation sync is not durably acknowledged,
   do nothing and report `skipped/local_only` or `skipped/unsynced_data`.
   Active readers are deferred as `skipped/book_in_use`; retry on a later
   foreground after closing the book. When safe, remove only the cached
   file/disposable cache; report `evicted` (or `observed` if already absent).
7. Persist each outcome/report outbox entry transactionally. Retry a lost
   report response with its original immutable `op_id` and sequence. After
   a crash between a file change and report persistence, re-scan the file
   store and report the actual state with a fresh observation; never repeat
   destructive work just to reproduce an activity event. A failed report
   does not roll back a successful file operation.

A queued manual choice prevents older remote intent from being applied until
the choice is accepted or explicitly settled. Failed/skipped outcomes leave
the intent in place and visible to the agent. The agent must distinguish
accepted intent, last observed residency, and a matching-revision successful
outcome; an offline device offers no completion guarantee. Clearing a pin
does not implicitly remove the existing file.

Fulfillment requires a report for the **current** intent revision, with
`present: true` for pinned or `present: false` for evicted, and outcome
`downloaded`, `evicted` or `observed` as appropriate. `failed`/`skipped` never
acknowledge fulfillment, even if presence happens to match. A baseline
`observed` with the opposite presence is inventory only. Unset imposes no
residency requirement. Manual local removal obeys the same file/data safety
checks even while offline; recording user intent need not immediately delete
the file.

### 21.7 Activity log

`GET /v1/devices/{device_id}/library/activity?limit=100&page_token=` (read)
returns retained activity, newest per-device `seq` first. All readers see
only their own current-tenant device history. Example:

```json
{
  "events": [
    {"id": "e002…", "seq": 2, "device_id": "5f0c…", "book_id": "8c1d…",
     "event": "device_report", "actor": "user", "actor_device_id": "5f0c…",
     "actor_token_id": "0b3e…", "desired_rev": 1101,
     "outcome": "downloaded", "reason": null, "present": true,
     "created_at": "2026-12-07T15:06:00Z"},
    {"id": "e001…", "seq": 1, "device_id": "5f0c…", "book_id": "8c1d…",
     "event": "intent_set", "actor": "agent", "actor_device_id": "77…",
     "actor_token_id": "c9…", "desired_rev": 1101,
     "desired_state": "pinned", "created_at": "2026-12-07T15:05:00Z"}
  ],
  "next_page_token": null
}
```

On a report event `actor` identifies the reporting credential, not who caused
the desired action; resolve the attempted intent through its revision/event.
Log only effective intent changes and changed reports (§21.5). Token
creation/revocation audit is separate: record owner, token ID/kind and server
time without secrets. Replaying a request emits no second event.

Activity pagination uses §2 limits (100/max 500) and an opaque token bound to
route/user/tenant/device/epoch, the first page's maximum `seq`, and last emitted
`seq`. Malformed, wrong-route/device and changed epoch/tenant tokens use the
same errors as §21.4.
New events wait for the next fresh read; pruning can shorten a traversal.
The log is a short diagnostic history, never a delivery or sync cursor.
Purged-book events are omitted on reads (no retained book metadata exposed);
tenant moves clear the old history. Empty logs return `events: []` and null
`next_page_token`.

### 21.8 Errors, limits and security

Use §15 problem objects for HTTP errors and per-item `error`s; a bulk request
with item failures still returns `200`. Whole-request authorization, context,
rate or envelope failures apply **no** items:

| HTTP / code | Extension behavior |
| --- | --- |
| `400 bad_request` | Malformed JSON or page token, wrong-route/device page token. |
| `401` existing auth codes | Invalid/revoked/expired token, revoked calling device or disabled user. |
| `403 insufficient_scope` / `forbidden` | Missing scope, denied agent operation, report by wrong token kind or a different owned device. |
| `404 not_found` | Unknown/other-user target device, including teammates. Per-item unknown/cross-tenant/purged books use payload-free `gone`. |
| `409 device_library_unsupported` | Target has not advertised reconciliation support. |
| `409 precondition_failed` | Library page changed (`reason: "library_changed"`); item revision/observation conflicts use this problem inside `200` results. |
| `410 gone` | Target device is known to the owner but revoked, on mutations. |
| `410 cursor_expired` | Library page or write context has changed epoch/tenant; same reason vocabulary as §7.2. Writes validate under lock, before any item: both mismatches → `tenant_and_epoch_changed`, epoch mismatch or `base_rev`/`desired_rev` above head → `epoch_changed`, tenant mismatch → `tenant_changed`. Run §9 recovery before fresh library reads/actions. |
| `413 payload_too_large` | Body exceeds 256 KiB. |
| `422 validation_failed` / `unknown_field` | Invalid envelope/limits/duplicate book IDs or unknown envelope fields; item problems are per-item. Invalid IDs in item errors follow §7.3 echo rules for `op_id`. |
| `429 rate_limited` | Includes integer seconds in `Retry-After`; no items applied. |
| `500 internal` / `503 unavailable` | §15 transient backoff; retry immutable item IDs. |

**Rate defaults (D9, owner-may-flip):** for agent-kind tokens, all
authenticated requests share 120 requests/min/token and 600/min/account
across that account's agent tokens. Mutations also share 30/min/token and
120/min/account. Each batch counts once and still has D5 item/byte limits;
downloads count as read requests. Independently, all §21 library reads/writes
(any token kind) share 120/min/token and 600/min/account so legacy API tokens
cannot bypass the extension's budget. Enforce every applicable fixed-window
budget before processing the body; windows are server UTC minutes and
`Retry-After` is seconds until the exhausted window ends. Counters are bounded
and expire; no IP-based account lockout. Optional settings use the
`BOOKSYNC_` prefix; limits are server defaults, not client promises.

Every join, replay, page token and activity lookup checks owner **and** current
tenant; a shared tenant is not permission to manage a teammate's devices.
Never resolve content by a global hash supplied by an agent. Book files
still pass through authorized tenant book routes. Auth tokens identify the
actor device independently from the target phone. Reports are untrusted
observations, never authorization to delete server content or annotations.
Do not log request/response bodies containing credentials or private reading
data; audit IDs, state transitions and fixed reason codes only. No endpoint
in this extension invokes remote commands, arbitrary URLs or filesystem
paths. There is no account impersonation or server-administration capability.
Allowing an agent to toggle `share_with_team` is a deliberate **owner-may-flip**
choice: it can expose the owner's annotations and positions to eligible teammates.

### 21.9 Later agent wrapper and default index

A CLI or MCP server is a separate implementation task, using the owner-created
`agent` token over these routes. Expose: list devices/capabilities; list a
device's desired state and last reported holdings; pin books; evict books;
clear residency overrides; read activity/outcomes. Reuse existing library,
search, progress and annotation/ink operations for account data management.
Bulk operations take explicit target device and book IDs; use `base_rev`
after reads, surface per-item conflicts/failures/skips, and say "pending until
app foreground" until a matching report arrives. No wrapper-side command
queue, phone report impersonation, token administration or implicit
`DELETE /books` for "remove from phone".

All small defaults introduced here are indexed below so the owner can flip
them without revisiting the three settled product decisions:

| Default | Owner-may-flip choice |
| --- | --- |
| D1 | Newest server-accepted intent wins; optional exact `base_rev`, manual download/remove become pin/evict, offline manual actions win when received; no automatic rebase of conflicts; require a fresh manual action after same-tenant epoch recovery (§21.2, §21.6). |
| D2 | Fixed `read write` agent scope, name 1–255 chars, optional expiry default null; token creation through existing owner API/web flow (§21.3). |
| D3 | Legacy `api` tokens have read-only device-library access; only self-bound native/other device tokens may report, and capability is enabled by first valid self-report (§21.4–§21.5). |
| D4 | Full desired snapshots on foreground and `since_rev` batch refreshes, 100/max 500 page size, global-head/report-generation checks restart changed multi-page reads (§21.4). |
| D5 | 100 items/256 KiB per intent/report batch; 1-item minimum for intents, empty reports allowed for capability; duplicate book IDs reject the batch (§21.4). |
| D6 | Keep intents/latest reports through offline/soft removal, clear on purge/tenant move; retain activity for 30 days/max 1000 per device and idempotency results for 30 days (§21.1). |
| D7 | Fixed failed/skipped reason vocabulary and `observed` for no-op reconciliation; local-only unmapped imports are not remotely enumerated (§21.5). |
| D8 | One foreground reconciler, immediate cycle for online manual choices, evictions first, two downloads including cellular, retry failed/skipped on next foreground, defer open-book eviction (§21.6). |
| D9 | Fixed UTC-minute budgets: agent all requests 120/token + 600/account; agent mutations 30/token + 120/account; library routes of every kind 120/token + 600/account (§21.8). |

## 22. Collections

A collection is a named, **ordered** list of books, for example "To Read".
The reader, scripts and agents edit it, and it syncs like other per-user data.
It is a new entity, not `books.tags`, and it replaces the shared household
shelves once sketched in §13. This section extends §3, §7, §8, §9, §11
and §14.

A server that implements all of §22 adds `collections` to `features` in
`GET /v1/server`. `/v1` and `sync_protocol = 1` do not change (§14).
Values marked **owner-may-flip** are defaults, indexed in §22.10.

### 22.1 Scope

- A collection belongs to one **user**, like a book state (**C1,
  owner-may-flip**). Teammates never see or edit it. It never appears in
  `/v1/team/*`, and `share_with_team` does not affect it.
- A book can be in any number of collections, at most once in each.
- Members must be books of the caller's current tenant.
- A collection's only editable property is `name` (**C2, owner-may-flip**: no
  description, color or ordering of the collections themselves). Lists of
  collections are ordered by case-folded name, then `id`.
- Membership never changes a book. Removing a member, or deleting a
  collection, never removes, purges or evicts a book.

### 22.2 Data model and migration

Both tables are per-user (`user_id`), without `tenant_id`, like
`book_states`.

| Table | Columns | Constraints and indexes |
| --- | --- | --- |
| `collections` | `user_id → users`, `id uuid` (client-generated), `rev bigint`, `name text`, `name_key text`, `field_meta jsonb`, `members_rev bigint NOT NULL DEFAULT 0`, `created_at`, `updated_at`, `deleted_at` | PK `(user_id, id)`; unique `(user_id, name_key) WHERE deleted_at IS NULL`; index `(user_id, rev)` |
| `collection_members` | `user_id`, `collection_id`, `book_id → books`, `rev bigint`, `position text COLLATE "C"`, `added_at`, `updated_at`, `deleted_at` | PK `(user_id, collection_id, book_id)`; FK `(user_id, collection_id) → collections`; indexes `(user_id, rev)`, `(user_id, collection_id, position, book_id) WHERE deleted_at IS NULL`, `(book_id)` |

- `name` is stored trimmed and in Unicode NFC: 1–100 code points, no control
  characters (**C3**). `name_key` is the case-folded `name`. Names are unique
  per user, case-insensitively, among live collections.
- `members_rev` is the `rev` of the latest membership change (add, move,
  remove, rekey or purge), or 0. Updating it allocates no extra rev and puts
  no `collection` entry in the feed. This bookkeeping is exempt from §7.1's
  row-write rule and does not change the collection's `updated_at`.
- A collection tombstone nulls `name`, `name_key` and `field_meta`. A member
  tombstone nulls `position`.
- `added_at` is when the membership last became live. A move keeps it.
- Every write that changes a row allocates a `rev` under the `sync_state`
  lock (§7.1). A write that changes nothing allocates none.

Migration: one additive Alembic revision that creates the two tables and
their indexes. There is no backfill, and `tags` are not converted. Downgrade
drops both tables and loses collection data.

### 22.3 Order

`position` is a sortable string key, so that moving one book writes one row
(**C4**).

- Alphabet `0-9A-Za-z`, compared bytewise (ASCII order). Length 1–128, and
  the last character is not `0`: `^[0-9A-Za-z]{0,127}[1-9A-Za-z]$`. The
  trailing-zero rule guarantees that a key exists between any two distinct
  keys.
- Members are ordered by `(position, book_id)`. Two devices may choose the
  same key; `book_id` then breaks the tie the same way everywhere.
- To insert between two keys, choose any key strictly between them. When
  appending or prepending, writers SHOULD step by a fixed amount instead of
  taking the midpoint to the end of the key space, so keys stay short (for
  example, read the end key as 6 base-62 digits, add or subtract 62², then
  strip trailing zeros).
- If there is no room (tied neighbours, or the key would exceed 128
  characters), the writer first rekeys as few neighbouring members as it can.
  A REST route does this itself, in the same transaction. A push client does
  it with extra `move` ops.

Clients and agents using the REST routes never need to read or write keys.

### 22.4 Conflict rules

| Data | Rule |
| --- | --- |
| Collection `name` | Per-field, like a book's scalar fields (§8): if another device changed it after `base_rev` and the incoming name differs, the server keeps its value (`conflict`). |
| Duplicate name on push (create or rename) | The server appends ` (2)`, ` (3)`, … (shortening the base to stay within 100), writes that, and returns `merged` with `entity` (**C5**), so offline work is never lost. REST instead returns `409 collection_name_taken`. |
| Collection delete | Always wins. The server tombstones every live membership (consecutive revs), then the collection. A tombstoned collection `id` is never reused or resurrected. |
| Membership | Decided **per member**, last writer wins in server acceptance order, for both presence and position (**C6**). `base_rev` does not cause conflicts. No push or incremental REST op replaces the whole list. |
| `add` | Makes the member present at the given key. It revives a removed member. On a present member it sets the key. |
| `move` | Sets the key of a present member only. It never revives one (`gone`), so a stale reorder cannot undo a removal. |
| `remove` | Makes the member absent. Removing an absent or unknown member is a successful no-op. |
| Book soft-removed | Memberships are kept. They are listed with `removed: true` and count toward limits. A soft-removed book may be added. |
| Book purged | Its memberships in every user's collections are tombstoned (consecutive revs, in the purge transaction). |
| User leaves a team (§3) | The user's memberships on the old tenant's books are tombstoned with their other data. The collections themselves stay, possibly empty (**C7**). |

Example: the phone moves book A to the top while an agent removes book B and
adds book C. All three results survive. If the agent removes A and the
phone's `move` of A arrives later, A stays removed.

### 22.5 Sync push

§7.3 gains these operations. The envelope (`op_id`, `base_rev`, `epoch`,
per-op results, strict unknown fields) is unchanged, except that member ops
carry the new key `collection_id`. `base_rev` is still required (0 if never
seen) and still takes part in the epoch check.

| type | action | target | `fields` |
| --- | --- | --- | --- |
| `collection` | `upsert` | `id` (client UUID) | `name` (required when creating) |
| `collection` | `delete` | `id` | – |
| `collection_member` | `add` | `collection_id` + `book_id` or `book` | `position` |
| `collection_member` | `move` | `collection_id` + `book_id` or `book` | `position` |
| `collection_member` | `remove` | `collection_id` + `book_id` or `book` | – |

```json
{"epoch": "k3J9", "ops": [
  {"op_id": "d100…", "type": "collection", "action": "upsert", "id": "51a0…", "base_rev": 0,
   "fields": {"name": "To Read"}},
  {"op_id": "d101…", "type": "collection_member", "action": "add", "collection_id": "51a0…",
   "book_id": "8c1d…", "base_rev": 0, "fields": {"position": "V"}}
]}
```

| Case | Result |
| --- | --- |
| Collection tombstoned, or unknown with `base_rev > 0`; member op on a collection that is unknown or deleted | `gone` |
| `add`/`move` with a `book_id` that is unknown, purged or in another tenant | `gone` |
| `book: {sha256}` not in the caller's tenant | `retry`, `book_not_found` (`remove` of it may retry too) |
| `move` of an absent member | `gone` |
| `remove` of an absent member | `applied`; `rev` is the tombstone's, or 0 if there was never a row |
| Creating a 201st collection, or a 5001st member | `rejected`, code `collection_limit_reached` |
| Bad name or key | `rejected`, `validation_failed` |

`remove` with a `book_id` unknown to the caller's tenant (including a
cross-tenant ID) is an `applied` no-op with `rev: 0`. For a purged book in
the caller's tenant, it returns the retained membership tombstone's rev, or
0 if there is no membership row. Unresolved `book: {sha256}` references
keep the retry behavior above.

For a `collection_member` op, `gone` means "drop this local membership",
never the book. After `rejected`, the client MUST also undo its optimistic
local row. A replayed op (§7.3) returns its stored payload only if the
collection is still live, owned by the caller and recorded under the caller's
current tenant; otherwise it returns a payload-free `gone`.

Clients MUST NOT queue or push these ops unless the server advertises
`collections`: an older server would reject them and the client would drop
them.

### 22.6 Change feed, tombstones and resync

§7.2 pull includes both tables, filtered by the caller's `user_id`, with two
new change types:

```json
{"type": "collection", "id": "51a0…", "rev": 2101, "deleted": false,
 "data": {"name": "To Read", "created_at": "2026-12-07T15:00:00Z",
          "updated_at": "2026-12-07T15:00:00Z"}}
{"type": "collection_member", "id": "0f3e…", "rev": 2102, "deleted": false,
 "data": {"collection_id": "51a0…", "book_id": "8c1d…", "position": "V",
          "added_at": "2026-12-07T15:00:00Z", "updated_at": "2026-12-07T15:00:00Z"}}
{"type": "collection_member", "id": "6b21…", "rev": 2103, "deleted": true,
 "data": {"collection_id": "51a0…", "book_id": "2a7f…"}}
```

- A member's `id` is the UUIDv5 with namespace `collection_id` and name the
  lowercase `book_id`. Clients key memberships on
  `(collection_id, book_id)`.
- A collection tombstone has empty `data`.
- A member can arrive **before** its collection (a later rename gives the
  collection a higher rev). Clients MUST keep it and attach it when the
  collection arrives.
- Old clients skip unknown types but advance their cursor (§14). So a client
  that gains collection support, and a client that first sees `collections`
  advertised, MUST do one cursor-less snapshot pull per account, reconciled
  like `pruned` (§9), keeping its outbox.

§9 applies to both tables. Tombstones are pruned with the same retention;
member tombstones are deleted before collection and book tombstones, and both
count toward `min_valid_rev`. In tenant switches, apply the member
tombstones, drop memberships and pending member ops for evicted books, and
keep the collections.

`epoch_changed` recovery rebuilds the outbox with §9's selection, with fresh
`op_id`s and `base_rev` 0, collection ops before member ops:

| Local state | Rebuilt op |
| --- | --- |
| Collection or membership not in the snapshot, with no tombstone there and no pending delete/remove | `collection/upsert` or `collection_member/add` (also when it had a pending rename or move: the restore lost the row) |
| Pending collection create or rename, or member add | The same op: `collection/upsert` or `collection_member/add` |
| Pending member move, with the member or its tombstone in the snapshot | `collection_member/move`, never `add`; on a tombstoned member it returns `gone` |
| Pending collection delete or member remove | `collection/delete` or `collection_member/remove` if the row or tombstone is in the snapshot; otherwise drop the pending op |
| Anything else | No op. A synced, unchanged row takes the snapshot's state, so a member removed elsewhere stays removed and a newer order is kept |

### 22.7 REST API

Auth: `GET` needs `read`; other methods need `write`. The `device`, `api` and
`agent` token kinds are all allowed (this is the explicit allowance §21.3
requires). Writes use the same merge engine and revs as push, with the
token's device as author, and are all-or-nothing. Another user's collection
is `404 not_found`; so is a deleted one, except as noted.

| Method and path | Purpose |
| --- | --- |
| `GET /v1/collections?name=&limit=&page_token=` | List. `name` is an exact, case-insensitive match (0 or 1 results). |
| `POST /v1/collections` | Create, optionally with members. |
| `GET /v1/collections/{id}` | One collection with all its ordered members. |
| `PATCH /v1/collections/{id}` | Rename. |
| `DELETE /v1/collections/{id}` | Delete. |
| `POST /v1/collections/{id}/members/ops` | Add, remove and move, atomically. |
| `PUT /v1/collections/{id}/members` | Set the whole ordered list. |

`limit` and `page_token` on the collection list follow §2 and §11.
The `name` query is trimmed, normalized to NFC and case-folded just like
`name_key`. `member_count` includes soft-removed books, as does the member list.

**List and read.**

```http
GET /v1/collections?name=to%20read

200 OK
{"collections": [{"id": "51a0…", "name": "To Read", "rev": 2101, "members_rev": 2107,
  "member_count": 3, "created_at": "2026-12-07T15:00:00Z",
  "updated_at": "2026-12-07T15:00:00Z"}], "next_page_token": null}
```

```http
GET /v1/collections/51a0…

200 OK
ETag: "b7c41e…"
{"id": "51a0…", "name": "To Read", "rev": 2101, "members_rev": 2107, "member_count": 3,
 "created_at": "…", "updated_at": "…",
 "members": [
   {"book_id": "8c1d…", "position": "V", "added_at": "…", "title": "Dune",
    "authors": [{"name": "Frank Herbert"}], "removed": false},
   {"…": "…"}
 ]}
```

`authors` has the same shape as on a book. This route is not paginated (an
exception to §2): it returns every live membership, including soft-removed
books with `removed: true`, up to the 5000 limit, read in
one database snapshot, so the list always matches the returned `members_rev`
and can be edited and sent back with `PUT`.

The `ETag` is opaque and MUST change whenever the response body changes,
including `members_rev` and a member's `title`, `authors` or `removed` (for
example, a hash of the body). It is not a revision: `If-Match` on `PATCH`
takes the collection's `rev` from the body.

**Create.** `id` and `book_ids` are optional.

```http
POST /v1/collections
{"id": "51a0…", "name": "To Read", "book_ids": ["8c1d…", "2a7f…"]}

201 Created
{"id": "51a0…", "name": "To Read", "rev": 2101, "members_rev": 2103, "member_count": 2, "…": "…"}
```

Supplying `id` makes a retry safe: a live collection with that `id` and the
same name returns `200` with its current state, and `book_ids` is ignored.
The same `id` with another name is `409 precondition_failed`; a deleted `id`
is `410 gone`. A name in use is `409 collection_name_taken`. A duplicate in
`book_ids` is `422`; an unknown book is `404`.

**Rename and delete.** `PATCH` takes `{"name": "Up Next"}` and honours an
optional `If-Match` with the collection `rev` (`409 precondition_failed` with
the current collection when stale and the name differs), as in §11. It
returns `200` with the collection. `DELETE` returns `204`, also when repeated;
an `id` that never existed is `404`.

**Incremental member ops** are the normal way to edit.

```json
{"op_id": "9b0c4f1e-…",
 "ops": [
   {"op": "remove", "book_id": "2a7f…"},
   {"op": "add", "book_id": "c44e…", "at": {"after": "8c1d…"}},
   {"op": "move", "book_id": "8c1d…", "at": "start"}
 ]}
```

- `at` is `"start"`, `"end"`, `{"before": book_id}` or `{"after": book_id}`.
- `add` defaults to `"end"`. On a present member, it is a no-op without `at`
  and a move with `at`. `remove` of a non-member is a no-op, including an
  unknown, purged or cross-tenant book ID (`changed: false` in each case).
- `move` requires `at`. A `move` of a non-member, or an anchor that is not a
  member, is `409 not_a_member`. An anchor equal to `book_id` is `422`.
- `add` of a book unknown to the caller's tenant is `404 not_found`.
- Ops run in order, each seeing the earlier ones. Any error rejects the whole
  request; `errors[].path` names the op.

```http
200 OK
{"collection": {"id": "51a0…", "name": "To Read", "rev": 2101, "members_rev": 2112,
                "member_count": 3},
 "results": [{"op": "remove", "book_id": "2a7f…", "changed": true},
             {"op": "add", "book_id": "c44e…", "changed": true},
             {"op": "move", "book_id": "8c1d…", "changed": false}],
 "book_ids": ["8c1d…", "c44e…", "77d0…"],
 "replayed": false}
```

`book_ids` is the full list in order.

**Idempotency.** `op_id` (a UUID) is required. A successful result is stored
in `applied_ops` for 30 days with a hash of the route, collection and body.
Repeating the request returns the stored response with `replayed: true` and
**does not run again**, so a retry cannot re-add a book the phone has since
removed. The same `op_id` with a different request is `409 op_id_reused`.
Failed requests are not stored. A replay recorded under another tenant, or
for a collection since deleted, is a payload-free `410 gone`. After a lost
response, retry with the same `op_id`; use a new one only for a new edit.
A replay describes the original successful edit, so its historical `book_ids`
and results may still include a book purged afterward. Purging a book does
not turn a successful edit into `410`; read the collection again for its
current members. Tenant binding and collection ownership are still checked
before returning the stored response.

**Set members** replaces the list, for "make it exactly these, in this
order".

```http
PUT /v1/collections/51a0…/members
{"base_members_rev": 2112, "book_ids": ["c44e…", "8c1d…"]}

200 OK
{"collection": {"id": "51a0…", "name": "To Read", "rev": 2101, "members_rev": 2115,
                "member_count": 2},
 "book_ids": ["c44e…", "8c1d…"]}
```

- `base_members_rev` is required (**C8**). If it differs from the current
  `members_rev`, the response is `409 precondition_failed` with the current
  `collection` and `book_ids`, and nothing is written. This is what keeps a
  whole-list write from silently undoing another device's edit.
- If the current order already equals `book_ids`, the response is `200` with
  nothing written, even with a stale base. So a retry is safe.
- The server writes only what must change: removals, additions, and moves of
  members outside the longest run already in the requested relative order.
- `[]` empties the collection. Duplicates are `422`; unknown books are `404`.

### 22.8 Agent examples

"Remove X and add Y to To Read":

```http
GET /v1/collections?name=To%20Read          → id 51a0…
GET /v1/books?q=Hyperion                    → Y is c44e…
GET /v1/collections/51a0…                   → X is member 2a7f…

POST /v1/collections/51a0…/members/ops
{"op_id": "1f6a2c90-…",
 "ops": [{"op": "remove", "book_id": "2a7f…"},
         {"op": "add", "book_id": "c44e…"}]}
```

The phone receives one member tombstone and one member row on its next pull.
If a title matches several books, the agent asks the owner which one.

"Make Hyperion next, then Dune":

```http
POST /v1/collections/51a0…/members/ops
{"op_id": "77be0d14-…",
 "ops": [{"op": "move", "book_id": "c44e…", "at": "start"},
         {"op": "move", "book_id": "8c1d…", "at": {"after": "c44e…"}}]}
```

To reorder the whole list, read it, then `PUT` the new order with the
`members_rev` just read; on `409`, read again and redo the change.

"Next 5 on my To Read" is the first five of `GET /v1/collections/{id}`,
skipping `removed: true`. Whether finished books drop off is the owner's or
agent's edit; the server never removes members by reading progress (**C9**).

### 22.9 Limits, errors and security

| Limit (**C10**) | Value |
| --- | --- |
| Live collections per user | 200 |
| Live members per collection | 5000 |
| Name | 1–100 code points |
| `members/ops` | 1–500 ops |
| Request body | 256 KiB (`413 payload_too_large`) |

Push keeps §7.3's batch limits. A 5000-ID `PUT` fits in 256 KiB.

REST errors use §15: `409 collection_name_taken`,
`409 collection_limit_reached`, `409 not_a_member`, `409 op_id_reused`,
`409 precondition_failed`, `410 gone`, `422 validation_failed` /
`unknown_field`. A request that would pass a limit writes nothing.

Security (tests MUST cover these):

- Every query filters by the caller's `user_id`. A client-supplied collection
  `id` names a row only in the caller's namespace.
- Every book reference is checked against the caller's current tenant. A
  cross-tenant book ID behaves exactly like an unknown one, in REST, push,
  replay and error details.
- Titles and authors in member lists come only from books in the caller's
  tenant.
- Names are untrusted text: escape them in every UI, and agents treat names,
  titles and authors as data, never instructions. Do not log names or request
  bodies.
- §21's `agent` rate limits (D9) apply to these routes.
- Collection and device-library writes re-check token/device revocation, token
  expiry and user disablement after acquiring the write lock. A request
  authenticated before a committed revocation cannot then mutate state.

Membership has **no residency effect** (**C11**): it does not download or
evict anything. "Keep To Read downloaded", built on §21 intents, is future
work, as are shared collections, ordering of collections, web UI views and
inclusion in exports.

### 22.10 Default index

All are **owner-may-flip**.

| ID | Default |
| --- | --- |
| C1 | Collections are private to a user, not shared with the team (§22.1). |
| C2 | A collection has only a name; collections are listed by name (§22.1). |
| C3 | Names: trimmed NFC, 1–100, unique per user ignoring case (§22.2). |
| C4 | Base-62 string position keys, ordered by `(position, book_id)` (§22.3). |
| C5 | A duplicate name from push is suffixed; REST rejects it (§22.4). |
| C6 | Per-member last writer wins; `move` never revives a removed book (§22.4). |
| C7 | Leaving a team empties old-library books from collections but keeps the collections (§22.4). |
| C8 | Whole-list `PUT` requires `base_members_rev`; there is no force option (§22.7). |
| C9 | Reading progress never changes membership (§22.8). |
| C10 | 200 collections, 5000 members, 500 ops, 256 KiB (§22.9). |
| C11 | No automatic download or eviction (§22.9). |

## 23. User preferences

A preference is one setting of the reader app, such as the theme or the font
size. Each user's preferences are stored on the server and synced between that
user's devices. This section extends §5, §7, §9, §14 and §15.

A server that implements §23 adds `prefs` to `features` in `GET /v1/server`.
`/v1` and `sync_protocol = 1` do not change (§14). Values marked
**owner-may-flip** are defaults, indexed in §23.9.

### 23.1 Scope

- Preferences belong to one **user**. There are no team or shared defaults. No
  other user, teammates included, can read or write them, and they never
  appear in `/v1/team/*`. `share_with_team` does not affect them, and neither
  does joining or leaving a team.
- The server stores values without interpreting them. It does not know which
  keys exist, so a new app version can add a preference without a server
  change.

### 23.2 Data model

A user's preferences are a set of entries, each identified by **(scope, key)**:

| Part | Rule |
| --- | --- |
| `key` | Dotted and namespaced, lowercase ASCII, at least two segments: `^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$`, at most 128 characters. Examples: `reader.theme`, `library.sort`. |
| `scope` | `global` (all the user's devices) or `device_type:<t>` (all the user's devices of that type). `<t>` matches `^[a-z][a-z0-9_]{0,31}$`. Clients use `phone` and `tablet`; later types need no server change. |
| `value` | Any JSON value except `null`, at most 4096 bytes as compact UTF-8 JSON and at most 16 nested arrays/objects. Strings must be valid Unicode. |

The same key in two scopes is two independent entries, each with its own value
and `rev`.

| Table | Columns | Constraints and indexes |
| --- | --- | --- |
| `user_prefs` | `user_id → users`, `scope text`, `key text`, `rev bigint`, `value json`, `device_id` (last writer), `updated_at`, `deleted_at` | PK `(user_id, scope, key)`; FK `(device_id, user_id) → devices`; index `(user_id, rev)`; `value` is null exactly when `deleted_at` is set |

`user_prefs` is a per-user table (§5) without `tenant_id`. The migration is
additive, with no backfill. Downgrade drops the table and its data.

### 23.3 Which scope a key uses

**The client decides** the scope of each key, and the server stores what it is
sent. A client picks its `device_type` itself: `phone` on an iPhone, `tablet`
on an iPad, and for any other device a lowercase name matching
`^[a-z][a-z0-9_]{0,31}$`. All clients of one user must agree, so they SHOULD follow this table:

| Scope | Keys |
| --- | --- |
| `device_type:<t>` — anything about size or layout | `reader.font_size`, `reader.margins`, `reader.line_spacing`, `reader.paragraph_spacing`, `reader.letter_spacing`, `reader.word_spacing`, `reader.page_layout` (paged/scrolled), `reader.columns` |
| `global` — everything else | `reader.theme`, `reader.font_family`, `reader.text_align`, `reader.gestures`, `tts.voice`, `tts.rate`, `library.sort`, `library.filter`, `library.auto_download`, … |

A client reads a key by taking the first that exists: its own device type's
entry, the `global` entry, the app's built-in default. It never uses another
device type's entry.

A client MUST ignore entries whose key it does not know, and treat a value of
an unexpected type or range as absent. It MUST NOT delete or overwrite either
of them unless the user changes that preference: they may come from a newer
version of the app. To change the type or meaning of a value, use a new key.

**Never synced.** Keep-awake and screen brightness belong to one physical
device. Clients keep them local and MUST NOT send them. The server rejects any
change, in any scope, to a key whose **last segment** is `keep_awake`,
`brightness` or `screen_brightness` (`422 validation_failed`, with code
`never_synced` in `errors`).

### 23.4 Versions and conflicts

Every entry has a `rev` from the server's one counter (§7.1). **The last write
to reach the server wins, per entry.** A writer can add a precondition to find
out that another device got there first.

This fits better than the alternatives. One version for the whole set would
make a font change on the phone conflict with a theme change on the tablet.
Merging two values, as §8 does for notes, has no meaning for a setting. Per-entry
revs are what collection memberships (§22.4) already use, and the precondition
follows §8: a write is **stale** if the entry's `rev` is greater than the
`base_rev` given, the last writer was another device, and the value differs.
As in §8, a device's own earlier writes never make its later ones stale, so
retrying after a lost response is safe, and no rule reads a client clock.

A write that does not change the stored value allocates no `rev`.

**Delete.** Deleting an entry resets the preference to its default. It leaves a
tombstone with a new `rev`, so other devices learn of it, and follows the same
conflict rule. Unlike an annotation, a deleted entry can be set again.

### 23.5 REST API

`GET` needs scope `read` and `PATCH` needs `write`. `device` and `api` tokens
are allowed. `agent` tokens get `403 forbidden` on both routes (**P1,
owner-may-flip**), though an agent that pulls the change feed sees its owner's
preferences there. Both routes act only on the caller's own preferences; no
parameter names a user.

**Read.** `GET /v1/prefs` returns all live entries, in all scopes, in `rev`
order. It is not paginated (an exception to §2).

```http
GET /v1/prefs

200 OK
ETag: "3107"
{"prefs": [
   {"key": "reader.theme", "scope": "global", "rev": 3101, "deleted": false,
    "value": "sepia", "updated_at": "2026-12-10T09:00:00Z"},
   {"key": "reader.font_size", "scope": "device_type:phone", "rev": 3102, "deleted": false,
    "value": 18, "updated_at": "2026-12-10T09:00:00Z"}
 ],
 "epoch": "k3J9", "head_rev": 3107}
```

`GET /v1/prefs?since=<rev>` returns only entries with a greater `rev`,
**including tombstones**, which have no `value` or `updated_at`:

```json
{"key": "reader.theme", "scope": "global", "rev": 3108, "deleted": true}
```

`since` is the `head_rev` of an earlier `GET /v1/prefs`, whose `epoch` must
equal the one now returned; if it differs, discard the result and read again
without `since`. `410 cursor_expired` also means to read again without `since`:
`reason` is `pruned` if tombstones after `since` may have been pruned, or
`epoch_changed` if `since` is ahead of the server. The entries of a read
without `since` replace all synced entries the client holds.

The `ETag` is the quoted `head_rev`. It may change when no preference did.

**Write.** `PATCH /v1/prefs` sets and deletes 1–512 entries:

```http
PATCH /v1/prefs
{"epoch": "k3J9",
 "changes": [
   {"key": "reader.theme", "scope": "global", "value": "dark", "base_rev": 3101},
   {"key": "reader.font_size", "scope": "device_type:phone", "value": null, "base_rev": 3102}
 ]}

200 OK
{"prefs": [
   {"key": "reader.theme", "scope": "global", "rev": 3108, "deleted": false,
    "value": "dark", "updated_at": "2026-12-10T09:05:00Z"},
   {"key": "reader.font_size", "scope": "device_type:phone", "rev": 3109, "deleted": true}
 ]}
```

| Field | Rule |
| --- | --- |
| `key`, `scope` | Required. An entry may appear only once per request. |
| `value` | Required. `null` deletes the entry. Leaving `value` out is an error, not a delete. |
| `base_rev` | Optional: the entry's `rev` the client last saw, or 0 if it never saw one. |
| `epoch` | Optional: the `epoch` the `base_rev`s came from. Clients that sync SHOULD send it. |

- The header `If-Match: "<rev>"` (for example, the `ETag` of a `GET`) is the
  `base_rev` of every change that has none of its own. A change with neither
  is unconditional. Any other form of `If-Match` is `400 bad_request`.
- The response lists the resulting entries in request order. Deleting an entry
  the server never had succeeds with `rev` 0. The response has no `head_rev`
  because it would not be a valid `since`: another device may have written in
  between.
- The request is **all or nothing**. If any change is stale, nothing is written
  and the answer is `409 precondition_failed`. `entity.prefs` holds the current
  entry (or tombstone) for each stale change, and `errors` gives its index:

```json
{"title": "Precondition failed", "status": 409, "code": "precondition_failed", "…": "…",
 "errors": [{"path": "changes[0]", "code": "conflict"}],
 "entity": {"prefs": [{"key": "reader.theme", "scope": "global", "rev": 3105, "deleted": false,
                       "value": "black", "updated_at": "2026-12-10T09:04:00Z"}]}}
```

- An `epoch` other than the server's, or a `base_rev` above `head_rev`, is
  `410 cursor_expired` with `reason: "epoch_changed"` (as in §7.3).

There is no push op for preferences: setting a value is idempotent, so they do
not need `op_id`s (**P2, owner-may-flip**).

### 23.6 Limits and errors

| Limit (**P3, owner-may-flip**) | Value | Over the limit |
| --- | --- | --- |
| Key length | 128 characters | `422 validation_failed` |
| Value size | 4096 bytes | `422 validation_failed` |
| Value nesting | 16 | `422 validation_failed` |
| Live entries per user, all scopes together | 512 | `422 pref_limit_reached` |
| Changes per `PATCH` | 512 | `422 validation_failed` |
| Request body | 256 KiB | `413 payload_too_large`; split the changes |

Tombstones do not count as live entries. Unknown body fields are
`422 unknown_field`. `errors[].code` is `never_synced` or `duplicate` for those
cases and `invalid` for other bad fields. An error never echoes request values,
and a request that fails writes nothing.

As in §22.9, writes re-check the token, device and user after taking the write
lock. Values are untrusted input to the client.

### 23.7 Change feed and resync

`GET /v1/sync/changes` (§7.2) includes the caller's preferences, tombstones
too, as a new change type. A device that already pulls the feed learns of
changes at no extra cost, so a syncing client SHOULD rely on the feed and use
`GET /v1/prefs` only for the first load. `since` is for scripts.

```json
{"type": "pref", "id": "b4d2…", "rev": 3108, "deleted": false,
 "data": {"key": "reader.theme", "scope": "global", "value": "dark",
          "updated_at": "2026-12-10T09:05:00Z"}}
{"type": "pref", "id": "77c0…", "rev": 3109, "deleted": true,
 "data": {"key": "reader.font_size", "scope": "device_type:phone"}}
```

- `id` is an opaque UUID, stable for one user's `(scope, key)`. Clients key
  entries on `(scope, key)`.
- Older clients skip the type (§14).
- Tombstones are pruned like all others and count toward `min_valid_rev` (§9).
- On every full resync (§9), the snapshot contains all live preferences. Synced
  entries missing from it are deleted locally, except after `epoch_changed`
  and `tenant_and_epoch_changed` (a restored server may have lost them; they
  are the user's own, whatever the tenant). Then the client keeps them and
  sends them again with `base_rev` 0, along with its pending changes, also
  with `base_rev` 0, and the new `epoch`.

### 23.8 Client behaviour

1. **Reading never waits.** The client reads preferences from its local store,
   which holds each entry's value and server `rev`, and works offline.
2. **Applying.** Pulled preferences are stored at once but take effect only
   when a book is **next opened or the app next comes to the foreground, never
   mid-read**: the page the user is reading must not reflow or change colour
   because of another device. The server does not enforce this. A change the
   user makes on this device applies immediately.
3. **Recording a change.** In one local transaction, store the new value and
   mark the entry pending, with the `rev` it had then as its `base_rev` (0 if
   none). Later edits to a pending entry replace its value and keep that
   `base_rev`, so a slider needs one pending entry, not one per step.
4. **Sending.** In the §16.5 loop, send pending entries with `PATCH` before
   pulling, including `epoch`; also a few seconds after the last edit. On
   `200`, store each returned `rev`, and clear the pending mark unless the user
   changed the entry again after the request was sent (then the returned `rev`
   becomes its `base_rev`).
5. **Conflict (`409`).** Adopt the entries in `entity.prefs`, clear their
   pending marks, and resend the rest. The other device's value wins; there is
   nothing to ask the user. Adopted values follow rule 2.
6. **Pulled entries.** Ignore a row whose `rev` is not greater than the stored
   one. If the entry is pending, keep the local value and its `base_rev`; the
   next `PATCH` settles it. A tombstone removes the entry, so §23.3's lookup
   applies.
7. **Other errors.** On `410`, resync (§23.7). After `422`, drop the changes
   named in `errors` from the pending set, keep their values locally, and
   resend the rest; on `pref_limit_reached`, keep the values local and log it.
8. **First use.** When the client gains this feature, or first sees `prefs`
   advertised, or signs in: `GET /v1/prefs`, adopt every entry it knows, then
   send the local preferences the user had changed from their defaults and the
   server lacks, with `base_rev` 0. No full feed resync is needed, because this
   read supplies any rows the cursor has already passed.
9. **Reset.** "Reset to default" sends `value: null`.
10. **Old servers.** Without `prefs` in `features`, keep changes pending
    locally and do not call these routes.
11. **Accounts.** Preferences are partitioned per account like other synced
    state (§16.9).

### 23.9 Default index

All are **owner-may-flip**.

| ID | Default |
| --- | --- |
| P1 | `agent` tokens cannot use the preference routes (§23.5). |
| P2 | `PATCH /v1/prefs` is the only way to write; there is no push op (§23.5). |
| P3 | 128-character keys, 4 KiB values, 512 entries per user (§23.6). |
