---
id: 0006
title: Blob store, single-shot book upload, dedup and ranged download
owner: codex
depends-on: 0004
spec: docs/specs/sync-protocol.md §4, §5 (blobs, books, book_files), §7.1, §10.1, §10.3, §11 (GET/DELETE books)
branch: task/0006-book-storage-upload-download
---

# 0006 — Book storage

## Deliverables

1. **Migration + models** for `blobs`, `books`, `book_files` (§5): library
   tables with no `user_id` (one shared household library, §4).
   `book_files` has `UNIQUE (blob_sha256)`. Include `books.rev` and
   `field_meta` (this task writes only `field_meta.removed`; 0009 adds the
   other edits).
2. **`sync/revisions.py`: `allocate_rev(session) -> int`** using
   `UPDATE sync_state SET head_rev = head_rev + 1 RETURNING head_rev` on the
   one server-wide row (§7.1). Test that two concurrent transactions (from
   two different users) get distinct, ordered revs and that the second
   blocks until the first commits.
3. **`storage/`:** stream an incoming body to a temp file in
   `<data_dir>/tmp` while computing sha256 and size; atomic rename to
   `<data_dir>/blobs/ab/cd/<sha256>`; open for reading; never overwrite an
   existing blob.
4. **`epub/safezip.py` + `epub/validate.py`** per the §10.1 validation
   table: one safe zip reader that every later EPUB reader uses (≤ 10 000
   entries, no absolute or `..` names, decompressed bytes counted while
   streaming, not trusted from headers, ≤ 20× compressed and ≤ 2 GiB total);
   `mimetype` equals `application/epub+zip` (accept it anywhere but warn in
   logs); `META-INF/container.xml` points at an OPF that parses with
   `defusedxml` (new dependency). Failure → `422 invalid_epub`. Title
   fallback for now: OPF `dc:title`, else filename.
5. **`POST /v1/books`** (scope `write`): multipart only, `file` (+ optional
   hex `sha256`). Enforce `max_upload_mb` while streaming (`413`). Verify
   digest (`422 checksum_mismatch`). Validation, metadata and the blob
   rename happen first; then one short transaction takes the `sync_state`
   lock (§10.1), checks dedup inside it and inserts `blobs` with
   `ON CONFLICT DO NOTHING`. Library-wide dedup by sha256, whoever
   uploaded it first: existing → `200` with `deduplicated: true`; if it was removed, un-remove it as a real
   write (new rev, `field_meta.removed = {rev, device}`). New → `201`, rev
   allocated, `field_meta` empty. Response shape per §10.1.
   **`library/serialize.py: serialize_book()`** produces the §7.2 `book.data`
   shape (`cover_url: null` without a cover); REST, the feed (0008) and
   search (0011) all use it.
6. **`GET /v1/books`** (the shared library: paged, `q` on title/author,
   `removed` filter, sort `title|added`), **`GET /v1/books/{id}`**,
   **`DELETE /v1/books/{id}`** (soft remove for everyone, by any user with
   `write`: new rev and `field_meta.removed = {rev, device}`; already
   removed → no-op, no new rev; `?purge=true` is 0010's, return 400 for
   now). 0009 reroutes it through the merge engine.
7. **`GET /v1/books/{id}/file`** with single-range `Range`, `If-Range`,
   `If-None-Match`, and the §10.3 headers (`ETag`, `Content-Digest`,
   `Accept-Ranges`, `X-Content-Type-Options: nosniff`, sanitized
   `Content-Disposition` with RFC 5987 `filename*`). Use a streaming response; don't
   load the file into memory.

## Out of scope

Cover and full metadata extraction (0007), resumable uploads (0012),
search indexing (0011; just set `index_state='pending'`), the change feed
(0008), blob GC.

## Done when

Tests: upload, dedup, re-upload of a removed book un-removes it
with a new rev, `DELETE` records `field_meta.removed` and a second `DELETE`
allocates no rev, two users uploading the same new file concurrently get one
book (one `201`, one `200`, no `500`), the same bytes uploaded by a second user return the first
user's book (`deduplicated: true`, one book, one blob), a second user lists,
downloads and can remove a book the first uploaded,
checksum mismatch, invalid EPUB, zip bomb (with lying size headers), too
many entries, `../` member name, size limit, filename with quotes/newlines
in `Content-Disposition`, unknown book id 404, download full/range/416/304, digest
header correct. Include a tiny valid EPUB fixture built in the test (no
copyrighted books). Lint, format and tests pass against Postgres.
