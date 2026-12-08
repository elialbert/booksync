---
id: 0026
title: Agent-managed device library — server API + agent token (spec §21)
owner: codex (coordinator t1b)
depends-on: —
spec: docs/specs/sync-protocol.md §21 (merged in #30)
branch: task/0026-agent-library-api
---

# 0026 — implement §21 server side

Implement the server half of spec §21 "Agent-managed device library":
- §21.1 state and storage: migrations, models.
- §21.2 intent ordering.
- §21.3 the owner-created `agent` token kind: create, list and revoke. The CLI and the web UI both need to be able to mint one.
- §21.4 device discovery, library reads and bulk intents.
- §21.5 device reports.
- §21.7 activity log with retention.
- §21.8 errors, limits and rate limits.

§21.6 (reconcile on the phone) is shpindle's job. §21.9 (the agent wrapper) is a later task.

## First, amend the spec in the same PR

Review P2s from logs/booksync-pr30-review.md. The coordinator has made these owner-may-flip calls:
1. **P2-1 snapshot refresh vs. rate limit.** Add a cheap delta read, `GET …/library/desired?since_rev=N`, that returns only the changed rows. Change §21.6 step 4 to "refresh once per batch of file operations using since_rev", not once per item.
2. **P2-2 report flood.** A report counts as changed only when `(present, file_sha256, outcome, reason, desired_rev)` differs from the stored row. An unchanged re-observation updates `observation_seq` and `reported_at` only. It writes no activity event and does not bump the generation.
3. **P2-5 existing `api` tokens.** Only `device` and `agent` tokens may write intents. `api` tokens get read-only access to §21 routes. Owners can flip this later.
4. **P3-1.** An `agent` token may log out its own token only.
5. **P3-3.** Add the new codes to the §15 table.
6. **P3-2.** Call out `share_with_team` in §21.8 as owner-may-flip.

Leave P2-3 (simplification) and P2-4 (base_rev) as written. Mention them in the report.

## Acceptance

- Tests for every route: happy path, authorization (each token kind, cross-tenant isolation, revoked tokens), pagination tokens and 409 restarts, idempotent batch replays, limits and 429s, retention pruning, and the report-unchanged no-op.
- `./factory.sh verify-booksync` passes (lint, types, tests, migrations up and down).
- This is security-sensitive (auth and tenant isolation): it needs a reviewer approve.
