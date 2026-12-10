---
id: 0035
title: Cap tags/authors per book; stale If-Match on DELETE returns 409 with the current row
owner: claude-sonnet (coordinator t1b)
depends-on: none
branch: task/0035-caps-and-delete-409
---

# 0035 Metadata caps and the DELETE precondition

## Work
1. Cap the number of tags and authors per book, and the length of each one. Where metadata
   comes from the client (create/update) or is extracted from an uploaded EPUB's OPF, a hostile
   or broken EPUB must not be able to store thousands of entries. Pick conservative limits
   (for example 64 tags and 32 authors, 256 chars each) as named constants.
   - Client-sent values over the limit: 422 with the usual error shape.
   - EPUB-extracted values: truncate silently and log at info.
   - Document the limits in `docs/specs/sync-protocol.md`.
2. `DELETE` with a stale `If-Match` should return 409 with the current row in the body, the
   same way PATCH/PUT conflicts do (check the spec's conflict section and match it). If the
   spec already says otherwise, follow the spec and note it in the report.

## Tests
- Over-limit tags/authors from the client → 422; at the limit → OK.
- An EPUB with too many tags/authors → stored truncated to the limits.
- DELETE with a stale If-Match → 409 and a body with the current version; a fresh If-Match deletes.

## Gates
Full pytest passes; ruff clean; spec updated.
