---
id: 0008
title: Change feed (pull and push engine) with reading positions
owner: codex (coordinator t1b)
depends-on: 0006
spec: docs/specs/sync-protocol.md §5 (positions, device_positions, applied_ops), §6, §7, §8 (position rows), §16
branch: task/0008-change-feed-and-positions
---

# 0008 — Change feed and positions

The core of sync. Get the engine right with one entity (positions) plus
books in the pull; 0009 adds annotations, book edits and book states to the same engine.

## Deliverables

1. **Migration + models** for `positions`, `device_positions`,
   `applied_ops` (with `payload_hash`).
2. **`sync/locators.py`:** validate a Readium Locator per §6
   (`422 invalid_locator` / per-op `rejected`), extract `total_progression`.
   `type` is optional.
3. **Cursors** (§7.2): incremental `i:<epoch>:<rev>` and snapshot
   `s:<epoch>:<rev>`, opaque to clients (URL-safe base64 of that form).
   Every pull response also returns `epoch` explicitly.
4. **`GET /v1/sync/changes`** (§7.2): `REPEATABLE READ` read-only
   transaction; `UNION ALL` over all `books` (shared library, by `rev`) and
   the caller's `positions` (by `(user_id, rev)`), ordered by rev; other
   users' positions never appear, and revs have gaps (server-wide counter); `limit` default 500 max `pull_max_limit`; book `data` via
   `serialize_book()`, position `data` per §7.2; `has_more`, `head_rev`.
   Cursor rules exactly as the §7.2 table: **the final page
   (`has_more=false`) always returns an incremental cursor at the snapshot's
   `head_rev`**; snapshot cursors skip the `min_valid_rev` check.
   `410 cursor_expired` with `reason` exactly per the §7.2 table
   (`epoch_changed` for epoch mismatch or rev > `head_rev`; `pruned` only
   for rev < `min_valid_rev`).
   Afterwards, in a separate short transaction, set
   `devices.last_pull_rev = GREATEST(COALESCE(last_pull_rev, 0), rev)`.
   Structure the union so 0009 adds `annotations` and `book_states` as one
   branch each.
5. **`POST /v1/sync/push`** (§7.3):
   - take the server-wide lock first (`SELECT … FOR UPDATE` on the one
     `sync_state` row);
   - epoch check: `410` with `reason: "epoch_changed"` before applying
     anything if `epoch` mismatches or any `base_rev > head_rev`; missing `epoch` allowed only if every
     `base_rev` is 0 (else `400`);
   - `push_max_ops` and 4 MiB limits, per-op savepoints, results in order,
     `head_rev`;
   - idempotency: store only `applied`/`merged`/`conflict`/`gone` with
     `payload_hash` (SHA-256 of canonical JSON, sorted keys, without
     `op_id`); same hash → stored result + `"replayed": true`; different
     hash → `rejected` / `op_id_reused`; `retry` and `rejected` never stored;
   - book resolution against the shared library: unknown `book_id` →
     `gone`; unknown `{"sha256"}` → `retry` / `book_not_found`;
   - unknown `type` → `rejected`;
   - field-by-field application, status precedence
     `gone > conflict > merged > applied`, rev allocated only when a value
     changes (shared helpers 0009 reuses);
   - `position`/`set` per the §8 position rows: upsert `device_positions`
     on every op; insert when no row; apply when `rev == base_rev` or last
     writer is this device; else `conflict` with `entity`; removed book
     applies.
6. **Merge rules as pure functions** in `sync/rules.py` with their own unit
   tests (no DB).
7. **`GET /v1/books/{id}/positions`** (§11; the caller's position and
   devices only), the caller's `position` embedded in `GET /v1/books/{id}`,
   and `sort=recent` (by the caller's position `updated_at`) on
   `GET /v1/books`.
8. **`426 client_too_old`** on `/v1/sync/*` when `Booksync-Client` reports
   a protocol below `min_sync_protocol`.

## Out of scope

Annotations, book metadata ops, book states (0009). Tombstone pruning, purge (0010).

## Done when

Tests: paging across many revs with `has_more`; final page cursor equals
`head_rev` even when the last returned row is older; snapshot paging with
`min_valid_rev` set above the first page's last rev completes without `410`
(set `min_valid_rev` directly); pull is ordered and never skips a
committed row under concurrent pushes from two users (two threads); a
user's pull includes books another user uploaded but none of that user's
positions, and two users' positions on one book are independent; replay returns the stored result; same
`op_id` with a different payload → `op_id_reused`; a `retry` op succeeds
when re-sent after the upload; push with a stale epoch or a future
`base_rev` → `410` `epoch_changed` and nothing applied; cursor rev above
`head_rev` → `epoch_changed`, below `min_valid_rev` → `pruned`; unknown `book_id` → `gone`;
two-device position scenarios (first position inserts, sequential apply,
concurrent conflict with `device_positions` recorded, same-device batch of
two positions both applied); no-op push allocates no rev; bad locator
rejected without failing the batch. Lint, format and tests pass against
Postgres.
