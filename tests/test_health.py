import logging
import socket
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from booksync import jobs
from booksync.config import Settings
from booksync.main import create_app


def test_default_app_disables_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "_registry", {})

    async def dummy() -> None:
        pass

    jobs.register("dummy", 1, dummy)
    with patch.object(jobs, "_run") as run:
        with TestClient(create_app()) as client:
            assert client.get("/healthz").status_code == 200
        run.assert_not_called()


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


def test_readyz_with_unreachable_database(caplog: pytest.LogCaptureFixture) -> None:
    # Reserve a local port without listening so the connection fails immediately.
    with socket.socket() as reserved_port:
        reserved_port.bind(("127.0.0.1", 0))
        port = reserved_port.getsockname()[1]
        settings = Settings(
            database_url=f"postgresql+psycopg://booksync:booksync@127.0.0.1:{port}/booksync"
        )
        with TestClient(create_app(settings)) as client:
            with caplog.at_level(logging.WARNING, logger="booksync.main"):
                response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    records = [record for record in caplog.records if record.name == "booksync.main"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "connection" in records[0].getMessage().lower()


@pytest.mark.parametrize("level, expected", [("DEBUG", logging.DEBUG), ("TRACE", 5)])
def test_app_configures_logging(
    monkeypatch: pytest.MonkeyPatch, level: str, expected: int
) -> None:
    root_logger = logging.getLogger()
    monkeypatch.setattr(root_logger, "level", logging.WARNING)
    create_app(Settings(log_level=level))
    assert root_logger.level == expected
