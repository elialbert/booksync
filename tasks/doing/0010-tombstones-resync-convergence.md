---
id: 0010
title: Purge, tombstone pruning, cursor expiry and a convergence test harness
owner: claude (coordinator t1b)
depends-on: 0009
spec: docs/specs/sync-protocol.md §7.1, §7.2, §8 (purge), §9, §16
branch: task/0010-tombstones-resync-convergence
---

# 0010 — Tombstones, full resync and convergence

## Deliverables

1. **Purge:** `DELETE /v1/books/{id}?purge=true` (any user, but only with a
   `device`-kind token: `api` tokens get `403 forbidden`, §3.1) tombstones the
   book (`purged_at`) and **every user's** position, book state and
   annotations on it,
   each with its own consecutive rev; deletes their `device_positions` and
   the `book_files` rows. Later ops on the book → `gone`.
2. **Pruning** (`sync/prune.py`): hard-delete tombstones (of all users)
   older than `tombstone_retention_days`, in one transaction, children
   (annotations, book states, positions) before books; set
   `sync_state.min_valid_rev = GREATEST(min_valid_rev, highest pruned rev)`
   with the highest rev taken across all four tables; delete `applied_ops` older
   than 30 days, and delete unreferenced blobs (no `book_files` or
   `books.cover_sha256` reference, older than 1 hour, to avoid racing an
   upload; `book_text` rows go with them via the cascade once 0011 lands).
   Registered as a daily job in the `jobs.py` registry, and available as
   `booksync sync prune`.
3. **Cursor expiry:** incremental pulls below `min_valid_rev` →
   `410` with `reason: "pruned"`. `booksync sync reset-epoch` regenerates
   the one server-wide epoch (`reason: "epoch_changed"` on pull and push).
4. **Convergence harness** in `tests/sync_sim.py`: a minimal in-memory
   client implementing §16 (outbox with op ids and never-modify-after-send,
   atomic page+cursor apply, server baselines with dirty-field
   preservation, position offers, full-resync reconciliation for both 410
   reasons: `pruned` deletes unseen synced rows and keeps the outbox;
   `epoch_changed` deletes nothing and rebuilds the outbox from local state
   with fresh op ids, uploads first, `base_rev` 0) driving the
   real app via the test client. Scenario tests:
   - two and three devices with random interleavings of offline edits,
     deletes, positions and pulls (seeded, ~200 steps) end with identical
     client state equal to the server's;
   - crash after push before recording results (replay); crash before
     cursor commit;
   - **multi-page full resync with `min_valid_rev` above the first page's
     last rev** completes, and the next incremental pull succeeds;
   - stale cursor after pruning → full resync removes deleted rows and keeps
     unpushed local creations;
   - simulated restore (`reset-epoch` plus deleting post-"backup" rows):
     a client on the old epoch gets `410` on push before anything is
     applied, then re-creates its unseen rows and books instead of deleting
     them, with no `op_id_reused` rejections, including when its last push
     before the restore was in flight;
   - restore *without* `reset-epoch`: a client whose cursor is above
     `head_rev` gets `epoch_changed`, never `pruned`;
   - a background sync with a concurrent position from another device never
     moves the local position (an offer is recorded instead);
   - two users: one removes a book and un-removes it, and the other's
     annotations, position and `favorite` survive unchanged; one purges it,
     and the other's client drops the book, its annotations and its book
     state via tombstones;
   - pruning a purged book whose child tombstones have higher revs than the
     book's sets `min_valid_rev` to the highest of them;
   - an `api` token with `write` can remove a book but gets `403 forbidden`
     on purge.

## Out of scope

Client code (the harness is a test double), reading sessions.

## Done when

The harness scenarios pass deterministically across 20 seeds in CI time
(< 60 s total). Lint, format and tests pass against Postgres.
