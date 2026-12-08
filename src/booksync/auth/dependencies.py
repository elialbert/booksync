from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import or_, select, text, update
from sqlalchemy.orm import Session

from booksync.auth.request_budgets import AGENT_ROUTES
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
    user_id: UUID
    device_id: UUID
    token_kind: str
    scopes: list[str]


@contextmanager
def tenant_read_snapshot(session: Session, user_id: UUID) -> Iterator[UUID]:
    """Resolve `user_id`'s tenant and run reads in one REPEATABLE READ snapshot.

    Ends any prior READ COMMITTED auth transaction first so membership and all
    queries in the block observe one consistent database snapshot: a removal
    committed before this snapshot sees the new tenant, and a snapshot started
    before removal cannot observe rows committed afterward.
    """
    if session.in_transaction():
        session.rollback()
    session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    tenant_id = session.execute(
        select(User.tenant_id).where(User.id == user_id)
    ).scalar_one()
    try:
        yield tenant_id
    finally:
        session.rollback()


def current_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    session: Annotated[Session, Depends(get_session)],
) -> Principal:
    if credentials is None:
        raise auth_error("unauthenticated")
    principal = principal_for_secret(
        session,
        credentials.credentials,
        resolved=getattr(request.state, "resolved_auth", None),
    )
    # Use the matched URL and parameter names; included routers may retain
    # local route paths, which would lose administrative prefixes.
    parameters = {
        str(value): "{" + key + "}" for key, value in request.path_params.items()
    }
    path = "/".join(
        parameters.get(part, part) for part in request.scope["path"].split("/")
    )
    agent = principal.token_kind == "agent"
    if agent and (request.method, path) not in AGENT_ROUTES:
        raise ApiError(
            403, "forbidden", "Forbidden", "Agent credential cannot use this route."
        )
    return principal


def principal_for_secret(
    session: Session, secret: str, *, resolved: tuple[User, Device, Token] | None = None
) -> Principal:
    """Resolve a token secret to a principal, throttling last-used bookkeeping."""
    if resolved is None:
        user, device, token = resolve_token(session, secret)
    else:
        # The budget middleware authenticated this same request before reading
        # its body. Attach its clean snapshots without a second token lookup;
        # writes still resolve current membership under the sync lock.
        user = session.merge(resolved[0], load=False)
        device = session.merge(resolved[1], load=False)
        token = session.merge(resolved[2], load=False)
    user_id, device_id = user.id, device.id
    token_kind, scopes = token.kind, list(token.scopes)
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
                    type(entity).user_id == user_id,
                    or_(column.is_(None), column <= cutoff),
                )
                .values({column.key: now})
            )
            touched = True
    if touched:
        session.commit()
    return Principal(
        user=user,
        device=device,
        token=token,
        user_id=user_id,
        device_id=device_id,
        token_kind=token_kind,
        scopes=scopes,
    )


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


def recheck_write_auth(session: Session, principal: Principal) -> None:
    """Revalidate after sync_state locks; share-lock the token until commit.

    Read columns from SQL rather than the identity map or middleware snapshot.
    A revoker that commits before this check must prevent the pending write.
    Only the token is locked here. Device revocation must lock its tokens
    before updating the device, matching auth bookkeeping and report writers.
    """
    row = session.execute(
        select(
            Token.revoked_at,
            Token.expires_at,
            Device.revoked_at,
            User.disabled_at,
            Token.kind,
            Token.scopes,
        )
        .join(
            Device, (Device.id == Token.device_id) & (Device.user_id == Token.user_id)
        )
        .join(User, User.id == Token.user_id)
        .where(
            Token.id == principal.token.id,
            Token.user_id == principal.user_id,
            Token.device_id == principal.device_id,
        )
        .with_for_update(read=True, of=Token)
    ).one_or_none()
    if row is None:
        raise auth_error("invalid_token")
    revoked, expires, device_revoked, disabled, kind, scopes = row
    if disabled is not None:
        raise auth_error("user_disabled")
    if revoked is not None or device_revoked is not None:
        raise auth_error("token_revoked")
    if expires is not None and expires <= datetime.now(UTC):
        raise auth_error("token_expired")
    if kind not in {"device", "api", "agent"}:
        raise ApiError(403, "forbidden", "Forbidden", "Credential kind is not allowed.")
    if "write" not in scopes:
        raise ApiError(403, "insufficient_scope", "Forbidden", "Write scope required.")
