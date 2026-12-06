---
id: 0007
title: EPUB metadata and cover extraction
owner: claude (coordinator t1b)
depends-on: 0006
spec: docs/specs/sync-protocol.md §5 (books), §10.1, §10.3 (cover)
branch: task/0007-epub-metadata-and-covers
---

# 0007 — EPUB metadata and covers

## Deliverables

1. **`epub/metadata.py`** (stdlib + `defusedxml`, reading through 0006's
   safe zip reader): from the OPF
   (EPUB 2 and 3) extract title, sort title (`file-as`), authors
   (`dc:creator` with `file-as`/role, EPUB 3 refinements), language,
   publisher, published date, description (strip HTML to text),
   identifiers (ISBN, UUID, etc. as a list of `{scheme, value}`), series
   and series index (EPUB 3 `belongs-to-collection` + `group-position`,
   and Calibre `calibre:series` / `calibre:series_index` meta).
2. **Cover:** EPUB 3 `properties="cover-image"`, else EPUB 2
   `<meta name="cover">` → manifest item, else the first image referenced
   by a guide/landmark cover page. Store as a blob (images are blobs too),
   set `books.cover_sha256`. Accept only raster images (`image/jpeg`,
   `image/png`, `image/webp`, `image/gif`, checked by magic bytes, ≤ 10 MiB);
   otherwise the book simply has no cover (SVG is never served).
3. Wire into book creation from 0006: metadata populates the `books` row on
   first creation only (a dedup hit doesn't overwrite user edits).
   Extracted fields get no `field_meta` entry (§5: absent = rev 0).
4. **`GET /v1/books/{id}/cover`** with `ETag`, `304`,
   `X-Content-Type-Options: nosniff`; `404 no_cover`. `serialize_book()`
   emits `cover_url` only when a cover exists.
5. A one-off CLI `booksync books reextract` that re-runs
   extraction for books whose fields were never edited (`field_meta` empty).

## Out of scope

Image resizing/thumbnails, user-uploaded covers, editing metadata (0009).

## Done when

Unit tests over small synthetic EPUB 2 and EPUB 3 fixtures (built in test
code) cover every field and each cover path, an SVG cover ignored, plus malformed OPF tolerance
(missing fields don't fail the upload). Endpoint tests for the cover. Lint,
format and tests pass against Postgres.
