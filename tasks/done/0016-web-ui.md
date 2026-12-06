---
id: 0016
title: Basic web UI for managing your library and data
owner: claude
depends-on: 0015 (merged)
spec: docs/specs/sync-protocol.md §3 (identities, auth, token kinds), §5 (data model), §10–§11 (books, library and annotation REST), §15 (errors)
branch: task/0016-web-ui
---

# 0016 — Basic web UI

Owner request (Eli, 2026-12-06): "lets add a very basic gui view just for
managing data". Eli and Sara (two users on the same tenant) must both be able
to log in with their normal booksync username and password.

## Wanted

A small server-rendered web UI under `/web/` (FastAPI + Jinja2 templates,
plain HTML + minimal CSS, no JS framework; a few lines of vanilla JS at most).

1. **Login / logout.** Username + password form. Success creates a `device`
   token for a device with `platform: "web"` (reuse the device across logins
   from the same browser if practical) and stores it in an `HttpOnly`,
   `SameSite=Lax`, `Secure`-when-HTTPS cookie. Logout revokes that token.
   Disabled users cannot log in. Reuse the existing login rate limiting.
2. **Library** (the user's tenant): list books (title, author, size, added),
   with search box using the existing search; book detail page with cover,
   metadata, edit form for title/author (and whatever fields the REST PATCH
   allows), download link, upload form (simple non-resumable upload is fine,
   reuse the existing upload path), remove (reversible) and purge (with a
   confirm step). Follow the same rules and permission checks as the REST API
   (call the same service functions; do not duplicate business logic).
3. **My annotations**: list highlights/notes/bookmarks per book, delete one.
4. **My reading positions**: per book, read-only.
5. **Devices & tokens**: list, revoke a token, rename/remove a device; create an
   API token (show the secret once).
6. **Team**: read-only list of tenant members; toggle my `share_with_team`.

Writes go through the same code paths as the REST API so the change feed,
revs and tombstones stay correct and phones receive the changes.

## Security

- CSRF protection on every POST form (per-session token in a hidden field,
  checked server-side; SameSite alone is not enough).
- Every page scoped to the logged-in user's tenant exactly like the REST API;
  no cross-tenant access. No user/tenant management in the UI (stays CLI-only, §3.1).
- Escape all user content (Jinja autoescape on).

## Spec

Add a short section to `docs/specs/sync-protocol.md` describing the web UI's
auth (cookie-held `device` token, `platform: "web"`, CSRF) and that it is a
thin client of the existing service layer. Mark design choices owner-may-flip.

## Done when

- Tests (pytest, TestClient) cover login/logout, cookie flags, CSRF rejection,
  tenant isolation (user from tenant B cannot see A's books), disabled user,
  and at least one write per area (edit book, delete annotation, revoke token,
  toggle share_with_team) producing the same change-feed effects as the REST API.
- ruff + full pytest pass.
- README: how to open the UI.
