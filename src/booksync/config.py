import logging
from ipaddress import IPv4Network, IPv6Network, ip_network
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="BOOKSYNC_")

    database_url: str = "postgresql+psycopg://booksync:booksync@localhost:5432/booksync"
    data_dir: Path = Path("data")
    max_upload_mb: int = Field(default=200, gt=0)
    # Preserve the sync protocol's existing 4 MiB push batch allowance.
    max_request_body_bytes: int = Field(default=4 * 1024**2, gt=0)
    convert_timeout_s: int = Field(default=120, gt=0)
    convert_concurrency: int = Field(default=1, gt=0)
    convert_spool_dir: Path = Path("/var/lib/shpindex/convert")
    push_max_ops: int = Field(default=500, gt=0)
    pull_max_limit: int = Field(default=1000, gt=0)
    upload_chunk_size: int = Field(default=8388608, gt=0)
    tombstone_retention_days: int = Field(default=180, gt=0)
    jobs_enabled: bool = True
    trusted_proxies: list[IPv4Network | IPv6Network] = Field(default_factory=list)
    log_level: Literal["critical", "error", "warning", "info", "debug", "trace"] = (
        "info"
    )

    @model_validator(mode="after")
    def spool_dir_outside_data_dir(self) -> "Settings":
        # Spool cleanup removes non-socket entries, so it must never reach data.
        data, spool = self.data_dir.resolve(), self.convert_spool_dir.resolve()
        if spool == data or data in spool.parents or spool in data.parents:
            raise ValueError(
                f"convert_spool_dir ({spool}) must differ from, and not contain "
                f"or sit inside, data_dir ({data})"
            )
        return self

    @field_validator("convert_concurrency")
    @classmethod
    def clamp_convert_concurrency(cls, value: int) -> int:
        # A compromised parser could read other jobs waiting in the spool.
        if value > 1:
            logger.warning("BOOKSYNC_CONVERT_CONCURRENCY=%d clamped to 1", value)
            return 1
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def normalize_log_level(cls, value: object) -> object:
        return value.lower() if isinstance(value, str) else value

    @field_validator("trusted_proxies", mode="before")
    @classmethod
    def parse_trusted_proxies(cls, value: object) -> object:
        if isinstance(value, list):
            return [ip_network(item, strict=False) for item in value]
        return value
