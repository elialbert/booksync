import socket
from unittest.mock import patch

from fastapi.testclient import TestClient

from booksync.config import Settings
from booksync.main import create_app


def test_healthz_does_not_connect_to_database() -> None:
    with TestClient(create_app()) as client:
        with patch.object(
            client.app.state.engine,
            "connect",
            side_effect=AssertionError("DB accessed"),
        ):
            response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readyz_with_database(database_client: TestClient) -> None:
    response = database_client.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_readyz_with_unreachable_database() -> None:
    # Reserve a local port without listening so the connection fails immediately.
    with socket.socket() as reserved_port:
        reserved_port.bind(("127.0.0.1", 0))
        port = reserved_port.getsockname()[1]
        settings = Settings(
            database_url=f"postgresql+psycopg://booksync:booksync@127.0.0.1:{port}/booksync"
        )
        with TestClient(create_app(settings)) as client:
            response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
