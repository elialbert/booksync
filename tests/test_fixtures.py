"""Probe real committed writes across connections without adding domain tables."""

from collections.abc import Iterator

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import Engine, inspect, text


@pytest.fixture(scope="module")
def isolation_tables(db_engine: Engine) -> Iterator[None]:
    with db_engine.begin() as connection:
        connection.execute(
            text(
                'CREATE TABLE "fixture parent" '
                "(id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY)"
            )
        )
        connection.execute(
            text(
                'CREATE TABLE "fixture child" '
                '(parent_id integer REFERENCES "fixture parent" (id))'
            )
        )
    yield
    with db_engine.begin() as connection:
        connection.execute(text('DROP TABLE "fixture child", "fixture parent"'))


@pytest.mark.parametrize("iteration", [1, 2])
def test_truncation_isolation(
    db_engine: Engine, isolation_tables: None, iteration: int
) -> None:
    # Both independent tests must start empty and get identity 1. Writes commit,
    # and a second connection observes them before fixture teardown truncates.
    with db_engine.begin() as connection:
        assert connection.scalar(text('SELECT count(*) FROM "fixture parent"')) == 0
        assert connection.scalar(text('SELECT count(*) FROM "fixture child"')) == 0
        assert (
            connection.scalar(
                text('INSERT INTO "fixture parent" DEFAULT VALUES RETURNING id')
            )
            == 1
        )
        connection.execute(text('INSERT INTO "fixture child" VALUES (1)'))
    with db_engine.connect() as connection:
        assert connection.scalar(text('SELECT count(*) FROM "fixture child"')) == 1


def test_engine_is_migrated(db_engine: Engine) -> None:
    with db_engine.connect() as connection:
        assert "alembic_version" in inspect(connection).get_table_names()
        assert MigrationContext.configure(connection).get_current_revision() == (
            ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
        )


def test_client_fixture_settings(client: TestClient) -> None:
    assert client.app.state.settings.jobs_enabled is False
    assert client.app.state.settings.data_dir.is_dir()
    assert client.get("/readyz").status_code == 200


def test_client_raises_unhandled_errors(client: TestClient) -> None:
    @client.app.get("/unexpected-error")
    def unexpected_error() -> None:
        raise RuntimeError("unexpected failure")

    with pytest.raises(RuntimeError, match="unexpected failure"):
        client.get("/unexpected-error")
