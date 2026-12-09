import errno
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Literal
from uuid import UUID
from zipfile import is_zipfile

from fastapi import Request
from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from booksync.converter import Converter, conversion_failed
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

    def __init__(
        self,
        incoming: IncomingBlob,
        check_csrf: Callable[[str | None], None] | None = None,
    ):
        self.incoming = incoming
        self.check_csrf = check_csrf
        self.csrf_checked = False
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
            # Browser forms put the token first. Refuse reordered/missing tokens
            # before writing a single file byte, even on a chunked request.
            if self.check_csrf is not None and not self.csrf_checked:
                self.check_csrf(None)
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
        if self.name == b"csrf" and self.check_csrf is not None:
            self.check_csrf(bytes(self.value).decode("utf-8", "replace"))
            self.csrf_checked = True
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


async def receive_upload(
    request: Request,
    incoming: IncomingBlob,
    *,
    check_csrf: Callable[[str | None], None] | None = None,
) -> UploadResult:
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
    handler = _MultipartUpload(incoming, check_csrf)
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
    if check_csrf is not None and not handler.csrf_checked:
        # No csrf part and no file part: still a missing token (403), not a 422.
        check_csrf(None)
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


class UnsafePathError(ValueError):
    """Raised when a local import path is a symlink, non-regular, or escapes root."""


