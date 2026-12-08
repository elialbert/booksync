---
id: 0030
title: Web library page sort buttons; default date added, newest first
owner: codex (coordinator t1b)
depends-on: none
branch: task/0030-web-library-sort
---

# 0030 Web library sort buttons

Eli: "add sortability buttons to the main library page - and make the default
be by date added desc."

The web library page (`src/booksync/web/routes.py`, `templates/books.html`) is
hard-coded to `sort="title"`. `list_books` already supports `title`, `added`
(created_at desc) and `recent` (this user's last read).

- Add a `sort` query parameter to the library page: `added` (default), `title`,
  `recent`. Reject or ignore unknown values safely (fall back to `added`).
- Show sort buttons/links above the table (Date added · Title · Recently read),
  with the active one marked (`aria-current`). They are plain links, no JS, and
  they keep the current `q` and `removed` params.
- Pagination: the next-page link carries `sort`, and page tokens stay valid for
  the sort they were made with (a token from another sort must not crash; a
  400 or restart from page 1 is fine).
- Default with no `sort` param: date added, newest first.
- Optional, if cheap: clickable column headers for Title / Added that do the
  same thing. Don't add new sort keys to `list_books` (no author/size sort)
  unless trivial and tested.
- Tests: default order is added-desc; each sort works; params survive
  pagination; bad sort value is safe; active button marked.
- Style matches the existing CSS; works at phone width.

## Scope addition (Eli 2026-12-08)

"there should be little "S" "E" or whatever icons next to each book that has
been started by a user on the team, and then something like that for finished
as well." Per-member initial badges (started vs finished, finished = progress
≥ 98%, owner-may-flip), same-tenant only, batched queries, distinct initials.
