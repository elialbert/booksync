---
id: 40
title: Web login lasts a year (persistent session cookie)
owner: claude (coordinator t1b)
depends-on: none
branch: task/40-web-login-year
---

Eli 2026-12-12: "change the shpindex login to last a year."

Today the web UI's `booksync_session` cookie is set with no `max_age` (`web/routes.py` login handler, `set_cookie(request, response, SESSION_COOKIE, result.token)`). That makes it a browser-session cookie, so closing the browser (or iOS evicting Safari) logs you out. The server-side login token has no expiry. App/device tokens from `auth/login.py` also have no expiry. Verify both on origin/main, and report if anything does expire.

## Do
1. Give the session cookie `max_age` of 365 days (a named constant next to `DEVICE_COOKIE_MAX_AGE` in `web/session.py`).
2. Sliding renewal: when an authenticated web request comes in and the cookie was set more than ~1 day ago (or simply on each authenticated page load, throttled), re-set it so the year counts from last use. Keep it cheap: no extra DB write per request beyond the existing throttled last-used bookkeeping.
3. Logout and token revocation still end the session right away (the server-side token check is unchanged).
4. If any login path (web or API/app) does put an expiry on its token, make it ≥ 365 days. Never shorten anything.
5. Tests: the login response sets `Max-Age` ≈ 365 days on `booksync_session`; renewal re-sets it; logout clears it; a revoked token is still rejected with the long-lived cookie.

## Acceptance
- [ ] Tests above, all green; full suite green.
- [ ] Report says what (if anything) expired before, besides the browser-session cookie.
