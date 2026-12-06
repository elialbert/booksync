"""Read-only teammate views: roster, per-book REST reads and the feed (§7.4, §11).

Every query here is scoped by the caller's tenant and the eligibility rule:
same tenant, not the caller, `share_with_team`, and not disabled.
"""

import hashlib
from datetime import datetime
from uuid import UUID

from sqlalchemy import Engine, func, literal, select, tuple_, union_all
from sqlalchemy.orm import Session

from booksync.api.pagination import decode_page_token, encode_page_token
from booksync.errors import ApiError
from booksync.library.books import get_book
from booksync.library.serialize import _time
from booksync.models import (
    Annotation,
    Book,
    Position,
    SyncState,
    TeamVisibilityTombstone,
    Tenant,
    User,
)
from booksync.sync.cursors import (
    decode_team_cursor,
    encode_team_cursor,
    validate_team_cursor,
)


def eligible_teammates(tenant_id: UUID, caller_id: UUID):
    return select(User.id).where(
        User.tenant_id == tenant_id,
        User.id != caller_id,
        User.share_with_team.is_(True),
        User.disabled_at.is_(None),
    )


def initial(username: str) -> str:
    for char in username:
        if char.isalnum():
            return char.upper()
    for char in username:
        if not char.isspace():
            return char.upper()
    return ""


