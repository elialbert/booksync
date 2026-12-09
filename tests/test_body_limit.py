import asyncio
import json
from uuid import uuid4

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from booksync.config import Settings
from booksync.main import create_app


def test_default_body_limit_preserves_four_mib_sync_allowance():
    app = create_app()

    @app.post("/body-probe")
    async def probe(request: Request):
        return {"size": len(await request.body())}

    with TestClient(app) as client:
        size = 4 * 1024**2
        response = client.post("/body-probe", content=b"x" * size)
        assert response.status_code == 200
        assert response.json() == {"size": size}
        assert client.post("/body-probe", content=b"x" * (size + 1)).status_code == 413


@pytest.mark.parametrize(
    "path,content_type",
    [
        ("/web/login", "application/x-www-form-urlencoded"),
        ("/web/login", "multipart/form-data; boundary=b"),
        ("/v1/auth/login", "application/json"),
        ("/healthz", "application/octet-stream"),
    ],
)
@pytest.mark.parametrize("length", [None, b"1", b"1000000"])
def test_body_limit_stops_before_unbounded_remainder(path, content_type, length):
    app = create_app(Settings(max_request_body_bytes=32))
    consumed = 0
    sent = []

    async def receive():
        nonlocal consumed
        consumed += 1
        assert consumed <= 3, "Read the unbounded remainder"
        return {"type": "http.request", "body": b"x" * 16, "more_body": True}

    async def send(message):
        sent.append(message)

    headers = [(b"content-type", content_type.encode())]
    if length is not None:
        headers.append((b"content-length", length))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "scheme": "http",
        "method": "POST",
        "path": path,
        "query_string": b"",
        "headers": headers,
    }
    asyncio.run(app(scope, receive, send))
    assert sent[0]["status"] == 413
    problem = json.loads(b"".join(m.get("body", b"") for m in sent))
    assert problem["code"] == "payload_too_large"
    assert consumed == (0 if length == b"1000000" else 3)


def test_disconnect_during_buffering_returns_without_unhandled_error(caplog):
    app = create_app()
    messages = iter(
        [
            {"type": "http.request", "body": b"partial", "more_body": True},
            {"type": "http.disconnect"},
        ]
    )
    sent = []

    async def receive():
        return next(messages, {"type": "http.disconnect"})

    async def send(message):
        sent.append(message)

    asyncio.run(
        app(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "scheme": "http",
                "method": "POST",
                "path": "/v1/auth/login",
                "query_string": b"",
                "headers": [],
            },
            receive,
            send,
        )
    )
    assert sent[0]["status"] == 499
    assert "Unhandled request exception" not in caplog.text


def test_body_limit_accepts_exact_boundary_and_replays_body():
    body = b'{"username":"reader"}'
    with TestClient(create_app(Settings(max_request_body_bytes=len(body)))) as client:
        # Validation proves the JSON reached FastAPI intact at the limit.
        response = client.post(
            "/v1/auth/login", content=body, headers={"Content-Type": "application/json"}
        )
        assert response.status_code == 422
        assert "password" in {e["path"] for e in response.json()["errors"]}
        assert client.post("/v1/auth/login", content=body + b" ").status_code == 413


@pytest.mark.parametrize(
    "method,path,expected",
    [
        ("POST", "/v1/books", 401),
        ("POST", "/web/books/upload", 303),
        ("PATCH", f"/v1/uploads/{uuid4()}", 401),
        ("POST", "/v1/uploads", 413),
        ("PATCH", "/v1/books", 413),
        ("POST", "/web/books/upload/extra", 413),
        ("POST", "/v1/books/extra", 413),
        ("PATCH", "/v1/uploads/id/extra", 413),
    ],
)
def test_only_streaming_upload_routes_keep_their_own_limit(method, path, expected):
    with TestClient(create_app(Settings(max_request_body_bytes=8))) as client:
        response = client.request(
            method, path, content=b"x" * 9, follow_redirects=False
        )
    assert response.status_code == expected


@pytest.mark.parametrize("length", ["-1", "oops", "1,2", "", "9" * 5000])
def test_invalid_or_oversized_content_length_is_rejected(length):
    with TestClient(create_app(Settings(max_request_body_bytes=8))) as client:
        response = client.post("/web/login", headers={"Content-Length": length})
    assert response.status_code == (413 if length.isdecimal() else 400)


@pytest.mark.parametrize("resumable", [False, True])
def test_authenticated_upload_exceeds_ordinary_body_limit(
    client, library_users, epub_factory, resumable
):
    import hashlib

    data = epub_factory()
    user = library_users[0]
    settings = client.app.state.settings.model_copy(
        update={"max_request_body_bytes": 64}
    )
    if resumable:
        response = client.post(
            "/v1/uploads",
            headers=user.headers,
            json={
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "filename": "book.epub",
            },
        )
        assert response.status_code == 201
        path = f"/v1/uploads/{response.json()['id']}"
    with TestClient(create_app(settings)) as limited:
        if resumable:
            response = limited.patch(
                path,
                content=data,
                headers={
                    **user.headers,
                    "Upload-Offset": "0",
                    "Content-Type": "application/offset+octet-stream",
                },
            )
        else:
            response = limited.post(
                "/v1/books",
                headers=user.headers,
                files={"file": ("book.epub", data, "application/epub+zip")},
            )
    assert response.status_code == 201, response.text


def test_client_disconnect_mid_body_is_a_quiet_disconnect_not_a_missing_response():
    from starlette.requests import ClientDisconnect

    from booksync.body_limit import BodyLimitMiddleware

    async def app(scope, receive, send):  # pragma: no cover - must not be reached
        raise AssertionError("handler ran after a disconnect")

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):  # pragma: no cover - no response is sent
        raise AssertionError(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/sync/push",
        "query_string": b"",
        "headers": [],
    }
    with pytest.raises(ClientDisconnect):
        asyncio.run(BodyLimitMiddleware(app, 1024)(scope, receive, send))


def test_client_disconnect_through_full_app_is_quiet(caplog, tmp_path):
    """App startup -> BodyLimit/budget middleware stack: no exception, no traceback."""
    import logging

    app = create_app()
    sent = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/sync/push",
        "raw_path": b"/v1/sync/push",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"t"), (b"content-length", b"10")],
        "client": ("127.0.0.1", 1),
        "server": ("t", 80),
        "app": app,
    }
    with caplog.at_level(logging.DEBUG):
        asyncio.run(app(scope, receive, send))
    assert not [r for r in caplog.records if r.exc_info]
    assert any("disconnected" in r.getMessage() for r in caplog.records)


def test_client_disconnect_mid_upload_stream_cleans_temp_and_is_quiet(caplog, tmp_path):
    import logging

    from starlette.requests import ClientDisconnect

    from booksync.storage import IncomingBlob

    app = create_app(Settings(data_dir=tmp_path))

    @app.post("/v1/disconnect-probe")
    async def probe(request: Request):
        with IncomingBlob(tmp_path, 1024) as blob:
            blob.write(b"partial")
            raise ClientDisconnect()

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        pass

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/disconnect-probe",
        "raw_path": b"/v1/disconnect-probe",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"t")],
        "client": ("127.0.0.1", 1),
        "server": ("t", 80),
        "app": app,
    }
    with caplog.at_level(logging.DEBUG):
        asyncio.run(app(scope, receive, send))
    assert list((tmp_path / "tmp").iterdir()) == []
    assert not [r for r in caplog.records if r.exc_info]