def open_directory_nofollow(path: Path) -> int:
    """Open `path` as a directory without following a symlink at `path` itself."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    try:
        return os.open(path, os.O_RDONLY | o_directory | nofollow)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UnsafePathError("symlink") from exc
        if exc.errno == errno.ENOTDIR:
            try:
                if stat.S_ISLNK(os.lstat(path).st_mode):
                    raise UnsafePathError("symlink") from exc
            except OSError:
                pass
        raise


def open_regular_file_nofollow(
    source_path: Path,
    *,
    root: Path | None = None,
    root_fd: int | None = None,
) -> BinaryIO:
    """Open a regular file without following symlinks, enforcing root containment.

    When `root_fd` is given, every component of `source_path` is resolved
    relative to that already-pinned directory descriptor without re-resolving
    any root path. When `root` is given without `root_fd`, `root` itself is
    opened with `O_DIRECTORY | O_NOFOLLOW` and every component under it is
    opened with `O_NOFOLLOW`. `O_NONBLOCK` prevents FIFOs from hanging before
    `fstat` rejects non-regular files.
    """
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    file_flags = os.O_RDONLY | nofollow | nonblock

    if root_fd is not None or root is not None:
        if root_fd is not None:
            if source_path.is_absolute():
                if root is None:
                    raise UnsafePathError("resolves outside import root")
                try:
                    rel = source_path.relative_to(root)
                except ValueError as exc:
                    raise UnsafePathError("resolves outside import root") from exc
            else:
                rel = source_path
        else:
            assert root is not None
            try:
                rel = source_path.relative_to(root)
            except ValueError as exc:
                raise UnsafePathError("resolves outside import root") from exc

        parts = rel.parts
        if not parts or any(part in {"", ".", ".."} for part in parts):
            raise UnsafePathError("resolves outside import root")

        if root_fd is not None:
            cur_fd = root_fd
            owns_cur = False
        else:
            assert root is not None
            cur_fd = open_directory_nofollow(root)
            owns_cur = True

        try:
            for part in parts[:-1]:
                try:
                    next_fd = os.open(
                        part,
                        os.O_RDONLY | o_directory | nofollow,
                        dir_fd=cur_fd,
                    )
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise UnsafePathError("symlink") from exc
                    if exc.errno == errno.ENOTDIR:
                        try:
                            if stat.S_ISLNK(os.lstat(part, dir_fd=cur_fd).st_mode):
                                raise UnsafePathError("symlink") from exc
                        except OSError:
                            pass
                    raise
                if owns_cur:
                    os.close(cur_fd)
                cur_fd = next_fd
                owns_cur = True
            try:
                file_fd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise UnsafePathError("symlink") from exc
                raise
        finally:
            if owns_cur:
                os.close(cur_fd)
    else:
        try:
            file_fd = os.open(source_path, file_flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise UnsafePathError("symlink") from exc
            raise

    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafePathError("not a regular file")
    except Exception:
        os.close(file_fd)
        raise
    return os.fdopen(file_fd, "rb")


def detect_book_format(
    path: Path, *, root: Path | None = None, root_fd: int | None = None
) -> Literal["epub", "kindle"] | None:
    """Detect EPUB or Kindle bytes by magic header, matching the upload path."""
    source = (
        open_regular_file_nofollow(path, root=root, root_fd=root_fd)
        if root is not None or root_fd is not None
        else path.open("rb")
    )
    with source:
        source.seek(60)
        if source.read(8) == b"BOOKMOBI":
            return "kindle"
        source.seek(0)
        if is_zipfile(source):
            return "epub"
    return None


def import_local_file(
    session: Session,
    store: BlobStore,
    *,
    source_path: Path,
    filename: str | None = None,
    root: Path | None = None,
    root_fd: int | None = None,
    device_id: UUID,
    user_id: UUID,
    converter: Converter | None = None,
    max_upload_bytes: int = 200 * 1024**2,
) -> tuple[dict, bool]:
    """Stream a local file through the exact same ingest path as HTTP uploads."""
    safe_name = safe_filename(filename if filename is not None else source_path.name)
    with IncomingBlob(store.data_dir, max_upload_bytes) as incoming:
        with open_regular_file_nofollow(
            source_path, root=root, root_fd=root_fd
        ) as source:
            while chunk := source.read(CHUNK_SIZE):
                incoming.write(chunk)
        sha256 = incoming.finish()
        return import_book(
            session,
            store,
            path=incoming.path,
            size=incoming.size,
            sha256=sha256,
            filename=safe_name,
            device_id=device_id,
            user_id=user_id,
            converter=converter,
            max_upload_bytes=max_upload_bytes,
        )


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
    converter: Converter | None = None,
    max_upload_bytes: int = 200 * 1024**2,
) -> tuple[dict, bool]:
    book_format = detect_book_format(path)
    if book_format is None:
        raise ApiError(
            422,
            "unsupported_format",
            "Unsupported format",
            "Expected EPUB or Kindle bytes.",
        )
    if book_format == "epub":
        return _import_epub(
            session,
            store,
            path=path,
            size=size,
            sha256=sha256,
            filename=filename,
            device_id=device_id,
            user_id=user_id,
            upload_id=upload_id,
        )
    # Avoid depending on Calibre for a known original. This first lookup is
    # only a hint: purge and tenant moves can race it, so repeat under the same
    # sync lock used by imports before restoring a book or consuming an upload.
    original_query = (
        select(BookFile)
        .join(User, User.tenant_id == BookFile.tenant_id)
        .where(
            User.id == user_id,
            BookFile.role == "original",
            BookFile.blob_sha256 == sha256,
        )
    )
    if session.scalar(original_query) is not None:
        lock_sync_state(session)
        original_file = session.scalar(original_query)
        if original_file is not None:
            _consume_upload(session, upload_id, original_file.tenant_id)
            book = original_file.book
            if book.removed_at is not None:
                set_removed(session, book, False, device_id)
            store.install(path, sha256)
            session.flush()
            result = rest_book(book)
            session.commit()
            return result, True
    # Release the lookup transaction/connection before waiting for conversion.
    session.rollback()
    if converter is None:
        raise conversion_failed("Converter unavailable.")
    # This function is invoked in a worker thread by every upload route.
    # Converting, hashing, validating and extraction all precede the sync lock.
    with IncomingBlob(store.data_dir, max_upload_bytes) as converted:
        converter.convert(path, converted)
        epub_sha256 = converted.finish()
        return _import_epub(
            session,
            store,
            path=converted.path,
            size=converted.size,
            sha256=epub_sha256,
            filename=str(Path(filename).with_suffix(".epub")),
            device_id=device_id,
            user_id=user_id,
            upload_id=upload_id,
            original=(path, size, sha256, filename),
        )


def _consume_upload(session: Session, upload_id: UUID | None, tenant_id: UUID) -> None:
    if upload_id is not None:
        deleted = session.execute(
            delete(Upload).where(Upload.id == upload_id, Upload.tenant_id == tenant_id)
        ).rowcount
        if not deleted:
            session.rollback()
            raise ApiError(404, "not_found", "Upload not found", "Upload not found")


def _import_epub(
    session: Session,
    store: BlobStore,
    *,
    path: Path,
    size: int,
    sha256: str,
    filename: str,
    device_id: UUID,
    user_id: UUID,
    upload_id: UUID | None,
    original: tuple[Path, int, str, str] | None = None,
) -> tuple[dict, bool]:
    title = validate_epub(path, filename)
    source_filename = original[3] if original is not None else filename
    extracted = extract_and_store(path, store.data_dir, filename=source_filename)
    lock_sync_state(session)
    # Re-read under the lock: a team move may have committed since auth.
    tenant_id = session.scalar(select(User.tenant_id).where(User.id == user_id))
    _consume_upload(session, upload_id, tenant_id)

    def find_file(digest: str) -> BookFile | None:
        return session.scalar(
            select(BookFile).where(
                BookFile.tenant_id == tenant_id, BookFile.blob_sha256 == digest
            )
        )

    # Original identity takes precedence: Calibre output is not byte-stable.
    # Both lookups are serialized with imports and purge by sync_state.
    original_file = find_file(original[2]) if original is not None else None
    file = original_file if original_file is not None else find_file(sha256)
    deduplicated = file is not None
    if file is not None:
        book = file.book
        if book.removed_at is not None:
            set_removed(session, book, False, device_id)
        if original is None:
            store.install(path, sha256)
    else:
        store.install(path, sha256)
        session.execute(
            insert(Blob)
            .values(sha256=sha256, size=size, media_type="application/epub+zip")
            .on_conflict_do_nothing(index_elements=[Blob.sha256])
        )
        insert_cover_blob(session, extracted.cover)
        book = Book(
            tenant_id=tenant_id,
            rev=allocate_rev(session),
            field_meta={},
            **extracted.values(title),
        )
        book.files.append(
            BookFile(
                tenant_id=tenant_id,
                role="epub",
                blob_sha256=sha256,
                filename=filename,
                index_state="pending",
            )
        )
        session.add(book)
    if original is not None:
        original_path, original_size, original_sha256, original_filename = original
        store.install(original_path, original_sha256)
        if original_file is None:
            session.execute(
                insert(Blob)
                .values(
                    sha256=original_sha256,
                    size=original_size,
                    media_type=(
                        "application/vnd.amazon.ebook"
                        if Path(original_filename).suffix.lower() == ".azw3"
                        else "application/x-mobipocket-ebook"
                    ),
                )
                .on_conflict_do_nothing(index_elements=[Blob.sha256])
            )
            book.files.append(
                BookFile(
                    tenant_id=tenant_id,
                    role="original",
                    blob_sha256=original_sha256,
                    filename=original_filename,
                    index_state="skipped",
                )
            )
    session.flush()
    result = rest_book(book)
    session.commit()
    return result, deduplicated
