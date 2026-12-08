"""Bounded HTTP adapters for the device library service."""

import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from booksync.auth.dependencies import Principal, require_scope
from booksync.db import get_session
from booksync.errors import ApiError
from booksync.library.device_library import (
    Envelope,
    IntentItem,
    ReportItem,
    read_library,
    write_batch,
)

router = APIRouter(prefix="/devices/{device_id}/library", tags=["device library"])
Read = Annotated[Principal, Depends(require_scope("read"))]
Write = Annotated[Principal, Depends(require_scope("write"))]
Db = Annotated[Session, Depends(get_session)]
Limit = Annotated[int, Query(ge=1, le=500)]
PageToken = Annotated[str | None, Query(max_length=8192)]


@router.get("")
def library(
    device_id: UUID,
    principal: Read,
    session: Db,
    limit: Limit = 100,
    page_token: PageToken = None,
) -> dict:
    return read_library(
        session, principal, device_id, limit=limit, page_token=page_token
    )


@router.get("/desired")
def library_desired(
    device_id: UUID,
    principal: Read,
    session: Db,
    limit: Limit = 100,
    page_token: PageToken = None,
    since_rev: Annotated[int | None, Query(ge=0, le=2**63 - 1)] = None,
) -> dict:
    return read_library(
        session,
        principal,
        device_id,
        route="desired",
        limit=limit,
        page_token=page_token,
        since_rev=since_rev,
    )


@router.get("/activity")
def library_activity(
    device_id: UUID,
    principal: Read,
    session: Db,
    limit: Limit = 100,
    page_token: PageToken = None,
) -> dict:
    return read_library(
        session,
        principal,
        device_id,
        route="activity",
        limit=limit,
        page_token=page_token,
    )


async def receive_batch(
    request: Request,
    principal: Principal,
    session: Session,
    device_id: UUID,
    *,
    report=False,
) -> dict:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 256 * 1024:
            raise ApiError(
                413, "payload_too_large", "Payload too large", "Batch exceeds 256 KiB."
            )
        body.extend(chunk)
    try:

        def invalid_constant(value):
            raise ValueError

        raw = json.loads(body, parse_constant=invalid_constant)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ApiError(400, "bad_request", "Bad request", "Malformed JSON.") from exc
    return await run_in_threadpool(
        write_batch, session, principal, device_id, raw, report=report
    )


def batch_request_schema(report: bool = False) -> dict:
    schema = Envelope.model_json_schema()
    schema["properties"]["items"].update(
        items=(ReportItem if report else IntentItem).model_json_schema(),
        minItems=0 if report else 1,
        maxItems=100,
    )
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": schema}},
        }
    }


@router.post("/desired", openapi_extra=batch_request_schema())
async def library_set_desired(
    request: Request, device_id: UUID, principal: Write, session: Db
) -> dict:
    return await receive_batch(request, principal, session, device_id)


@router.post("/report", openapi_extra=batch_request_schema(report=True))
async def library_report(
    request: Request, device_id: UUID, principal: Write, session: Db
) -> dict:
    return await receive_batch(request, principal, session, device_id, report=True)
