---
id: 0020
title: Ink annotations (translucent page drawings)
owner: codex (coordinator t1b)
depends-on: none
spec: docs/specs/sync-protocol.md §5 (annotations, ink payload), §6 (ink anchor locators), §7.2, §7.3, §7.4, §8, §9, §11, §18 (Q22–Q26)
branch: task/0020-ink-annotations
---

# 0020 — Ink annotations

Add the `"ink"` annotation kind to booksync so clients can sync finger-drawn,
translucent highlighter ink anchored to a book page using the same revision
counter, tombstones, tenant isolation, and read-only teammate visibility as
highlights.

## Deliverables

1. **Model + Alembic migration (`0011_ink_annotations.py`).**
   - Update `Annotation` in `src/booksync/models/annotations.py`:
     - Extend `CheckConstraint` `kind` to `kind IN ('highlight', 'note', 'bookmark', 'ink')`.
     - Add nullable columns `strokes` (`JSONB(none_as_null=True)`), `opacity` (`Double`),
       `width` (`Double`), and `layout` (`JSONB(none_as_null=True)`).
   - Write migration `migrations/versions/0011_ink_annotations.py`:
     - Upgrade adds the four nullable columns and updates the `kind` check constraint.
     - Downgrade aborts with a clear error if any `kind = 'ink'` rows exist, then
       restores the 3-kind check constraint and drops the four columns.

2. **Wire shape and validation (§5, §6, §7.3).**
   - Add `"strokes"`, `"opacity"`, `"width"`, `"layout"` to `ANNOTATION_FIELDS` in
     `src/booksync/sync/entities.py` so `annotation_entity()`, `rest_annotation()`,
     delete tombstoning (`edits.py`), book purge (`purge.py`), and team leave
     (`tenants.py`) all serialize and null them automatically.
   - Extend `AnnotationFields` and `annotation_patch()` in `src/booksync/sync/edits.py`:
     - Allow `kind = "ink"` (immutable after creation, `immutable_field`).
     - Enforce per-kind fields (§5 table): `ink` allows `color`, `strokes`,
       `opacity`, `width`, `layout` (plus `locator`, `file_sha256`, `client_data`,
       `client_created_at`) and rejects `style`, `note`, `title`; `highlight`,
       `note`, and `bookmark` reject `strokes`, `opacity`, `width`, `layout`.
     - On `ink` create: require `locator` (§6 validation — MUST include `href`
       **and** `locations.progression` in `[0, 1]`; reject missing/invalid
       `locations.progression` on `ink` create or update with `422 invalid_locator`;
       `locations.position` and `locations.totalProgression` are optional and
       validated when present; `text.highlight` is not required), `color`
       (non-empty string ≤ 32 chars), `strokes`, `width`, and `layout`; default
       `opacity` to `0.35` when omitted.
     - Validate `strokes`: non-empty JSON array of strokes; each stroke is a flat
       array of even length ≥ 2 containing strict `int`s (reject `bool` and `float`)
       in `[0, 10000]`; total point count `sum(len(s) // 2)` in `1..4000`; compact
       UTF-8 JSON byte length ≤ `65536` bytes (64 KiB defensive cap; note the
       largest valid 4000-point compact encoding is 56,001 bytes). Reject empty
       `strokes` (`[]`) — erasing the last stroke must delete the annotation.
     - Validate `opacity`: finite number (reject `bool`, `NaN`, `Inf`) in `(0, 1]`.
     - Validate `width`: finite number (reject `bool`, `NaN`, `Inf`) in `(0, 0.25]`.
     - Validate `layout`: JSON object ≤ 1 KiB with exact keys `aspect_ratio`
       (finite number in `(0.1, 10.0)`), `font_size` (finite number in `(0, 1000]`),
       and `layout_id` (non-empty string ≤ 128 chars); reject unknown keys with
       `unknown_field`.
     - Reject invalid or oversize payloads with the standard error model
       (`422 validation_failed` / `unknown_field` / `invalid_locator` /
       `immutable_field` on REST; `status: "rejected"` with problem object on push).

3. **Change feed push/pull, whole-record conflict rule, and tombstones (§7.2, §7.3, §8, §9).**
   - `POST /v1/sync/push` (`annotation/upsert`, `annotation/delete`) and
     `GET /v1/sync/changes` carry `ink` annotations using the shared revision
     counter and §7.2 wire shape.
   - Implement whole-record atomic concurrency for `ink` in
     `src/booksync/sync/rules.py` and `src/booksync/sync/edits.py` (§8):
     - No stroke-level merge and no partial-field application across concurrent
       `ink` edits.
     - An update to an existing `ink` row is concurrent if **any** entry in
       `row.field_meta` has `rev > base_rev` and `device != device_id`.
     - When concurrent and any incoming field differs from the stored row, write
       nothing (no `rev` allocated, even for incoming fields untouched by the
       other device or equal to the server) and return `status: "conflict"` with
       the unchanged server `entity` and every differing incoming field in
       `conflicts` (§7.3, §8).
     - Non-concurrent updates (including same-device updates per §8 and REST
       `PATCH` without `If-Match`) write the replacement fields together and
       update `field_meta` (`applied`, new `rev`).
   - Deleting an `ink` annotation (`annotation/delete` or `DELETE /v1/annotations/{id}`),
     purging its book, or removing the user from a team produces a payload-free
     tombstone with `strokes`, `opacity`, `width`, `layout`, and all other payload
     columns nulled (`deleted: true`), pruned identically under §9.

