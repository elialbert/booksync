"""User-scoped device and credential management; callers commit mutations."""

import logging
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from booksync.api.schemas.credentials import TokenCreate
from booksync.auth.tokens import mint_token
from booksync.errors import ApiError
from booksync.models import Device, Token

logger = logging.getLogger(__name__)


def get_device(session: Session, user_id: UUID, device_id: UUID) -> Device:
    device = session.scalar(
        select(Device).where(Device.id == device_id, Device.user_id == user_id)
    )
    if device is None:
        raise ApiError(404, "not_found", "Not found", "Device not found.")
    return device


def revoke_device(session: Session, user_id: UUID, device_id: UUID) -> None:
    device = get_device(session, user_id, device_id)
    # Auth bookkeeping and report writers take a token lock before updating
    # their device. Acquire every affected token first, in a stable order, so
    # revocation cannot hold the device while waiting for a writer's token.
    tokens = list(
        session.scalars(
            select(Token)
            .where(
                Token.user_id == user_id,
                Token.device_id == device_id,
                Token.revoked_at.is_(None),
            )
            .order_by(Token.id)
            .with_for_update()
        )
    )
    now = datetime.now(UTC)
    if device.revoked_at is None:
        device.revoked_at = now
    for token in tokens:
        revoke_token(session, user_id, token.id, now=now)


def revoke_token(
    session: Session, user_id: UUID, token_id: UUID, *, now: datetime | None = None
) -> None:
    token = session.scalar(
        select(Token).where(Token.id == token_id, Token.user_id == user_id)
    )
    if token is None:
        raise ApiError(404, "not_found", "Not found", "Token not found.")
    if token.revoked_at is None:
        revoked_at = now or datetime.now(UTC)
        token.revoked_at = revoked_at
        logger.info(
            "Token revoked owner=%s token=%s kind=%s at=%s",
            user_id,
            token.id,
            token.kind,
            revoked_at.isoformat(),
        )


def create_named_token(
    session: Session, user_id: UUID, data: TokenCreate
) -> tuple[str, Token]:
    device = Device(user_id=user_id, name=data.name, platform="agent")
    session.add(device)
    session.flush()
    secret, token = mint_token(
        session,
        user_id=user_id,
        device_id=device.id,
        kind=data.kind,
        name=data.name,
        scopes=list(dict.fromkeys(data.scopes)),
        expires_at=data.expires_at,
    )
    session.flush()
    logger.info(
        "Token created owner=%s token=%s kind=%s at=%s",
        user_id,
        token.id,
        token.kind,
        token.created_at.isoformat(),
    )
    return secret, token
