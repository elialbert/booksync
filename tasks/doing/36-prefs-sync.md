---
id: 0036
title: Sync user preferences (spec + server)
owner: claude-opus (coordinator t1b)
depends-on: none
branch: task/36-prefs-sync
spec: docs/specs/sync-protocol.md (new section 23)
---

# 0036 Preferences sync: spec and server

The owner wants every user preference stored on shpindex and synced between that user's devices.
This task covers the spec section and the server. The iOS app work comes in a later shpindle task.

## Owner decisions (2026-12-10)
- **Scope:** per person only. There are no team or shared defaults, and a user never sees another user's prefs.
- **Size/layout keys** (font size, margins, line/paragraph spacing, page layout and similar) are stored
  **per device type** (`phone`, `tablet`, open-ended for later types). All phones share one set and all tablets share another.
- **Every other key** (theme, font family, TTS voice/rate, gestures, library sort/filter, auto-download, ...)
  is shared across all of the user's devices.
- **Never synced:** keep-awake and screen brightness. The spec lists them as client-local, and the server rejects them.
- **Applying pulled prefs is client behaviour.** Clients apply them on next open/foreground, never mid-read.
  Say so in the spec; the server does not enforce it.

## Work
1. Spec section 23 "User preferences":
   - Data model: a per-user document of key → JSON value, with scope `global` or `device_type:<t>`.
   - Endpoints: GET the whole set (optionally `since` a version); PATCH a set of keys with per-key or
     document versioning. Use the existing If-Match/ETag/409 conventions. Choose per-key last-writer-wins
     with server versions if that fits the spec's existing patterns, and justify the choice.
   - Key names: dotted and namespaced (`reader.theme`, `reader.font_size`, ...). Unknown keys are allowed
     so new app versions can add prefs without a server change. Values are bounded: key length, value
     size (for example 4 KB) and key count per user (for example 512), as named constants.
   - Which keys are device-type scoped: the client decides, and the spec gives a recommended list.
     The server stores whatever scope the client sends.
   - The never-sync keys and how the server rejects them (422).
   - How prefs appear in the existing pull/changes feed, if the protocol has one, so a device learns of changes cheaply.
   - Deleting a key (reset to default).
2. Server: migration, models, routes and auth (strictly the caller's own user), wired into the changes feed if one exists.
3. Tests: own-user isolation (user B can't read or write A's prefs); a global versus a device-type scoped
   value on the same key; version conflict returns 409 with the current value; limits return 422;
   never-sync keys return 422; key delete; incremental fetch `since`.

## Gates
Full pytest passes; ruff is clean; the spec section is complete enough for an app task to be written from it alone.
