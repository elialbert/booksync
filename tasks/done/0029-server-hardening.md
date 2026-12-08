---
id: 0029
title: Server hardening follow-ups (web redirect, converter, body limit)
owner: codex (coordinator t1b)
depends-on: —
spec: docs/specs/sync-protocol.md (only if a behaviour change touches it)
branch: task/0029-server-hardening
---

# 0029: server hardening follow-ups

Small, independent fixes collected from earlier reviews. Each one needs a test where it can be tested.

1. **`/web/` redirect scheme.** Behind a TLS proxy, the trailing-slash redirect builds an `http://` URL. The cause is Starlette `redirect_slashes` with uvicorn running `--no-proxy-headers`. Make `/web/` and `/web` both work over HTTPS without a scheme downgrade, for example by serving both paths or by emitting relative redirects. Don't enable proxy headers globally unless they are restricted to a trusted proxy.
2. **Converter restart (0018 N1).** Give the converter service `restart: unless-stopped` in the compose file(s).
3. **Converter concurrency (0018 N2).** Clamp `BOOKSYNC_CONVERT_CONCURRENCY` to 1 and log a warning if it is set higher, or document why not. A value above 1 lets a compromised parser see other queued jobs.
4. **Converter socket swap (0018 N3).** After each sweep, check the converter socket's inode. If the socket was replaced, exit so the service restarts (fail closed).
5. **Calibre stderr (0018 P3-4).** Don't put spool paths in user-visible error detail. Redact paths or use a generic message, and keep the full text in the server log.
6. **Request body limit (0016 P3).** Add an app-wide request body-size limit for form and JSON routes, separate from the existing upload limit, and reject oversized bodies with 413 before reading them fully. Upload routes keep their own, larger limit. Where feasible, check CSRF on web upload before the full body is read.
7. **Flaky test.** `verify-booksync` failed once in three runs during 0026 (test unidentified). Run the full suite at least 5 times. If a flake shows up, fix it or report its name.

Out of scope: the advisory-lock sharding from the PR #32 P2-1 note, and new features.

## Acceptance
- All repo checks green (lint, types, tests, migrations).
- Each item above is fixed with a test, or explained in the report with the reason it was deferred.
