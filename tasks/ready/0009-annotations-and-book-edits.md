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
2. **Push ops** `annotation/upsert` and `annotation/delete`, and
   `book/update`, implementing every annotation and book row of the §8
   table with `field_meta` per field: create, create-of-existing-id,
   concurrent scalar → `conflict`, concurrent `note` → concatenation
   `merged`, delete wins, update to tombstone → `gone`, `tags` union,
   `removed` as a normal field. `kind` immutable (`rejected`). Per-kind
   field validation (§5 table). `client_data` ≤ 16 KiB, stored and
   returned unchanged.
3. Add `annotations` to the pull union with the §7.2 `data` shape;
   tombstones as `"deleted": true` with only `book_id`.
4. **REST** (§11): `PATCH /v1/books/{id}`, `GET /v1/books/{id}/annotations`
   (reading order; `?format=markdown`), `POST /v1/books/{id}/annotations`,
   `GET/PATCH/DELETE /v1/annotations/{id}`, `GET /v1/annotations?q=`
   (ILIKE over `locator->text->highlight` and `note` is fine). Writes go
   through the push engine; `If-Match: "<rev>"` → `base_rev`, absent →
   current rev; a stale `If-Match` with a conflicting field →
   `409 precondition_failed` with the current row.

## Out of scope

Purge and pruning (0010), collections, reading sessions.

## Done when

Pure-function tests for each §8 rule. Integration tests: two simulated
devices editing color/note/locator concurrently, delete-vs-edit, tag union,
**lossless round trip** of a highlight carrying a full Readium Locator with
`text`, `partialCfi`, unknown extra keys and a nested `client_data` (pull
returns JSON equal to what was pushed). REST tests incl. If-Match. Lint,
format and tests pass against Postgres.
