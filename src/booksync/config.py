from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="BOOKSYNC_")

    database_url: str = "postgresql+psycopg://booksync:booksync@localhost:5432/booksync"
    data_dir: Path = Path("data")
    log_level: Literal["critical", "error", "warning", "info", "debug", "trace"] = (
        "info"
    )
