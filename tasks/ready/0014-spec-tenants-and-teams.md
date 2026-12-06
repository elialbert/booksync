---
id: 0014
title: Spec - tenants, teams and teammate visibility
owner: unassigned (agy Neon per matrix)
depends-on: none
spec: docs/specs/sync-protocol.md §3 (users), §4 (library), §5 (schema), §7 (feed), §11 (REST)
branch:
---

# 0014 — Spec: tenants, teams and teammate visibility

Spec-only task: amend `docs/specs/sync-protocol.md`. No code.

## Product decisions (owner, 2026-12-06)

- Libraries are fully separate per tenant by default (books, files, blobs, covers,
  metadata, search, positions, annotations, everything).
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
   is a tenant of one. Every library table gains `tenant_id`; per-user tables
   keep `user_id`. Spell out the dedup rule: by `(tenant_id, sha256)`; blobs
   may be shared on disk across tenants but a tenant can never learn another
   tenant's books exist.
2. **Isolation rules.** Every query is scoped by the caller's tenant. The
   feed, search, covers, blob download and upload-by-hash resolve only inside
   the tenant (a cross-tenant hash probe returns `not_found`, not a hint). Revs
   stay one server-wide counter (§7); say what that leaks across tenants
   (gaps only) and whether that is acceptable.
3. **Teammate visibility.** Per-user flag `share_with_team` (default `true`,
   covers annotations and positions together), owner-may-flip. Teammate rows
   are never in the caller's own sync feed as writable rows; define a
   separate read-only surface (below). Say what happens to visibility on
   leave/removal and for a `disabled_at` user.
4. **API surface** (REST, with shapes):
   - `GET /v1/team` (members: id, username, display initial, color slot)
   - `GET /v1/books/{id}/team/positions` (each teammate's current position:
     locator, `total_progression`, `updated_at`)
   - `GET /v1/books/{id}/team/annotations?since=` (teammates' annotations,
     tagged with `user_id`; omit those of a user with the flag off)
   - `PATCH /v1/me` for the `share_with_team` flag.
   Decide pull vs. feed: recommendation is a **separate teammate feed**
   (`GET /v1/team/changes?cursor=`) so own-feed semantics, tombstones and
   cursors stay unchanged. Specify cursor, tombstone and flag-off behaviour.
5. **Management.** No self-registration stays. CLI: `booksync tenant add`,
   `booksync team add <tenant> <user>`, `booksync team remove`,
   `booksync user add --tenant`. No invite API in v1.
6. **Migration from the household model.** All existing users go into one
   default tenant ("the household"), so a current install behaves exactly as
   today after upgrade. Define the migration, backfill and rollback.
7. Update the §3 token-scope text (`write` covers the whole *tenant* library),
   the glossary and the error table.

## Open questions for Eli (proposed conservative defaults, owner-may-flip)

1. Can a user be on several teams? **Default: no, one tenant per user in v1.**
2. Who can add/remove members? **Default: server admin via CLI only; no invite flow.**
3. Visibility opt-out? **Default: one per-user `share_with_team`, on by default; not per-book or per-teammate.**
4. Can note text be hidden while highlight position stays visible? **Default: no, all or nothing.**
5. Leaving a team: does a leaver keep a copy of the books? **Default: no; their annotations stay in the team library, hidden from others if the flag is off.**
6. Do teammates see each other's `favorite`/book states? **Default: no.**

## Done when

The amended spec is internally consistent (§3, §4, §5, §7, §8, §11, glossary,
error table), has no TODOs, and records each open question with its default
marked owner-may-flip. Reviewed by a different vendor.
