import fcntl
import hashlib
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from fastapi import Request
from python_multipart.multipart import parse_options_header
from sqlalchemy import delete, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from booksync.auth.dependencies import tenant_read_snapshot
from booksync.converter import Converter
from booksync.errors import ApiError
from booksync.jobs import expire_uploads
from booksync.library.books import set_removed
from booksync.library.filenames import safe_filename
from booksync.library.serialize import _time, rest_book
from booksync.library.upload import import_book
from booksync.models import BookFile, Upload, User
from booksync.storage import CHUNK_SIZE, BlobStore, upload_path
from booksync.sync.revisions import locked_tenant_id

UPLOAD_TTL = timedelta(hours=24)
__all__ = [
    "create_upload",
    "delete_upload",
    "expire_uploads",
    "get_upload_offset",
    "patch_upload",
    "upload_path",
]


def _offset_mismatch(current_offset: int) -> ApiError:
    return ApiError(
        409,
        "upload_offset_mismatch",
        "Upload offset mismatch",
        f"Upload offset mismatch; current offset is {current_offset}.",
        headers={"Upload-Offset": str(current_offset)},
        offset=current_offset,
    )


def _current_tenant(user_id: UUID):
    return select(User.tenant_id).where(User.id == user_id).scalar_subquery()


def _get_active_upload(
    session: Session, upload_id: UUID, user_id: UUID, tenant_id: UUID
) -> Upload:
    upload = session.scalar(
        select(Upload).where(
            Upload.id == upload_id,
            Upload.user_id == user_id,
            Upload.tenant_id == tenant_id,
            Upload.expires_at > datetime.now(UTC),
        )
    )
    if upload is None:
        raise ApiError(404, "not_found", "Upload not found", "Upload not found")
    return upload


def _discard_upload(session: Session, upload_id: UUID, path: Path) -> None:
    session.execute(delete(Upload).where(Upload.id == upload_id))
    session.commit()
    path.unlink(missing_ok=True)


def _hash_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as source:
        while chunk := source.read(CHUNK_SIZE):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _open_and_lock(path: Path) -> BinaryIO:
    try:
        handle = path.open("r+b")
    except FileNotFoundError as exc:
        raise ApiError(
            404, "not_found", "Upload not found", "Upload not found"
        ) from exc
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    except Exception:
        handle.close()
        raise
    return handle


def _reset_file_to_offset(handle: BinaryIO, offset: int) -> None:
    handle.seek(offset)
    handle.truncate(offset)


def _write_chunk(handle: BinaryIO, data: bytes) -> None:
    for pos in range(0, len(data), CHUNK_SIZE):
        handle.write(data[pos : pos + CHUNK_SIZE])


def _flush_and_sync(handle: BinaryIO) -> None:
    handle.flush()
    os.fsync(handle.fileno())


def _rollback_file(handle: BinaryIO, offset: int) -> None:
    handle.seek(offset)
    handle.truncate(offset)
    handle.flush()
    os.fsync(handle.fileno())


