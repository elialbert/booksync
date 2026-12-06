---
id: 0015
title: Tenants, teams and teammate read endpoints
owner: claude (coordinator t1b)
depends-on: 0014 (merged spec)
spec: docs/specs/sync-protocol.md (sections as amended by 0014)
branch: task/0015-tenants-and-teams-impl
---

# 0015 — Tenants, teams and teammate read endpoints

Implement the spec as amended by 0014. Read only the amended sections.

## Deliverables

1. **Migration** adding `tenants`, team membership and `tenant_id` on
   tenant-owned `books` and `book_files`, with consistent tenant ownership
   and `UNIQUE (tenant_id, blob_sha256)` on `book_files` replacing the global
   hash uniqueness constraint. Keep `blobs` and `book_text` global and
   content-addressed, without `tenant_id` or duplicate FTS chunks. Backfill
   all current users and tenant-owned library rows into one default tenant
   so an existing install is unchanged. Downgrade works, or the migration
   says why not.
2. **Tenant scoping** in every library query (books, files, covers, blobs,
   uploads, search, dedup, feed, upload-by-hash). Access global blobs/text
   only through tenant-scoped joins; GC checks references across all tenants.
   Cross-tenant resource-ID reads return `404 not_found`. `POST /v1/uploads`
   returns `exists` only within the caller's tenant; otherwise it starts a
   normal upload session, including for hashes held by another tenant.
   Push-by-hash outside the caller's library returns `retry`/`book_not_found`.
   Book remove/purge affects only the caller's tenant. Use one shared
   helper/dependency, not ad hoc filters; retain one server-wide rev counter.
3. **`share_with_team` flag** on users (`PATCH /v1/me`) and `GET /v1/me`
   tenant/flag fields, with scopes and token-kind rules per the amended spec.
4. **Teammate read endpoints** as specced: `GET /v1/team`,
   `GET /v1/books/{id}/team/positions`, `GET /v1/books/{id}/team/annotations`
   and, if specced, the teammate feed. Include `user_id` on positions and
   annotations, display-field derivation and annotation pagination per spec.
   Read-only; a flag-off user's rows are absent. Handle flag-on/off and
   member join/leave, including visibility of rows with older revs and
   eviction of cached rows, without putting teammate rows in the own feed.
5. **CLI**: tenant and team management commands per the spec, including new
   solo tenants for users created without `--tenant` and the prior-library
   edge case on team add. On removal, move the user to a new solo tenant,
   drop former teammates' visibility of their rows and deliver tombstones
   for their own positions, book states and annotations on old-team books
   after the tenant switch; no book copy (Q5 default, owner-may-flip).

## Tests

Two tenants never see each other's books, search hits, covers or blobs
(including by guessed id and by hash). Cross-tenant resource-ID reads return
`404 not_found`; upload initiation for another tenant's hash behaves like an
unseen hash, while push-by-hash returns `retry`/`book_not_found`. Identical
bytes produce separate tenant books with shared blob/text storage; removing
or purging one tenant's book leaves the other's data and referenced blobs
intact.

Two teammates see each other's positions and annotations, with owner IDs and
pagination as specced. Flag-off hides rows and evicts cached visibility;
flag-on and member join expose eligible rows even with revs older than the
teammate cursor. Teammate rows never enter the own feed; book states remain
private. Verify `GET/PATCH /v1/me` fields and permissions per spec.

Writes never mutate a teammate's rows. REST annotation GET/PATCH/DELETE use
`(caller.user_id, id)` and return `404 not_found` for a teammate-only ID.
Push retains caller-local unknown-ID create/delete semantics, including
distinct annotations with the same UUID for different users; it never
targets another user's annotation by UUID alone.

Removal moves the user to a new solo tenant, ends former teammates'
visibility of their rows, revokes the leaver's access to old-team books,
and delivers payload-free tombstones to the leaver for their own old-team
positions, book states and annotations despite the tenant switch. Check
membership cursor/cache reconciliation and CLI defaults, including joining
from a solo tenant with books, against the amended spec. Migration test on
a household-model database.
Update shared-user fixtures (including `tests/conftest.py:151-172`
`library_users`) to put teammates in one tenant; existing suites must pass
with those fixture updates while preserving their shared-library coverage.

## Out of scope

Invite flows, multiple teams per user (unless 0014 decided otherwise), any
client work.
