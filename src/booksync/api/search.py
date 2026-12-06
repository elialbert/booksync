from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from booksync.auth.dependencies import Principal, require_scope
from booksync.db import get_session
from booksync.search.query import search

router = APIRouter(tags=["search"])


@router.get("/search")
def search_endpoint(
    principal: Annotated[Principal, Depends(require_scope("read"))],
    session: Annotated[Session, Depends(get_session)],
    q: Annotated[str, Query(min_length=1, max_length=1024, pattern=r"^[^\x00]*$")],
    book_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 20,
    page_token: Annotated[str | None, Query(max_length=8192)] = None,
) -> dict:
    return search(
        session,
        tenant_id=principal.tenant_id,
        q=q,
        book_id=book_id,
        limit=limit,
        page_token=page_token,
    )
