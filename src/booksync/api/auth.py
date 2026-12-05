from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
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


@router.get("/me")
def me_endpoint(
    principal: Annotated[Principal, Depends(require_scope("read"))],
) -> MeResult:
    return MeResult(
        user=UserInfo.model_validate(principal.user),
        device=DeviceInfo.model_validate(principal.device),
        scopes=principal.scopes,
    )
