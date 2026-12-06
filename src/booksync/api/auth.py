from datetime import UTC, datetime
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
from booksync.auth.dependencies import Principal, current_principal, require_scope
from booksync.auth.login import login
from booksync.auth.rate_limit import client_ip
from booksync.db import get_session
from booksync.errors import ApiError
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
    principal.token.revoked_at = datetime.now(UTC)
    session.commit()


def _me(principal: Principal) -> MeResult:
    return MeResult(
        user=UserInfo.model_validate(principal.user),
        tenant_id=principal.user.tenant_id,
        share_with_team=principal.user.share_with_team,
        device=DeviceInfo.model_validate(principal.device),
        scopes=principal.scopes,
    )


@router.get("/me")
def me_endpoint(
    principal: Annotated[Principal, Depends(require_scope("read"))],
) -> MeResult:
    return _me(principal)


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
    set_share_with_team(session, principal.user.id, share)
    session.commit()
    session.refresh(principal.user)
    return _me(principal)
