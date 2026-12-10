import logging
from html.parser import HTMLParser
from importlib.metadata import version
from typing import Annotated
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from fastapi import Depends, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel

from booksync.api.dependencies import ClientInfo, get_client_info
from booksync.errors import PROBLEM_TYPE, ApiError


def test_server(client: TestClient) -> None:
    response = client.get("/v1/server")
    assert response.status_code == 200
    assert response.json() == {
        "name": "booksync",
        "version": version("booksync"),
        "api_versions": ["v1"],
        "sync_protocol": 1,
        "min_sync_protocol": 1,
        "limits": {
            "max_upload_mb": 200,
            "push_max_ops": 500,
            "pull_max_limit": 1000,
            "upload_chunk_size": 8388608,
        },
        "features": [
            "resumable_uploads",
            "search",
            "agent_tokens",
            "device_library_management",
            "collections",
            "prefs",
        ],
    }


def test_server_uses_settings_without_database(client: TestClient) -> None:
    settings = client.app.state.settings
    settings.max_upload_mb = 12
    settings.push_max_ops = 13
    settings.pull_max_limit = 14
    settings.upload_chunk_size = 15
    with patch.object(
        client.app.state.engine, "connect", side_effect=AssertionError("DB accessed")
    ):
        response = client.get("/v1/server")
    assert response.json()["limits"] == {
        "max_upload_mb": 12,
        "push_max_ops": 13,
        "pull_max_limit": 14,
        "upload_chunk_size": 15,
    }


def test_api_error(client: TestClient) -> None:
    @client.app.get("/problem")
    def problem() -> None:
        raise ApiError(
            410,
            "cursor_expired",
            "Cursor expired",
            "Cursor is older than retained tombstones; perform a full resync.",
            reason="pruned",
        )

    response = client.get("/problem")
    assert response.status_code == 410
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": PROBLEM_TYPE,
        "title": "Cursor expired",
        "status": 410,
        "code": "cursor_expired",
        "detail": "Cursor is older than retained tombstones; perform a full resync.",
        "reason": "pruned",
        "errors": [],
    }


class Locator(BaseModel):
    href: str


class Fields(BaseModel):
    locator: Locator


class Op(BaseModel):
    fields: Fields


class Push(BaseModel):
    ops: list[Op]


def test_validation_error(client: TestClient) -> None:
    @client.app.post("/validate")
    def validate(push: Push, limit: int) -> None:
        pass

    response = client.post(
        "/validate?limit=secret-value",
        json={
            "ops": [
                {"fields": {"locator": {"href": "a"}}},
                {"fields": {"locator": {"href": "b"}}},
                {"fields": {"locator": {}}},
            ]
        },
    )
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": PROBLEM_TYPE,
        "title": "Validation failed",
        "status": 422,
        "code": "validation_failed",
        "detail": "Request validation failed.",
        "errors": [
            {"path": "limit", "code": "int_parsing"},
            {"path": "ops[2].fields.locator.href", "code": "required"},
        ],
    }
    assert "secret-value" not in response.text


