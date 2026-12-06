from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, Query, Response

from booksync.api.books import Db, Read, Write
from booksync.library.annotations import (
    create_annotation,
    edit_annotation,
    get_annotation,
    list_annotations,
)
from booksync.sync.entities import rest_annotation

router = APIRouter(tags=["annotations"])
Kind = Literal["highlight", "note", "bookmark"]
Limit = Annotated[int, Query(ge=1, le=500)]
PageToken = Annotated[str | None, Query(max_length=8192)]
IfMatch = Annotated[str | None, Header()]


@router.get("/books/{book_id}/annotations", response_model=None)
def book_annotations_endpoint(
    book_id: UUID,
    principal: Read,
    session: Db,
    kind: Kind | None = None,
    limit: Limit = 100,
    page_token: PageToken = None,
    format: Literal["json", "markdown"] = "json",
) -> dict | Response:
    result = list_annotations(
        session,
        principal.user.id,
        principal.tenant_id,
        book_id=book_id,
        kind=kind,
        limit=limit,
        page_token=page_token,
        markdown=format == "markdown",
    )
    return (
        Response(result, media_type="text/markdown")
        if isinstance(result, str)
        else result
    )


@router.post("/books/{book_id}/annotations", status_code=201)
def create_endpoint(
    book_id: UUID,
    fields: dict,
    principal: Write,
    session: Db,
    if_match: IfMatch = None,
) -> dict:
    return create_annotation(
        session,
        principal.user.id,
        principal.device.id,
        book_id,
        fields,
        if_match,
    )


@router.get("/annotations")
def search_endpoint(
    principal: Read,
    session: Db,
    q: Annotated[str | None, Query(max_length=1024, pattern=r"^[^\x00]*$")] = None,
    limit: Limit = 100,
    page_token: PageToken = None,
) -> dict:
    return list_annotations(
        session,
        principal.user.id,
        principal.tenant_id,
        q=q,
        limit=limit,
        page_token=page_token,
    )


@router.get("/annotations/{annotation_id}")
def get_endpoint(annotation_id: UUID, principal: Read, session: Db) -> dict:
    return rest_annotation(get_annotation(session, principal.user.id, annotation_id))


@router.patch("/annotations/{annotation_id}")
def patch_endpoint(
    annotation_id: UUID,
    fields: dict,
    principal: Write,
    session: Db,
    if_match: IfMatch = None,
) -> dict:
    return edit_annotation(
        session,
        principal.user.id,
        principal.device.id,
        annotation_id,
        fields,
        if_match,
    )


@router.delete("/annotations/{annotation_id}", status_code=204)
def delete_endpoint(
    annotation_id: UUID,
    principal: Write,
    session: Db,
    if_match: IfMatch = None,
) -> None:
    edit_annotation(
        session,
        principal.user.id,
        principal.device.id,
        annotation_id,
        {},
        if_match,
        delete=True,
    )
