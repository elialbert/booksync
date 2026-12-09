---
id: 0032
title: Cleanup epic 1 — shpindex review follow-ups batch
owner: Claude Sonnet (coordinator t1b) (coordinator t1b)
depends-on: none
branch: task/0032-cleanup-followups
---

# 0032 Cleanup epic, batch 1 (shpindex)

Eli (2026-12-06): "launch a 'cleanup the code' epic". This batch clears the logged review
follow-ups on shpindex. No behaviour change except the small bug fixes listed. Same review gate.

## Sources (read them; they're on the desktop, outside the repo)
- /home/eli/factory/logs/booksync-pr32-review.md (6 P3s, agent library API)
- /home/eli/factory/logs/booksync-pr34-review.md (3 P3s)
- /home/eli/factory/logs/booksync-pr35-review.md, booksync-pr36-review.md, booksync-pr37-review.md (P3s)
- Known items from the coordinator's notes:
  - #36: size sort INNER JOINs the epub BookFile, so a book with no epub file drops out of
    size sort. Make it a LEFT/OUTER join with nulls last, and add a test.
  - #35: case-only username initials collide; the exact query-count test is brittle (make it an upper bound).
  - #37: `.visually-hidden` CSS is now unused (remove it); add a test for the style.css cache-buster.
  - #32 P2-2: library writes don't re-check token revocation under the write lock. Re-check
    it under the lock and add a test.
  - Flaky: tests/test_kindle_uploads.py::test_converter_queue_timeout_is_retryable[resumable]
    sometimes returns 422 'converter unavailable' instead of 503 under full-suite load.
    Find the race and fix it, or make the test deterministic.

## Rules
- For each P3, fix it if it's cheap and safe, or write one line in the report saying why you skipped it.
  No spec changes (docs/specs/sync-protocol.md) unless an item is a pure doc fix.
- Don't do large refactors. Keep the diff reviewable (aim for under ~600 changed lines).
- The full gate must pass (verify-booksync). Run the flaky test 20× in a loop and report the result.

## Report
The report has these headings: Changes, Gates, Tests, Risks, plus a table with one row per item: fixed / skipped (why).