@pytest.mark.parametrize("body", ["{invalid", '{"ops": [', '{"ops": [{"fields": }]}'])
def test_malformed_json(client: TestClient, body: str) -> None:
    @client.app.post("/validate")
    def validate(push: Push) -> None:
        pass

    response = client.post(
        "/validate", content=body, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 400
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "bad_request"
    assert response.json()["errors"] == []


@pytest.mark.parametrize("client", [{"raise_server_exceptions": False}], indirect=True)
def test_unhandled_error(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    @client.app.get("/crash")
    def crash() -> None:
        raise RuntimeError("private database credentials")

    with caplog.at_level(logging.ERROR, logger="booksync.errors"):
        response = client.get("/crash")
    assert response.status_code == 500
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": PROBLEM_TYPE,
        "title": "Internal server error",
        "status": 500,
        "code": "internal",
        "detail": "An internal error occurred.",
        "errors": [],
    }
    assert "private" not in response.text
    assert any(record.exc_info for record in caplog.records)
    assert "private database credentials" in caplog.text


@pytest.mark.parametrize(
    "status,code",
    [
        (400, "bad_request"),
        (401, "unauthenticated"),
        (403, "forbidden"),
        (404, "not_found"),
        (405, "bad_request"),
        (409, "precondition_failed"),
        (410, "gone"),
        (413, "payload_too_large"),
        (415, "unsupported_media_type"),
        (416, "range_not_satisfiable"),
        (422, "validation_failed"),
        (426, "client_too_old"),
        (429, "rate_limited"),
        (500, "internal"),
        (503, "unavailable"),
    ],
)
def test_http_errors(client: TestClient, status: int, code: str) -> None:
    @client.app.get("/http-error")
    def http_error() -> None:
        raise HTTPException(status, "Public detail", headers={"Retry-After": "10"})

    response = client.get("/http-error")
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["retry-after"] == "10"
    assert response.json()["code"] == code
    assert response.json()["detail"] == "Public detail"
    assert response.json()["errors"] == []


def test_framework_errors(client: TestClient) -> None:
    assert client.get("/missing").json()["code"] == "not_found"
    response = client.post("/healthz")
    assert response.status_code == 405
    assert response.headers["allow"] == "GET"
    assert response.json()["code"] == "bad_request"


def test_versioned_openapi_and_docs(client: TestClient) -> None:
    response = client.get("/v1/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    assert schema["info"]["title"] == "Shpindex"
    assert "/v1/server" in schema["paths"]
    assert "/healthz" in schema["paths"]
    assert "/readyz" in schema["paths"]
    assert schema["components"]["schemas"]["ServerInfo"]["examples"]
    assert "/v1/openapi.json" in client.get("/v1/docs").text
    for path in ["/openapi.json", "/docs", "/v1/healthz", "/v1/readyz"]:
        assert client.get(path).status_code == 404


def test_docs_use_local_assets(client: TestClient) -> None:
    class AssetParser(HTMLParser):
        urls: list[str]

        def __init__(self) -> None:
            super().__init__()
            self.urls = []

        def handle_starttag(
            self, tag: str, attrs: list[tuple[str, str | None]]
        ) -> None:
            if tag in {"script", "link"}:
                self.urls.extend(
                    value for key, value in attrs if key in {"src", "href"} and value
                )

    response = client.get("/v1/docs")
    assert response.status_code == 200
    assert "<title>Shpindex" in response.text
    assert "/web/static/spool-32.png" in response.text
    parser = AssetParser()
    parser.feed(response.text)
    assert len(parser.urls) >= 3  # JavaScript, stylesheet, favicon.
    origin = urlsplit(str(response.url))
    for url in parser.urls:
        asset_url = urlsplit(url)
        assert (asset_url.scheme, asset_url.netloc) == (origin.scheme, origin.netloc)
        asset = client.get(url)
        assert asset.status_code == 200
        assert asset.content
    assert '"validatorUrl": null' in response.text


@pytest.mark.parametrize(
    "header,expected",
    [
        (None, None),
        ("broken", None),
        ("reader/1 (sync -1)", None),
        ("reader/1 (sync 0)", {"name": "reader", "version": "1", "sync_protocol": 0}),
        ("reader/1", {"name": "reader", "version": "1", "sync_protocol": None}),
        (
            "vreader-ios/0.4.0 (sync 1)",
            {"name": "vreader-ios", "version": "0.4.0", "sync_protocol": 1},
        ),
    ],
)
def test_client_header_dependency(
    client: TestClient, header: str | None, expected: dict | None
) -> None:
    @client.app.get("/client-info")
    def client_info(
        info: Annotated[ClientInfo | None, Depends(get_client_info)],
    ) -> ClientInfo | None:
        return info

    response = client.get(
        "/client-info",
        headers={"Booksync-Client": header} if header is not None else {},
    )
    assert response.status_code == 200
    assert response.json() == expected
