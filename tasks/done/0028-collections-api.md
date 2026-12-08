---
id: 0028
title: Collections server side (spec §22)
owner: codex (coordinator t1b)
depends-on: —
spec: docs/specs/sync-protocol.md §22 (merged in #31)
branch: task/0028-collections-api
---

# 0028: implement the server side of §22 collections

Build the server half of spec §22 "Collections":
- §22.2: data model and migration. Use the next free revision after 0012.
- §22.3: fractional position keys.
- §22.4: conflict rules (per-member last-writer-wins).
- §22.5: sync push ops.
- §22.6: change feed entries, tombstones and resync. This includes epoch-rebuild behaviour, as fixed in the #31 review.
- §22.7: the REST API, including the unpaginated member list and an ETag that covers members.
- §22.8: the agent token gets read+write on collection routes. Add them to the explicit agent allowlist from 0026, which denies by default.
- §22.9: limits (200 collections, 5000 members, names of 1–100 characters), errors added to the §15 table, and security. Other users' or deleted collections return 404 and never 403.
- §22.10: default index.

The shpindle UI and sync is a separate task (shpindle 0052).

## Also fold in (from the PR #32 review, logs/booksync-pr32-review.md)
- P2-2: library *and* collection writes re-check token revocation under the write lock.

## Done when
- Spec-conformant routes and sync ops, with tests covering:
  - tenant and user isolation (404s),
  - agent allowlist access,
  - limits,
  - LWW conflicts,
  - change-feed and resync,
  - op_id replay,
  - the migration's upgrade, downgrade and upgrade cycle.
- `factory.sh verify-booksync` is green.
- Any spec amendments go in the same PR, listed in the report.
