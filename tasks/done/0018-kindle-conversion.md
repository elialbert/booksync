---
id: 0018
title: Convert MOBI/AZW/AZW3 to EPUB on upload (shell out to Calibre)
owner: codex (coordinator t1b)
depends-on: none
spec: §4 (book identity), §5 (book_files), §10.1, §10.2, §10.3 — this task amends them
branch: task/0018-kindle-conversion
---

# 0018 — Kindle-format conversion on upload

Owner request (Eli, 2026-12-06): "install the easiest open source mobi-epub
converter _into_ shpindex so it happens automatically on import". Decision:
**shell out to Calibre's `ebook-convert`**, installed in the Docker image. Do
not vendor or link a conversion library. Calibre is GPLv3, but invoking it as a
separate process leaves shpindex MIT.

## Wanted

1. **Spec amendment (do this first, same PR).** In `docs/specs/sync-protocol.md`:
   - §4/§5 `book_files`: role `original` is now live. A converted book has one
     `epub` row (converted, what clients read) plus one or more `original`
     rows (uploaded bytes). `UNIQUE (tenant_id, blob_sha256)` already covers both.
   - §10.1/§10.2: uploads may be EPUB, MOBI, AZW or AZW3. The format is
     detected by magic bytes, not filename (Kindle: `BOOKMOBI` at offset 60;
     EPUB: the zip check). Kindle bytes are converted, and the result goes
     through normal EPUB validation and metadata extraction.
   - **Dedup and the `exists` check** also match `original`-role hashes, so
     re-uploading the same MOBI returns the existing book. Conversion output
     is not byte-stable, so the original hash is the book's identity. Wherever
     a client names a book by `sha256` (push `book: {sha256}`, `POST /v1/uploads`),
     a match on either role counts.
   - **Collisions.** The constraint `UNIQUE (tenant_id, blob_sha256)` can
     collide in two cases:
     - *The converted EPUB is already a book in this tenant.* Attach the
       original to that existing book as its `original` row and return it as
       deduplicated. Don't create a second book.
     - *The book already has an original.* Allow several `original` rows per
       book: each distinct uploaded Kindle file maps to the book it first
       produced. There is still exactly one `epub` row per book.
     - The `epub` rendition of an existing book is **never replaced**, because
       locators and annotations reference its paths.
     - Concurrent uploads of identical originals yield one book. Both lookups
       (the original's hash and the converted EPUB's hash) run inside the
       existing `sync_state`-locked transaction. Conversion happens before
       the lock is taken.
   - **Tenant isolation is unchanged.** If the original's hash matches a book
     only in *another* tenant, the upload creates a new book in the caller's
     tenant (`201`), never `exists`. If it matches a removed book in the
     caller's tenant, that book is un-removed, as §4 says. Both upload paths
     follow these rules.
   - **Responses and downloads.** The response's `file` is always the `epub`
     rendition. Originals are **not downloadable** in this task: no new
     endpoint, and §10.3 says so.
   - Errors:
     - `422 unsupported_format`: neither format, or converter not installed.
     - `422 conversion_failed`: DRM, corrupt file, or timeout. Include a short
       `detail`; never echo converter stderr verbatim beyond ~200 chars.
   - Add `BOOKSYNC_CONVERT_TIMEOUT_S` (default 120) and `BOOKSYNC_CONVERT_CONCURRENCY` (default 1) to the config table.
