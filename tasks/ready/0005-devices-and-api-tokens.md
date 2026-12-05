---
id: 0005
title: Device and API-token management
owner: unassigned
depends-on: 0004
spec: docs/specs/sync-protocol.md §3.3, §3.4
branch:
---

# 0005 — Devices and API tokens

## Deliverables

1. `GET /v1/devices` (with `current: true` for the caller's device),
   `PATCH /v1/devices/{id}` (rename), `DELETE /v1/devices/{id}` (sets
   `revoked_at` on the device and all its tokens). Revoking your own
   current device is allowed and logs you out.
2. `POST /v1/tokens` (scope `write`): creates an `api` token bound to a new
   device with `platform: "agent"` and the token name; requested scopes
   must be a subset of the caller's and default to `["read"]`; optional
   `expires_at`. Secret returned once. `GET /v1/tokens` lists without
   secrets; `DELETE /v1/tokens/{id}` revokes.
3. CLI `booksync token add <user> <name> [--scope read --scope write]
   [--expires-days N]` prints the secret.
4. All of these return 404 for another user's ids.

## Out of scope

`admin` scope endpoints, token rotation.

## Done when

Tests cover list/rename/revoke, revoked device's tokens rejected, API token
scopes (a `read` token gets `403 insufficient_scope` on a write endpoint;
use `PATCH /v1/devices` as the probe), cross-user 404s, CLI token. Lint,
format and tests pass against Postgres.
