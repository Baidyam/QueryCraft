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
    # Reject plans whose EXPLAIN total cost exceeds this. Heaviest gold query
    # costs ~27k; accidental cross joins cost 1e8+ (see docs/ENGINEERING_LOG.md).
    query_max_cost: float = Field(default=1_000_000, gt=0)

    # LLM (Claude). Credentials are resolved by the Anthropic SDK itself:
    # ANTHROPIC_API_KEY, or a profile from `ant auth login`.
    llm_model: str = "claude-opus-5-6"
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    llm_answer_effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    llm_max_tokens: int = Field(default=16_000, gt=0, le=128_000)
    llm_timeout_s: float = Field(default=120.0, gt=0)
    # Server-side fallback model if the primary model declines a request.
    llm_fallbacks: bool = True
    # How many times a failed or rejected SQL draft is sent back for repair.
    max_repairs: int = Field(default=2, ge=0, le=5)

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
