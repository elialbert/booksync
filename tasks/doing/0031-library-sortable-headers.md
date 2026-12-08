---
id: 0031
title: Web library: standard sortable column headers with up/down arrows
owner: codex (coordinator t1b)
depends-on: 0030
branch: task/0031-library-sortable-headers
---

# 0031 Sortable column headers

Eli on 0030's sort buttons: "can you make the sort buttons for the shpindex
library be next to the column headers? your solution is pretty ugly and hard to
use. it should be a standard sort with the up down arrows"

- Remove the separate sort-link row added by 0030.
- Make the table headers the sort controls, like a standard data table:
  - Clicking a header sorts by it, and clicking the active header again flips
    the direction.
  - The active header shows ▲ (ascending) or ▼ (descending). Sortable inactive
    headers show a faint ↕.
  - The headers stay plain links (no JS required), with `aria-sort` on the
    active `<th>`.
- Sortable columns: at least Title, Author, Added and Size, each in both
  directions. "Recently read" becomes the My progress header (sorted by this
  user's last-read time; the tooltip says so). Annotations can stay unsortable
  unless cheap.
- Default with no params: Added, descending (newest first). Each column's first
  click uses its natural direction (text A→Z, dates and size newest/largest
  first).
- Extend `list_books` and keyset pagination with direction and the new keys,
  keeping NULLs sensible (no author goes last). The `/books` API must stay
  backward compatible: existing `sort` values behave as before.
- Page tokens are bound to sort+direction. A mismatched token gives a friendly
  restart at page 1 on the web page, not a raw 400.
- `q`/`removed` survive sorting and pagination. Badges (0030) are unchanged.
- Tests for each sort key and direction, pagination under each, the default,
  aria-sort, and NULL authors. It must look good at phone width.
