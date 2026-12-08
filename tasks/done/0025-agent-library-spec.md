---
id: 0025
title: Spec addendum — agent-managed device library (desired state + agent token)
owner: codex (coordinator t1b)
depends-on: —
spec: docs/specs/sync-protocol.md (new section)
branch: task/0025-agent-library-spec
---

# 0025 — spec: an agent manages the library on the phone

Spec-only task (no code). Write a new section of `docs/specs/sync-protocol.md`
(and update its table of contents / version notes) describing how an owner's
AI agent uses shpindex to manage which books are on a given device.

Owner's request: "my agent should be able to use shpindex to manage the library on my phone - like, remove these books, or download these, etc".
Owner's decisions: "remove just off the phone. and agent should see and manage anything. and sync when app opens for now".

## Must cover
1. **Desired device library state**, not a command queue: per (device, book) a
   desired state `pinned` (must be on device) / `evicted` (must not be on
   device) / unset (user's choice). Idempotent; survives the device being offline.
   Evict removes only the file from the phone; the server copy and all
   annotations (positions, highlights, notes, ink) stay.
2. **Device reporting**: the device reports what it actually holds and the
   outcome per book (downloaded, evicted, failed + reason, skipped because
   local-only/unsynced data would be lost). Server keeps a short activity log.
3. **Reconcile on app open/foreground** (no push for now); ordering vs the
   existing sync cycle; conflict rule when the user manually downloads/deletes
   a book the agent pinned/evicted (spell out who wins; recommend newest
   intent wins, recorded with actor = user|agent).
4. **Agent token**: a separate token kind created by the account owner (web UI
   or API), scoped to that one account; can read and manage everything the
   owner's own client can (books, progress, highlights, notes, ink, device
   library state); cannot manage accounts, tokens, server admin or other
   tenants. Revocable; listed with last-used time; stored hashed; never logged.
   Rate limits.
5. **Endpoints**: request/response shapes and error codes, in the style of the
   existing sections: list devices; list a device's library with on-device
   status; bulk set desired state (by book ids, per-item results); read the
   activity log; device side: pull desired state + post report.
6. **Security notes**: tenant isolation, token storage, audit, and what an
   agent token must never be able to do.
7. A short "agent wrapper" note: a CLI or MCP server on top of these
   endpoints is a later task; list the operations it would expose.

Keep consistent with existing conventions (auth, error model, client
obligations, device ids). Mark small open choices as "owner-may-flip" defaults.

Done when: the section is complete, consistent with the rest of the spec,
and the PR touches only docs/ and this task file.
