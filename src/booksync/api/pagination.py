import base64
import binascii
import json
import re
from typing import Any

from pydantic import BaseModel

from booksync.errors import ApiError


class Page[T](BaseModel):
    items: list[T]
    next_page_token: str | None = None


def encode_page_token(value: dict[str, Any]) -> str:
    """Tokens are opaque to clients, but are not signed or authorization proofs."""
    payload = json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _reject_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def decode_page_token(token: str) -> dict[str, Any]:
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", token):
            raise ValueError("Invalid base64")
        payload = base64.b64decode(
            token + "=" * (-len(token) % 4), altchars=b"-_", validate=True
        )
        value = json.loads(payload.decode("utf-8"), parse_constant=_reject_constant)
        if not isinstance(value, dict):
            raise ValueError("Expected an object")
        return value
    except (ValueError, binascii.Error, RecursionError) as error:
        raise ApiError(
            400,
            "bad_request",
            "Bad request",
            "Invalid page token.",
            errors=[{"path": "page_token", "code": "invalid"}],
        ) from error
