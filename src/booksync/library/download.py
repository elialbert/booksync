import base64
import re

from fastapi import Response
from fastapi.responses import StreamingResponse

from booksync.errors import ApiError
from booksync.library.filenames import content_disposition
from booksync.models import Book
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


def download_book(
    store: BlobStore,
    book: Book,
    range_header: str | None,
    if_range: str | None,
    if_none_match: str | None,
) -> Response:
    file = next(file for file in book.files if file.role == "epub")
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
    if if_none_match is not None and any(
        value.strip().removeprefix("W/") in {etag, "*"}
        for value in if_none_match.split(",")
    ):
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