2. **Implementation.**
   - **Converter module.** `subprocess.Popen([ebook-convert, in, out.epub], …)`:
     - No shell.
     - Run it off the event loop, never while holding the `sync_state` lock.
     - At most `BOOKSYNC_CONVERT_CONCURRENCY` (default 1) conversions at a
       time, using a semaphore. Uploads beyond that wait.
   - **Containment.** The parser is handling hostile input:
     - The child runs in its own process group (`start_new_session=True`). On
       timeout or error, kill the whole group (SIGKILL) and reap it.
     - **No `preexec_fn`** (it can deadlock in a threaded server). Apply
       the limits through a separate launcher process instead:
       `prlimit --as=… --cpu=… --fsize=… --nofile=256 --nproc=… -- ebook-convert …`
       (util-linux `prlimit` in the image), with Python only doing
       `Popen(..., start_new_session=True)`:
       - `--as` about 2 GiB
       - `--cpu` = timeout + 10 s
       - `--fsize` = `BOOKSYNC_MAX_UPLOAD_MB`
     - **Isolation: a separate `converter` service.** The parser never runs
       in the app container. Compose adds a `converter` service built from the
       same image (entrypoint `booksync converter-serve`) with:
       - `network_mode: none`
       - `read_only: true`, `cap_drop: [ALL]`,
         `security_opt: [no-new-privileges:true]`, non-root user
       - `mem_limit` (e.g. 2g) and `pids_limit` (e.g. 128); `tmpfs: /tmp`
         with a small size cap
       - no `data_dir` volume, no `.env`, no DB URL, no secrets
       - one shared mount: the **spool**, a named volume with tmpfs driver
         options and a size cap (`driver_opts: {type: tmpfs, device: tmpfs,
         o: "size=${BOOKSYNC_CONVERT_SPOOL_MB:-1024}m,uid=…,mode=0700"}`),
         mounted at `/var/lib/shpindex/convert` in both `app` and `converter`.
         The size cap is the aggregate disk bound: a runaway conversion fills
         only the spool and fails, and never touches `data_dir`.
     - **Protocol.** The app copies the input into a fresh job dir in the
       spool (`<spool>/<uuid>/in.<ext>`), then sends one JSON request line
       (`{"job": "<uuid>", "ext": "mobi"}`) over a Unix socket at
       `<spool>/converter.sock` and reads one JSON reply line
       (`{"ok": true}` or `{"ok": false, "error": "…"}`). The converter
       validates the job id (UUID only, no paths), runs the launcher below
       inside that job dir, and writes `out.epub` there. The app reads the
       result and removes the job dir on every path. The app-side timeout
       is `BOOKSYNC_CONVERT_TIMEOUT_S` + 15 s; a dead or missing converter
       → `422 conversion_failed` and a logged error.
     - **In the converter**, `converter-serve` handles one job per
       connection, at most `BOOKSYNC_CONVERT_CONCURRENCY` at a time, using:
       - the `prlimit` launcher above, with `start_new_session=True` and
         the process group killed on timeout
       - a minimal env: `PATH`, `HOME` and `TMPDIR` set to the job dir,
         `QT_QPA_PLATFORM=offscreen`
       - stdout/stderr to files in the job dir, at most 4 KiB read back
         into the error reply and logs
     - **The spool is untrusted on the app side.** A compromised parser
       controls everything in the job dir, so the app:
       - opens the job dir and `out.epub` with `O_NOFOLLOW` (dir via
         `os.open(..., O_DIRECTORY | O_NOFOLLOW)`, file via `dir_fd=`), and
         rejects symlinks and anything that isn't a regular file (`fstat`)
       - copies the output from that fd into app-private scratch under
         `data_dir` (same filesystem as the blob store) with a byte limit
         (`BOOKSYNC_MAX_UPLOAD_MB`), and fails with `422 conversion_failed`
         past it
       - validates, hashes and installs only that private copy, never a
         spool path
       - adds adversarial tests: `out.epub` as a symlink (to a file outside
         the spool and to another tenant's blob path), a symlinked job dir,
         a FIFO/dir as `out.epub`, and oversized output.
     - The converter is a seam: the app talks to a `Converter` interface,
       with the socket client as the production implementation. Tests
       inject a fake; one test runs `converter-serve` in-process on a temp
       dir with a fake `ebook-convert` script to cover the protocol, job-id
       validation and timeout kill.
     - Single-container / non-compose runs: if the socket is absent, MOBI
       uploads fail with `422 conversion_failed` (no in-process fallback).
       Document this in the README.
     - Before converting, check free space in the spool (at least 3× the
       input size); if there isn't enough, fail with `503`.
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
   - Add the `converter` service and the tmpfs spool volume to
     `docker-compose.yml` as described above, and verify with
     `docker compose up` that the app reaches it, that
     `docker compose exec converter python -c "import socket; socket.create_connection(('1.1.1.1', 53), 2)"`
     fails, and that a real MOBI upload converts. Paste the results into the
     task report.
4. **Tests.**
   - Unit tests with a fake converter (injected or monkeypatched) for:
     - success
     - DRM or failure → 422
     - timeout → 422, with the process group killed
     - converter missing → 422
     - dedup by original hash, on both upload paths
     - the `exists` check by original hash
     - another tenant holding the same original → new book, `201`
     - a removed same-tenant book → un-removed
     - converted EPUB already in the tenant → original attached, deduplicated
     - two different originals → one book
     - concurrent identical original uploads → one book, epub row unchanged
     - purge removing all rows
   - One real round-trip integration test: build a MOBI from an existing EPUB
     fixture with `ebook-convert`, then upload it. Mark it to skip when
     `ebook-convert` is not on PATH; CI may skip it.

## Out of scope

- PDF or other formats.
- Client (shpindle) changes.
- Re-converting existing books.
- Exposing originals for download.
- seccomp/AppArmor profiles beyond Docker defaults.
