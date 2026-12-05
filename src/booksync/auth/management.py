"""User-scoped device and credential management; callers commit mutations."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from booksync.api.schemas.credentials import TokenCreate
from booksync.auth.tokens import mint_token
from booksync.errors import ApiError
from booksync.models import Device, Token


def get_device(session: Session, user_id: UUID, device_id: UUID) -> Device:
    device = session.scalar(
        select(Device).where(Device.id == device_id, Device.user_id == user_id)
    )
    if device is None:
        raise ApiError(404, "not_found", "Not found", "Device not found.")
    return device


def revoke_device(session: Session, user_id: UUID, device_id: UUID) -> None:
    device = get_device(session, user_id, device_id)
    now = datetime.now(UTC)
    if device.revoked_at is None:
        device.revoked_at = now
    session.execute(
        update(Token)
        .where(
            Token.user_id == user_id,
            Token.device_id == device_id,
            Token.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )


def revoke_token(session: Session, user_id: UUID, token_id: UUID) -> None:
    token = session.scalar(
        select(Token).where(Token.id == token_id, Token.user_id == user_id)
    )
    if token is None:
        raise ApiError(404, "not_found", "Not found", "Token not found.")
    if token.revoked_at is None:
        token.revoked_at = datetime.now(UTC)


def create_api_token(
    session: Session, user_id: UUID, data: TokenCreate
) -> tuple[str, Token]:
    device = Device(user_id=user_id, name=data.name, platform="agent")
    session.add(device)
    session.flush()
    secret, token = mint_token(
        session,
        user_id=user_id,
        device_id=device.id,
        kind="api",
        name=data.name,
        scopes=list(dict.fromkeys(data.scopes)),
        expires_at=data.expires_at,
    )
    session.flush()
    return secret, token
