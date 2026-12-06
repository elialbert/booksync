---
id: 0019
title: Bulk import a folder of books, with dedupe and metadata cleanup
owner: agy (coordinator t1b)
depends-on: 0018
spec: §4 (book identity), §10.1–§10.3 (upload) — read only these
branch: task/0019-bulk-import
---

# 0019 — `booksync books import <dir>`

Owner request (Eli, 2026-12-06): load a big folder of DRM-free books (≈440
files, ⅔ EPUB, ⅓ MOBI, mostly libgen/z-lib downloads) into shpindex, converted,
cleaned and organized for the reader. Survey of the real folder:
- 2 byte-identical duplicates; ~13 more same-book-different-file groups
  (e.g. `Underworld by Delillo, Don (z-lib.org).mobi` + `Underworld by Don
  Delillo (z-lib.org).mobi`, `Focusing - Eugene T Gendlin.epub` +
  `[] Gendlin, Eugene T - Focusing (...).epub`).
- Embedded metadata is mostly good (≈98% have a title, half have ISBNs, 20 have
  series). Problems: ~20 authors stored as "Last, First"; a handful of titles
  are missing or are the filename; junk tokens such as `(z-lib.org)`,
  `libgen.li`, a leading `[]`, `_` used for `:`.
- Some filenames are non-ASCII (NFD-decomposed `é`, Cyrillic); they must work.

## Wanted

1. **CLI** `booksync books import <dir> --user <email> [--dry-run] [--report <file>]`
   in `src/booksync/cli.py`. Walks `<dir>` recursively for EPUB/MOBI/AZW/AZW3
   (detect by magic bytes like the upload path; skip and report anything else).
   Each book goes through **the same ingest code path as an HTTP upload**
   (conversion via the 0018 converter sidecar, blob dedupe, extraction). Do not
   duplicate that logic; factor a shared function if needed.
2. **Dedupe across the batch and against the library.** Byte-identical files
   are already deduped by sha256. Additionally group by normalized
   (title, first-author surname); within a group import one file: prefer native
   EPUB over a Kindle format, then one with an ISBN, then the larger file. Skip
   a book whose normalized key already exists in the user's library. Dry run and
   report list every group and which file won.
3. **Metadata cleanup at extraction** (applies to all uploads, not only bulk):
   - Strip junk tokens from titles: `(z-lib.org)`, `z-lib`, `libgen.li`,
     `libgen`, leading `[]`, trailing ` - libgen.li`; turn ` _ `/`_ ` into `: `;
     collapse whitespace.
   - Authors: `Last, First` → `First Last` for display (keep a sort form if the
     model has one); drop Calibre's `[sort]` suffix if it leaks through.
   - If the title is missing or equals the filename stem, fall back to parsing
     the filename (`Author - Title (Year, Publisher)` and `Title by Author`
     patterns), then cleaned as above.
   - Keep series/series_index/tags as extracted (organizing in the reader is by
     author and series). Do not invent series.
   Pure functions, unit-tested with the real-world examples above.
4. **Robustness:** a bad file never aborts the batch; it is logged in the
   report with the reason. Idempotent: re-running the same import adds nothing.
   Progress line per file; summary at the end (imported, converted, duplicate,
   skipped, failed).
5. Docs: a short section in the README/ops docs.

## Out of scope
Web UI for import, cover fetching from the internet, any network lookups
(books never leave the server), changing the sync protocol.

## Tests
Unit tests for the cleanup and grouping functions; one integration test that
imports a temp dir with an EPUB, a duplicate EPUB under another name, a MOBI
(or stubbed converter) and a junk file, then re-runs and asserts no change.
