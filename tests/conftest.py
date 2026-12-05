import os
import secrets
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, inspect, text

from booksync.config import Settings
from booksync.db import create_db_engine
from booksync.main import create_app


@pytest.fixture(autouse=True)
def _disable_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    # Jobs tests opt in through explicit Settings or the registry lifespan.
    monkeypatch.setenv("BOOKSYNC_JOBS_ENABLED", "false")


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("BOOKSYNC_TEST_DATABASE_URL")
    if not url:
        pytest.skip("BOOKSYNC_TEST_DATABASE_URL is not set")
    return url


@pytest.fixture(scope="session")
def db_engine(database_url: str) -> Iterator[Engine]:
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    command.upgrade(config, "head")
    engine = create_db_engine(Settings(database_url=database_url, jobs_enabled=False))
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def _truncate_database(request: pytest.FixtureRequest) -> Iterator[None]:
    # Only tests using the database need a configured URL. Run after their
    # connections/clients close, and discover tables added by later tasks too.
    engine = (
        request.getfixturevalue("db_engine")
        if "db_engine" in request.fixturenames
        else None
    )
    yield
    if engine is not None:
        with engine.begin() as connection:
            preparer = engine.dialect.identifier_preparer
            tables = [
                preparer.quote(table)
                for table in inspect(connection).get_table_names()
                if table != "alembic_version"
            ]
            if tables:
                connection.execute(
                    text(f"TRUNCATE TABLE {', '.join(tables)} RESTART IDENTITY CASCADE")
                )
            if "sync_state" in tables:
                connection.execute(
                    text(
                        "INSERT INTO sync_state (id, head_rev, min_valid_rev, epoch) "
                        "VALUES (1, 0, 0, :epoch)"
                    ),
                    {"epoch": secrets.token_hex(16)},
                )


@pytest.fixture
def client(
    db_engine: Engine, tmp_path: Path, request: pytest.FixtureRequest
) -> Iterator[TestClient]:
    settings = Settings(
        database_url=db_engine.url.render_as_string(hide_password=False),
        data_dir=tmp_path,
        jobs_enabled=False,
    )
    options = getattr(request, "param", {})
    with TestClient(create_app(settings), **options) as client:
        yield client


@pytest.fixture
def database_client(client: TestClient) -> TestClient:
    return client
