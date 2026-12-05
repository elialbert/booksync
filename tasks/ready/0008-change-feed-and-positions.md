---
id: 0008
title: Change feed (pull and push engine) with reading positions
owner: unassigned
depends-on: 0006
spec: docs/specs/sync-protocol.md §5 (positions, device_positions, applied_ops), §6, §7, §8 (position rows), §16
branch:
---

# 0008 — Change feed and positions

The core of sync. Get the engine right with one entity (positions) plus
books in the pull; 0009 adds annotations and book edits to the same engine.

## Deliverables

1. **Migration + models** for `positions`, `device_positions`,
   `applied_ops`.
2. **`sync/locators.py`:** validate a Readium Locator per §6
   (`422 invalid_locator` / per-op `rejected`), extract `total_progression`.
3. **Cursor** encode/decode `<epoch>:<rev>` (opaque to clients).
4. **`GET /v1/sync/changes`** (§7.2): `REPEATABLE READ` read-only
   transaction; `UNION ALL` over `books` and `positions` by `(user_id, rev)`
   ordered by rev; `limit` default 500 max `pull_max_limit`; book and
   position `data` shapes exactly as §7.2; `has_more`, `cursor`,
   `head_rev`; `410 cursor_expired` for wrong epoch or rev > head (the
   `min_valid_rev` check can be wired now; pruning comes in 0010). Updates
   `devices.last_pull_rev`. Structure the union so adding `annotations` in
   0009 is one more branch.
5. **`POST /v1/sync/push`** (§7.3): op envelope parsing, `push_max_ops` and
   4 MiB limits, per-op savepoints, `applied_ops` idempotency with
   `"replayed": true`, results in order, `head_rev`. Book resolution by
   `book_id` or `{"sha256"}` with `retry`/`book_not_found`. Unknown `type`
   → `rejected`. Implement `position`/`set` per the §8 position rows,
   including same-device and `device_positions` behavior; position ops on a
   removed book apply.
6. **Merge rules as pure functions** in `sync/rules.py` with their own unit
   tests (no DB).
7. **`GET /v1/books/{id}/positions`** (§11) and embed `position` in
   `GET /v1/books/{id}`.
8. **`426 client_too_old`** on `/v1/sync/*` when `Booksync-Client` reports
   a protocol below `min_sync_protocol`.

## Out of scope

Annotations, book metadata ops (0009). Tombstone pruning, purge (0010).

## Done when

Tests: paging across many revs with `has_more`; pull is ordered and
gap-free under concurrent pushes (two threads); replayed op returns stored
result; two-device position scenarios (sequential apply, concurrent
conflict with `device_positions` recorded, same-device batch of two
positions both applied, retry until book uploaded); bad locator rejected
without failing the batch; wrong-epoch cursor → 410. Lint, format and tests
pass against Postgres.
