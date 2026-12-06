---
id: 0014
title: Spec - tenants, teams and teammate visibility
owner: agy (coordinator t1b)
depends-on: none
spec: docs/specs/sync-protocol.md §3, §4, §5, §7, §8, §10, §11, §12, §15, §18
branch: task/0014-spec-tenants-and-teams
---

# 0014 — Spec: tenants, teams and teammate visibility

Spec-only task: amend `docs/specs/sync-protocol.md`. No code.

## Product decisions (owner, 2026-12-06)

- Libraries are fully separate per tenant by default (books, files, blobs, covers,
  metadata, search, positions, annotations, everything visible to a client).
  Global content-addressed blob and text storage may be shared internally;
  access always goes through the caller's tenant library.
- Users can be added to a **team**. A team shares one library (e.g. Eli and
  Sarah see the same books). Each member keeps their own notes, highlights,
  bookmarks, book states and reading positions.
- On a team, **by default each member can see the other members' annotations
  and reading positions, read-only.**

## Today

§3/§4 define one shared "household" library for all users on a server, with
per-user positions, book states and annotations. This task replaces "one
household per server" with "one library per tenant".

## Deliverables

1. **Model.** Define `tenants` (the library owner: one library each) and
   team membership. Recommendation: a team *is* a tenant, so a solo user
   is a tenant of one. Tenant-owned library tables `books` and `book_files`
   gain `tenant_id`; per-user tables keep `user_id`. Change `book_files`
   dedup from `UNIQUE (blob_sha256)` to `UNIQUE (tenant_id, blob_sha256)`
   and enforce that a file and its book belong to the same tenant.
   `blobs` (PK `sha256`) and `book_text` (PK `(blob_sha256, seq)`) stay
   global content-addressed storage, without `tenant_id` or duplicate FTS
   chunks. Access them only through tenant-scoped joins; blob GC checks
   references across all tenants, including covers. A tenant can never
   learn another tenant's books exist.
2. **Isolation rules.** Every query is scoped by the caller's tenant. The
   feed, search (including pending-index results), covers and blob download
   resolve only inside the tenant. Cross-tenant resource-ID reads return
   `404 not_found`. `POST /v1/uploads` returns `exists` only for a book in
   the caller's tenant; otherwise it starts a normal upload session, just
   as for an unseen hash. Push-by-hash resolves only in that tenant and
   returns `retry` with `book_not_found` if absent. §8 book remove/purge
   affects only the caller's tenant, with global blob GC as above. Revs
   stay one server-wide counter (§7); say what that leaks across tenants
   (gaps only) and whether that is acceptable.
3. **Teammate visibility.** Per-user flag `share_with_team` (default `true`,
   covers annotations and positions together), owner-may-flip. Teammate rows
   are never in the caller's own sync feed as writable rows; define a
   separate read-only surface (below). On leave/removal, default
   owner-may-flip: move the user to a new solo tenant without copying books;
   former teammates lose visibility of their rows. Their own positions,
   book states and annotations on the old team's books are removed from
   their own feed via tombstones. Specify how these payload-free tombstones
   remain deliverable to the former owner after the tenant switch despite
   normal tenant scoping, and how cursors/cached old books are reconciled.
   Say what happens to teammate visibility for a `disabled_at` user.
   Preserve caller ownership on writes: REST annotation GET/PATCH/DELETE
   look up `(caller.user_id, id)` and return `404 not_found` for a
   teammate-only ID (§5, §15). Push also resolves annotations in the
   caller's namespace, preserving unknown-ID create/delete semantics;
   a caller-owned annotation may have the same UUID as a teammate's and
   never modifies that teammate's row. There is no teammate write route.
4. **API surface** (REST, with shapes):
   - `GET /v1/me` includes `tenant_id` and `share_with_team` alongside
     the existing user, device and scopes.
   - `GET /v1/team` (members: id, username, display initial, color slot).
     Default: derive the initial from username and a stable color slot
     from user ID; specify the derivation and palette, without new stored
     display fields.
   - `GET /v1/books/{id}/team/positions` (each teammate's current position:
     `user_id`, locator, `total_progression`, `updated_at`)
   - `GET /v1/books/{id}/team/annotations?limit=&page_token=` (teammates'
     annotations, tagged with `user_id`; omit those of a user with the flag
     off). Use §11 pagination; incremental changes use the teammate feed.
   - `PATCH /v1/me` for the caller's `share_with_team` flag: requires
     `write` scope; default allows both device- and API-kind tokens, with
     no additional device-kind restriction. State GETs require `read`.
   Decide pull vs. feed: recommendation is a **separate teammate feed**
   (`GET /v1/team/changes?cursor=`) with its own cursors and visibility
   tombstones. Specify cursor and tombstone behaviour for
   flag-off, flag-on and member join/leave. Re-enabling sharing or joining
   must expose eligible rows even when their existing revs precede the
   cursor; hiding or leaving must evict cached teammate rows. Define the
   visibility refresh/reseed mechanism, not just a `rev > cursor` filter.
5. **Management.** No self-registration stays. CLI:
   `booksync tenant add <name>`, `booksync team add <tenant> <user>`,
   `booksync team remove <tenant> <user>`,
   `booksync user add <name> [--tenant <tenant>]`. Without `--tenant`, user
   creation makes a new solo tenant; with it, the user joins that tenant.
   Define membership-change handling, including attempts to add a user
   whose prior solo tenant has books. Default: reject that move with a
   clear CLI error; no implicit book transfer or library merge. Removal
   follows deliverable 3. No invite API in v1.
6. **Migration from the household model.** All existing users go into one
   default tenant ("the household"), so a current install behaves exactly as
   today after upgrade. Define the migration, backfill and rollback.
7. Update the §3 token-scope text (`write` covers the whole *tenant* library),
   the §3.1 Entities and §4 Concept tables, §15 error table and §18
   decisions (including the replacement of the single-household Q4).

## Open questions for Eli (proposed conservative defaults, owner-may-flip)

1. Can a user be on several teams? **Default: no, one tenant per user in v1.**
2. Who can add/remove members? **Default: server admin via CLI only; no invite flow.**
3. Visibility opt-out? **Default: one per-user `share_with_team`, on by default; not per-book or per-teammate.**
4. Can note text be hidden while highlight position stays visible? **Default: no, all or nothing.**
5. Leaving a team: does a leaver keep a copy of the books? **Default (owner-may-flip): no; the user moves to a new solo tenant, former teammates lose visibility of their rows, and their own positions, book states and annotations on the old team's books are removed from their own feed via tombstones.**
6. Do teammates see each other's `favorite`/book states? **Default: no.**

## Done when

The amended spec is internally consistent (§3, §4, §5, §7, §8, §10, §11,
§12, §15, §18), including the §3.1 Entities and §4 Concept tables and §15
error table, has no TODOs, and records each open question with its default
marked owner-may-flip in §18. Reviewed by a different vendor.
