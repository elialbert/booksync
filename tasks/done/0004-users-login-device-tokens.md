---
id: 0004
title: Users, password login and device tokens
owner: codex
depends-on: 0003
spec: docs/specs/sync-protocol.md §3.1, §3.2, §5 (users, devices, tokens, sync_state)
branch: task/0004-users-login-device-tokens
---

# 0004 — Users, login and device tokens

## Deliverables

1. **Migration + models** for `users`, `devices`, `tokens` and `sync_state`
   as in §5. `sync_state` is one server-wide row (`id = 1`), not one per
   user: the migration inserts it with `head_rev=0`, `min_valid_rev=0` and a
   random `epoch`. Extend 0003's truncate-after-each-test fixture to re-seed
   that row (fresh epoch), since truncation removes it. Usernames unique
   case-insensitively. No `is_admin` column; v1 has no user-management API.
   UUID inputs (e.g. `device.id`) are accepted in any case.
2. **`auth/passwords.py`:** Argon2id via `argon2-cffi` (new dependency;
   say so in the report).
3. **`auth/tokens.py`:** mint `bks_` + 32 random bytes base32, store
   `sha256` and 8-char prefix; look up by hash; reject revoked/expired.
4. **`current_principal` dependency** returning user, device, token kind
   and scopes; rejects users with `disabled_at` set (`401 user_disabled`);
   `require_scope("write")` helper; updates `tokens.last_used_at` and
   `devices.last_seen_at` at most once a minute. Errors per §15
   (`unauthenticated`, `invalid_token`, `token_revoked`, `token_expired`).
5. **Endpoints:** `POST /v1/auth/login` (creates or reuses the device as
   §3.2 describes; a supplied `device.id` that belongs to another user or
   is revoked is ignored and a new device is created), `POST /v1/auth/logout`,
   `GET /v1/me`.
6. **Login rate limit:** in-memory, 10 failures per 10 minutes per username
   and per client IP → `429 rate_limited` with `Retry-After`. The map is
   bounded (evict oldest). Client IP comes from `X-Forwarded-For` only when
   the peer address is in the new `BOOKSYNC_TRUSTED_PROXIES` setting (list
   of IPs/CIDRs, default empty); document this for reverse-proxy setups.
   Failed logins for unknown or disabled users still hash, to keep timing
   uniform; a disabled user gets `invalid_credentials`.
7. **CLI** (`booksync` console script): `booksync user add <name>`
   (prompts for the password, or reads `--password-stdin`),
   `booksync user passwd <name>` and `booksync user disable|enable <name>`. Document `docker compose exec app booksync
   user add …` in the README.

## Out of scope

Device listing/revocation and API tokens (0005). User-management
endpoints and an `admin` scope (§13, later). OIDC.

## Done when

Tests: the `sync_state` row exists after migration and after a test's
truncation, login success/failure, device reuse, logout revokes, `/v1/me`,
revoked and expired tokens rejected, disabled user rejected at login and on
an existing token, scope enforcement, rate limit (incl. trusted-proxy and
untrusted `X-Forwarded-For`), CLI user
creation (invoke the function, not a subprocess, is fine). Lint, format and
tests pass against Postgres.
