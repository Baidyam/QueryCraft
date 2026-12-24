"""Typed application settings, read from environment variables and `.env`.

Connection strings are wrapped in SecretStr so they never appear in logs,
reprs or tracebacks by accident.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Admin connection: only the data loader uses it.
    admin_database_url: SecretStr | None = None
    # Read-only connection: the only one the text-to-SQL system may use.
    reader_database_url: SecretStr | None = None

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: Literal["console", "json"] = "console"

    # Per-query limits, enforced by the application on every reader query.
    query_timeout_ms: int = Field(default=15_000, gt=0, le=300_000)
    query_max_rows: int = Field(default=1_000, gt=0, le=100_000)

    def require_admin_url(self) -> str:
        if self.admin_database_url is None:
            raise ConfigError("ADMIN_DATABASE_URL is not set (see .env.example)")
        return self.admin_database_url.get_secret_value()

    def require_reader_url(self) -> str:
        if self.reader_database_url is None:
            raise ConfigError("READER_DATABASE_URL is not set (see .env.example)")
        return self.reader_database_url.get_secret_value()


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
