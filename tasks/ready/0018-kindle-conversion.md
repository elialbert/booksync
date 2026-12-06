---
id: 0018
title: Convert MOBI/AZW/AZW3 to EPUB on upload (shell out to Calibre)
owner: unassigned
depends-on: none
spec: §6 (book_files), §10.1, §10.2, §10.3 — this task amends them
branch: unassigned
---

# 0018 — Kindle-format conversion on upload

Owner request (Eli, 2026-12-06): "install the easiest open source mobi-epub
converter _into_ shpindex so it happens automatically on import". Decision:
**shell out to Calibre's `ebook-convert`**, installed in the Docker image. Do
not vendor or link a conversion library. Calibre is GPLv3, but invoking it as a
separate process leaves shpindex MIT.

## Wanted

1. **Spec amendment (do this first, same PR).** In `docs/specs/sync-protocol.md`:
   - §6 `book_files`: role `original` is now live. A converted book has two
     rows: `epub` (converted, what clients read) and `original` (uploaded
     bytes). `UNIQUE (tenant_id, blob_sha256)` already covers both.
   - §10.1/§10.2: uploads may be EPUB, MOBI, AZW or AZW3. The format is
     detected by magic bytes, not filename (Kindle: `BOOKMOBI` at offset 60;
     EPUB: the zip check). Kindle bytes are converted, and the result goes
     through normal EPUB validation and metadata extraction.
   - **Dedup and the `exists` check** also match `original`-role hashes, so
     re-uploading the same MOBI returns the existing book. Conversion output
     is not byte-stable, so the original hash is the book's identity. Wherever
     a client names a book by `sha256` (push `book: {sha256}`, `POST /v1/uploads`),
     a match on either role counts.
   - The response's `file` is always the `epub` rendition. State whether the
     original is downloadable (§10.3). Suggested default, owner-may-flip: no
     new endpoint in v1.
   - Errors:
     - `422 unsupported_format`: neither format, or converter not installed.
     - `422 conversion_failed`: DRM, corrupt file, or timeout. Include a short
       `detail`; never echo converter stderr verbatim beyond ~200 chars.
   - Add `BOOKSYNC_CONVERT_TIMEOUT_S` (default 120) to the config table.
2. **Implementation.**
   - Converter module: `subprocess.run([ebook-convert, in.mobi, out.epub], …)`
     - No shell, timeout, private temp dir under `data_dir`.
     - Minimal env with `QT_QPA_PLATFORM=offscreen`.
     - Output size capped by the existing upload limit.
     - Clean up on every path.
     - Run it off the event loop (threadpool), never while holding the
       `sync_state` lock.
   - Both upload paths (single-shot and the final resumable PATCH) and the
     web UI upload use it. The web UI file picker accepts `.mobi,.azw,.azw3`.
   - Store the `original` blob and row in the same transaction as the book.
     Purge and GC must handle both rows.
   - The search indexer uses the `epub` row only.
3. **Docker.**
   - Install Calibre in the runtime image (Debian `calibre` package with
     `--no-install-recommends`, or Calibre's official CLI tarball, whichever
     is smaller and works headless). Report the image-size delta in the task
     report.
   - The container runs as a non-root user. If it already does, keep it.
4. **Tests.**
   - Unit tests with a fake converter (injected or monkeypatched) for: success,
     DRM/failure → 422, timeout → 422, converter missing → 422, dedup by
     original hash across both upload paths, the `exists` check by original
     hash, and purge removing both rows.
   - One real round-trip integration test: build a MOBI from an existing EPUB
     fixture with `ebook-convert`, then upload it. Mark it to skip when
     `ebook-convert` is not on PATH; CI may skip it.

## Out of scope

- PDF or other formats.
- Client (shpindle) changes.
- Re-converting existing books.
- Exposing originals for download (unless the spec default above is flipped).
