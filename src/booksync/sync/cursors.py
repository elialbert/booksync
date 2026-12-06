"""Opaque change-feed cursors (§7.2 own feed, §7.4 teammate feed).

Own cursors are `i|s:<epoch>:<tenant_id>:<rev>`; teammate cursors are
`ti:<epoch>:<tenant_id>:<reseed>:<rev>` and
`ts:<epoch>:<tenant_id>:<reseed>:<snapshot_head_rev>:<rev>`. Each feed rejects
the other's cursors with 400.
"""

import base64
import binascii
from dataclasses import dataclass
from uuid import UUID

from booksync.errors import ApiError


@dataclass(frozen=True)
class Cursor:
    kind: str
    epoch: str
    # None only for a legacy pre-tenant 3-part cursor, which is always stale.
    tenant_id: UUID | None
    rev: int


@dataclass(frozen=True)
class TeamCursor:
    kind: str
    epoch: str
    tenant_id: UUID
    reseed: int
    rev: int
    snapshot_head: int | None = None


def _encode(*parts: object) -> str:
    raw = ":".join(str(part) for part in parts)
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def encode_cursor(kind: str, epoch: str, tenant_id: UUID, rev: int) -> str:
    return _encode(kind, epoch, tenant_id, rev)


def encode_team_cursor(
    kind: str,
    epoch: str,
    tenant_id: UUID,
    reseed: int,
    rev: int,
    snapshot_head: int | None = None,
) -> str:
    if kind == "ts":
        return _encode(kind, epoch, tenant_id, reseed, snapshot_head, rev)
    return _encode(kind, epoch, tenant_id, reseed, rev)


def _invalid() -> ApiError:
    return ApiError(400, "bad_request", "Bad request", "Invalid sync cursor")


def _parts(value: str) -> list[str]:
    raw = base64.b64decode(
        value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
    )
    parts = raw.decode().split(":")
    if len(parts) < 3 or not parts[1]:
        raise ValueError
    return parts


def _number(value: str) -> int:
    if not value.isascii() or not value.isdecimal():
        raise ValueError
    return int(value)


def _tenant(value: str) -> UUID:
    # Only the canonical form, so a cursor has exactly one encoding.
    tenant = UUID(value)
    if str(tenant) != value:
        raise ValueError
    return tenant


def decode_cursor(value: str) -> Cursor:
    """Decode an own-feed cursor; teammate and malformed cursors are 400."""
    try:
        parts = _parts(value)
        kind = parts[0]
        if kind not in {"i", "s"}:
            raise ValueError
        if len(parts) == 3:
            return Cursor(kind, parts[1], None, _number(parts[2]))
        if len(parts) != 4:
            raise ValueError
        return Cursor(kind, parts[1], _tenant(parts[2]), _number(parts[3]))
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise _invalid() from exc


def decode_team_cursor(value: str) -> TeamCursor:
    """Decode a teammate-feed cursor; own-feed and malformed cursors are 400."""
    try:
        parts = _parts(value)
        kind = parts[0]
        if kind == "ti" and len(parts) == 5:
            snapshot_head = None
        elif kind == "ts" and len(parts) == 6:
            snapshot_head = _number(parts[4])
        else:
            raise ValueError
        return TeamCursor(
            kind,
            parts[1],
            _tenant(parts[2]),
            _number(parts[3]),
            _number(parts[-1]),
            snapshot_head,
        )
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise _invalid() from exc


def expired(reason: str) -> ApiError:
    return ApiError(
        410, "cursor_expired", "Cursor expired", "Perform a full resync", reason=reason
    )


def validate_cursor(
    cursor: Cursor, epoch: str, tenant_id: UUID, head_rev: int, min_valid_rev: int
) -> None:
    """§7.2's checks, in order."""
    if cursor.tenant_id is None:
        raise expired("epoch_changed")
    stale = cursor.epoch != epoch or cursor.rev > head_rev
    if cursor.tenant_id != tenant_id:
        raise expired("tenant_and_epoch_changed" if stale else "tenant_changed")
    if stale:
        raise expired("epoch_changed")
    if cursor.kind == "i" and cursor.rev < min_valid_rev:
        raise expired("pruned")


def validate_team_cursor(
    cursor: TeamCursor,
    epoch: str,
    tenant_id: UUID,
    reseed: int,
    head_rev: int,
    min_valid_rev: int,
) -> None:
    """§7.4's checks, in order."""
    if (
        cursor.epoch != epoch
        or cursor.rev > head_rev
        or (cursor.snapshot_head is not None and cursor.snapshot_head > head_rev)
    ):
        raise expired("epoch_changed")
    if cursor.tenant_id != tenant_id or cursor.reseed != reseed:
        raise expired("team_changed")
    floor = cursor.rev if cursor.kind == "ti" else cursor.snapshot_head
    if floor < min_valid_rev:
        raise expired("pruned")
