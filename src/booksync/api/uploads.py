from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy.orm import Session

from booksync.auth.dependencies import Principal, require_scope
from booksync.db import get_session
from booksync.library.resumable import (
    create_upload,
    delete_upload,
    get_upload_offset,
    patch_upload,
)

router = APIRouter(prefix="/uploads", tags=["uploads"])
Write = Annotated[Principal, Depends(require_scope("write"))]
Db = Annotated[Session, Depends(get_session)]


class CreateUploadRequest(BaseModel):
    sha256: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")]
    size: Annotated[StrictInt, Field(gt=0)]
    filename: Annotated[str, Field(min_length=1, max_length=1024)]


@router.post("", status_code=201)
def create_upload_endpoint(
    body: CreateUploadRequest,
    request: Request,
    response: Response,
    principal: Write,
    session: Db,
) -> dict:
    settings = request.app.state.settings
    payload, status_code = create_upload(
        session,
        data_dir=settings.data_dir,
        user_id=principal.user.id,
        tenant_id=principal.tenant_id,
        device_id=principal.device.id,
        sha256=body.sha256,
        size=body.size,
        filename=body.filename,
        max_upload_bytes=settings.max_upload_mb * 1024**2,
        chunk_size=settings.upload_chunk_size,
    )
    response.status_code = status_code
    return payload


@router.head("/{upload_id}", status_code=204)
def head_upload_endpoint(
    upload_id: UUID,
    principal: Write,
    session: Db,
) -> Response:
    offset = get_upload_offset(
        session, upload_id, principal.user.id, principal.tenant_id
    )
    return Response(status_code=204, headers={"Upload-Offset": str(offset)})


@router.patch(
    "/{upload_id}",
    status_code=204,
    response_class=Response,
    responses={
        200: {"description": "Upload complete (deduplicated)"},
        201: {"description": "Upload complete (book created)"},
        204: {"description": "Chunk accepted"},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/offset+octet-stream": {
                    "schema": {"type": "string", "format": "binary"}
                }
            },
        }
    },
)
async def patch_upload_endpoint(
    upload_id: UUID,
    request: Request,
    principal: Write,
    session: Db,
) -> Response:
    settings = request.app.state.settings
    book, deduplicated, new_offset = await patch_upload(
        request,
        session,
        data_dir=settings.data_dir,
        upload_id=upload_id,
        user_id=principal.user.id,
        tenant_id=principal.tenant_id,
        device_id=principal.device.id,
    )
    if book is None:
        return Response(status_code=204, headers={"Upload-Offset": str(new_offset)})
    return JSONResponse(
        status_code=200 if deduplicated else 201,
        content={"book": book, "deduplicated": deduplicated},
        headers={"Upload-Offset": str(new_offset)},
    )


@router.delete("/{upload_id}", status_code=204)
def delete_upload_endpoint(
    upload_id: UUID,
    request: Request,
    principal: Write,
    session: Db,
) -> None:
    delete_upload(
        session,
        request.app.state.settings.data_dir,
        upload_id,
        principal.user.id,
        principal.tenant_id,
    )
