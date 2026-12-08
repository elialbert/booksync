"""Irreversible library purge, serialized with every other feed writer."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from booksync.library.books import get_book
from booksync.library.serialize import rest_book
from booksync.models import Annotation, BookFile, BookState, DevicePosition, Position
from booksync.models.device_library import (
    DeviceLibraryActivity,
    DeviceLibraryIntent,
    DeviceLibraryReport,
)
from booksync.sync.entities import ANNOTATION_FIELDS
from booksync.sync.rest import base_revision, precondition_failed
from booksync.sync.revisions import locked_tenant_id
from booksync.sync.writes import write_fields


def purge_book(
    session: Session, user_id: UUID, book_id: UUID, if_match: str | None
) -> None:
    tenant_id = locked_tenant_id(session, user_id)
    book = get_book(session, tenant_id, book_id)
    if base_revision(if_match, book.rev) != book.rev:
        raise precondition_failed(rest_book(book))
    from booksync.sync.collections import tombstone_members

    tombstone_members(session, book_ids=[book_id])
    now = datetime.now(UTC)
    # Keep only identity and revision bookkeeping on tombstones.
    write_fields(
        session,
        book,
        dict.fromkeys(
            (
                "title",
                "sort_title",
                "language",
                "publisher",
                "published",
                "description",
                "series",
                "series_index",
                "cover_sha256",
                "removed_at",
            )
        )
        | dict(authors=[], identifiers=[], tags=[], field_meta={}, purged_at=now),
    )
    for model, payload in (
        (Annotation, (*ANNOTATION_FIELDS, "total_progression", "created_device_id")),
        (BookState, ("favorite",)),
        (
            Position,
            ("locator", "total_progression", "file_sha256", "device_id", "client_time"),
        ),
    ):
        # Do not renew the retention period or revision of an existing tombstone.
        for row in session.scalars(
            select(model)
            .where(model.book_id == book_id, model.deleted_at.is_(None))
            .order_by(model.user_id, model.rev)
        ):
            values = dict.fromkeys(payload) | {"deleted_at": now}
            if model in (Annotation, BookState):
                values["field_meta"] = {}
            write_fields(session, row, values)
    for model in (DeviceLibraryIntent, DeviceLibraryReport, DeviceLibraryActivity):
        session.execute(delete(model).where(model.book_id == book_id))
    session.execute(delete(DevicePosition).where(DevicePosition.book_id == book_id))
    session.execute(delete(BookFile).where(BookFile.book_id == book_id))
    session.commit()
