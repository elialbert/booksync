---
id: 0010
title: Purge, tombstone pruning, cursor expiry and a convergence test harness
owner: unassigned
depends-on: 0009
spec: docs/specs/sync-protocol.md §8 (purge), §9, §16
branch:
---

# 0010 — Tombstones, full resync and convergence

## Deliverables

1. **Purge:** `DELETE /v1/books/{id}?purge=true` tombstones the book
   (`purged_at`), its position and its annotations, each with a new rev;
   removes `book_files` rows. Later ops on the book → `gone`.
2. **Pruning** (`sync/prune.py`): hard-delete tombstones older than
   `tombstone_retention_days`, raise `sync_state.min_valid_rev` to the
   highest pruned rev, delete `applied_ops` older than 30 days, and delete
   unreferenced blobs (no `book_files` or `books.cover_sha256` reference,
   older than 1 hour, to avoid racing an upload). Runs daily from an
   in-process job started in the lifespan, and via `booksync sync prune`.
3. **Cursor expiry:** pulls with a cursor below `min_valid_rev` → `410`.
   `booksync sync reset-epoch [--user U]` regenerates epochs.
4. **Convergence harness** in `tests/sync_sim.py`: a minimal in-memory
   client implementing §16 (outbox with op ids, atomic page+cursor apply,
   full-resync reconciliation) driving the real app via the test client.
   Scenario tests: two and three devices with random interleavings of
   offline edits, deletes, positions and pulls (seeded, ~200 steps) end
   with identical client state equal to the server's; crash after push
   before recording results (replay); crash before cursor commit;
   stale cursor after pruning → full resync removes deleted rows and keeps
   unpushed local creations.

## Out of scope

Client code (the harness is a test double), reading sessions.

## Done when

The harness scenarios pass deterministically across 20 seeds in CI time
(< 60 s total). Lint, format and tests pass against Postgres.
