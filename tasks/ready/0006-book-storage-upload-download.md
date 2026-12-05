---
id: 0006
title: Blob store, single-shot book upload, dedup and ranged download
owner: unassigned
depends-on: 0004
spec: docs/specs/sync-protocol.md §4, §5 (blobs, books, book_files), §7.1, §10.1, §10.3, §11 (GET/DELETE books)
branch:
---

# 0006 — Book storage

## Deliverables

1. **Migration + models** for `blobs`, `books`, `book_files` (§5). Include
   `books.rev` and `field_meta`, unused until 0009.
2. **`sync/revisions.py`: `allocate_rev(session, user_id) -> int`** using
   `UPDATE sync_state … RETURNING head_rev` (§7.1). Test that two concurrent
   transactions for one user get distinct, ordered revs and that the second
   blocks until the first commits.
3. **`storage/`:** stream an incoming body to a temp file in
   `<data_dir>/tmp` while computing sha256 and size; atomic rename to
   `<data_dir>/blobs/ab/cd/<sha256>`; open for reading; never overwrite an
   existing blob.
4. **`epub/validate.py`:** zip opens; first entry `mimetype` equals
   `application/epub+zip` (accept it anywhere but warn in logs);
   `META-INF/container.xml` points at an OPF that parses with `defusedxml`
   (new dependency); uncompressed total ≤ 20× compressed and ≤ 2 GiB.
   Failure → `422 invalid_epub`. Title fallback for now: OPF `dc:title`,
   else filename.
5. **`POST /v1/books`** (scope `write`): multipart `file` (+ optional
   `sha256`) or raw `application/epub+zip` body (+ optional `Content-Digest`).
   Enforce `max_upload_mb` while streaming (`413`). Verify digest
   (`422 checksum_mismatch`). Per-user dedup by sha256: existing → `200`
   with `deduplicated: true` and un-remove if removed. New → `201`, rev
   allocated. Response shape per §10.1.
6. **`GET /v1/books`** (paged, `q` on title/author, `removed` filter, sort
   `title|added`), **`GET /v1/books/{id}`**, **`DELETE /v1/books/{id}`**
   (soft remove, new rev; `?purge=true` is 0010's, return 400 for now).
7. **`GET /v1/books/{id}/file`** with single-range `Range`, `If-Range`,
   `If-None-Match`, and the §10.3 headers (`ETag`, `Content-Digest`,
   `Accept-Ranges`, `Content-Disposition`). Use a streaming response; don't
   load the file into memory.

## Out of scope

Cover and full metadata extraction (0007), resumable uploads (0012),
search indexing (0011; just set `index_state='pending'`), the change feed
(0008), blob GC.

## Done when

Tests: upload (multipart and raw), dedup per user, same bytes by two users
yield two books and one blob, checksum mismatch, invalid EPUB, zip bomb
ratio, size limit, cross-user 404, download full/range/416/304, digest
header correct. Include a tiny valid EPUB fixture built in the test (no
copyrighted books). Lint, format and tests pass against Postgres.
