---
id: 0023
title: Web UI shows all reading data (highlights, notes, bookmarks, ink, progress)
owner: codex (coordinator t1b)
depends-on: 0016 (web UI), 0020 (ink)
spec: docs/specs/sync-protocol.md §5 (annotation kinds, ink payload), §6 (locators), team visibility rules
branch: task/0023-web-annotations-view
---

# 0023 — See everything in the web UI

Owner request (Eli, 2026-12-07): "we should be able to see all the annotations,
highlights, notes, progress, etc in the web ui."

Today `/web/annotations` lists highlights/notes/bookmarks flat, `/web/positions`
lists positions, and `/web/books/{id}` shows one progress number. Ink is not
shown anywhere.

## Deliverables

1. **Book page (`/web/books/{id}`) becomes the reading-data hub.**
   - Progress: overall progression bar plus a per-device table (device name,
     progression %, chapter/href title if known, last updated, relative time).
   - All non-deleted annotations for the book, in reading order (by
     `total_progression`, then locator), grouped by chapter (locator `title` or
     `href`). Each kind rendered distinctly:
     - highlight: quoted text with a swatch/background in its `color`, style if set;
     - note: highlighted text (if any) plus the note body (escaped, newlines kept);
     - bookmark: title/locator and progression;
     - ink: an inline SVG preview of the strokes (scale stroke coordinates using
       `layout` per spec §5; honour `color`, `opacity`, `width`, round caps), with
       page/progression label. Render server-side in the template (no JS needed);
       cap preview size, and be robust to missing/odd `layout`.
   - Counts per kind at the top, with kind filter links (all/highlight/note/bookmark/ink).
   - Created/updated timestamps and originating device where available.
2. **Global `/web/annotations`** gains an `ink` filter and ink previews, shows the
   book title linking to the book page, and paginates if it does not already.
3. **Books list**: show progress % and an annotation count per book.
4. **Teammates**: respect existing tenant/team visibility exactly as the REST/sync
   API does (teammates' shared books' annotations read-only, labelled with the
   owner; never leak another tenant's data). Reuse the existing query helpers;
   do not add new visibility logic if one exists.
5. **Tests** (pytest): book page renders each kind including an ink SVG; per-device
   progress table; filters; tombstoned rows hidden; cross-tenant isolation (other
   tenant's annotations/positions never appear); HTML escaping of note text and
   highlight text (XSS). Keep templates consistent with the existing style.css.

## Out of scope

Editing annotations in the web UI (delete already exists — keep it working),
exports, new API endpoints, schema changes (no migrations expected).

## Done when

`./factory.sh verify-booksync` is green, screenshots not required.
