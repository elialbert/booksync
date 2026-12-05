from pathlib import Path

import pytest
from pydantic import ValidationError

from booksync.config import Settings


def test_settings_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "BOOKSYNC_DATABASE_URL", "postgresql+psycopg://reader:password@db/library"
    )
    monkeypatch.setenv("BOOKSYNC_DATA_DIR", "/srv/booksync")
    monkeypatch.setenv("BOOKSYNC_LOG_LEVEL", "debug")

    settings = Settings()

    assert settings.database_url == "postgresql+psycopg://reader:password@db/library"
    assert settings.data_dir == Path("/srv/booksync")
    assert settings.log_level == "debug"


def test_settings_reject_invalid_log_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOKSYNC_LOG_LEVEL", "invalid")
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize("level", ["DEBUG", "Info", "WaRnInG", "TRACE"])
def test_log_level_is_case_insensitive(
    monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    monkeypatch.setenv("BOOKSYNC_LOG_LEVEL", level)
    assert Settings().log_level == level.lower()
