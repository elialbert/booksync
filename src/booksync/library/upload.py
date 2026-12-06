import re
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from fastapi import Request
from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from booksync.epub.validate import validate_epub
from booksync.errors import ApiError
from booksync.library.books import set_removed
from booksync.library.extract import extract_and_store, insert_cover_blob
from booksync.library.filenames import safe_filename
from booksync.library.serialize import rest_book
from booksync.models import Blob, Book, BookFile, Upload, User
from booksync.storage import CHUNK_SIZE, BlobStore, IncomingBlob
from booksync.sync.revisions import allocate_rev, lock_sync_state


@dataclass
class UploadResult:
    filename: str
    sha256: str
    fields: dict[str, str] = field(default_factory=dict)


class _MultipartUpload:
    """Feed bounded request chunks directly into the blob writer.

    Starlette's ordinary UploadFile parser spools the entire body before an
    endpoint can enforce its file limit. These callbacks enforce it immediately,
    including for chunked requests without a Content-Length.
    """

    def __init__(self, incoming: IncomingBlob):
        self.incoming = incoming
        self.filename: str | None = None
        self.checksum: bytes | None = None
        self.ended = False
        self.part_count = 0
        self.fields: dict[str, str] = {}

    def on_part_begin(self) -> None:
        self.part_count += 1
        if self.part_count > 32:
            raise ApiError(
                400, "bad_request", "Bad request", "Too many multipart fields"
            )
        self.headers: dict[bytes, bytes] = {}
        self.header_name = bytearray()
        self.header_value = bytearray()
        self.header_size = 0
        self.name = b""
        self.value = bytearray()

    def _header(self, target: bytearray, data: bytes, start: int, end: int) -> None:
        self.header_size += end - start
        if self.header_size > 8192:
            raise ApiError(
                400, "bad_request", "Bad request", "Multipart headers too large"
            )
        target.extend(data[start:end])

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._header(self.header_name, data, start, end)

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._header(self.header_value, data, start, end)

    def on_header_end(self) -> None:
        key = bytes(self.header_name).lower()
        if key in self.headers:
            raise ApiError(
                400, "bad_request", "Bad request", "Duplicate multipart header"
            )
        self.headers[key] = bytes(self.header_value)
        self.header_name.clear()
        self.header_value.clear()

    def on_headers_finished(self) -> None:
        kind, options = parse_options_header(self.headers.get(b"content-disposition"))
        if kind != b"form-data":
            raise ApiError(
                400, "bad_request", "Bad request", "Expected multipart form-data"
            )
        self.name = options.get(b"name", b"")
        if self.name == b"file":
            if self.filename is not None or b"filename" not in options:
                raise ApiError(
                    422,
                    "validation_failed",
                    "Validation failed",
                    "Expected one file field",
                )
            self.filename = safe_filename(
                options[b"filename"].decode("utf-8", "replace")
            )
        elif self.name == b"sha256" and self.checksum is not None:
            raise ApiError(
                422, "validation_failed", "Validation failed", "Duplicate sha256 field"
            )

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self.name == b"file":
            self.incoming.write(data[start:end])
        else:
            if len(self.value) + end - start > 8192:
                raise ApiError(
                    400, "bad_request", "Bad request", "Multipart field too large"
                )
            self.value.extend(data[start:end])

    def on_part_end(self) -> None:
        if self.name == b"sha256":
            self.checksum = bytes(self.value)
        elif self.name != b"file":
            # Small text fields (e.g. the web UI's CSRF token); first one wins.
            self.fields.setdefault(
                self.name.decode("utf-8", "replace"),
                bytes(self.value).decode("utf-8", "replace"),
            )

    def on_end(self) -> None:
        self.ended = True


