---
id: 38
title: Server robustness bundle 2 (no-EPUB books, web device name, proxy proto, spool check, budget lock)
owner: claude (coordinator t1b)
depends-on: none
branch: task/38-robustness-2
---

Leftovers from earlier shpindex reviews (NOTES: #40 P3s, 0016 web, 0021 P3s, #32 P2-1). Before changing each item, grep origin/main and drop it from the task if it is already fixed (several nearby items were).

## Do
1. A book with no `epub` file must not 500: `src/booksync/library/download.py:64` and `library/extract.py:136` use a bare `next(...)`. Return 404 (download) / skip with a log line (extract). Test red-first with a book that has only a cover or no files.
2. Web re-login resets a renamed web device to "Web browser" (`web/routes.py:~257`): keep the existing device name when the device cookie already maps to a device row.
3. `web/session.py` `is_https` reads only the first `X-Forwarded-Proto` value; take the last hop from a trusted proxy (or check all values are https). Unit test with a comma-separated header.
4. Startup check: `convert_spool_dir` must differ from (and not sit inside) `data_dir`; fail fast with a clear message (spool cleanup removes non-socket entries).
5. #32 P2-1: the global request-budget advisory lock (`auth/request_budgets.py`) serialises all requests; make it per-user/tenant or document why not, with a test that two users' budget checks do not block each other. If a real fix is large, write the finding into the task report instead.
6. Restore the 30 s safety timeout on the Kindle queue-timeout test in `tests/test_kindle_uploads.py` (`test_converter_queue_timeout_is_retryable`) so a regression fails instead of hanging.
7. "Eli 1"/"Eli 2" web badge suffixes can collide with another member's label: make them unique per team.

## Acceptance
- [ ] Each item has a test that fails before the fix (items 1, 2, 3, 4, 7) or is explicitly noted as dropped (already fixed).
- [ ] `./factory.sh verify-booksync` / pytest green, including the full suite.
- [ ] No spec change needed; if one is, keep it to a sentence in docs/specs/sync-protocol.md.
