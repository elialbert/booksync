import json
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from booksync.api.dependencies import ClientInfo, get_client_info
from booksync.auth.dependencies import Principal, require_scope
from booksync.db import get_session
from booksync.errors import ApiError
from booksync.sync import MIN_SYNC_PROTOCOL
from booksync.sync.pull import pull_changes
from booksync.sync.push import push_ops

MAX_PUSH_BYTES = 4 * 1024 * 1024


def require_protocol(
    client: Annotated[ClientInfo | None, Depends(get_client_info)],
) -> None:
    if (
        client
        and client.sync_protocol is not None
        and client.sync_protocol < MIN_SYNC_PROTOCOL
    ):
        raise ApiError(
            426, "client_too_old", "Client too old", "Upgrade the sync client"
        )


router = APIRouter(
    prefix="/sync", tags=["sync"], dependencies=[Depends(require_protocol)]
)
Read = Annotated[Principal, Depends(require_scope("read"))]
Write = Annotated[Principal, Depends(require_scope("write"))]
Db = Annotated[Session, Depends(get_session)]


class PushBody(BaseModel):
    epoch: str | None = None
    ops: list


@router.get("/changes")
def changes_endpoint(
    request: Request,
    principal: Read,
    session: Db,
    cursor: Annotated[str | None, Query(max_length=8192)] = None,
    limit: Annotated[int | None, Query(ge=1)] = None,
) -> dict:
    maximum = request.app.state.settings.pull_max_limit
    limit = min(500, maximum) if limit is None else limit
    if limit > maximum:
        raise ApiError(422, "validation_failed", "Invalid limit", "Pull limit exceeded")
    user_id, device_id = principal.user.id, principal.device.id
    # Release auth's connection before opening the feed's read-only snapshot.
    session.close()
    return pull_changes(request.app.state.engine, user_id, device_id, cursor, limit)


@router.post(
    "/push",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": PushBody.model_json_schema(),
                }
            },
        },
    },
)
async def push_endpoint(request: Request, principal: Write, session: Db) -> dict:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_PUSH_BYTES:
            raise ApiError(
                413, "payload_too_large", "Payload too large", "Push exceeds 4 MiB"
            )
        body.extend(chunk)
    try:

        def invalid_constant(value: str) -> None:
            raise ValueError

        raw = json.loads(body, parse_constant=invalid_constant)
    except (ValueError, UnicodeError) as exc:
        raise ApiError(400, "bad_request", "Bad request", "Malformed JSON") from exc
    try:
        payload = PushBody.model_validate(raw)
    except ValidationError as exc:
        raise ApiError(
            422, "validation_failed", "Invalid push", "Invalid push body"
        ) from exc
    if len(payload.ops) > request.app.state.settings.push_max_ops:
        raise ApiError(
            413,
            "payload_too_large",
            "Too many operations",
            "Push operation limit exceeded",
        )
    user_id, device_id = principal.user.id, principal.device.id
    return await run_in_threadpool(
        push_ops,
        session,
        user_id,
        device_id,
        payload.epoch,
        payload.ops,
        principal=principal,
    )
