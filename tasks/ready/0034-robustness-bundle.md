---
id: 0034
title: Robustness bundle (NUL tag 422, IPv4-mapped rate limit, book_states index, nullable file)
owner: claude-sonnet (coordinator t1b)
depends-on: none
branch: task/0034-robustness-bundle
---

# 0034 Small robustness fixes from review follow-ups

## Work
1. `/v1/books?tag=` (and any other string query filter that reaches Postgres) containing a NUL
   byte currently returns 500. Return 422 with the usual error shape instead.
2. Rate limiting (src/booksync/auth/rate_limit.py, ~line 79): IPv4-mapped IPv6 client addresses
   (`::ffff:a.b.c.d`) are bucketed by /64, so every IPv4 client seen that way shares one budget.
   Convert via `ip_address(...).ipv4_mapped` and bucket them as the IPv4 address.
3. Add an index on `book_states(book_id)` with an Alembic migration (check whether an existing
   composite index already leads with book_id; if so, skip it and say so in the report).
4. A book with no EPUB serializes `file: null`. Spec `docs/specs/sync-protocol.md` §6 does not
   allow a null `file`. Update the spec to say `file` (and `search_index`) may be null. No server
   behaviour change beyond that.

## Tests
- NUL in tag filter → 422 (not 500).
- `::ffff:1.2.3.4` and `::ffff:1.2.3.5` get separate budgets; `::ffff:1.2.3.4` and `1.2.3.4` share one.
- Migration upgrade/downgrade runs (existing migration test pattern).
