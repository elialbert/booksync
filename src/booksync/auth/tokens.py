import base64
import hashlib
import hmac
import secrets
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from booksync.errors import ApiError
from booksync.models import Device, Token, User


def auth_error(code: str) -> ApiError:
    return ApiError(
        401,
        code,
        "Unauthorized",
        "Authentication failed.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def hash_token(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


def mint_token(
    session: Session,
    *,
    user_id: UUID,
    device_id: UUID,
    kind: str = "device",
    scopes: list[str] | None = None,
    name: str | None = None,
    expires_at: datetime | None = None,
) -> tuple[str, Token]:
    """Return the secret once; only its digest and display prefix are persisted."""
    secret = "bks_" + base64.b32encode(secrets.token_bytes(32)).decode("ascii").rstrip(
        "="
    )
    token = Token(
        user_id=user_id,
        device_id=device_id,
        kind=kind,
        name=name,
        expires_at=expires_at,
        scopes=scopes if scopes is not None else ["read", "write"],
        token_hash=hash_token(secret),
        prefix=secret[:8],
    )
    session.add(token)
    return secret, token


def resolve_token(session: Session, secret: str) -> tuple[User, Device, Token]:
    digest = hash_token(secret)
    token = session.scalar(select(Token).where(Token.token_hash == digest))
    # The database lookup is indexed; any in-process digest comparison is constant-time.
    if token is None or not hmac.compare_digest(token.token_hash, digest):
        raise auth_error("invalid_token")
    user = session.get(User, token.user_id)
    device = session.scalar(
        select(Device).where(
            Device.id == token.device_id, Device.user_id == token.user_id
        )
    )
    if user is None or device is None:
        raise auth_error("invalid_token")
    if user.disabled_at is not None:
        raise auth_error("user_disabled")
    if token.revoked_at is not None or device.revoked_at is not None:
        raise auth_error("token_revoked")
    if token.expires_at is not None and token.expires_at <= datetime.now(UTC):
        raise auth_error("token_expired")
    return user, device, token
