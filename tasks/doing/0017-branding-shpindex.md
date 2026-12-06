---
id: 0017
title: Rebrand to Shpindex (README, web UI, spindle mark)
owner: codex (coordinator t1b)
depends-on: none
spec: none (no protocol change)
branch: task/0017-branding-shpindex
---

# 0017 — Rebrand booksync → Shpindex

Owner request (Eli, 2026-12-06): rename the server **booksync → shpindex** and
the iOS app **vreader → shpindle**, with new names, logos and icons for both;
"the icon can be a spindle looking thing". The README should explain that the
pair belongs together and why.

This task does the server side **and designs the shared spindle mark**, which
vreader task 0017 reuses for the app icon.

## Wanted

1. **Spindle mark.** A hand-written, simple, flat SVG of a drop spindle:
   vertical shaft, round whorl, and a cone of wound yarn. It must read clearly
   at 16 px and at 1024 px, with no text and no gradients (at most one subtle
   one). Two colourways:
   - `docs/brand/shpindex.svg`: the server, a cool or ink tone.
   - `docs/brand/shpindle.svg`: the reader app, a warm paper or amber tone,
     on a full-bleed square background suitable for an iOS app icon (no
     rounded corners, since iOS masks them).

   Also add `docs/brand/shpindle-1024.png`, rendered from the SVG, for vreader
   to use. Use any local renderer (`rsvg-convert`, Inkscape, cairosvg via `uv
   run --with`). Keep the files small.
2. **Web UI** (`/web/`): the page title and header say "Shpindex", with the
   mark inline or as `<img>`. Serve the favicon (SVG, plus a PNG fallback if
   trivial).
3. **README** rewritten at the top:
   - **What it is:** Shpindex (formerly booksync) is a small self-hosted sync
     server for ebooks, reading positions, highlights and notes.
   - **Paired with Shpindle:** the iOS reader at
     github.com/elialbert/shpindle (Eli's fork of VReader). Why they go
     together: your books and reading state live on a server you run, with no
     vendor account and no telemetry; positions can follow you between devices,
     and a household can share a library. Note that Shpindle's sync client is
     still planned, not built. Upstream VReader has no self-hosted
     sync of that kind.
   - **Status:** public, but built for Eli's personal use right now. No
     stability promises, and the protocol may change.

   Keep the rest of the README (setup, config) accurate.
4. **User-facing strings:** OpenAPI/FastAPI `title`, the web UI, log banner if
   any, and docs prose → "Shpindex".

## Keep (owner-may-flip, record in .task-report.md)

Do **not** rename the wire-level or deploy-level identifiers. The
`booksync` Python package and import path, the `Booksync-Client` header,
`BOOKSYNC_*` env vars, Docker image and service names, and the DB name all stay.
(The GitHub repo itself was renamed to elialbert/shpindex on 2026-12-06;
update any README/doc links that point at github.com/elialbert/booksync.) Renaming them breaks existing deploys and clients for no
user-visible gain. You may add a one-line note in the README that the code
still says `booksync` internally.

## Done when

- The mark SVGs and PNG are committed and render correctly (describe them in
  the report; the coordinator will check a rendering).
- The web UI shows the new name and favicon; tests are updated and green;
  ruff is clean.
