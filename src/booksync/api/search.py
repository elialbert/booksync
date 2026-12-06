from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from booksync.auth.dependencies import Principal, require_scope, tenant_read_snapshot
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
    with tenant_read_snapshot(session, principal.user_id) as tenant_id:
        return search(
            session,
            tenant_id=tenant_id,
            q=q,
            book_id=book_id,
            limit=limit,
            page_token=page_token,
        )
