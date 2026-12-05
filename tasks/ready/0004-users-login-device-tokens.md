---
id: 0004
title: Users, password login and device tokens
owner: unassigned
depends-on: 0003
spec: docs/specs/sync-protocol.md §3.1, §3.2, §5 (users, devices, tokens, sync_state)
branch:
---

# 0004 — Users, login and device tokens

## Deliverables

1. **Migration + models** for `users`, `devices`, `tokens` and `sync_state`
   as in §5 (create a `sync_state` row with `head_rev=0`, `min_valid_rev=0`
   and a random `epoch` whenever a user is created). Usernames unique
   case-insensitively.
2. **`auth/passwords.py`:** Argon2id via `argon2-cffi` (new dependency;
   say so in the report).
3. **`auth/tokens.py`:** mint `bks_` + 32 random bytes base32, store
   `sha256` and 8-char prefix; look up by hash; reject revoked/expired.
4. **`current_principal` dependency** returning user, device and scopes;
   `require_scope("write")` helper; updates `tokens.last_used_at` and
   `devices.last_seen_at` at most once a minute. Errors per §15
   (`unauthenticated`, `invalid_token`, `token_revoked`, `token_expired`).
5. **Endpoints:** `POST /v1/auth/login` (creates or reuses the device as
   §3.2 describes; a supplied `device.id` that belongs to another user or
   is revoked is ignored and a new device is created), `POST /v1/auth/logout`,
   `GET /v1/me`.
6. **Login rate limit:** in-memory, 10 failures per 10 minutes per username
   and per client IP → `429 rate_limited` with `Retry-After`. Failed logins
   for unknown users still hash, to keep timing uniform.
7. **CLI** (`booksync` console script): `booksync user add <name> [--admin]`
   (prompts for the password, or reads `--password-stdin`) and
   `booksync user passwd <name>`. Document `docker compose exec app booksync
   user add …` in the README.

## Out of scope

Device listing/revocation and API tokens (0005). Admin user-management
endpoints. OIDC.

## Done when

Tests: login success/failure, device reuse, logout revokes, `/v1/me`,
revoked and expired tokens rejected, scope enforcement, rate limit, CLI user
creation (invoke the function, not a subprocess, is fine). Lint, format and
tests pass against Postgres.