def create_upload(
    session: Session,
    *,
    data_dir: Path,
    user_id: UUID,
    device_id: UUID,
    sha256: str,
    size: int,
    filename: str,
    max_upload_bytes: int,
    chunk_size: int,
) -> tuple[dict, int]:
    if size > max_upload_bytes:
        raise ApiError(
            413, "payload_too_large", "Payload too large", "Upload too large"
        )
    normalized_sha = sha256.lower()
    clean_name = safe_filename(filename)

    # Lock and refresh membership before both the hash lookup and session
    # creation, holding the sync_state lock through commit so a concurrent
    # team move cannot leave an upload bound to the former tenant.
    tenant_id = locked_tenant_id(session, user_id)
    file = session.scalar(
        select(BookFile).where(
            BookFile.tenant_id == tenant_id, BookFile.blob_sha256 == normalized_sha
        )
    )
    if file is not None and file.book.purged_at is None:
        book = file.book
        if book.removed_at is not None:
            set_removed(session, book, False, device_id)
            session.flush()
        result = rest_book(book)
        session.commit()
        return {"status": "exists", "book": result}, 200

    expires_at = datetime.now(UTC) + UPLOAD_TTL
    upload = Upload(
        user_id=user_id,
        tenant_id=tenant_id,
        sha256=normalized_sha,
        size=size,
        offset=0,
        filename=clean_name,
        expires_at=expires_at,
    )
    session.add(upload)
    session.flush()
    payload = {
        "id": str(upload.id),
        "offset": upload.offset,
        "expires_at": _time(upload.expires_at),
        "chunk_size": chunk_size,
    }
    path = upload_path(data_dir, upload.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.touch(exist_ok=True)
        session.commit()
    except Exception:
        session.rollback()
        path.unlink(missing_ok=True)
        raise
    return payload, 201


def get_upload_offset(
    session: Session, upload_id: UUID, user_id: UUID, tenant_id: UUID
) -> int:
    upload = _get_active_upload(session, upload_id, user_id, tenant_id)
    return upload.offset


def delete_upload(
    session: Session, data_dir: Path, upload_id: UUID, user_id: UUID
) -> None:
    deleted = session.scalar(
        delete(Upload)
        .where(
            Upload.id == upload_id,
            Upload.user_id == user_id,
            Upload.tenant_id == _current_tenant(user_id),
            Upload.expires_at > datetime.now(UTC),
        )
        .returning(Upload.id)
    )
    if deleted is None:
        raise ApiError(404, "not_found", "Upload not found", "Upload not found")
    session.commit()
    upload_path(data_dir, upload_id).unlink(missing_ok=True)


def _read_upload_snapshot(
    session: Session, upload_id: UUID, user_id: UUID
) -> tuple[int, int, str, str]:
    with tenant_read_snapshot(session, user_id) as tenant_id:
        upload = _get_active_upload(session, upload_id, user_id, tenant_id)
        return upload.offset, upload.size, upload.sha256, upload.filename


def _advance_upload_offset(
    session: Session,
    upload_id: UUID,
    user_id: UUID,
    expected_offset: int,
    new_offset: int,
) -> None:
    upload = session.scalar(
        select(Upload)
        .where(
            Upload.id == upload_id,
            Upload.user_id == user_id,
            Upload.tenant_id == _current_tenant(user_id),
            Upload.expires_at > datetime.now(UTC),
        )
        .with_for_update()
    )
    if upload is None:
        session.rollback()
        raise ApiError(404, "not_found", "Upload not found", "Upload not found")
    if upload.offset != expected_offset:
        current = upload.offset
        session.rollback()
        raise _offset_mismatch(current)
    upload.offset = new_offset
    upload.expires_at = datetime.now(UTC) + UPLOAD_TTL
    session.commit()


def _finalize_upload(
    session: Session,
    *,
    data_dir: Path,
    upload_id: UUID,
    user_id: UUID,
    device_id: UUID,
    total_size: int,
    expected_sha256: str,
    filename: str,
    path: Path,
    converter: Converter,
    max_upload_bytes: int,
) -> tuple[dict, bool]:
    # Confirm upload still exists before hashing/importing.
    exists = session.scalar(
        select(Upload.id).where(
            Upload.id == upload_id,
            Upload.user_id == user_id,
            Upload.tenant_id == _current_tenant(user_id),
        )
    )
    session.rollback()
    if exists is None:
        raise ApiError(404, "not_found", "Upload not found", "Upload not found")

    try:
        actual_sha256, actual_size = _hash_file(path)
    except FileNotFoundError as exc:
        if session.get(Upload, upload_id) is None:
            raise ApiError(
                404, "not_found", "Upload not found", "Upload not found"
            ) from exc
        raise
    if actual_size != total_size or actual_sha256 != expected_sha256:
        _discard_upload(session, upload_id, path)
        raise ApiError(
            422, "checksum_mismatch", "Validation failed", "Checksum mismatch"
        )
    try:
        return import_book(
            session,
            BlobStore(data_dir),
            path=path,
            size=total_size,
            sha256=actual_sha256,
            filename=filename,
            device_id=device_id,
            user_id=user_id,
            upload_id=upload_id,
            converter=converter,
            max_upload_bytes=max_upload_bytes,
        )
    except FileNotFoundError as exc:
        session.rollback()
        if session.get(Upload, upload_id) is None:
            raise ApiError(
                404, "not_found", "Upload not found", "Upload not found"
            ) from exc
        raise
    except ApiError as exc:
        if exc.status == 422:
            _discard_upload(session, upload_id, path)
        raise


def _parse_non_negative_int(raw: str | None, name: str) -> int:
    if raw is None or re.fullmatch(r"[0-9]+", raw.strip()) is None:
        raise ApiError(400, "bad_request", "Bad request", f"Invalid {name} header")
    return int(raw.strip())


async def patch_upload(
    request: Request,
    session: Session,
    *,
    data_dir: Path,
    upload_id: UUID,
    user_id: UUID,
    device_id: UUID,
) -> tuple[dict | None, bool, int]:
    media_type, _ = parse_options_header(request.headers.get("content-type"))
    if media_type != b"application/offset+octet-stream":
        raise ApiError(
            415,
            "unsupported_media_type",
            "Unsupported media type",
            "Expected application/offset+octet-stream",
        )
    client_offset = _parse_non_negative_int(
        request.headers.get("upload-offset"), "Upload-Offset"
    )
    raw_length = request.headers.get("content-length")
    content_length = (
        _parse_non_negative_int(raw_length, "Content-Length")
        if raw_length is not None
        else None
    )

    # End auth's read transaction before reading the upload row or body.
    await run_in_threadpool(session.rollback)
    current_offset, total_size, _, _ = await run_in_threadpool(
        _read_upload_snapshot, session, upload_id, user_id
    )
    if client_offset != current_offset:
        raise _offset_mismatch(current_offset)
    if content_length is not None and content_length > total_size - current_offset:
        raise ApiError(
            413,
            "payload_too_large",
            "Payload too large",
            "Upload chunk exceeds declared size",
        )

    path = upload_path(data_dir, upload_id)
    handle = await run_in_threadpool(_open_and_lock, path)
    try:
        current_offset, total_size, expected_sha256, filename = await run_in_threadpool(
            _read_upload_snapshot, session, upload_id, user_id
        )
        if client_offset != current_offset:
            raise _offset_mismatch(current_offset)
        remaining = total_size - current_offset
        if content_length is not None and content_length > remaining:
            raise ApiError(
                413,
                "payload_too_large",
                "Payload too large",
                "Upload chunk exceeds declared size",
            )

        await run_in_threadpool(_reset_file_to_offset, handle, current_offset)
        written = 0
        try:
            async for data in request.stream():
                if not data:
                    continue
                if written + len(data) > remaining:
                    raise ApiError(
                        413,
                        "payload_too_large",
                        "Payload too large",
                        "Upload chunk exceeds declared size",
                    )
                await run_in_threadpool(_write_chunk, handle, data)
                written += len(data)
        except BaseException:
            await run_in_threadpool(_rollback_file, handle, current_offset)
            raise

        await run_in_threadpool(_flush_and_sync, handle)
        new_offset = current_offset + written
        if new_offset < total_size:
            await run_in_threadpool(
                _advance_upload_offset,
                session,
                upload_id,
                user_id,
                current_offset,
                new_offset,
            )
            return None, False, new_offset

        book, deduplicated = await run_in_threadpool(
            _finalize_upload,
            session,
            data_dir=data_dir,
            upload_id=upload_id,
            user_id=user_id,
            device_id=device_id,
            total_size=total_size,
            expected_sha256=expected_sha256,
            filename=filename,
            path=path,
            converter=request.app.state.converter,
            max_upload_bytes=request.app.state.settings.max_upload_mb * 1024**2,
        )
        return book, deduplicated, new_offset
    finally:
        await run_in_threadpool(handle.close)
