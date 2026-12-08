---
id: 0027
title: Spec addendum — collections (ordered, synced, agent-editable)
owner: claude (coordinator t1b)
depends-on: —
spec: docs/specs/sync-protocol.md (new §22)
branch: task/0027-collections-spec
---

# 0027 — spec: collections

Eli, 2026-12-07: "id love a collections primitive in the library. just a simple way to group some books together. use case is, ive got these few dozen books downloaded, but i want my 'to read' list to show the next 5 or whatever ... make it so it syncs with shpindex and is modifiable via agent? so i could ask claude on the desktop, hey update my collection by removing x and adding y, etc, and itll sync down"

## What it is

A collection is a named, **ordered** list of books. The order matters, because "To Read" is a queue. A book can belong to many collections.

It is a new entity, not a reuse of `books.tags`: tags are unordered and shared across the whole tenant.

## Defaults (coordinator; owner may flip)

1. **Scope:** collections are per user, in the user's tenant, like book states. They are not shared with teammates.
2. **Ordering:** each member has a sortable position key (fractional or lexorank), so a move touches one row. Concurrent edits merge per member: last writer wins on that member's position or presence, never a whole-list overwrite.
3. **Sync:** collections and memberships ride the existing rev/change feed used for book states (§ for pull/push). Deletes are tombstones. Removing a book from a collection never removes the book. Purging a book drops its memberships.
4. **Agent:** the §21 `agent` token gets full read and write on collections. Device and `api` tokens get read and write with the `write` scope. Bulk endpoint shapes are agent-friendly: "set members to [ids…]" and "add/remove/move" ops in one request, idempotent.
5. **Limits:** 200 collections per user, 5000 members per collection, names of 1–100 characters, unique per user (case-insensitive).
6. **Residency:** membership has no effect on residency. A later option could have the agent ask "keep To Read downloaded" via §21 intents; note it as future work.

## Deliverables

- A new §22 in sync-protocol.md covering: data model and migrations sketch; REST routes with request/response JSON; change-feed integration; conflict rules; errors (add them to §15); limits; security and tenant isolation; examples of the agent requests "remove X, add Y to To Read" and "reorder".
- Avoid editing §21, because the 0026 implementation is amending it in parallel. Append §22 after §21 and only add rows to §15.
- Spec only, no code. Write a report listing the defaults and the implementation split (server API, then shpindle UI and sync).
