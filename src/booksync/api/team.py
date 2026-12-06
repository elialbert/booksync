"""Teammate reads: roster, per-book positions/annotations and the feed (§7.4, §11)."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request

from booksync.api.books import Db, Read
from booksync.auth.dependencies import tenant_read_snapshot
from booksync.errors import ApiError
from booksync.team import (
    book_team_annotations,
    book_team_positions,
    team_changes,
    team_roster,
)

router = APIRouter(tags=["team"])
Kind = Literal["highlight", "note", "bookmark", "ink"]


@router.get("/team")
def team_endpoint(principal: Read, session: Db) -> dict:
    with tenant_read_snapshot(session, principal.user_id) as tenant_id:
        return team_roster(session, tenant_id, principal.user_id)


@router.get("/team/changes")
def team_changes_endpoint(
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
    user_id = principal.user.id
    # Release auth's connection before opening the feed's read-only snapshot.
    session.close()
    return team_changes(request.app.state.engine, user_id, cursor, limit)


@router.get("/books/{book_id}/team/positions")
def team_positions_endpoint(book_id: UUID, principal: Read, session: Db) -> dict:
    with tenant_read_snapshot(session, principal.user_id) as tenant_id:
        return book_team_positions(session, tenant_id, principal.user_id, book_id)


@router.get("/books/{book_id}/team/annotations")
def team_annotations_endpoint(
    book_id: UUID,
    principal: Read,
    session: Db,
    kind: Kind | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    page_token: Annotated[str | None, Query(max_length=8192)] = None,
) -> dict:
    with tenant_read_snapshot(session, principal.user_id) as tenant_id:
        return book_team_annotations(
            session,
            tenant_id,
            principal.user_id,
            book_id,
            kind=kind,
            limit=limit,
            page_token=page_token,
        )