def color_slot(user_id: UUID) -> int:
    digest = hashlib.sha256(str(user_id).lower().encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % 8


def team_roster(session: Session, tenant_id: UUID, user_id: UUID) -> dict:
    tenant = session.get(Tenant, tenant_id)
    members = session.scalars(
        select(User)
        .where(User.tenant_id == tenant.id, User.disabled_at.is_(None))
        .order_by(User.username, User.id)
    )
    return {
        "tenant_id": str(tenant.id),
        "name": tenant.name,
        "members": [
            {
                "id": str(member.id),
                "username": member.username,
                "initial": initial(member.username),
                "color_slot": color_slot(member.id),
                "current": member.id == user_id,
            }
            for member in members
        ],
    }


def team_position_data(row: Position) -> dict:
    return {
        "book_id": str(row.book_id),
        "user_id": str(row.user_id),
        "locator": row.locator,
        "total_progression": row.total_progression,
        "file_sha256": row.file_sha256,
        "updated_at": _time(row.updated_at),
    }


def team_annotation_data(row: Annotation) -> dict:
    """The teammate shape: no `created_device_id` or `client_data`."""
    return {
        "book_id": str(row.book_id),
        "user_id": str(row.user_id),
        "kind": row.kind,
        "locator": row.locator,
        "total_progression": row.total_progression,
        "file_sha256": row.file_sha256,
        "color": row.color,
        "style": row.style,
        "note": row.note,
        "title": row.title,
        "strokes": row.strokes,
        "opacity": row.opacity,
        "width": row.width,
        "layout": row.layout,
        "client_created_at": _time(row.client_created_at)
        if row.client_created_at
        else None,
        "created_at": _time(row.created_at),
        "updated_at": _time(row.updated_at),
    }


def book_team_positions(
    session: Session, tenant_id: UUID, user_id: UUID, book_id: UUID
) -> dict:
    get_book(session, tenant_id, book_id)
    rows = session.scalars(
        select(Position)
        .where(
            Position.book_id == book_id,
            Position.user_id.in_(eligible_teammates(tenant_id, user_id)),
            Position.deleted_at.is_(None),
        )
        .order_by(Position.user_id)
    )
    positions = []
    for row in rows:
        data = team_position_data(row)
        del data["book_id"]
        positions.append(data)
    return {"book_id": str(book_id), "positions": positions}


def book_team_annotations(
    session: Session,
    tenant_id: UUID,
    user_id: UUID,
    book_id: UUID,
    *,
    kind: str | None,
    limit: int,
    page_token: str | None,
) -> dict:
    get_book(session, tenant_id, book_id)
    # Progressions lie in [0, 1]; 2.0 sorts NULLs last and keeps tokens finite.
    progression = func.coalesce(Annotation.total_progression, 2.0)
    statement = select(Annotation).where(
        Annotation.book_id == book_id,
        Annotation.user_id.in_(eligible_teammates(tenant_id, user_id)),
        Annotation.deleted_at.is_(None),
    )
    if kind is not None:
        statement = statement.where(Annotation.kind == kind)
    filters = {"team": str(user_id), "book_id": str(book_id), "kind": kind}
    if page_token is not None:
        token = decode_page_token(page_token)
        try:
            if token["filters"] != filters:
                raise ValueError
            progress = token["progression"]
            if type(progress) not in (int, float) or not 0 <= progress <= 2:
                raise ValueError
            created = datetime.fromisoformat(token["created_at"])
            if created.tzinfo is None:
                raise ValueError
            after = (progress, created, UUID(token["user_id"]), UUID(token["id"]))
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ApiError(
                400, "bad_request", "Bad request", "Invalid page token"
            ) from exc
        statement = statement.where(
            tuple_(
                progression, Annotation.created_at, Annotation.user_id, Annotation.id
            )
            > tuple_(*after)
        )
    rows = list(
        session.scalars(
            statement.order_by(
                progression, Annotation.created_at, Annotation.user_id, Annotation.id
            ).limit(limit + 1)
        )
    )
    next_token = None
    if len(rows) > limit:
        last = rows[limit - 1]
        next_token = encode_page_token(
            {
                "filters": filters,
                "progression": last.total_progression
                if last.total_progression is not None
                else 2.0,
                "created_at": last.created_at.isoformat(),
                "user_id": str(last.user_id),
                "id": str(last.id),
            }
        )
    return {
        "annotations": [
            {"id": str(row.id), **team_annotation_data(row)} for row in rows[:limit]
        ],
        "next_page_token": next_token,
    }


def _feed_branches(tenant_id: UUID, caller_id: UUID, snapshot: bool) -> list:
    """Initial snapshot: live rows on non-purged books. Otherwise (incremental
    and `ts:` continuation) rows and tombstones on any tenant book, plus
    visibility markers."""
    eligible = eligible_teammates(tenant_id, caller_id)
    books = select(Book.id).where(Book.tenant_id == tenant_id)
    if snapshot:
        books = books.where(Book.purged_at.is_(None))
    branches = []
    for model, kind, key in (
        (Position, "team_position", Position.book_id),
        (Annotation, "team_annotation", Annotation.id),
    ):
        branch = select(
            literal(kind).label("type"),
            model.user_id.label("user_id"),
            key.label("id"),
            model.rev.label("rev"),
        ).where(model.user_id.in_(eligible), model.book_id.in_(books))
        if snapshot:
            branch = branch.where(model.deleted_at.is_(None))
        branches.append(branch)
    if not snapshot:
        branches.append(
            select(
                literal("team_member"),
                TeamVisibilityTombstone.user_id,
                TeamVisibilityTombstone.user_id,
                TeamVisibilityTombstone.rev,
            ).where(
                TeamVisibilityTombstone.tenant_id == tenant_id,
                TeamVisibilityTombstone.user_id != caller_id,
            )
        )
    return branches


def _entity(kind: str, row, user_id: UUID, rev: int) -> dict:
    deleted = row is None or row.deleted_at is not None
    if kind == "team_position":
        data = team_position_data(row) if not deleted else None
        entity_id = str(row.book_id)
    else:
        data = team_annotation_data(row) if not deleted else None
        entity_id = str(row.id)
    return {
        "type": kind,
        "id": entity_id,
        "user_id": str(user_id),
        "rev": rev,
        "deleted": deleted,
        "data": data or {"book_id": str(row.book_id), "user_id": str(user_id)},
    }


def team_changes(engine: Engine, user_id: UUID, cursor: str | None, limit: int) -> dict:
    incoming = decode_team_cursor(cursor) if cursor is not None else None
    with (
        engine.connect().execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        ) as connection,
        Session(connection) as session,
        session.begin(),
    ):
        state = session.get(SyncState, 1)
        tenant_id = session.scalar(select(User.tenant_id).where(User.id == user_id))
        reseed = session.scalar(
            select(Tenant.team_reseed_epoch).where(Tenant.id == tenant_id)
        )
        if incoming:
            validate_team_cursor(
                incoming,
                state.epoch,
                tenant_id,
                reseed,
                state.head_rev,
                state.min_valid_rev,
            )
        after = incoming.rev if incoming else 0
        feed = union_all(*_feed_branches(tenant_id, user_id, incoming is None))
        feed = feed.subquery()
        rows = session.execute(
            select(feed).where(feed.c.rev > after).order_by(feed.c.rev).limit(limit + 1)
        ).all()
        has_more = len(rows) > limit
        rows = rows[:limit]
        loaded = {}
        for model, kind, key in (
            (Position, "team_position", Position.book_id),
            (Annotation, "team_annotation", Annotation.id),
        ):
            keys = [(row.user_id, row.id) for row in rows if row.type == kind]
            if keys:
                for entity in session.scalars(
                    select(model).where(tuple_(model.user_id, key).in_(keys))
                ):
                    loaded[(kind, entity.user_id, getattr(entity, key.key))] = entity
        changes = []
        for row in rows:
            if row.type == "team_member":
                changes.append(
                    {
                        "type": "team_member",
                        "id": str(row.user_id),
                        "user_id": str(row.user_id),
                        "rev": row.rev,
                        "deleted": True,
                        "data": {"user_id": str(row.user_id)},
                    }
                )
            else:
                entity = loaded[(row.type, row.user_id, row.id)]
                changes.append(_entity(row.type, entity, row.user_id, row.rev))
        if not has_more:
            next_cursor = encode_team_cursor(
                "ti", state.epoch, tenant_id, reseed, state.head_rev
            )
        elif incoming is not None and incoming.kind == "ti":
            next_cursor = encode_team_cursor(
                "ti", state.epoch, tenant_id, reseed, rows[-1].rev
            )
        else:
            snapshot_head = incoming.snapshot_head if incoming else state.head_rev
            next_cursor = encode_team_cursor(
                "ts", state.epoch, tenant_id, reseed, rows[-1].rev, snapshot_head
            )
        return {
            "changes": changes,
            "cursor": next_cursor,
            "has_more": has_more,
            "head_rev": state.head_rev,
        }
