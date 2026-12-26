"""Typed application settings, read from environment variables and `.env`.

Connection strings are wrapped in SecretStr so they never appear in logs,
reprs or tracebacks by accident.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Admin connection: only the data loader uses it.
    admin_database_url: SecretStr | None = None
    # Read-only connection: the only one the text-to-SQL system may use.
    reader_database_url: SecretStr | None = None
    # Audit database (separate from the data): append-only for the app role.
    # Unset = questions are not recorded (a warning is logged).
    app_database_url: SecretStr | None = None
    # Passwords for the roles `querycraft db migrate` creates (app writer,
    # Grafana read-only). Only the migrate command reads them.
    app_db_password: SecretStr | None = None
    grafana_db_password: SecretStr | None = None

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
    # Where spend is recorded. "file": a JSON file, for one process on one
    # machine. "postgres": billing.llm_spend in the app database, shared by the
    # CLI, eval runs and every API instance (needs APP_DATABASE_URL).
    llm_spend_store: Literal["file", "postgres"] = "file"
    llm_spend_file: str = ".querycraft/spend.json"
    # Override the price table (USD per million tokens) for models it doesn't know.
    llm_price_input: float | None = Field(default=None, ge=0)
    llm_price_output: float | None = Field(default=None, ge=0)

    # How many times a failed or rejected SQL draft is sent back for repair.
    max_repairs: int = Field(default=2, ge=0, le=5)

    # --- Audit trail and tracing (see docs/OBSERVABILITY.md) ---
    environment: Literal["development", "ci", "staging", "production"] = "development"
    # Who is asking. The CLI has no login, so this is a label (overridable per call).
    querycraft_user: str = "local"
    audit_result_rows: int = Field(default=50, ge=0, le=1_000)  # result rows kept per query
    # Mask emails, phone numbers, CPF and card-like numbers before anything is
    # stored or sent to the tracing backend.
    audit_redact_pii: bool = True
    audit_retention_days: int = Field(default=90, ge=1)
    # Tracing: OpenTelemetry spans exported to Langfuse (or printed with "console").
    tracing_exporter: Literal["langfuse", "console", "none"] = "langfuse"
    langfuse_host: str = "https://cloud.langfuse.com"
    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_project_id: str | None = None

    # --- HTTP service (Phase D, `querycraft serve`) ---
    # Redis for the answer cache and rate limits shared across instances.
    # Unset = in-process versions (fine for a single process).
    redis_url: SecretStr | None = None
    api_cache_ttl_seconds: int = Field(default=86_400, ge=0)  # 0 = no answer cache
    # Part of the cache key: bump it when the data is reloaded, so old answers expire.
    data_version: str = "olist-2018"
    api_key_cache_seconds: float = Field(default=60, ge=0)  # how fast a revocation applies
    # Reuse a user's spent-today total for this long (the daily budget check).
    api_spend_cache_seconds: float = Field(default=2, ge=0, le=60)
    api_max_question_chars: int = Field(default=500, ge=10, le=5_000)
    # Single-flight: identical new questions arriving together wait for the first
    # one's answer instead of each calling the LLM. The wait is bounded; after it
    # a waiter computes the answer itself. 0 turns single-flight off.
    api_singleflight_wait_seconds: float = Field(default=30, ge=0, le=120)
    # The lock expires on its own after this long (a crashed request can't hold it).
    api_singleflight_lock_seconds: float = Field(default=90, gt=0, le=600)
    # Connection pools (HTTP service only; the CLI opens one connection per use).
    # Per instance and per pool: keep instances x db_pool_max under the roles'
    # connection limits (reader: READER_CONNECTION_LIMIT, app role: 20).
    db_pool_min: int = Field(default=1, ge=0, le=50)
    db_pool_max: int = Field(default=5, ge=1, le=50)
    db_pool_timeout_seconds: float = Field(default=5, gt=0, le=60)
    # Prometheus metrics on their own port, for the internal network only
    # (never the public API port). 0 = off; the containers use 9100.
    metrics_port: int = Field(default=0, ge=0, le=65_535)
    # Worker threads for the API's (synchronous) endpoints. A question holds its
    # thread while it waits for the LLM, so this caps the questions in flight
    # per instance. The library default is 40; the load test found that limit
    # (docs/LOADTEST.md). Threads that wait on I/O are cheap.
    api_threads: int = Field(default=100, ge=1, le=1_000)

    @field_validator(
        "langfuse_public_key",
        "langfuse_secret_key",
        "langfuse_project_id",
        "app_database_url",
        "redis_url",
        "openrouter_api_key",
        "gemini_api_key",
        "openai_api_key",
        "mistral_api_key",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, v: Any) -> Any:
        """`KEY=` in .env means "not set", not an empty secret."""
        return None if isinstance(v, str) and not v.strip() else v

    @model_validator(mode="after")
    def _no_placeholder_secrets_when_deployed(self) -> Settings:
        """Staging and production refuse to start with the `.env.example`
        placeholders: a copied example file must never reach a real host."""
        if self.environment not in ("staging", "production"):
            return self
        placeholders = [
            name
            for name in (
                "admin_database_url",
                "reader_database_url",
                "app_database_url",
                "app_db_password",
                "grafana_db_password",
            )
            if (v := getattr(self, name)) is not None and "change-me" in v.get_secret_value()
        ]
        if placeholders:
            # ConfigError, not ValueError: pydantic passes it through unwrapped,
            # so the message can't carry an `input_value=` echo of the secrets.
            raise ConfigError(
                f"{self.environment}: placeholder secrets from .env.example in "
                + ", ".join(sorted(placeholders))
            )
        return self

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

    def require_app_url(self) -> str:
        if self.app_database_url is None:
            raise ConfigError("APP_DATABASE_URL is not set (see .env.example)")
        return self.app_database_url.get_secret_value()

    def require_reader_url(self) -> str:
        if self.reader_database_url is None:
            raise ConfigError("READER_DATABASE_URL is not set (see .env.example)")
        return self.reader_database_url.get_secret_value()


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
