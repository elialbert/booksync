---
id: 37
title: Agent CLI for the device library (spec §21.9)
owner: claude (coordinator t1b)
depends-on: none
branch: task/37-agent-cli
---

# 37 Agent CLI for the device library

## Goal
Eli (2026-12-11), after the first real use of the agent API was done by hand with raw
HTTP and IDs looked up in Postgres: "update the api to be easier to use?" The routes are
fine. Build the thin wrapper that spec §21.9 plans, as a CLI shipped in this repo.
No server, schema or protocol changes.

## Scope
1. **Packaging.** Its own console script (suggested `shpindex-agent`), separate from the admin
   `booksync` CLI: it must run on a machine with no database or server settings. Standard
   library or httpx only, and importing it must not import server modules.
2. **Auth and config.** `SHPINDEX_URL`; the token comes from the file in `SHPINDEX_TOKEN_FILE`
   (default `~/.config/shpindex/agent-token`) or from `SHPINDEX_TOKEN`. Never print or log the
   token, including in errors and `--verbose`. Refuse plain http except to loopback, and do not
   send the token across a redirect to another origin. Warn when the token file is readable by others.
3. **Commands** (human-readable by default, `--json` on all):
   - `devices`: name, platform, supported, last report.
   - `library [--device]`: pinned, evicted and on-device books, with titles from `/v1/books`.
   - `pin`, `evict`, `clear`: take book IDs or titles. Titles resolve through `GET /v1/books?q=`.
     An ambiguous or missing title lists candidates and stops before anything is sent for the
     whole command; never guess. Fetch epoch and tenant, send `base_rev` from that read, send an
     idempotency key as the spec requires, and print applied / conflict / gone / rejected per item.
   - `status` / `activity`: "pending until app foreground" until a matching device report
     arrives, then the outcome and reason.
   - `--device` accepts a name, unique prefix or ID. Default: the only supported iOS device;
     with more than one, list them and stop.
4. **Paging, limits, errors.** Follow the paging and restart rules of §21.4, split batches at
   100 items, respect 429 `Retry-After` with a bounded wait, and map errors to short messages.
   Conflicts are reported, not retried automatically. Exit codes: 0 all applied, 1 some items
   not applied, 2 usage, config or network error. Document them.
5. Nothing beyond §21.9: no command queue, no impersonating phone reports, no token
   administration, no `DELETE /books`.
6. **Docs.** A short README or docs page: creating the token (owner flow), config, one example
   per command, and the note that evict removes a book from the phone, not from the library.

## Gates
- Unit tests for title resolution (exact, ambiguous, missing), device defaulting, per-item
  outcomes, exit codes, batch splitting, paging restart, redirect and http refusal, and that
  the token never appears in output.
- Integration tests run the CLI against the real app in the test suite, including two tenants
  that own a book with the same title: only the caller's copy is ever resolved.
- ruff, mypy or whatever AGENTS.md requires, and full pytest are green.

## Report
Example output of each command (from tests or a throwaway local stack, no real data or tokens).
