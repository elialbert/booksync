from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from booksync.auth.dependencies import Principal, require_scope, tenant_read_snapshot
from booksync.db import get_session
from booksync.errors import ApiError
from booksync.library.books import get_book, list_books
from booksync.library.download import download_book, download_cover
from booksync.library.edits import book_detail, edit_book
from booksync.library.upload import import_book, receive_upload
from booksync.models import Blob
from booksync.storage import BlobStore, IncomingBlob
from booksync.sync.positions import book_positions
from booksync.sync.purge import purge_book

router = APIRouter(prefix="/books", tags=["books"])
Read = Annotated[Principal, Depends(require_scope("read"))]
Write = Annotated[Principal, Depends(require_scope("write"))]
Db = Annotated[Session, Depends(get_session)]


@router.post(
    "",
    status_code=201,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {
                            "file": {"type": "string", "format": "binary"},
                            "sha256": {
                                "type": "string",
                                "pattern": "^[a-fA-F0-9]{64}$",
                            },
                        },
                    }
                }
            },
        }
    },
)
async def upload_endpoint(
    request: Request,
    response: Response,
    principal: Write,
    session: Db,
) -> dict:
    settings = request.app.state.settings
    device_id, user_id = principal.device.id, principal.user.id
    # End auth's read transaction before receiving the body.
    await run_in_threadpool(session.rollback)
    with IncomingBlob(settings.data_dir, settings.max_upload_mb * 1024**2) as incoming:
        upload = await receive_upload(request, incoming)
        book, deduplicated = await run_in_threadpool(
            import_book,
            session,
            BlobStore(settings.data_dir),
            path=incoming.path,
            size=incoming.size,
            sha256=upload.sha256,
            filename=upload.filename,
            device_id=device_id,
            user_id=user_id,
            converter=request.app.state.converter,
            max_upload_bytes=settings.max_upload_mb * 1024**2,
        )
    response.status_code = 200 if deduplicated else 201
    return {"book": book, "deduplicated": deduplicated}


@router.get("")
def list_endpoint(
    principal: Read,
    session: Db,
    q: Annotated[str | None, Query(max_length=1024, pattern=r"^[^\x00]*$")] = None,
    tag: Annotated[str | None, Query(max_length=1024, pattern=r"^[^\x00]*$")] = None,
    removed: bool = False,
    sort: Literal["title", "added", "recent"] = "title",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    page_token: Annotated[str | None, Query(max_length=8192)] = None,
) -> dict:
    with tenant_read_snapshot(session, principal.user_id) as tenant_id:
        return list_books(
            session,
            tenant_id=tenant_id,
            user_id=principal.user_id,
            q=q,
            tag=tag,
            removed=removed,
            sort=sort,
            limit=limit,
            page_token=page_token,
        )


@router.get("/{book_id}")
def get_endpoint(book_id: UUID, principal: Read, session: Db) -> dict:
    with tenant_read_snapshot(session, principal.user_id) as tenant_id:
        return book_detail(
            session, get_book(session, tenant_id, book_id), principal.user_id
        )


@router.patch("/{book_id}")
def patch_endpoint(
    book_id: UUID,
    fields: dict,
    principal: Write,
    session: Db,
    if_match: Annotated[str | None, Header()] = None,
) -> dict:
    return edit_book(
        session,
        book_id,
        principal.user.id,
        principal.device.id,
        fields,
        if_match,
    )


@router.delete("/{book_id}", status_code=204)
def delete_endpoint(
    book_id: UUID,
    principal: Write,
    session: Db,
    purge: bool = False,
    if_match: Annotated[str | None, Header()] = None,
) -> None:
    if purge:
        if principal.token_kind != "device":
            raise ApiError(403, "forbidden", "Forbidden", "A device token is required.")
        purge_book(session, principal.user.id, book_id, if_match)
        return
    edit_book(
        session,
        book_id,
        principal.user.id,
        principal.device.id,
        {"removed": True},
        if_match,
    )


@router.get("/{book_id}/file")
def download_endpoint(
    book_id: UUID,
    request: Request,
    principal: Read,
    session: Db,
    range_header: Annotated[str | None, Header(alias="Range")] = None,
    if_range: Annotated[str | None, Header()] = None,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    with tenant_read_snapshot(session, principal.user_id) as tenant_id:
        return download_book(
            BlobStore(request.app.state.settings.data_dir),
            get_book(session, tenant_id, book_id),
            range_header,
            if_range,
            if_none_match,
        )


@router.get("/{book_id}/cover")
def cover_endpoint(
    book_id: UUID,
    request: Request,
    principal: Read,
    session: Db,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    with tenant_read_snapshot(session, principal.user_id) as tenant_id:
        book = get_book(session, tenant_id, book_id)
        cover = session.get(Blob, book.cover_sha256) if book.cover_sha256 else None
        return download_cover(
            BlobStore(request.app.state.settings.data_dir), cover, if_none_match
        )


@router.get("/{book_id}/positions")
def positions_endpoint(book_id: UUID, principal: Read, session: Db) -> dict:
    with tenant_read_snapshot(session, principal.user_id) as tenant_id:
        get_book(session, tenant_id, book_id)
        return book_positions(session, principal.user_id, book_id)
