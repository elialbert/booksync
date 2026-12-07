# 0024 — small server fixes (follow-ups)

Owner: codex. Source: coordinator NOTES (PR #28 agy review, desktop deploy, 0018 Opus re-review).

## Deliverables
1. **Book hub query (PR #28 P2):** `/web/books/{book_id}` must not fetch every annotation then filter/count in Python. Compute per-kind counts with a `GROUP BY kind` query, pass `kind` into `annotations()`, and bound the list (keyset pagination or a sensible cap with a "more" link, consistent with `/web/annotations`). Only render ink previews for rows actually shown.
2. **Empty library (P3):** `library_reading_data` returns early when `book_ids` is empty (no `IN ()` queries).
3. **Defensive ink preview (P3):** `ink_preview` tolerates malformed `strokes` (odd-length, non-numeric) — skip bad strokes, never raise.
4. **`/web/` redirect behind TLS proxy:** `/web/` currently redirects to an `http://` URL behind the tailscale TLS proxy (Starlette redirect_slashes; uvicorn runs with `--no-proxy-headers`). Make `/web/` serve or redirect with a relative/path-only Location so the scheme is preserved. Add a test.
5. **Converter restart (0018 N1):** converter service in compose gets `restart: unless-stopped`.
6. **Converter concurrency (0018 N2):** clamp `BOOKSYNC_CONVERT_CONCURRENCY` to 1 (log a warning if set higher) and document why (a compromised parser could see other queued jobs).

## Acceptance
- Tests for 1–4 (query count/bounding, empty input, malformed strokes, redirect Location has no scheme/host or keeps https).
- Team/tenant visibility unchanged; existing tests pass. No schema changes.
