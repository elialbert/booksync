"""Turn extracted EPUB metadata into `books` columns and a stored cover blob."""

import logging
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Engine, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from booksync.epub.metadata import MAX_COVER_SIZE, EpubMetadata, extract_metadata
from booksync.library.cleanup import clean_metadata
from booksync.models import Blob, Book
from booksync.storage import BlobStore, IncomingBlob
from booksync.sync.edits import MAX_AUTHOR_FIELD_LENGTH, MAX_AUTHORS
from booksync.sync.revisions import allocate_rev, lock_sync_state

logger = logging.getLogger(__name__)


@dataclass
class StoredCover:
    sha256: str
    size: int
    media_type: str


def _continues_cluster(previous: str, char: str) -> bool:
    """True if `char` attaches to `previous` (combining mark, ZWJ, selector)."""
    return (
        unicodedata.category(char) in {"Mn", "Me", "Mc"}
        or char in {"\u200d", "\u200c"}
        or previous == "\u200d"
        or "\U0001f3fb" <= char <= "\U0001f3ff"  # emoji skin tone modifiers
    )


def truncate_text(value: str, limit: int) -> str:
    """Cut `value` to at most `limit` characters without splitting a cluster.

    Backs off to the start of the cluster the cut would land in. A string with
    no usable boundary (all combining marks) is cut at the limit instead. A
    cluster with a base that is itself longer than the limit is dropped whole.
    """
    if len(value) <= limit:
        return value
    cut = limit
    while cut > 0 and _continues_cluster(value[cut - 1], value[cut]):
        cut -= 1
    if cut > 0:
        return value[:cut]
    # The whole prefix is one cluster. Drop it unless it has no base at all
    # (the string starts with a mark), where there is nothing to keep it with.
    return "" if not _continues_cluster("", value[0]) else value[:limit]


def bounded_authors(authors: list[dict]) -> list[dict]:
    """Truncate hostile or broken OPF authors to the REST/push limits."""
    result = [
        {key: truncate_text(value, MAX_AUTHOR_FIELD_LENGTH) for key, value in a.items()}
        for a in authors[:MAX_AUTHORS]
    ]
    if len(authors) > MAX_AUTHORS:
        logger.info(
            "Dropped extracted authors beyond the first %d entries", MAX_AUTHORS
        )
    if any(
        len(value) > MAX_AUTHOR_FIELD_LENGTH
        for author in authors[:MAX_AUTHORS]
        for value in author.values()
    ):
        logger.info(
            "Shortened extracted author fields to %d characters",
            MAX_AUTHOR_FIELD_LENGTH,
        )
    return result


@dataclass
class Extracted:
    metadata: EpubMetadata
    cover: StoredCover | None

    def values(self, fallback_title: str) -> dict:
        """Column values for a book; `title` falls back to the given title."""
        meta = self.metadata
        title = meta.title or fallback_title
        return {
            "title": title,
            "sort_title": meta.sort_title or title,
            "authors": bounded_authors(meta.authors),
            "language": meta.language,
            "publisher": meta.publisher,
            "published": meta.published,
            "description": meta.description,
            "identifiers": meta.identifiers,
            "series": meta.series,
            "series_index": meta.series_index,
            "cover_sha256": self.cover.sha256 if self.cover else None,
        }


def extract_and_store(
    path: Path, data_dir: Path, *, filename: str | None = None
) -> Extracted:
    """Extract and clean metadata and install the cover in the blob store.

    Runs before the sync_state lock: decompression and filesystem writes stay
    outside the short library transaction. A cover file installed for a book
    that turns out to be a dedup hit is content-addressed and harmless.
    """
    metadata = clean_metadata(extract_metadata(path), filename=filename)
    cover = None
    if metadata.cover is not None:
        data, media_type = metadata.cover.data, metadata.cover.media_type
        with IncomingBlob(data_dir, MAX_COVER_SIZE) as incoming:
            incoming.write(data)
            sha256 = incoming.finish()
            BlobStore(data_dir).install(incoming, sha256)
        cover = StoredCover(sha256, len(data), media_type)
        metadata.cover = None  # Don't keep the image bytes around.
    return Extracted(metadata, cover)


def insert_cover_blob(session: Session, cover: StoredCover | None) -> None:
    if cover is not None:
        session.execute(
            insert(Blob)
            .values(sha256=cover.sha256, size=cover.size, media_type=cover.media_type)
            .on_conflict_do_nothing(index_elements=[Blob.sha256])
        )


def unedited_changes(book: Book, values: dict) -> dict:
    """The values that differ from `book`, for fields with no field_meta entry.

    A field_meta entry means a user edited the field (or, for `removed`, wrote
    it); extracted values never overwrite those.
    """
    changes = {}
    for name, value in values.items():
        meta_key = "cover" if name == "cover_sha256" else name
        if meta_key in book.field_meta:
            continue
        if name == "sort_title" and "title" in book.field_meta:
            continue
        if getattr(book, name) != value:
            changes[name] = value
    return changes


@dataclass
class ReextractSummary:
    checked: int = 0
    changed: int = 0
    failed: int = 0


def reextract_books(engine: Engine, data_dir: Path) -> ReextractSummary:
    """Re-run extraction for every live book, never touching edited fields.

    Each book is extracted outside any transaction, then updated under the
    sync_state lock with a new rev so devices pull the change.
    """
    store = BlobStore(data_dir)
    summary = ReextractSummary()
    with Session(engine) as session:
        book_ids = session.scalars(
            select(Book.id).where(Book.purged_at.is_(None)).order_by(Book.created_at)
        ).all()
    for book_id in book_ids:
        summary.checked += 1
        with Session(engine) as session:
            book = session.get(Book, book_id)
            file = next((file for file in book.files if file.role == "epub"), None)
            if file is None:
                logger.warning("Book %s: no EPUB file", book_id)
                summary.failed += 1
                continue
            path = store.path(file.blob_sha256)
            filename = file.filename
            session.rollback()
            try:
                if not path.is_file():
                    raise OSError("EPUB blob is missing")
                extracted = extract_and_store(path, data_dir, filename=filename)
            except OSError as error:
                logger.warning("Book %s: %s", book_id, error)
                summary.failed += 1
                continue
            lock_sync_state(session)
            book = session.get(Book, book_id, populate_existing=True)
            if book is None or book.purged_at is not None:
                session.rollback()
                continue
            changes = unedited_changes(book, extracted.values(book.title))
            if changes:
                if "cover_sha256" in changes:
                    insert_cover_blob(session, extracted.cover)
                for name, value in changes.items():
                    setattr(book, name, value)
                book.rev = allocate_rev(session)
                book.updated_at = datetime.now(UTC)
                summary.changed += 1
            session.commit()
    return summary
