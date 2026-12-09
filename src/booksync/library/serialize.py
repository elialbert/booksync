from datetime import UTC, datetime

from booksync.models import Book


def _time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def serialize_book(book: Book) -> dict:
    """The protocol's book.data shape, shared by REST, sync and search."""
    file = next((file for file in book.files if file.role == "epub"), None)
    return {
        "title": book.title,
        "sort_title": book.sort_title,
        "authors": book.authors,
        "language": book.language,
        "publisher": book.publisher,
        "published": book.published,
        "description": book.description,
        "identifiers": book.identifiers,
        "series": book.series,
        "series_index": float(book.series_index)
        if book.series_index is not None
        else None,
        "tags": book.tags,
        "removed": book.removed_at is not None,
        "file": {
            "sha256": file.blob_sha256,
            "size": file.blob.size,
            "fingerprint": f"epub:{file.blob_sha256}:{file.blob.size}",
            "url": f"/v1/books/{book.id}/file",
        }
        if file is not None
        else None,
        "cover_url": f"/v1/books/{book.id}/cover" if book.cover_sha256 else None,
        "search_index": file.index_state if file is not None else None,
        "created_at": _time(book.created_at),
        "updated_at": _time(book.updated_at),
    }


def rest_book(book: Book) -> dict:
    return {"id": str(book.id), "rev": book.rev, **serialize_book(book)}
