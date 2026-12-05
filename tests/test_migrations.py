import logging
from io import StringIO
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


@pytest.mark.parametrize("override", [False, True])
def test_offline_migrations_use_configured_url(
    monkeypatch: pytest.MonkeyPatch, override: bool
) -> None:
    output = StringIO()
    config = Config(str(ALEMBIC_INI), output_buffer=output)
    url = "postgresql+psycopg://booksync:booksync@localhost/booksync"
    monkeypatch.setenv("BOOKSYNC_DATABASE_URL", "invalid" if override else url)
    if override:
        config.set_main_option("sqlalchemy.url", url)
    logger = logging.getLogger("booksync.migration_test")
    monkeypatch.setattr(logger, "disabled", False)

    command.upgrade(config, "head", sql=True)

    assert "0001_baseline" in output.getvalue()
    assert not logger.disabled


def test_upgrade_head_uses_supplied_database(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOOKSYNC_DATABASE_URL", "invalid")
    config = Config(str(ALEMBIC_INI))
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))

    command.upgrade(config, "head")

    engine = create_engine(database_url)
    try:
        with engine.connect() as connection:
            assert MigrationContext.configure(connection).get_current_revision() == (
                ScriptDirectory.from_config(config).get_current_head()
            )
    finally:
        engine.dispose()


def test_auth_migration_matches_models(db_engine) -> None:
    from alembic.autogenerate import compare_metadata

    from booksync.db import Base

    with db_engine.connect() as connection:
        assert (
            compare_metadata(MigrationContext.configure(connection), Base.metadata)
            == []
        )
