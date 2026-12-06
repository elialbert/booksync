"""Annotation and book-state wire shapes shared by REST and sync."""

from booksync.library.serialize import _time, serialize_book
from booksync.models import Annotation, Book, BookState

ANNOTATION_FIELDS = (
    "kind",
    "locator",
    "file_sha256",
    "color",
    "style",
    "note",
    "title",
    "strokes",
    "opacity",
    "width",
    "layout",
    "client_data",
    "client_created_at",
)


def annotation_entity(row: Annotation) -> dict:
    data = {"book_id": str(row.book_id)}
    if row.deleted_at is None:
        data.update({field: getattr(row, field) for field in ANNOTATION_FIELDS})
        data.update(
            created_device_id=str(row.created_device_id)
            if row.created_device_id
            else None,
            created_at=_time(row.created_at),
            updated_at=_time(row.updated_at),
            client_created_at=_time(row.client_created_at)
            if row.client_created_at
            else None,
        )
    return {
        "type": "annotation",
        "id": str(row.id),
        "rev": row.rev,
        "deleted": row.deleted_at is not None,
        "data": data,
    }


def book_state_entity(row: BookState) -> dict:
    data = {"book_id": str(row.book_id)}
    if row.deleted_at is None:
        data.update(favorite=row.favorite, updated_at=_time(row.updated_at))
    return {
        "type": "book_state",
        "id": str(row.book_id),
        "rev": row.rev,
        "deleted": row.deleted_at is not None,
        "data": data,
    }


def book_entity(row: Book) -> dict:
    return {
        "type": "book",
        "id": str(row.id),
        "rev": row.rev,
        "deleted": row.purged_at is not None,
        "data": {} if row.purged_at else serialize_book(row),
    }


def rest_annotation(row: Annotation) -> dict:
    return {"id": str(row.id), "rev": row.rev, **annotation_entity(row)["data"]}
