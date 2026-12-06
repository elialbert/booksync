---
id: 0011
title: Full-text search over book contents
owner: codex (coordinator t1b)
depends-on: 0007, 0008
spec: docs/specs/sync-protocol.md §5 (book_text), §12
branch: task/0011-full-text-search
---

# 0011 — Full-text search

## Deliverables

1. **Migration** for `book_text` (§5), FK to `blobs` with
   `ON DELETE CASCADE`, `tsv` = `to_tsvector('english', text)` (a stored
   generated column is fine) and one GIN index on `tsv`. No per-book
   configuration column: every book uses `english` (Q5, §18).
2. **`epub/text.py`** (through 0006's safe zip reader): walk the spine in order; parse each XHTML document
   (stdlib `html.parser` is fine; ignore `script`/`style`); produce text with
   block boundaries; chunk at block boundaries to ~2 000 chars, recording
   `href` (container-root-relative, matching Readium's form), `spine_index`
   and `char_start`.
3. **Indexer job:** in-process worker that claims `book_files` with
   `index_state='pending'` (`FOR UPDATE SKIP LOCKED`), indexes the blob
   once (skip if `book_text` already has rows for that sha256), sets
   `ready`/`failed`. Registered in the `jobs.py` registry; sweeps at
   startup. No language detection.
4. **`GET /v1/search`** per §12: one query with
   `websearch_to_tsquery('english', :q)` (check with `EXPLAIN` that the GIN
   index is used) over every non-removed book in the shared library,
   optional `book_id`, `ts_rank` ordering, paging,
   `ts_headline` snippet with `<mark>`, and a Readium Locator per hit
   (approximate `progression`, `text.before/highlight/after` around the
   first match within the chunk). `index_pending` lists the library's
   unindexed books. Expose `search_index` through `serialize_book()`.
5. Add `"search"` to `/v1/server` `features`.

## Out of scope

`/text` and `/toc` endpoints, OCR, search over annotations (0009 has the
simple version).

## Done when

Tests with synthetic multi-chapter EPUBs: English stemming matches an
inflected form (`running` finds `runs`); a book with non-English
`dc:language` is indexed and found the same way; hits in the right chapter
with correct `href`, phrase and negation queries, a book uploaded by one
user is found by another user's search, removed books excluded, failed
extraction marks `failed` without crashing the worker. Lint, format and
tests pass against Postgres.
