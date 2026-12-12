---
id: 39
title: Test gaps and spec touch-ups from 0016 / #42 / #43 reviews
owner: claude (coordinator t1b)
depends-on: none
branch: task/39-test-gaps-spec-touchups
---

Collects the deferred P3s that are test gaps or doc fixes (NOTES: 0016 web UI, bs #42/35, #43/36, 0020 PR25, 0022). Grep origin/main first and drop what is already done.

## Do
1. Web tests: hostile text (HTML/script, `%`/`_`) in search snippets is escaped; one user cannot act on another user's device or token through `/web` (403/404), including a team member.
2. #42 gaps: stale `If-Match` on DELETE without a conflict still deletes; push of over-length tags/authors is rejected; a union of exactly 64 tags succeeds and 65 is handled deterministically.
3. `library/extract.py`: the "truncated to 32 entries" log text is wrong for length cuts; make the message say what was cut. Truncate strings by grapheme (or at least never split a combining sequence) when capping.
4. Spec touch-ups in `docs/specs/sync-protocol.md`: §11 DELETE row missing period; §23.3 says how a client picks its `device_type` (`phone` for iPhone, `tablet` for iPad, others lowercase `[a-z][a-z0-9_]{0,31}`); `GET /v1/devices` and `/v1/tokens` return plain arrays with no pagination; converter kills only own-uid processes.
5. Ink: markdown export escapes the ink colour (`library/annotations.py:~188`); ink validators check shape before size (`sync/edits.py`); decide and test explicit `opacity: null` on create (default or reject, document it).
6. `search`: non-UTF-8 XHTML in an EPUB must not fail the whole index permanently; skip the file with a log line and index the rest. Test red-first.

## Acceptance
- [ ] New tests fail on origin/main for items 1-2, 5-6 where behaviour changes; pass after.
- [ ] Spec edits are text-only and consistent with code.
- [ ] pytest green (full suite via `./factory.sh verify-booksync`).
