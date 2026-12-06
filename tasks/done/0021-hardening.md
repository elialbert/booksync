---
id: 0021
title: Converter and import hardening (restart, sweep EPERM, socket, concurrency, encodings, redirects, invalid EPUB repair)
owner: claude
depends-on: 0018, 0019
spec: docs/specs/sync-protocol.md — only the book upload / conversion sections touched by 0018 (read the 0018 and 0019 task files in tasks/done/ for context)
branch: task/0021-hardening
---

# 0021 — Converter and import hardening

Follow-ups from the 0018/0019 reviews and the first real bulk import (2026-12-06).

## Scope

1. **Sweep EPERM kills the converter (production bug).** `converter.py` `_sweep_processes`
   SIGKILLs every PID in the container. During a Docker healthcheck exec, a transient
   root-owned `runc init` process exists in the PID namespace; `os.kill` raises
   `PermissionError`, the sweep's `except BaseException` calls `os._exit(1)`, and the
   converter stays down. In a real 443-book import, one Calibre failure → converter dead →
   118 later conversions failed with "Converter unavailable". Fix: only kill processes
   owned by the converter's own uid (read `/proc/<pid>/status` Uid); ignore other-uid
   processes (and PIDs that vanish mid-read) when deciding whether the sweep is done. A
   compromised parser runs as our uid, so this keeps the isolation guarantee. Test it.
2. **N1:** converter service gets `restart: unless-stopped` in compose.yaml, so a fail-closed
   exit recovers.
3. **N2:** clamp `BOOKSYNC_CONVERT_CONCURRENCY` to 1 (log a warning if set higher) — >1 lets a
   compromised parser see other queued jobs. Document it.
4. **N3:** a compromised parser can replace `converter.sock`. After each sweep, check the
   socket's inode is unchanged; if it changed, exit (fail closed; N1 restarts it).
5. **validate.py LookupError:** `src/booksync/epub/validate.py` (~line 42) doesn't catch
   `LookupError`; an EPUB whose OPF declares an unknown XML encoding makes HTTP upload
   return 500. Return the normal validation error (422/whatever the spec says) instead.
   Test it.
6. **/web/ redirect scheme:** behind a TLS proxy, `/web/` → slash redirect builds an
   `http://` URL (Starlette redirect_slashes; uvicorn runs `--no-proxy-headers`). Make
   that redirect relative (path-only Location) or otherwise scheme-correct without trusting
   arbitrary forwarded headers. Test it.
7. **Clearer validation failures + repair in bulk import:** 4 real-world EPUBs failed with a
   bare "EPUB validation failed." (a) Include which check failed in the import report line.
   (b) In `books import` only, when an EPUB fails validation, try one EPUB→EPUB
   normalization through the existing isolated converter, re-validate the output, and
   import it if valid (report it as "repaired"); otherwise keep the failure. HTTP upload
   behaviour is unchanged. Test with a synthetic malformed EPUB and a stubbed converter.
8. **Converter-down handling in import:** if the converter is unavailable, `books import`
   should stop converting after the first "unavailable" (report the rest as
   "skipped: converter unavailable") rather than attempting each one; a rerun retries them.

## Out of scope
Anything else. No spec changes beyond documenting N2.

## Acceptance
ruff + full pytest green; new tests for items 1, 3/4 where testable, 5, 6, 7, 8.
