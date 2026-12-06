from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from booksync.auth.tokens import auth_error, resolve_token
from booksync.db import get_session
from booksync.errors import ApiError
from booksync.models import Device, Token, User

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Principal:
    user: User
    device: Device
    token: Token

    @property
    def tenant_id(self) -> UUID:
        """The one source of tenant scoping for every request (§4)."""
        return self.user.tenant_id

    @property
    def token_kind(self) -> str:
        return self.token.kind

    @property
    def scopes(self) -> list[str]:
        return self.token.scopes


def current_principal(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    session: Annotated[Session, Depends(get_session)],
) -> Principal:
    if credentials is None:
        raise auth_error("unauthenticated")
    user, device, token = resolve_token(session, credentials.credentials)
    now = datetime.now(UTC)
    cutoff = now - timedelta(minutes=1)
    touched = False
    for entity, column in ((token, Token.last_used_at), (device, Device.last_seen_at)):
        previous = getattr(entity, column.key)
        if previous is None or previous <= cutoff:
            # Recheck in SQL to throttle concurrent requests as well.
            session.execute(
                update(type(entity))
                .where(
                    type(entity).id == entity.id,
                    type(entity).user_id == user.id,
                    or_(column.is_(None), column <= cutoff),
                )
                .values({column.key: now})
            )
            touched = True
    if touched:
        session.commit()
    return Principal(user=user, device=device, token=token)


def require_scope(scope: str) -> Callable[..., Principal]:
    def dependency(
        principal: Annotated[Principal, Depends(current_principal)],
    ) -> Principal:
        if scope not in principal.scopes:
            raise ApiError(
                403,
                "insufficient_scope",
                "Forbidden",
                "The token lacks the required scope.",
            )
        return principal

    return dependency


def require_device_token(
    principal: Annotated[Principal, Depends(require_scope("write"))],
) -> Principal:
    if principal.token_kind != "device":
        raise ApiError(403, "forbidden", "Forbidden", "A device token is required.")
    return principal
