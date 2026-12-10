"""HTTP adapters for the caller's own preferences (§23)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from booksync.api.collections import receive, request_schema
from booksync.auth.dependencies import Principal, require_scope
from booksync.db import get_session
from booksync.sync.prefs import PrefPatch, read_prefs, write_prefs
from booksync.sync.rest import base_revision

router = APIRouter(prefix="/prefs", tags=["preferences"])
Read = Annotated[Principal, Depends(require_scope("read"))]
Write = Annotated[Principal, Depends(require_scope("write"))]
Db = Annotated[Session, Depends(get_session)]


@router.get("")
def prefs_read(
    principal: Read,
    session: Db,
    response: Response,
    since: Annotated[int | None, Query(ge=0, le=2**63 - 1)] = None,
) -> dict:
    result = read_prefs(session, principal.user_id, since)
    response.headers["ETag"] = f'"{result["head_rev"]}"'
    return result


@router.patch("", openapi_extra=request_schema(PrefPatch))
async def prefs_write(
    request: Request,
    principal: Write,
    session: Db,
    if_match: Annotated[str | None, Header()] = None,
) -> dict:
    default_base = None if if_match is None else base_revision(if_match, 0)
    patch = await receive(request, PrefPatch)
    return await run_in_threadpool(write_prefs, session, principal, patch, default_base)