4. **Teammate feed and team REST (§7.4, §11).**
   - Update `team_annotation_data()` in `src/booksync/team.py` to include
     `strokes`, `opacity`, `width`, and `layout` (continuing to omit
     `created_device_id` and `client_data`).
   - Update `Kind` in `src/booksync/api/team.py` to accept `"ink"` for
     `GET /v1/books/{id}/team/annotations?kind=ink`.
   - Ensure `GET /v1/team/changes` emits eligible teammates' live and tombstoned
     `ink` annotations as `team_annotation` and respects `share_with_team`,
     `disabled_at`, and `team_visibility_tombstones` identically to highlights.

5. **Annotation REST API (§11).**
   - Update `Kind` in `src/booksync/api/annotations.py` to accept `"ink"` for
     `GET /v1/books/{id}/annotations?kind=ink`.
   - `POST /v1/books/{id}/annotations`, `GET/PATCH/DELETE /v1/annotations/{id}`,
     and `GET /v1/annotations` handle `ink`: `PATCH` runs through the shared §8
     whole-record concurrency rule with `If-Match: "<rev>"` as `base_rev`
     (omitted → LWW; stale `If-Match` after another device's edit with any
     differing field → `409 precondition_failed` writing nothing; stale
     `If-Match` from the same device succeeds under §8's same-device exemption).
   - Update `?format=markdown` export in `src/booksync/library/annotations.py` so
     `ink` renders cleanly (e.g., color, stroke count, and `locator['href']`)
     without errors.

6. **Tests.**
   - Migration upgrade/downgrade test (including downgrade refusal when an `ink`
     row exists).
   - Push + pull + REST CRUD round-trips for `ink`: create with default `opacity`
     (`0.35`), create with explicit `opacity`, list/filter `?kind=ink`, reading
     order via `total_progression`, `?format=markdown`, replace strokes (eraser),
     delete (tombstone).
   - Validation tests: 4000-point maximum valid compact encoding (4000
     singleton strokes of `[10000,10000]` = 56,001 bytes) accepted vs.
     4001-point rejected; 64 KiB (`65536` bytes) defensive byte-cap rejection
     via an oversized payload (e.g. >64 KiB malformed/oversized `strokes`) plus
     an isolated unit test of the byte-limit validator; coordinate bounds
     (`0`/`10000` ok; `-1`, `10001`, float, bool, odd-length stroke, empty
     stroke, `strokes: []` rejected); `opacity` and `width` bounds; `layout`
     bounds and unknown key → `unknown_field`; disallowed cross-kind fields;
     immutable `kind`/`book_id`/`client_created_at`; `ink` anchor locator
     validation (`href` + `locations.progression` accepted with/without
     `position` and `totalProgression`; `href`-only locator missing
     `locations.progression` rejected with `invalid_locator` on both REST and
     push).
   - Whole-record conflict tests: concurrent edits on disjoint fields (`color`
     vs. `strokes`) and mixed-field ops (e.g. differing `color` + unchanged
     `opacity`) from two devices → entire second op returns `conflict` with
     unchanged server `entity`, unchanged `rev`, nothing written, and
     `conflicts` listing only the differing field(s); REST `PATCH` with stale
     `If-Match` from **another device** (including on a disjoint field) →
     `409 precondition_failed` with unchanged server row; REST `PATCH` with
     stale `If-Match` from the **same device** → `200 OK` (applies under §8's
     same-device exemption); REST `PATCH` without `If-Match` → `200 OK` (LWW);
     `annotation/delete` wins over concurrent edit.
   - Tombstone tests: delete, book purge, and team leave null `strokes`, `opacity`,
     `width`, `layout` and emit payload-free tombstones; tombstone pruning cleans
     them up.
   - Teammate & tenant tests: `GET /v1/team/changes` and
     `GET /v1/books/{id}/team/annotations?kind=ink` expose eligible teammate `ink`
     without `client_data`/`created_device_id`, evict on `share_with_team=false`
     or `disabled_at`, and enforce tenant isolation.

## Acceptance criteria

- All existing and new unit/Postgres tests pass (`uv run pytest`).
- `uv run ruff check . && uv run ruff format --check .` passes cleanly.
- `ink` annotations round-trip identically across push/pull, teammate feed, and
  REST endpoints with full validation, whole-record conflict semantics, and
  payload-free tombstones.

## Out of scope

- Web UI rendering or listing of `ink` annotations (deferred per §18 Q26).
- iOS client (`shpindle`) changes (tracked separately in `vreader` task 0023).
- Per-stroke colors/widths, stroke-level CRDT/merging, or Apple Pencil pressure/tilt
  metadata.
