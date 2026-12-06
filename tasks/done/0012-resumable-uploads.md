---
id: 0012
title: Resumable book uploads
owner: agy (coordinator t1b)
depends-on: 0006
spec: docs/specs/sync-protocol.md §10.2
branch: task/0012-resumable-uploads
---

# 0012 — Resumable uploads

Independent of the rest of the sync work; can be deferred past the MVP if
the client starts with single-shot uploads.

## Deliverables

1. **Migration + model** for `uploads` (§5).
2. **Endpoints** per §10.2: `POST /v1/uploads` (returns `exists` with the
   book when the shared library already has those bytes, whoever uploaded
   them, un-removing it first if removed: new rev, `field_meta.removed`,
   under the `sync_state` lock; checks `size` against
   `max_upload_mb`), `HEAD`, `PATCH` with `Upload-Offset` and
   `application/offset+octet-stream` (append to
   `<data_dir>/uploads/<id>`, fsync, update offset; `409
   upload_offset_mismatch` with the current offset; reject bytes beyond
   `size`), `DELETE`.
3. On the final chunk, hash the assembled file and hand it to the same
   book-creation path as `POST /v1/books` (refactor 0006's code so both
   share it); `422 checksum_mismatch` discards the upload.
4. Expiry: uploads idle > 24 h are deleted (row and file) by a job in the
   `jobs.py` registry.
5. Add `"resumable_uploads"` to `/v1/server` `features`.

## Out of scope

Parallel chunk uploads, the tus protocol's extensions.

## Done when

Tests: chunked upload in 3 parts, resume after a simulated interruption
(HEAD then continue), offset mismatch, oversize, checksum mismatch, dedup
short-circuit (including for bytes another user uploaded, and un-removing a
removed book with a new rev), final `PATCH` returns `200` dedup when the
bytes arrived by another upload meanwhile, another user's
upload id → 404, expiry. Lint, format and tests pass
against Postgres.
