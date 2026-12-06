# 0022: Retry Calibre conversion when EPUB splitting fails

- owner: codex
- branch: task/0022-split-retry
- spec: none (converter internals; see docs on Kindle conversion in README)

## Why

Bulk import of a real library hit two MOBI files that Calibre's EPUB output
could not convert: `calibre.ebooks.oeb.transforms.split.SplitError: Could not
find reasonable point at which to split: index.html Sub-tree size: 392 KB`.
These are large single-file books. Calibre's documented workaround is to turn
off size-based splitting (`--flow-size 0`).

## Scope

1. In the converter worker (`src/booksync/converter.py`, where `ebook-convert`
   runs), when a conversion fails and Calibre's output contains `SplitError`,
   retry once with `--flow-size 0` within the same job (same limits, same
   sandbox, same sweep after each attempt, fresh output path). Do not retry on
   any other failure.
2. The overall job deadline still bounds both attempts together; make sure the
   client-side timeouts still fit (an HTTP upload must not exceed its current
   bound, the CLI import may wait longer).
3. Tests: a fake `ebook-convert` that fails with SplitError unless
   `--flow-size 0` is passed → job succeeds with one retry; a non-split failure
   → no retry; split failure on retry → reported failure.
4. Keep every existing security property of the worker (peer check, sweep,
   undumpable, spool cleanup) untouched.

Out of scope: other conversion options, changes to import dedupe.
