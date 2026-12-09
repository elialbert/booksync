from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, column, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from booksync.api.pagination import decode_page_token, encode_page_token
from booksync.errors import ApiError
from booksync.library.serialize import rest_book
from booksync.models import Blob, Book, BookFile, Position
from booksync.sync.revisions import allocate_rev

SORT_DIRECTIONS = {
    "title": "asc",
    "author": "asc",
    "added": "desc",
    "size": "desc",
    "recent": "desc",
}


def get_book(session: Session, tenant_id: UUID, book_id: UUID) -> Book:
    """A live book of `tenant_id`; other tenants' ids are plain 404s."""
    book = session.scalar(
        select(Book).where(
            Book.id == book_id, Book.tenant_id == tenant_id, Book.purged_at.is_(None)
        )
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


def list_books(
    session: Session,
    *,
    tenant_id: UUID,
    user_id: UUID,
    q: str | None,
    tag: str | None,
    removed: bool,
    sort: Literal["title", "author", "added", "size", "recent"],
    limit: int,
    page_token: str | None,
    direction: Literal["asc", "desc"] | None = None,
) -> dict:
    direction = direction or SORT_DIRECTIONS[sort]
    statement = select(Book).where(
        Book.tenant_id == tenant_id, Book.purged_at.is_(None)
    )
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
        key = Position.updated_at
    elif sort == "author":
        author = Book.authors[0]
        key = func.lower(
            func.coalesce(
                func.nullif(func.trim(author["sort_name"].astext), ""),
                func.nullif(func.trim(author["name"].astext), ""),
            )
        )
    elif sort == "size":
        # Outer joins: a book without an epub file sorts last, not out of the list.
        statement = statement.outerjoin(
            BookFile, (BookFile.book_id == Book.id) & (BookFile.role == "epub")
        ).outerjoin(Blob, Blob.sha256 == BookFile.blob_sha256)
        key = Blob.size
    else:
        key = func.lower(Book.sort_title) if sort == "title" else Book.created_at
    filters = {
        "q": q,
        "tag": tag,
        "removed": removed,
        "sort": sort,
        "direction": direction,
        **({"user_id": str(user_id)} if sort == "recent" else {}),
    }
    if page_token is not None:
        token = decode_page_token(page_token)
        try:
            # Existing API cursors implied the natural direction.
            legacy = "direction" not in token["filters"]
            if legacy:
                token["filters"]["direction"] = SORT_DIRECTIONS[sort]
            if token["filters"] != filters:
                raise ValueError
            value = token["key"]
            if value is not None:
                if sort == "size":
                    if type(value) is not int or value < 0:
                        raise ValueError
                elif not isinstance(value, str):
                    raise ValueError
                elif sort in ("added", "recent"):
                    value = datetime.fromisoformat(value)
                    if value.tzinfo is None:
                        raise ValueError
                    if (
                        legacy
                        and sort == "recent"
                        and value == datetime.min.replace(tzinfo=UTC)
                    ):
                        value = None
            elif sort == "added":
                # This key is non-nullable in the database.
                raise ValueError
            book_id = UUID(token["id"])
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ApiError(
                400, "bad_request", "Bad request", "Invalid page token"
            ) from exc
        if value is None:
            after = Book.id > book_id if direction == "asc" else Book.id < book_id
            statement = statement.where(and_(key.is_(None), after))
        else:
            comparison = tuple_(key, Book.id)
            after = (
                comparison > tuple_(value, book_id)
                if direction == "asc"
                else comparison < tuple_(value, book_id)
            )
            statement = statement.where(or_(after, key.is_(None)))
    statement = statement.order_by(
        key.asc().nulls_last() if direction == "asc" else key.desc().nulls_last(),
        Book.id.asc() if direction == "asc" else Book.id.desc(),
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
                "key": last_key.isoformat()
                if isinstance(last_key, datetime)
                else last_key,
                "id": str(last.id),
            }
        )
    return {"items": [rest_book(book) for book in books], "next_page_token": token}