async def receive_upload(request: Request, incoming: IncomingBlob) -> UploadResult:
    media_type, options = parse_options_header(request.headers.get("content-type"))
    if media_type != b"multipart/form-data":
        raise ApiError(
            415,
            "unsupported_media_type",
            "Unsupported media type",
            "Expected multipart/form-data",
        )
    boundary = options.get(b"boundary", b"")
    if not boundary or len(boundary) > 70 or b"\r" in boundary or b"\n" in boundary:
        raise ApiError(400, "bad_request", "Bad request", "Invalid multipart boundary")
    handler = _MultipartUpload(incoming)
    callbacks = {
        name: getattr(handler, name) for name in dir(handler) if name.startswith("on_")
    }
    parser = MultipartParser(boundary, callbacks)
    total = 0
    try:
        async for data in request.stream():
            # Bound all multipart overhead, not just the file and each field.
            total += len(data)
            if total > incoming.max_size + 64 * 1024:
                raise ApiError(
                    413, "payload_too_large", "Payload too large", "Upload too large"
                )
            for offset in range(0, len(data), CHUNK_SIZE):
                await run_in_threadpool(
                    parser.write, data[offset : offset + CHUNK_SIZE]
                )
        parser.finalize()
    except MultipartParseError as exc:
        raise ApiError(
            400, "bad_request", "Bad request", "Malformed multipart body"
        ) from exc
    if not handler.ended:
        raise ApiError(400, "bad_request", "Bad request", "Incomplete multipart body")
    if handler.filename is None:
        raise ApiError(
            422, "validation_failed", "Validation failed", "Missing file field"
        )
    sha256 = await run_in_threadpool(incoming.finish)
    if handler.checksum is not None:
        if re.fullmatch(rb"[0-9a-fA-F]{64}", handler.checksum) is None:
            raise ApiError(
                422, "validation_failed", "Validation failed", "Expected a hex sha256"
            )
        if handler.checksum.decode().lower() != sha256:
            raise ApiError(
                422, "checksum_mismatch", "Validation failed", "Checksum mismatch"
            )
    return UploadResult(handler.filename, sha256, handler.fields)


def import_book(
    session: Session,
    store: BlobStore,
    *,
    path: Path,
    size: int,
    sha256: str,
    filename: str,
    device_id: UUID,
    user_id: UUID,
    upload_id: UUID | None = None,
) -> tuple[dict, bool]:
    title = validate_epub(path, filename)
    extracted = extract_and_store(path, store.data_dir)
    # Hashing, decompression and extraction precede this short lock. Installing
    # under it prevents blob GC from unlinking an old orphan during a re-import.
    # Auth may already have opened a transaction; commit only this library write.
    lock_sync_state(session)
    # Re-read under the lock: a team move may have committed since auth.
    tenant_id = session.scalar(select(User.tenant_id).where(User.id == user_id))
    if upload_id is not None:
        deleted = session.execute(
            delete(Upload).where(Upload.id == upload_id, Upload.tenant_id == tenant_id)
        ).rowcount
        if not deleted:
            session.rollback()
            raise ApiError(404, "not_found", "Upload not found", "Upload not found")
    store.install(path, sha256)
    # Dedup is per tenant (§10): another tenant's copy of the same bytes only
    # shares the global blob row, never the book.
    file = session.scalar(
        select(BookFile).where(
            BookFile.tenant_id == tenant_id, BookFile.blob_sha256 == sha256
        )
    )
    deduplicated = file is not None
    if file is not None:
        book = file.book
        if book.removed_at is not None:
            set_removed(session, book, False, device_id)
    else:
        session.execute(
            insert(Blob)
            .values(
                sha256=sha256,
                size=size,
                media_type="application/epub+zip",
            )
            .on_conflict_do_nothing(index_elements=[Blob.sha256])
        )
        insert_cover_blob(session, extracted.cover)
        # Extracted metadata fills a new book only: a dedup hit keeps the
        # library's (possibly user-edited) row. Extracted fields get no
        # field_meta entry (§5: absent = rev 0).
        book = Book(
            tenant_id=tenant_id,
            rev=allocate_rev(session),
            field_meta={},
            **extracted.values(title),
        )
        file = BookFile(
            tenant_id=tenant_id,
            role="epub",
            blob_sha256=sha256,
            filename=filename,
            index_state="pending",
        )
        book.files.append(file)
        session.add(book)
    session.flush()
    result = rest_book(book)
    session.commit()
    return result, deduplicated
