from uuid import UUID

from sqlalchemy.orm import Session

from booksync.library.books import get_book
from booksync.library.serialize import rest_book
from booksync.models import Book, BookState
from booksync.sync.positions import current_position
from booksync.sync.rest import base_revision, precondition_failed, rest_write
from booksync.sync.revisions import lock_sync_state


def book_detail(session: Session, book: Book, user_id: UUID) -> dict:
    state = session.get(BookState, (user_id, book.id))
    return {
        **rest_book(book),
        "favorite": bool(state and state.deleted_at is None and state.favorite),
        "position": current_position(session, user_id, book.id),
    }


def edit_book(
    session: Session,
    book_id: UUID,
    user_id: UUID,
    device_id: UUID,
    fields: dict,
    if_match: str | None,
    *,
    remove: bool = False,
) -> dict:
    lock_sync_state(session)
    book = get_book(session, book_id)
    current = book_detail(session, book, user_id)
    base = base_revision(if_match, book.rev)
    if remove and if_match is not None and base != book.rev:
        raise precondition_failed(current)
    metadata = {key: value for key, value in fields.items() if key != "favorite"}
    rest_write(
        session,
        user_id,
        device_id,
        current,
        base_rev=base,
        type="book",
        action="update",
        id=book_id,
        fields=metadata,
    )
    if "favorite" in fields:
        state = session.get(BookState, (user_id, book_id))
        rest_write(
            session,
            user_id,
            device_id,
            current,
            base_rev=state.rev if state else 0,
            type="book_state",
            action="update",
            book_id=book_id,
            fields={"favorite": fields["favorite"]},
        )
    session.commit()
    return book_detail(session, book, user_id)
