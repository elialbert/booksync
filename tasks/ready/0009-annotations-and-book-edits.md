---
id: 0009
title: Annotations (highlights, notes, bookmarks) and book metadata edits
owner: unassigned
depends-on: 0008
spec: docs/specs/sync-protocol.md §5 (annotations, field_meta), §7.3, §8, §11
branch:
---

# 0009 — Annotations and book edits

## Deliverables

1. **Migration + model** for `annotations` (§5), PK `(user_id, id)`.
   Annotations are per user; books are shared, so `book/update` and
   `PATCH /v1/books/{id}` accept any user's write.
2. **Push ops** `annotation/upsert` and `annotation/delete`, and
   `book/update`, implementing every annotation and book row of the §8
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
   - book `tags` union; `removed` a normal field.
   - Per-kind field validation (§5 table); `color`/`style` open strings
     ≤ 32 chars; `client_data` ≤ 16 KiB, returned unchanged.
3. Add the caller's `annotations` to the pull union with the §7.2 `data` shape;
   tombstones as `"deleted": true` with only `book_id`.
4. **REST** (§11): `PATCH /v1/books/{id}`, `GET /v1/books/{id}/annotations`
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
another user's annotations never appear in a pull or `GET
/v1/annotations?q=` and their ids return 404; a multi-field op
where one field conflicts and another applies; delete-vs-edit; tag union;
first edit of an OPF-extracted book title never conflicts; uppercase UUIDs
in, lowercase out; **lossless round trip** of a highlight carrying a full
Readium Locator with `text`, `partialCfi`, unknown extra keys and a nested
`client_data` (pull returns JSON equal to what was pushed). REST tests incl.
`If-Match` and that a 409 leaves the row unchanged. Lint, format and tests
pass against Postgres.
