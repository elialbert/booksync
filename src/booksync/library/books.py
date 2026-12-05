from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import column, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from booksync.api.pagination import decode_page_token, encode_page_token
from booksync.errors import ApiError
from booksync.library.serialize import rest_book
from booksync.models import Book, Position
from booksync.sync.revisions import allocate_rev, lock_sync_state


def get_book(session: Session, book_id: UUID) -> Book:
    book = session.scalar(
        select(Book).where(Book.id == book_id, Book.purged_at.is_(None))
    )
    if book is None:
        raise ApiError(404, "not_found", "Book not found", "Book not found")
    return book


def set_removed(session: Session, book: Book, removed: bool, device_id: UUID) -> None:
    """Caller must hold sync_state's lock before reading the book."""
    if (book.removed_at is not None) == removed:
        return
    book.rev = allocate_rev(session)
    book.updated_at = datetime.now(UTC)
    book.removed_at = book.updated_at if removed else None
    book.field_meta = {
        **book.field_meta,
        "removed": {"rev": book.rev, "device": str(device_id)},
    }


def remove_book(
    session: Session, book_id: UUID, device_id: UUID, if_match: str | None
) -> None:
    lock_sync_state(session)
    book = get_book(session, book_id)
    if if_match is not None:
        try:
            if not if_match.startswith('"') or not if_match.endswith('"'):
                raise ValueError
            base_rev = int(if_match[1:-1])
            if base_rev < 0:
                raise ValueError
        except ValueError as exc:
            raise ApiError(
                400, "bad_request", "Bad request", "Invalid If-Match revision"
            ) from exc
        removed_rev = book.field_meta.get("removed", {}).get("rev", 0)
        if book.removed_at is None and removed_rev > base_rev:
            raise ApiError(
                409,
                "precondition_failed",
                "Precondition failed",
                "Book removal changed",
            )
    set_removed(session, book, True, device_id)
    session.commit()


def list_books(
    session: Session,
    *,
    user_id: UUID,
    q: str | None,
    tag: str | None,
    removed: bool,
    sort: Literal["title", "added", "recent"],
    limit: int,
    page_token: str | None,
) -> dict:
    statement = select(Book).where(Book.purged_at.is_(None))
    statement = statement.where(
        Book.removed_at.is_not(None) if removed else Book.removed_at.is_(None)
    )
    if q:
        # Treat q as a literal substring, not SQL's '%' / '_' wildcard language.
        pattern = (
            "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        )
        authors = func.jsonb_array_elements(Book.authors).table_valued(
            column("value", JSONB)
        )
        author_match = (
            select(1)
            .select_from(authors)
            .where(authors.c.value["name"].astext.ilike(pattern, escape="\\"))
            .exists()
        )
        statement = statement.where(
            or_(
                Book.title.ilike(pattern, escape="\\"),
                Book.series.ilike(pattern, escape="\\"),
                author_match,
            )
        )
    if tag is not None:
        statement = statement.where(Book.tags.contains([tag]))
    if sort == "recent":
        statement = statement.outerjoin(
            Position,
            (Position.book_id == Book.id)
            & (Position.user_id == user_id)
            & Position.deleted_at.is_(None),
        )
        # A finite sentinel keeps keyset pagination simple for unread books.
        key = func.coalesce(Position.updated_at, datetime.min.replace(tzinfo=UTC))
    else:
        key = func.lower(Book.sort_title) if sort == "title" else Book.created_at
    filters = {
        "q": q,
        "tag": tag,
        "removed": removed,
        "sort": sort,
        **({"user_id": str(user_id)} if sort == "recent" else {}),
    }
    if page_token is not None:
        token = decode_page_token(page_token)
        try:
            if token["filters"] != filters:
                raise ValueError
            value = token["key"]
            if not isinstance(value, str):
                raise ValueError
            if sort != "title":
                value = datetime.fromisoformat(value)
                if value.tzinfo is None:
                    raise ValueError
            book_id = UUID(token["id"])
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ApiError(
                400, "bad_request", "Bad request", "Invalid page token"
            ) from exc
        comparison = tuple_(key, Book.id)
        statement = statement.where(
            comparison > tuple_(value, book_id)
            if sort == "title"
            else comparison < tuple_(value, book_id)
        )
    statement = statement.order_by(
        key.asc() if sort == "title" else key.desc(),
        Book.id.asc() if sort == "title" else Book.id.desc(),
    )
    # Use Postgres's actual sort key in the cursor: Python's Unicode lower()
    # need not agree with the database collation's lower().
    rows = list(session.execute(statement.add_columns(key).limit(limit + 1)))
    books = [row[0] for row in rows[:limit]]
    token = None
    if len(rows) > limit:
        last = books[-1]
        last_key = rows[limit - 1][1]
        token = encode_page_token(
            {
                "filters": filters,
                "key": last_key if sort == "title" else last_key.isoformat(),
                "id": str(last.id),
            }
        )
    return {"items": [rest_book(book) for book in books], "next_page_token": token}
