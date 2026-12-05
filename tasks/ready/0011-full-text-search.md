---
id: 0011
title: Full-text search over book contents
owner: unassigned
depends-on: 0007, 0008
spec: docs/specs/sync-protocol.md §5 (book_text), §12
branch:
---

# 0011 — Full-text search

## Deliverables

1. **Migration** for `book_text` (§5) with `ts_config regconfig`, FK to
   `blobs` with `ON DELETE CASCADE`, and a GIN index on `tsv`.
2. **`epub/text.py`** (through 0006's safe zip reader): walk the spine in order; parse each XHTML document
   (stdlib `html.parser` is fine; ignore `script`/`style`); produce text with
   block boundaries; chunk at block boundaries to ~2 000 chars, recording
   `href` (container-root-relative, matching Readium's form), `spine_index`
   and `char_start`.
3. **Indexer job:** in-process worker that claims `book_files` with
   `index_state='pending'` (`FOR UPDATE SKIP LOCKED`), indexes the blob
   once (skip if `book_text` already has rows for that sha256), sets
   `ready`/`failed`. Registered in the `jobs.py` registry; sweeps at
   startup. Configuration from the book's language when `pg_ts_config` has
   one, else `simple`; stored in `book_text.ts_config`.
4. **`GET /v1/search`** per §12: find the distinct `ts_config`s across the
   caller's searchable books, run one sub-query per config with a constant
   `websearch_to_tsquery(:cfg, :q)` and `ts_config = :cfg` (check with
   `EXPLAIN` that the GIN index is used), merge by rank; only the caller's
   non-removed books, optional `book_id`, `ts_rank` ordering, paging,
   `ts_headline` snippet with `<mark>`, and a Readium Locator per hit
   (approximate `progression`, `text.before/highlight/after` around the
   first match within the chunk). `index_pending` lists the caller's
   unindexed books. Expose `search_index` through `serialize_book()`.
5. Add `"search"` to `/v1/server` `features`.

## Out of scope

`/text` and `/toc` endpoints, OCR, search over annotations (0009 has the
simple version).

## Done when

Tests with synthetic multi-chapter EPUBs: an English and a `simple`-config
book both found by one query; hits in the right chapter with
correct `href`, phrase and negation queries, another user's identical book
is indexed once but results stay scoped, removed books excluded, failed
extraction marks `failed` without crashing the worker. Lint, format and
tests pass against Postgres.
