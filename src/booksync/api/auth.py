from typing import Annotated

from fastapi import APIRouter, Body, Depends, Request, Response
from sqlalchemy.orm import Session

from booksync.api.schemas.auth import (
    DeviceInfo,
    LoginInput,
    LoginResult,
    MeResult,
    UserInfo,
)
from booksync.auth.dependencies import (
    Principal,
    current_principal,
    require_scope,
    tenant_read_snapshot,
)
from booksync.auth.login import login
from booksync.auth.management import revoke_token
from booksync.auth.rate_limit import client_ip
from booksync.db import get_session
from booksync.errors import ApiError
from booksync.models import Device, User
from booksync.sync.operations import reject_unknown
from booksync.tenants import set_share_with_team

router = APIRouter(tags=["auth"])


@router.post("/auth/login")
def login_endpoint(
    data: LoginInput,
    request: Request,
    response: Response,
    session: Annotated[Session, Depends(get_session)],
) -> LoginResult:
    response.headers["Cache-Control"] = "no-store"
    return login(
        session, data, request.app.state.login_rate_limiter, client_ip(request)
    )


@router.post("/auth/logout", status_code=204)
def logout_endpoint(
    principal: Annotated[Principal, Depends(current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> None:
    revoke_token(session, principal.user_id, principal.token.id)
    session.commit()


def _me(user: User, device: Device, scopes: list[str]) -> MeResult:
    return MeResult(
        user=UserInfo.model_validate(user),
        tenant_id=user.tenant_id,
        share_with_team=user.share_with_team,
        device=DeviceInfo.model_validate(device),
        scopes=scopes,
    )


@router.get("/me")
def me_endpoint(
    principal: Annotated[Principal, Depends(require_scope("read"))],
    session: Annotated[Session, Depends(get_session)],
) -> MeResult:
    with tenant_read_snapshot(session, principal.user_id):
        user = session.get(User, principal.user_id)
        device = session.get(Device, principal.device_id)
        return _me(user, device, principal.scopes)


@router.patch("/me")
def patch_me_endpoint(
    body: Annotated[dict, Body()],
    principal: Annotated[Principal, Depends(require_scope("write"))],
    session: Annotated[Session, Depends(get_session)],
) -> MeResult:
    """Toggle the caller's `share_with_team` flag (§3.1, §11; any token kind)."""
    reject_unknown(body, {"share_with_team"})
    share = body.get("share_with_team")
    if not isinstance(share, bool):
        raise ApiError(
            422,
            "validation_failed",
            "Validation failed",
            "share_with_team must be a boolean",
            errors=[{"path": "share_with_team", "code": "invalid"}],
        )
    user = set_share_with_team(session, principal.user_id, share)
    device = session.get(Device, principal.device_id)
    result = _me(user, device, principal.scopes)
    session.commit()
    return result
