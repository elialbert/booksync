import base64
import re

from fastapi import Response
from fastapi.responses import StreamingResponse

from booksync.epub.metadata import RASTER_TYPES
from booksync.errors import ApiError
from booksync.library.filenames import content_disposition
from booksync.models import Blob, Book
from booksync.storage import BlobStore


def _range(value: str, size: int) -> tuple[int, int]:
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", value)
    if match is None or not any(match.groups()):
        raise ValueError
    first, last = match.groups()
    if not first:
        suffix = int(last)
        if not suffix:
            raise ValueError
        start, end = max(0, size - suffix), size - 1
    else:
        start = int(first)
        end = min(int(last), size - 1) if last else size - 1
    if start > end or start >= size:
        raise ValueError
    return start, end


def _matches(if_none_match: str | None, etag: str) -> bool:
    return if_none_match is not None and any(
        value.strip().removeprefix("W/") in {etag, "*"}
        for value in if_none_match.split(",")
    )


def download_cover(
    store: BlobStore, cover: Blob | None, if_none_match: str | None
) -> Response:
    # Serve only the raster types extraction stores; never anything sniffable.
    if cover is None or cover.media_type not in RASTER_TYPES:
        raise ApiError(404, "no_cover", "No cover", "This book has no cover")
    etag = f'"sha256:{cover.sha256}"'
    headers = {"ETag": etag, "X-Content-Type-Options": "nosniff"}
    if _matches(if_none_match, etag):
        return Response(status_code=304, headers=headers)
    headers["Content-Length"] = str(cover.size)
    return StreamingResponse(
        store.chunks(cover.sha256, 0, cover.size),
        media_type=cover.media_type,
        headers=headers,
    )


def download_book(
    store: BlobStore,
    book: Book,
    range_header: str | None,
    if_range: str | None,
    if_none_match: str | None,
) -> Response:
    file = next((file for file in book.files if file.role == "epub"), None)
    if file is None:
        raise ApiError(404, "not_found", "Not found", "The book has no EPUB file.")
    sha256, size = file.blob_sha256, file.blob.size
    etag = f'"sha256:{sha256}"'
    digest = base64.b64encode(bytes.fromhex(sha256)).decode()
    headers = {
        "ETag": etag,
        "Content-Digest": f"sha-256=:{digest}:",
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": content_disposition(file.filename),
    }
    if _matches(if_none_match, etag):
        return Response(status_code=304, headers=headers)
    start, end = 0, size - 1
    status = 200
    # Unsupported units and multiple ranges fall back to the full response.
    if (
        range_header is not None
        and range_header.startswith("bytes=")
        and "," not in range_header
        and (if_range is None or if_range == etag)
    ):
        try:
            start, end = _range(range_header, size)
        except ValueError as exc:
            raise ApiError(
                416,
                "range_not_satisfiable",
                "Range not satisfiable",
                "Range not satisfiable",
                headers={**headers, "Content-Range": f"bytes */{size}"},
            ) from exc
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(end - start + 1)
    return StreamingResponse(
        store.chunks(sha256, start, end - start + 1),
        status_code=status,
        media_type="application/epub+zip",
        headers=headers,
    )
