---
id: 0015
title: Tenants, teams and teammate read endpoints
owner: unassigned
depends-on: 0014 (merged spec)
spec: docs/specs/sync-protocol.md (sections as amended by 0014)
branch:
---

# 0015 — Tenants, teams and teammate read endpoints

Implement the spec as amended by 0014. Read only the amended sections.

## Deliverables

1. **Migration** adding `tenants`, team membership and `tenant_id` on every
   library table, backfilling all current users into one default tenant so an
   existing install is unchanged. Downgrade works, or the migration says why not.
2. **Tenant scoping** in every library query (books, files, covers, blobs,
   uploads, search, dedup, feed, upload-by-hash). Cross-tenant access is
   `not_found`. Use one shared helper/dependency, not ad hoc filters.
3. **`share_with_team` flag** on users (`PATCH /v1/me`).
4. **Teammate read endpoints** as specced: `GET /v1/team`,
   `GET /v1/books/{id}/team/positions`, `GET /v1/books/{id}/team/annotations`
   and, if specced, the teammate feed. Read-only; a flag-off user's rows are absent.
5. **CLI**: tenant and team management commands per the spec.

## Tests

Two tenants never see each other's books, search hits, covers or blobs
(including by guessed id and by hash). Two teammates see each other's
positions and annotations, the flag hides them, writes to a teammate's rows are
rejected, removal from a team drops visibility. Migration test on a
household-model database. Existing suites pass unchanged.

## Out of scope

Invite flows, multiple teams per user (unless 0014 decided otherwise), any
client work.
