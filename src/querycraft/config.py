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

    # LLM: any provider with an OpenAI-compatible chat API (see querycraft.llm).
    llm_provider: Literal["openrouter", "gemini", "openai", "mistral", "ollama"] = "openrouter"
    # Primary model. None = the provider's default from llm.PROVIDERS.
    llm_model: str | None = None
    # Comma-separated backup models, tried in order when the primary is down
    # (connection error, 429, 5xx, model not found) or returns unusable output.
    # None = the provider's default backup; "" = no backup.
    llm_fallback_models: str | None = None
    # After a model fails as unavailable, skip it for this many seconds.
    llm_cooldown_s: float = Field(default=60.0, ge=0)
    # SDK retries per model before falling back (low, so failover is fast).
    llm_max_retries: int = Field(default=1, ge=0, le=5)
    # Override the provider's endpoint (for example a proxy or a remote Ollama).
    llm_base_url: str | None = None
    # Optional; only sent to models that support it (OpenAI/Gemini reasoning models).
    llm_reasoning_effort: Literal["minimal", "low", "medium", "high"] | None = None
    llm_max_tokens: int = Field(default=4_000, gt=0, le=64_000)
    llm_timeout_s: float = Field(default=60.0, gt=0)
    # One key per provider; only the active provider's key is used.
    openrouter_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    mistral_api_key: SecretStr | None = None

    # Spending guard: refuse new LLM calls once the recorded spend reaches this.
    # Also set a hard limit in the provider's billing console; this is a second layer.
    llm_budget_usd: float = Field(default=5.0, ge=0)
    llm_spend_file: str = ".querycraft/spend.json"
    # Override the price table (USD per million tokens) for models it doesn't know.
    llm_price_input: float | None = Field(default=None, ge=0)
    llm_price_output: float | None = Field(default=None, ge=0)

    # How many times a failed or rejected SQL draft is sent back for repair.
    max_repairs: int = Field(default=2, ge=0, le=5)

    def api_key_for(self, provider: str) -> str | None:
        key: SecretStr | None = {
            "openrouter": self.openrouter_api_key,
            "gemini": self.gemini_api_key,
            "openai": self.openai_api_key,
            "mistral": self.mistral_api_key,
        }.get(provider)
        return key.get_secret_value() if key else None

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
