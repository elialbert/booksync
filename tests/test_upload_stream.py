import asyncio

import pytest
from starlette.requests import Request

from booksync.errors import ApiError
from booksync.library.upload import receive_upload
from booksync.storage import IncomingBlob
from booksync.web.session import WebSession


@pytest.mark.parametrize("csrf", [None, "wrong", "after-file", "é"])
def test_web_csrf_rejected_before_receiving_file(tmp_path, csrf):
    consumed = 0
    prefix = b""
    if csrf and csrf != "after-file":
        prefix = (
            b'--b\r\nContent-Disposition: form-data; name="csrf"\r\n\r\n'
            + csrf.encode()
            + b"\r\n"
        )

    async def receive():
        nonlocal consumed
        consumed += 1
        assert consumed == 1, "Read file data before validating CSRF"
        return {
            "type": "http.request",
            "body": prefix + b'--b\r\nContent-Disposition: form-data; name="file"; '
            b'filename="book.epub"\r\n\r\n',
            "more_body": True,
        }

    request = Request(
        {
            "type": "http",
            "headers": [(b"content-type", b"multipart/form-data; boundary=b")],
        },
        receive,
    )
    ws = WebSession(principal=None, csrf="correct", username="reader")
    with pytest.raises(ApiError) as error:
        with IncomingBlob(tmp_path, 2048) as incoming:
            asyncio.run(receive_upload(request, incoming, check_csrf=ws.check_csrf))
    assert error.value.status == 403
    assert consumed == 1
    assert not list((tmp_path / "tmp").iterdir())


@pytest.mark.parametrize("csrf", [None, "correct"])
def test_web_upload_without_file_still_checks_csrf(tmp_path, csrf):
    body = b'--b\r\nContent-Disposition: form-data; name="other"\r\n\r\nx\r\n'
    if csrf:
        body += (
            b'--b\r\nContent-Disposition: form-data; name="csrf"\r\n\r\n'
            + csrf.encode()
            + b"\r\n"
        )
    body += b"--b--\r\n"

    async def receive():
        return {"type": "http.request", "body": body}

    request = Request(
        {
            "type": "http",
            "headers": [(b"content-type", b"multipart/form-data; boundary=b")],
        },
        receive,
    )
    ws = WebSession(principal=None, csrf="correct", username="reader")
    with IncomingBlob(tmp_path, 2048) as incoming, pytest.raises(ApiError) as error:
        asyncio.run(receive_upload(request, incoming, check_csrf=ws.check_csrf))
    assert error.value.status == (403 if csrf is None else 422)
    assert error.value.code == ("csrf_failed" if csrf is None else "validation_failed")
    assert not list((tmp_path / "tmp").iterdir())


def test_limit_stops_receiving_body_and_cleans_temp(tmp_path):
    consumed = 0

    async def receive():
        nonlocal consumed
        consumed += 1
        if consumed == 1:
            body = (
                b'--b\r\nContent-Disposition: form-data; name="file"; '
                b'filename="book.epub"\r\n\r\n'
            )
        else:
            body = b"x" * 1024
        # There is deliberately no final boundary: the server must reject the
        # oversized file before reading an unbounded remainder of the request.
        return {"type": "http.request", "body": body, "more_body": True}

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/books",
            "headers": [(b"content-type", b"multipart/form-data; boundary=b")],
        },
        receive,
    )
    with pytest.raises(ApiError) as error:
        with IncomingBlob(tmp_path, 2048) as incoming:
            asyncio.run(receive_upload(request, incoming))
    assert error.value.status == 413
    assert consumed <= 5
    assert not list((tmp_path / "tmp").iterdir())


def test_fragmented_multipart_checksum_after_file(tmp_path):
    import hashlib

    body = (
        b'--b\r\nContent-Disposition: form-data; name="file"; '
        b'filename="book.epub"\r\n\r\nbytes\r\n'
        b'--b\r\nContent-Disposition: form-data; name="sha256"\r\n\r\n'
        + hashlib.sha256(b"bytes").hexdigest().encode()
        + b'\r\n--b\r\nContent-Disposition: form-data; name="future-field"\r\n\r\n'
        b"ignored\r\n--b--\r\n"
    )
    position = 0

    async def receive():
        nonlocal position
        chunk = body[position : position + 3]
        position += len(chunk)
        return {
            "type": "http.request",
            "body": chunk,
            "more_body": position < len(body),
        }

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/books",
            "headers": [(b"content-type", b"multipart/form-data; boundary=b")],
        },
        receive,
    )
    with IncomingBlob(tmp_path, 1024) as incoming:
        result = asyncio.run(receive_upload(request, incoming))
        assert result.sha256 == hashlib.sha256(b"bytes").hexdigest()
        assert result.filename == "book.epub"
        assert incoming.path.read_bytes() == b"bytes"
    assert not list((tmp_path / "tmp").iterdir())


def test_web_upload_without_any_part_is_csrf_403_not_missing_file_422(tmp_path):
    sent = False

    async def receive():
        nonlocal sent
        sent = True
        return {"type": "http.request", "body": b"--b--\r\n", "more_body": False}

    request = Request(
        {
            "type": "http",
            "headers": [(b"content-type", b"multipart/form-data; boundary=b")],
        },
        receive,
    )
    ws = WebSession(principal=None, csrf="correct", username="reader")
    with pytest.raises(ApiError) as error:
        with IncomingBlob(tmp_path, 2048) as incoming:
            asyncio.run(receive_upload(request, incoming, check_csrf=ws.check_csrf))
    assert sent and error.value.status == 403
