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


@pytest.mark.parametrize(
    "name,default",
    [
        ("max_upload_mb", 200),
        ("max_request_body_bytes", 4 * 1024**2),
        ("convert_timeout_s", 120),
        ("push_max_ops", 500),
        ("pull_max_limit", 1000),
        ("upload_chunk_size", 8388608),
        ("tombstone_retention_days", 180),
    ],
)
def test_limit_settings(
    monkeypatch: pytest.MonkeyPatch, name: str, default: int
) -> None:
    monkeypatch.delenv(f"BOOKSYNC_{name.upper()}", raising=False)
    assert getattr(Settings(), name) == default
    monkeypatch.setenv(f"BOOKSYNC_{name.upper()}", "123")
    assert getattr(Settings(), name) == 123
    monkeypatch.setenv(f"BOOKSYNC_{name.upper()}", "0")
    with pytest.raises(ValidationError):
        Settings()


def test_convert_concurrency_is_clamped_to_one(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("BOOKSYNC_CONVERT_CONCURRENCY", raising=False)
    assert Settings().convert_concurrency == 1
    assert "clamped" not in caplog.text
    monkeypatch.setenv("BOOKSYNC_CONVERT_CONCURRENCY", "4")
    assert Settings().convert_concurrency == 1
    assert "clamped to 1" in caplog.text
    monkeypatch.setenv("BOOKSYNC_CONVERT_CONCURRENCY", "0")
    with pytest.raises(ValidationError):
        Settings()


def test_jobs_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOOKSYNC_JOBS_ENABLED", raising=False)
    assert Settings().jobs_enabled is True
    monkeypatch.setenv("BOOKSYNC_JOBS_ENABLED", "false")
    assert Settings().jobs_enabled is False


def test_trusted_proxies_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from ipaddress import ip_address

    monkeypatch.delenv("BOOKSYNC_TRUSTED_PROXIES", raising=False)
    assert Settings().trusted_proxies == []
    monkeypatch.setenv(
        "BOOKSYNC_TRUSTED_PROXIES", '["10.0.0.1", "192.0.2.0/24", "2001:db8::/32"]'
    )
    networks = Settings().trusted_proxies
    assert ip_address("10.0.0.1") in networks[0]
    assert ip_address("10.0.0.2") not in networks[0]
    assert ip_address("192.0.2.5") in networks[1]
    assert ip_address("2001:db8::1") in networks[2]
    monkeypatch.setenv("BOOKSYNC_TRUSTED_PROXIES", '["not-an-ip"]')
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize(
    "spool", ["/srv/data", "/srv/data/convert", "/srv", "/srv/data/../data"]
)
def test_convert_spool_dir_must_not_overlap_data_dir(
    monkeypatch: pytest.MonkeyPatch, spool: str
) -> None:
    monkeypatch.setenv("BOOKSYNC_DATA_DIR", "/srv/data")
    monkeypatch.setenv("BOOKSYNC_CONVERT_SPOOL_DIR", spool)
    with pytest.raises(ValidationError, match="convert_spool_dir"):
        Settings()


def test_convert_spool_dir_outside_data_dir_is_fine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BOOKSYNC_DATA_DIR", "/srv/data")
    monkeypatch.setenv("BOOKSYNC_CONVERT_SPOOL_DIR", "/var/lib/shpindex/convert")
    assert Settings().convert_spool_dir == Path("/var/lib/shpindex/convert")
