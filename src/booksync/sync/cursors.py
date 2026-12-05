import base64
import binascii
from dataclasses import dataclass

from booksync.errors import ApiError


@dataclass(frozen=True)
class Cursor:
    kind: str
    epoch: str
    rev: int


def encode_cursor(kind: str, epoch: str, rev: int) -> str:
    return (
        base64.urlsafe_b64encode(f"{kind}:{epoch}:{rev}".encode()).decode().rstrip("=")
    )


def decode_cursor(value: str) -> Cursor:
    try:
        raw = base64.b64decode(
            value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
        )
        kind, epoch, revision = raw.decode().split(":")
        if (
            kind not in {"i", "s"}
            or not epoch
            or not revision.isascii()
            or not revision.isdecimal()
        ):
            raise ValueError
        return Cursor(kind, epoch, int(revision))
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise ApiError(
            400, "bad_request", "Bad request", "Invalid sync cursor"
        ) from exc


def expired(reason: str) -> ApiError:
    return ApiError(
        410, "cursor_expired", "Cursor expired", "Perform a full resync", reason=reason
    )


def validate_cursor(
    cursor: Cursor, epoch: str, head_rev: int, min_valid_rev: int
) -> None:
    if cursor.epoch != epoch or cursor.rev > head_rev:
        raise expired("epoch_changed")
    if cursor.kind == "i" and cursor.rev < min_valid_rev:
        raise expired("pruned")
