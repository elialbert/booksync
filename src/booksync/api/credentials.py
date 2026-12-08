from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from booksync.api.schemas.auth import DeviceInfo
from booksync.api.schemas.credentials import (
    DeviceDetails,
    DeviceRename,
    TokenCreate,
    TokenCreated,
    TokenDetails,
)
from booksync.auth.dependencies import Principal, require_device_token, require_scope
from booksync.auth.management import (
    create_named_token,
    get_device,
    revoke_device,
    revoke_token,
)
from booksync.db import get_session
from booksync.errors import ApiError
from booksync.models import Device, Token

router = APIRouter(tags=["credentials"])
Read = Annotated[Principal, Depends(require_scope("read"))]
Manage = Annotated[Principal, Depends(require_device_token)]
Db = Annotated[Session, Depends(get_session)]


def device_details(device: Device, principal: Principal) -> DeviceDetails:
    return DeviceDetails(
        **DeviceInfo.model_validate(device).model_dump(),
        current=device.id == principal.device.id,
        library_management={
            "supported": device.library_management_supported,
            "last_reported_at": device.library_last_reported_at,
        },
    )


@router.get("/devices")
def list_devices(principal: Read, session: Db) -> list[DeviceDetails]:
    devices = session.scalars(
        select(Device)
        .where(Device.user_id == principal.user.id)
        .order_by(Device.created_at, Device.id)
    )
    return [device_details(device, principal) for device in devices]


@router.patch("/devices/{device_id}")
def rename_device(
    device_id: UUID, data: DeviceRename, principal: Manage, session: Db
) -> DeviceDetails:
    device = get_device(session, principal.user.id, device_id)
    device.name = data.name
    session.commit()
    return device_details(device, principal)


@router.delete("/devices/{device_id}", status_code=204)
def delete_device(device_id: UUID, principal: Manage, session: Db) -> None:
    revoke_device(session, principal.user.id, device_id)
    session.commit()


@router.post("/tokens", status_code=201)
def add_token(
    data: TokenCreate, response: Response, principal: Manage, session: Db
) -> TokenCreated:
    if not set(data.scopes).issubset(principal.scopes):
        raise ApiError(
            403,
            "insufficient_scope",
            "Forbidden",
            "Requested scopes exceed the caller's.",
        )
    secret, token = create_named_token(session, principal.user.id, data)
    result = TokenCreated(
        kind=token.kind,
        id=token.id,
        token=secret,
        prefix=token.prefix,
        device_id=token.device_id,
        scopes=token.scopes,
        expires_at=token.expires_at,
    )
    session.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/tokens")
def list_tokens(principal: Read, session: Db) -> list[TokenDetails]:
    if principal.token_kind == "agent":
        raise ApiError(
            403, "forbidden", "Forbidden", "Agent tokens cannot list credentials."
        )
    tokens = session.scalars(
        select(Token)
        .where(Token.user_id == principal.user.id)
        .order_by(Token.created_at, Token.id)
    )
    return [TokenDetails.model_validate(token) for token in tokens]


@router.delete("/tokens/{token_id}", status_code=204)
def delete_token(token_id: UUID, principal: Manage, session: Db) -> None:
    revoke_token(session, principal.user.id, token_id)
    session.commit()
