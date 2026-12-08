"""Bounded HTTP adapters for private collections."""

import hashlib
import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import ValidationError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from booksync.auth.dependencies import Principal, require_scope
from booksync.db import get_session
from booksync.errors import ApiError, validation_path
from booksync.library.collections import (
    Create,
    MemberOps,
    Named,
    SetMembers,
    list_collections,
    read_collection,
    write_collection,
)

router = APIRouter(prefix="/collections", tags=["collections"])
Db = Annotated[Session, Depends(get_session)]


def collection_scope(scope):
    def dependency(principal: Annotated[Principal, Depends(require_scope(scope))]):
        if principal.token_kind not in {"device", "api", "agent"}:
            raise ApiError(
                403, "forbidden", "Forbidden", "Credential kind is not allowed."
            )
        return principal

    return dependency


Read = Annotated[Principal, Depends(collection_scope("read"))]
Write = Annotated[Principal, Depends(collection_scope("write"))]


@router.get("")
def list_route(
    principal: Read,
    session: Db,
    name: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    page_token: Annotated[str | None, Query(max_length=8192)] = None,
):
    return list_collections(session, principal, name, limit, page_token)


@router.get("/{collection_id}")
def read_route(collection_id: UUID, principal: Read, session: Db, response: Response):
    result = read_collection(session, principal, collection_id)
    digest = hashlib.sha256(
        json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    response.headers["ETag"] = f'"{digest}"'
    return result


async def receive(request: Request, model):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 256 * 1024:
            raise ApiError(
                413, "payload_too_large", "Payload too large", "Body exceeds 256 KiB."
            )
        body.extend(chunk)
    try:

        def reject_constant(value):
            raise ValueError

        raw = json.loads(body, parse_constant=reject_constant)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ApiError(400, "bad_request", "Bad request", "Malformed JSON.") from exc
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        unknown = any(item["type"] == "extra_forbidden" for item in exc.errors())
        raise ApiError(
            422,
            "unknown_field" if unknown else "validation_failed",
            "Invalid request",
            "Request validation failed.",
            errors=[
                dict(
                    path=validation_path(item["loc"]),
                    code="unknown_field"
                    if item["type"] == "extra_forbidden"
                    else "invalid",
                )
                for item in exc.errors()
            ],
        ) from exc


def request_schema(model):
    schema = model.model_json_schema()
    definitions = schema.pop("$defs", {})

    def inline(value):
        if isinstance(value, dict):
            if "$ref" in value:
                return inline(definitions[value["$ref"].rsplit("/", 1)[-1]])
            return {key: inline(item) for key, item in value.items()}
        if isinstance(value, list):
            return [inline(item) for item in value]
        return value

    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": inline(schema)}},
        }
    }


@router.post("", openapi_extra=request_schema(Create))
async def create_route(
    request: Request, principal: Write, session: Db, response: Response
):
    data = await receive(request, Create)
    result, response.status_code = await run_in_threadpool(
        write_collection, session, principal, "create", data
    )
    return result


@router.patch("/{collection_id}", openapi_extra=request_schema(Named))
async def rename_route(
    request: Request,
    collection_id: UUID,
    principal: Write,
    session: Db,
    if_match: Annotated[str | None, Header()] = None,
):
    data = await receive(request, Named)
    result, _ = await run_in_threadpool(
        write_collection, session, principal, "rename", data, collection_id, if_match
    )
    return result


@router.delete("/{collection_id}", status_code=204)
def delete_route(collection_id: UUID, principal: Write, session: Db):
    write_collection(session, principal, "delete", key=collection_id)
    return Response(status_code=204)


@router.post("/{collection_id}/members/ops", openapi_extra=request_schema(MemberOps))
async def ops_route(
    request: Request, collection_id: UUID, principal: Write, session: Db
):
    data = await receive(request, MemberOps)
    result, _ = await run_in_threadpool(
        write_collection, session, principal, "ops", data, collection_id
    )
    return result


@router.put("/{collection_id}/members", openapi_extra=request_schema(SetMembers))
async def set_route(
    request: Request, collection_id: UUID, principal: Write, session: Db
):
    data = await receive(request, SetMembers)
    result, _ = await run_in_threadpool(
        write_collection, session, principal, "set", data, collection_id
    )
    return result
