---
id: 0009
title: Annotations (highlights, notes, bookmarks), book metadata edits and per-user book state
owner: codex (coordinator t1b)
depends-on: 0008
spec: docs/specs/sync-protocol.md §5 (annotations, book_states, field_meta), §7.3, §8, §11
branch: task/0009-annotations-and-book-edits
---

# 0009 — Annotations and book edits

## Deliverables

1. **Migration + model** for `annotations` (§5), PK `(user_id, id)`.
   Annotations are per user; books are shared, so `book/update` and
   `PATCH /v1/books/{id}` accept any user's write.
   Also `book_states` (§5), PK `(user_id, book_id)`, holding the per-user
   `favorite` (`books` has no `favorite` column).
2. **Push ops** `annotation/upsert`, `annotation/delete`, `book/update` and
   `book_state/update`, implementing every annotation, book and book state row of the §8
   table on 0008's engine:
   - `field_meta`: every provided annotation field recorded at creation;
     book fields with no entry count as rev 0;
   - create (`id` unknown, `base_rev` 0) inserts; unknown `id` with
     `base_rev` > 0 → `gone`; create-of-existing-id is an update;
   - concurrent scalar → `conflict` (other fields of the op still apply);
   - concurrent `note` → `merged` per the §8 rule (null/empty side keeps the
     non-empty one; containment keeps the longer; else concatenation);
     notes > 64 KiB `rejected`;
   - delete wins; delete of an unknown id → `applied` no-op without a
     tombstone; update to a tombstone → `gone`;
   - `kind` and `book_id` immutable → `rejected` / `immutable_field`;
   - book `tags` union; `removed` a normal field;
   - `book_state/update` (`favorite`): inserts the row if missing, else the
     scalar rule; feed type `book_state` with `id` = `book_id`.
   - Per-kind field validation (§5 table); `color`/`style` open strings
     ≤ 32 chars; `client_data` ≤ 16 KiB, returned unchanged.
3. Add the caller's `annotations` and `book_states` to the pull union with the §7.2 `data` shapes;
   tombstones as `"deleted": true` with only `book_id`.
4. **REST** (§11): `PATCH /v1/books/{id}` (a `favorite` in the body writes
   the caller's book state, last-writer-wins, two consecutive revs when both
   change; the caller's `favorite` is embedded in `GET /v1/books/{id}`,
   `false` without a row), `DELETE /v1/books/{id}` without `purge` rerouted
   from 0006's direct write through the engine as `removed=true` (honours
   `If-Match`), `GET /v1/books/{id}/annotations`
   (order `total_progression NULLS LAST, created_at, id`;
   `?format=markdown`), `POST /v1/books/{id}/annotations`,
   `GET/PATCH/DELETE /v1/annotations/{id}`, `GET /v1/annotations?q=`
   (ILIKE over `locator->text->highlight` and `note` is fine). Writes go
   through the push engine; `If-Match: "<rev>"` → `base_rev`, absent →
   current rev. REST is all-or-nothing: any conflicting field → roll back,
   `409 precondition_failed` with the current row.

## Out of scope

Purge and pruning (0010), collections, reading sessions.

## Done when

Pure-function tests for each §8 rule, including note merge edge cases
(null, empty, containment, both non-empty). Integration tests: two
simulated devices editing color/note/locator concurrently; two users
editing one book's title concurrently → `conflict`, and tags → union;
one user's `favorite` is invisible to another user's pull and
`GET /v1/books/{id}`; another user's annotations never appear in a pull or `GET
/v1/annotations?q=` and their ids return 404; a multi-field op
where one field conflicts and another applies; delete-vs-edit; tag union;
first edit of an OPF-extracted book title never conflicts; uppercase UUIDs
in, lowercase out; **lossless round trip** of a highlight carrying a full
Readium Locator with `text`, `partialCfi`, unknown extra keys and a nested
`client_data` (pull returns JSON equal to what was pushed). REST tests incl.
`If-Match` and that a 409 leaves the row unchanged; a REST remove followed
by a push of `removed: false` with a `base_rev` older than the remove →
`conflict`. Lint, format and tests
pass against Postgres.
